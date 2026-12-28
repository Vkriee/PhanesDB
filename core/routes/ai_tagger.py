# @role: 本地 AI 打标控制面与模型管理 REST API 路由
"""本地 AI 打标控制面与模型管理 REST API 路由。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from typing import Any

from ..app_config import PROJECT_ROOT, load_app_settings, update_app_settings
from ..db.ai_tag_ops import (
    clear_folder_ai_data,
    get_model_coverage_stats,
    resolve_ai_tag_thresholds,
    set_work_rating_locked,
)
from ..tagger.hardware import detect_hardware
from ..tagger.job_manager import AiTaggingConflictError
from ..tagger.models import (
    ModelChecksumError,
    ModelDownloadCancelled,
    download_model_profile,
    get_model_profile,
    list_model_profiles,
)
from ..tagger.pipeline import TaggingJobOptions
from ..tagger.worker_client import resolve_ai_python_executable
from .ai_tagger_library import handle_ai_tagger_library_routes
from .context import RequestContext
_RE_JOB_ID = re.compile(r"^/api/ai-tag/jobs/([A-Za-z0-9_-]+)$")
_RE_JOB_CANCEL = re.compile(r"^/api/ai-tag/jobs/([A-Za-z0-9_-]+)/cancel$")
def _parse_bool(val: Any, default: bool = False) -> bool:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def _parse_optional_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        iv = int(val)
        return iv if iv > 0 else None
    except (TypeError, ValueError):
        return None


def _parse_int_list(raw: Any) -> list[int] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        return []
    out: list[int] = []
    seen: set[int] = set()
    for x in raw:
        try:
            iv = int(x)
        except (TypeError, ValueError):
            continue
        if iv > 0 and iv not in seen:
            seen.add(iv)
            out.append(iv)
    return out


def _resolve_models_dir(settings: dict[str, Any]) -> str:
    ai_cfg = settings.get("ai_tagging") if isinstance(settings, dict) else {}
    raw = str((ai_cfg or {}).get("models_dir") or "data/ai_models").strip()
    if os.path.isabs(raw):
        return os.path.normpath(raw)
    return os.path.normpath(os.path.join(PROJECT_ROOT, raw))


def _get_downloads_registry(srv: Any) -> dict[str, dict[str, Any]]:
    reg = getattr(srv, "_ai_model_downloads", None)
    if reg is None:
        reg = {}
        setattr(srv, "_ai_model_downloads", reg)
    return reg


def _serialize_download_state(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "model_id": entry.get("model_id", ""),
        "status": entry.get("status", "idle"),
        "filename": entry.get("filename", ""),
        "downloaded_bytes": int(entry.get("downloaded_bytes") or 0),
        "total_bytes": entry.get("total_bytes"),
        "percent": entry.get("percent"),
        "error": entry.get("error", ""),
        "started_at": int(entry.get("started_at") or 0),
        "updated_at": int(entry.get("updated_at") or 0),
    }


def _start_model_download_task(
    srv: Any,
    model_id: str,
    *,
    models_root: str,
    force: bool = False,
) -> dict[str, Any]:
    profile = get_model_profile(model_id)
    reg = _get_downloads_registry(srv)
    existing = reg.get(profile.model_id)
    if existing and existing.get("status") in ("queued", "downloading"):
        return _serialize_download_state(existing)

    cancel_ev = threading.Event()
    now_ts = int(time.time())
    state: dict[str, Any] = {
        "model_id": profile.model_id,
        "status": "downloading",
        "filename": "",
        "downloaded_bytes": 0,
        "total_bytes": None,
        "percent": 0.0,
        "error": "",
        "started_at": now_ts,
        "updated_at": now_ts,
        "cancel_event": cancel_ev,
        "task": None,
    }
    reg[profile.model_id] = state
    last_emit = [0.0]

    def _emit(force_emit: bool = False) -> None:
        now_m = time.monotonic()
        if not force_emit and (now_m - last_emit[0]) < 0.25:
            return
        last_emit[0] = now_m
        state["updated_at"] = int(time.time())
        srv.broadcast_sync({"type": "ai_model_download_progress", "data": _serialize_download_state(state)})

    def _progress_cb(filename: str, downloaded: int, total: int | None) -> None:
        state["filename"] = str(filename or "")
        state["downloaded_bytes"] = int(downloaded or 0)
        state["total_bytes"] = int(total) if total else None
        if total and total > 0:
            state["percent"] = round(min(100.0, (float(downloaded) / float(total)) * 100.0), 2)
        _emit(force_emit=False)

    async def _runner() -> None:
        _emit(force_emit=True)
        try:
            await asyncio.to_thread(
                download_model_profile,
                profile,
                models_root,
                force=force,
                progress_cb=_progress_cb,
                cancel_check=cancel_ev.is_set,
            )
            state["status"] = "completed"
            state["percent"] = 100.0
            state["error"] = ""
        except ModelDownloadCancelled:
            state["status"] = "cancelled"
            state["error"] = "用户取消下载"
        except ModelChecksumError as exc:
            state["status"] = "failed"
            state["error"] = f"校验失败: {exc}"
        except Exception as exc:
            state["status"] = "failed"
            state["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            _emit(force_emit=True)

    state["task"] = asyncio.create_task(_runner())
    return _serialize_download_state(state)


def _compute_folder_stats_sync(db: Any, creator_id: int, ai_cfg: dict[str, Any]) -> dict[str, Any]:
    conn = db._get_conn()
    active_wd = str(ai_cfg.get("active_wd_model") or "").strip()

    total_works = int(
        conn.execute(
            "SELECT COUNT(*) FROM works WHERE creator_id = ? AND trashed_at = 0 AND cover_rel_path != ''",
            (creator_id,),
        ).fetchone()[0]
        or 0
    )
    total_media = int(
        conn.execute(
            """
            SELECT COUNT(*) FROM media_files mf
            JOIN works w ON w.id = mf.work_id
            WHERE w.creator_id = ? AND w.trashed_at = 0 AND w.cover_rel_path != ''
            """,
            (creator_id,),
        ).fetchone()[0]
        or 0
    )
    untagged_works = int(
        conn.execute(
            """
            SELECT COUNT(*) FROM works w
            WHERE w.creator_id = ? AND w.trashed_at = 0 AND w.cover_rel_path != ''
              AND NOT EXISTS (
                  SELECT 1 FROM media_ai_state mas
                  WHERE mas.work_id = w.id AND mas.wd_done = 1
              )
            """,
            (creator_id,),
        ).fetchone()[0]
        or 0
    )
    upgradeable_works = int(
        conn.execute(
            """
            SELECT COUNT(DISTINCT w.id) FROM works w
            JOIN media_ai_state mas ON mas.work_id = w.id
            WHERE w.creator_id = ? AND w.trashed_at = 0 AND w.cover_rel_path != ''
              AND (mas.wd_done = 1 AND mas.wd_model != ?)
            """,
            (creator_id, active_wd),
        ).fetchone()[0]
        or 0
    )
    return {
        "creator_id": creator_id,
        "total_works": total_works,
        "total_media": total_media,
        "untagged_works": untagged_works,
        "upgradeable_works": upgradeable_works,
        "active_wd_model": active_wd,
    }


def _collect_coverage_sync(srv: Any, settings: dict[str, Any]) -> dict[str, Any]:
    ai_cfg = settings.get("ai_tagging") if isinstance(settings, dict) else {}
    models_root = _resolve_models_dir(settings)
    per_source: dict[str, Any] = {}

    total_works = 0
    total_media = 0
    tagged_works = 0
    faced_works = 0
    wd_agg: dict[str, dict[str, int]] = {}
    face_agg: dict[str, dict[str, int]] = {}
    wd_prec_agg: dict[tuple[str, str], dict[str, int]] = {}

    for src, db in srv.db.all_dbs():
        st = get_model_coverage_stats(db)
        per_source[src] = dict(st)

        total_works += int(st["total_works"])
        total_media += int(st["total_media"])
        tagged_works += int(st["tagged_works"])
        faced_works += int(st["faced_works"])

        for bucket, target in (
            (st["wd_models"], wd_agg),
            (st["face_models"], face_agg),
        ):
            for slug, counts in bucket.items():
                cur = target.setdefault(slug, {"works": 0, "media": 0})
                cur["works"] += int(counts.get("works") or 0)
                cur["media"] += int(counts.get("media") or 0)

        for item in st.get("wd_model_precisions") or ():
            key = (str(item.get("model_id") or ""), "fp16" if item.get("precision") == "fp16" else "fp32")
            if key[0]:
                cur = wd_prec_agg.setdefault(key, {"works": 0, "media": 0})
                cur["works"] += int(item.get("works") or 0)
                cur["media"] += int(item.get("media") or 0)

    wd_model_precisions = [
        {"model_id": mid, "precision": prec, "works": cnt["works"], "media": cnt["media"]}
        for (mid, prec), cnt in sorted(wd_prec_agg.items())
        if cnt["media"] > 0
    ]
    buckets = [
        {"family": "wd", **item} for item in wd_model_precisions
    ] + [
        {"family": "face", "model_id": slug, "precision": None, "works": cnt["works"], "media": cnt["media"]}
        for slug, cnt in sorted(face_agg.items())
        if cnt["media"] > 0
    ]

    active_wd = str((ai_cfg or {}).get("active_wd_model") or "")
    active_face = str((ai_cfg or {}).get("active_face_model") or "")
    profiles = [p.to_dict(models_root=models_root) for p in list_model_profiles()]
    return {
        "active": {
            "active_wd_model": active_wd,
            "active_face_model": active_face,
        },
        "global": {
            "total_works": total_works,
            "total_media": total_media,
            "tagged_works": tagged_works,
            "faced_works": faced_works,
            "wd_models": wd_agg,
            "face_models": face_agg,
            "wd_model_precisions": wd_model_precisions,
            "buckets": buckets,
        },
        "profiles": profiles,
        "sources": per_source,
    }


def _query_faces_sync(
    srv: Any,
    *,
    source: str | None,
    work_id: int | None,
    media_id: int | None,
    creator_id: int | None,
    limit: int,
) -> list[dict[str, Any]]:
    dbs = [(source, srv.db.get_db(source))] if source else list(srv.db.all_dbs())
    items: list[dict[str, Any]] = []
    for src, db in dbs:
        conn = db._get_conn()
        where = ["w.trashed_at = 0"]
        params: list[Any] = []
        if work_id is not None:
            where.append("f.work_id = ?")
            params.append(work_id)
        if media_id is not None:
            where.append("f.media_id = ?")
            params.append(media_id)
        if creator_id is not None:
            where.append("w.creator_id = ?")
            params.append(creator_id)
        rows = conn.execute(
            f"""
            SELECT
                f.id, f.media_id, f.work_id, f.face_index,
                f.bbox_json, f.score, f.model_name, f.person_id, f.created_at,
                mf.rel_path, mf.media_index, w.creator_id
            FROM media_faces f
            JOIN works w ON w.id = f.work_id
            LEFT JOIN media_files mf ON mf.id = f.media_id
            WHERE {' AND '.join(where)}
            ORDER BY f.score DESC, f.id DESC
            LIMIT ?
            """,
            [*params, limit],
        ).fetchall()
        for r in rows:
            bbox: list[Any] = []
            try:
                parsed = json.loads(str(r["bbox_json"] or "[]"))
                if isinstance(parsed, list):
                    bbox = parsed
            except Exception:
                bbox = []
            items.append(
                {
                    "id": int(r["id"]),
                    "source": src,
                    "media_id": int(r["media_id"]),
                    "work_id": int(r["work_id"]),
                    "creator_id": int(r["creator_id"] or 0),
                    "media_index": int(r["media_index"] or 0),
                    "rel_path": str(r["rel_path"] or ""),
                    "face_index": int(r["face_index"] or 0),
                    "bbox": bbox,
                    "score": round(float(r["score"] or 0.0), 4),
                    "model_name": str(r["model_name"] or ""),
                    "person_id": int(r["person_id"]) if r["person_id"] is not None else None,
                    "created_at": int(r["created_at"] or 0),
                }
            )
    items.sort(key=lambda x: (-x["score"], -x["id"]))
    return items[:limit]


async def handle_ai_tagger_routes(ctx: RequestContext) -> bool:
    """分发 `/api/ai-tag/*` 路由。"""
    path = ctx.path
    if not path.startswith("/api/ai-tag"):
        return False

    srv, method = ctx.server, ctx.method
    if await handle_ai_tagger_library_routes(ctx, method, path):
        return True
    # ---------------- 1. 运行态 ----------------
    if path == "/api/ai-tag/runtime" and method == "GET":
        settings = load_app_settings()
        ai_cfg = settings.get("ai_tagging") or {}
        models_root = _resolve_models_dir(settings)
        ai_python = resolve_ai_python_executable(ai_cfg.get("ai_venv_path"), project_root=PROJECT_ROOT)
        hw = await asyncio.to_thread(detect_hardware)
        profiles = [p.to_dict(models_root=models_root) for p in list_model_profiles()]
        downloads = {k: _serialize_download_state(v) for k, v in _get_downloads_registry(srv).items()}
        active_jobs = [
            j for j in srv.ai_job_manager.list_jobs(limit=20) if j.get("status") in ("queued", "running")
        ]
        await ctx.send_json(
            {
                "ai_venv_path": ai_cfg.get("ai_venv_path", ".venv"),
                "ai_python": ai_python,
                "ai_venv_ready": os.path.isfile(ai_python),
                "models_dir": models_root,
                "hardware": hw.to_dict(),
                "config": ai_cfg,
                "profiles": profiles,
                "active_jobs_count": len(active_jobs),
                "downloads": downloads,
            }
        )
        return True

    # ---------------- 2. 模型覆盖率、下载、无痛换模与清理 ----------------
    if path == "/api/ai-tag/models/coverage" and method == "GET":
        settings = load_app_settings()
        cov = await asyncio.to_thread(_collect_coverage_sync, srv, settings)
        await ctx.send_json(cov)
        return True

    if path == "/api/ai-tag/models/download" and method == "POST":
        payload = ctx.json_body()
        model_id = str(payload.get("model_id") or "").strip()
        if not model_id:
            await ctx.send_json({"ok": False, "error": "缺少 model_id"}, status=400)
            return True
        try:
            get_model_profile(model_id)
        except KeyError:
            await ctx.send_json({"ok": False, "error": f"未注册的模型: {model_id}"}, status=404)
            return True

        settings = load_app_settings()
        models_root = _resolve_models_dir(settings)
        state = _start_model_download_task(
            srv,
            model_id,
            models_root=models_root,
            force=_parse_bool(payload.get("force"), False),
        )
        await ctx.send_json({"ok": True, "download": state}, status=202)
        return True

    if path == "/api/ai-tag/models/download/cancel" and method == "POST":
        payload = ctx.json_body()
        model_id = str(payload.get("model_id") or "").strip()
        reg = _get_downloads_registry(srv)
        entry = reg.get(model_id)
        if not entry:
            await ctx.send_json({"ok": False, "error": "无进行中的下载任务"}, status=404)
            return True
        ev = entry.get("cancel_event")
        if ev is not None:
            ev.set()
        await ctx.send_json({"ok": True, "model_id": model_id})
        return True

    if path == "/api/ai-tag/models/switch" and method == "POST":
        payload = ctx.json_body()
        if not isinstance(payload, dict):
            await ctx.send_json({"ok": False, "error": "请求体必须为 JSON 对象"}, status=400)
            return True

        ai_patch: dict[str, Any] = {}
        model_checks = (
            ("active_wd_model", "tagger_danbooru"),
            ("active_face_model", "face_detector"),
        )
        for field_name, expected_family in model_checks:
            if field_name in payload and payload[field_name] is not None:
                mid = str(payload[field_name]).strip()
                try:
                    prof = get_model_profile(mid)
                except KeyError:
                    await ctx.send_json({"ok": False, "error": f"未注册的模型: {mid}"}, status=400)
                    return True
                if prof.family != expected_family:
                    await ctx.send_json(
                        {"ok": False, "error": f"{field_name} 需要 {expected_family} 族模型，收到 {prof.family}"},
                        status=400,
                    )
                    return True
                ai_patch[field_name] = mid

        for opt_key in ("pacing_mode", "questionable_as_r18"):
            if opt_key in payload:
                ai_patch[opt_key] = payload[opt_key]
        if "fp16_enabled" in payload:
            if not isinstance(payload["fp16_enabled"], bool):
                await ctx.send_json({"ok": False, "error": "fp16_enabled 必须为布尔值"}, status=400)
                return True
            ai_patch["fp16_enabled"] = payload["fp16_enabled"]

        updated_settings = await asyncio.to_thread(update_app_settings, {"ai_tagging": ai_patch})
        srv.settings = updated_settings
        new_ai = updated_settings["ai_tagging"]
        if ("pacing_mode" in ai_patch or "fp16_enabled" in ai_patch) and hasattr(getattr(srv, "ai_worker_client", None), "update_runtime_config"):
            await srv.ai_worker_client.update_runtime_config(**{k: new_ai.get(k) for k in ("pacing_mode", "fp16_enabled") if k in ai_patch})

        if hasattr(srv, "broadcast_sync"):
            srv.broadcast_sync({"type": "ai_tagging_updated", "data": {"config": new_ai}})

        await ctx.send_json(
            {
                "ok": True,
                "config": new_ai,
            }
        )
        return True

    # ---------------- 3. 文件夹打标任务与标签/分级/人脸管理 ----------------
    if path == "/api/ai-tag/folder-stats" and method == "GET":
        source = ctx.q_str("source", "").strip().lower()
        creator_id = _parse_optional_int(ctx.q_str("creator_id", ""))
        if not source or creator_id is None:
            await ctx.send_json({"error": "缺少 source 或 creator_id"}, status=400)
            return True
        try:
            db = srv.db.get_db(source)
        except KeyError:
            await ctx.send_json({"error": f"未知数据源: {source}"}, status=404)
            return True
        settings = load_app_settings()
        stats = await asyncio.to_thread(_compute_folder_stats_sync, db, creator_id, settings.get("ai_tagging") or {})
        await ctx.send_json({"source": source, **stats})
        return True

    if path == "/api/ai-tag/jobs" and method == "POST":
        payload = ctx.json_body()
        source = str(payload.get("source") or "").strip().lower()
        creator_id = _parse_optional_int(payload.get("creator_id"))
        if not source or creator_id is None:
            await ctx.send_json({"ok": False, "error": "必须指定 source 与 creator_id（禁止全库打标）"}, status=400)
            return True
        try:
            srv.db.get_db(source)
        except KeyError:
            await ctx.send_json({"ok": False, "error": f"未知数据源: {source}"}, status=404)
            return True
        try:
            opts = TaggingJobOptions(
                source=source,
                creator_id=creator_id,
                work_ids=_parse_int_list(payload.get("work_ids")),
                enable_wd14=_parse_bool(payload.get("enable_wd14"), True),
                enable_rating=_parse_bool(payload.get("enable_rating"), True),
                enable_face_extract=_parse_bool(payload.get("enable_face_extract"), False),
                gallery_sampling=str(payload.get("gallery_sampling") or "adaptive"),
                sample_k=_parse_optional_int(payload.get("sample_k")),
                include_video_keyframes=_parse_bool(payload.get("include_video_keyframes"), True),
                force_recompute=_parse_bool(payload.get("force_recompute"), False),
                batch_size=_parse_optional_int(payload.get("batch_size")),
            )
            state = srv.ai_job_manager.start_job(opts)
        except ValueError as exc:
            await ctx.send_json({"ok": False, "error": str(exc)}, status=400)
            return True
        except AiTaggingConflictError as exc:
            await ctx.send_json(
                {
                    "ok": False,
                    "error": str(exc),
                    "active_job_id": exc.active_job_id,
                    "source": exc.source,
                    "creator_id": exc.creator_id,
                },
                status=409,
            )
            return True

        await ctx.send_json({"ok": True, "job": state.to_dict()}, status=202)
        return True

    if path == "/api/ai-tag/jobs" and method == "GET":
        source = ctx.q_str("source", "").strip().lower() or None
        creator_id = _parse_optional_int(ctx.q_str("creator_id", ""))
        restore_flag = _parse_bool(ctx.q_str("restore", ""), False)
        limit = max(1, min(100, ctx.q_int("limit", 50)))
        if restore_flag:
            data = srv.ai_job_manager.restore(source=source, creator_id=creator_id)
            await ctx.send_json(data)
            return True
        jobs = srv.ai_job_manager.list_jobs(source=source, creator_id=creator_id, limit=limit)
        await ctx.send_json({"jobs": jobs})
        return True

    m_job_cancel = _RE_JOB_CANCEL.match(path)
    if m_job_cancel and method == "POST":
        job_id = m_job_cancel.group(1)
        st = srv.ai_job_manager.cancel_job(job_id)
        if st is None:
            await ctx.send_json({"ok": False, "error": f"任务不存在: {job_id}"}, status=404)
            return True
        await ctx.send_json({"ok": True, "job": st.to_dict()})
        return True

    m_job_get = _RE_JOB_ID.match(path)
    if m_job_get and method == "GET":
        job_id = m_job_get.group(1)
        st = srv.ai_job_manager.get_job(job_id)
        if st is None:
            await ctx.send_json({"error": f"任务不存在: {job_id}"}, status=404)
            return True
        await ctx.send_json({"job": st.to_dict()})
        return True

    if path == "/api/ai-tag/clear" and method == "POST":
        payload = ctx.json_body()
        source = str(payload.get("source") or "").strip().lower()
        creator_id = _parse_optional_int(payload.get("creator_id"))
        work_ids = _parse_int_list(payload.get("work_ids"))
        if not source or creator_id is None:
            await ctx.send_json({"ok": False, "error": "必须指定 source 与 creator_id"}, status=400)
            return True
        try:
            db = srv.db.get_db(source)
        except KeyError:
            await ctx.send_json({"ok": False, "error": f"未知数据源: {source}"}, status=404)
            return True

        settings = load_app_settings()
        th = resolve_ai_tag_thresholds(db, (settings.get("ai_tagging") or {}).get("tag_thresholds"))
        cleared = await asyncio.to_thread(clear_folder_ai_data, db, creator_id, work_ids=work_ids, thresholds=th)
        srv.broadcast_sync(
            {
                "type": "work_tags_updated",
                "data": {
                    "source": source,
                    "creator_id": creator_id,
                    "work_ids": cleared.get("cleared_work_ids") or [],
                    "action": "ai_cleared",
                },
            }
        )
        await ctx.send_json({"ok": True, "source": source, **cleared})
        return True

    if path == "/api/ai-tag/thresholds/apply" and method == "POST":
        payload = ctx.json_body()
        raw_th = payload.get("tag_thresholds") if isinstance(payload.get("tag_thresholds"), dict) else payload
        patch_th: dict[str, Any] = {}
        for k in ("general", "character"):
            if k in raw_th and raw_th[k] is not None:
                patch_th[k] = raw_th[k]
        if not patch_th:
            await ctx.send_json({"ok": False, "error": "缺少 general 或 character 阈值"}, status=400)
            return True

        updated_settings = await asyncio.to_thread(
            update_app_settings, {"ai_tagging": {"tag_thresholds": patch_th}}
        )
        srv.settings = updated_settings
        eff_th = updated_settings["ai_tagging"]["tag_thresholds"]

        dbs_dict = dict(srv.db.all_dbs())
        for db in dbs_dict.values():
            setattr(db, "_ai_tag_thresholds", dict(eff_th))

        refresh_started = False
        if _parse_bool(payload.get("refresh_fts"), True) and dbs_dict:
            srv.ai_threshold_refresher.schedule_refresh(
                dbs_dict,
                eff_th,
                on_progress=lambda info: srv.broadcast_sync({"type": "ai_thresholds_fts_progress", "data": info}),
            )
            refresh_started = True

        await ctx.send_json(
            {
                "ok": True,
                "tag_thresholds": eff_th,
                "fts_refresh_scheduled": refresh_started,
            }
        )
        return True

    if path == "/api/ai-tag/rating" and method == "POST":
        payload = ctx.json_body()
        source = str(payload.get("source") or "").strip().lower()
        work_id = _parse_optional_int(payload.get("work_id"))
        rating_level = str(payload.get("rating_level") or "").strip().lower()
        locked = _parse_bool(payload.get("locked"), True)
        if not source or work_id is None or not rating_level:
            await ctx.send_json({"ok": False, "error": "必须提供 source、work_id 与 rating_level"}, status=400)
            return True
        try:
            db = srv.db.get_db(source)
        except KeyError:
            await ctx.send_json({"ok": False, "error": f"未知数据源: {source}"}, status=404)
            return True
        try:
            res = await asyncio.to_thread(set_work_rating_locked, db, work_id, rating_level, locked=locked)
        except ValueError as exc:
            await ctx.send_json({"ok": False, "error": str(exc)}, status=400)
            return True
        if res is None:
            await ctx.send_json({"ok": False, "error": "作品不存在"}, status=404)
            return True

        srv.broadcast_sync(
            {
                "type": "work_tags_updated",
                "data": {"source": source, "work_ids": [work_id], "action": "rating_updated", **res},
            }
        )
        await ctx.send_json({"ok": True, "source": source, **res})
        return True

    if path == "/api/ai-tag/faces" and method == "GET":
        source = ctx.q_str("source", "").strip().lower() or None
        work_id = _parse_optional_int(ctx.q_str("work_id", ""))
        media_id = _parse_optional_int(ctx.q_str("media_id", ""))
        creator_id = _parse_optional_int(ctx.q_str("creator_id", ""))
        if (work_id is not None or media_id is not None or creator_id is not None) and not source:
            await ctx.send_json(
                {"error": "指定 work_id、media_id 或 creator_id 时必须同时指定 source"},
                status=400,
            )
            return True
        limit = max(1, min(500, ctx.q_int("limit", 100)))
        if source:
            try:
                srv.db.get_db(source)
            except KeyError:
                await ctx.send_json({"error": f"未知数据源: {source}"}, status=404)
                return True
        items = await asyncio.to_thread(
            _query_faces_sync,
            srv,
            source=source,
            work_id=work_id,
            media_id=media_id,
            creator_id=creator_id,
            limit=limit,
        )
        await ctx.send_json({"items": items, "total": len(items)})
        return True

    return False
