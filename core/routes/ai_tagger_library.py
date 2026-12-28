# @role: 全库一键 AI 打标与 0-GPU 内容分级重算 REST API 路由
"""全库一键 AI 打标、模型删标与 0-GPU 内容分级重算控制面 REST API 路由（零私有直访）。"""

from __future__ import annotations

import asyncio
from typing import Any

from ..app_config import load_app_settings
from ..db.ai_tag_purge import purge_ai_tags_by_model
from ..tagger.library_job import AiLibraryTagConflictError
from ..tagger.rating_recompute import AiRatingRecomputeConflictError
from .context import RequestContext


def _is_ai_pipeline_busy(srv: Any) -> bool:
    lib_mgr = getattr(srv, "ai_library_tagger", None)
    if lib_mgr is not None and callable(getattr(lib_mgr, "is_busy", None)) and lib_mgr.is_busy():
        return True
    recomputer = getattr(srv, "ai_rating_recomputer", None)
    if recomputer is not None and callable(getattr(recomputer, "is_busy", None)) and recomputer.is_busy():
        return True
    jm = getattr(srv, "ai_job_manager", None)
    if jm is not None and callable(getattr(jm, "list_jobs", None)):
        if any(str(j.get("status") or "") in ("queued", "running") for j in (jm.list_jobs() or []) if isinstance(j, dict)):
            return True
    refresher = getattr(srv, "ai_threshold_refresher", None)
    return bool(getattr(refresher, "is_running", False))


def _purge_all_dbs_sync(db_hub: Any, *, family: str, model_id: str, precision: str | None) -> dict[str, int]:
    totals = {"deleted_media": 0, "affected_works": 0, "deleted_faces": 0}
    for _src, db in db_hub.all_dbs():
        res = purge_ai_tags_by_model(db, family=family, model_id=model_id, precision=precision)
        for k in totals:
            totals[k] += int(res.get(k) or 0)
    return totals


def _load_effective_ai_settings(payload: dict[str, Any] | None) -> dict[str, Any]:
    raw = load_app_settings()
    ai_cfg = dict(raw.get("ai_tagging") or {}) if isinstance(raw, dict) else {}
    if isinstance(payload, dict):
        if "enable_face_extract" in payload and payload["enable_face_extract"] is not None:
            ai_cfg["enable_face_extract"] = bool(payload["enable_face_extract"])
    return ai_cfg


async def handle_ai_tagger_library_routes(
    ctx: RequestContext,
    method: str,
    path: str,
) -> bool:
    """分发 `/api/ai-tag/library-*`、`/api/ai-tag/models/purge` 与 `/api/ai-tag/ratings/recompute*`。"""
    if path == "/api/ai-tag/library-stats" and method == "GET":
        mgr = getattr(ctx.server, "ai_library_tagger", None)
        if mgr is None:
            await ctx.send_json({"ok": False, "error": "全库 AI 打标服务尚未就绪"}, status=503)
            return True
        status = await mgr.get_status_async()
        await ctx.send_json({"ok": True, **status})
        return True

    if path == "/api/ai-tag/library-failed" and method == "GET":
        mgr = getattr(ctx.server, "ai_library_tagger", None)
        if mgr is None:
            await ctx.send_json({"ok": False, "error": "全库 AI 打标服务尚未就绪"}, status=503)
            return True
        limit = max(1, min(200, ctx.q_int("limit", 60)))
        offset = max(0, ctx.q_int("offset", 0))
        source = ctx.q_str("source", "").strip().lower() or None
        data = await mgr.get_failed_works_async(limit=limit, offset=offset, source=source)
        await ctx.send_json({"ok": True, **data})
        return True

    if path == "/api/ai-tag/library-job" and method == "POST":
        mgr = getattr(ctx.server, "ai_library_tagger", None)
        if mgr is None:
            await ctx.send_json({"ok": False, "error": "全库 AI 打标服务尚未就绪"}, status=503)
            return True
        if mgr.is_busy():
            snap = mgr.get_job_snapshot()
            await ctx.send_json(
                {
                    "ok": False,
                    "error": f"全库 AI 打标任务已在运行中：{snap.get('job_id', '')}",
                    "active_job_id": snap.get("job_id", ""),
                },
                status=409,
            )
            return True
        recomputer = getattr(ctx.server, "ai_rating_recomputer", None)
        if recomputer is not None and callable(getattr(recomputer, "is_busy", None)) and recomputer.is_busy():
            r_snap = recomputer.get_state() if callable(getattr(recomputer, "get_state", None)) else {}
            r_id = str(r_snap.get("job_id") or "")
            await ctx.send_json(
                {
                    "ok": False,
                    "error": f"内容分级重算任务正在运行中：{r_id}",
                    "active_job_id": r_id,
                },
                status=409,
            )
            return True
        try:
            payload = ctx.json_body()
        except Exception:
            payload = {}
        eff_cfg = _load_effective_ai_settings(payload if isinstance(payload, dict) else {})
        stats = await mgr.get_stats_async()
        try:
            job = mgr.start_library_job(ai_settings=eff_cfg, initial_stats=stats)
        except AiLibraryTagConflictError as exc:
            await ctx.send_json(
                {"ok": False, "error": str(exc), "active_job_id": exc.active_job_id},
                status=409,
            )
            return True
        await ctx.send_json({"ok": True, "job": job, "stats": stats})
        return True

    if path == "/api/ai-tag/library-job/cancel" and method == "POST":
        mgr = getattr(ctx.server, "ai_library_tagger", None)
        if mgr is None:
            await ctx.send_json({"ok": False, "error": "全库 AI 打标服务尚未就绪"}, status=503)
            return True
        job = mgr.cancel_library_job()
        await ctx.send_json({"ok": True, "job": job})
        return True

    if path == "/api/ai-tag/models/purge" and method == "POST":
        try:
            payload = ctx.json_body()
        except Exception:
            await ctx.send_json({"ok": False, "error": "请求体必须为合法 JSON 对象"}, status=400)
            return True
        if not isinstance(payload, dict):
            await ctx.send_json({"ok": False, "error": "请求体必须为 JSON 对象"}, status=400)
            return True

        family = str(payload.get("family") or "").strip().lower()
        raw_mid = payload.get("model_id")
        model_id = raw_mid.strip() if isinstance(raw_mid, str) else ""
        raw_prec = payload.get("precision")
        if raw_prec is None or raw_prec == "":
            precision: str | None = None
        elif isinstance(raw_prec, str):
            precision = raw_prec.strip().lower()
        else:
            precision = "__invalid__"

        if family not in ("wd", "face") or not model_id or precision not in (None, "fp32", "fp16"):
            await ctx.send_json(
                {"ok": False, "error": "参数无效：需要 family(wd|face)、非空 model_id 与可选 precision(fp32|fp16|null)"},
                status=400,
            )
            return True
        if family == "face":
            precision = None

        srv = ctx.server
        if _is_ai_pipeline_busy(srv):
            await ctx.send_json(
                {"ok": False, "error": "请先停止正在运行的打标或阈值刷新任务后再删除打标数据"},
                status=409,
            )
            return True

        db_hub = getattr(srv, "db", None)
        if db_hub is None:
            await ctx.send_json({"ok": False, "error": "数据库尚未就绪"}, status=503)
            return True

        totals = await asyncio.to_thread(
            _purge_all_dbs_sync,
            db_hub,
            family=family,
            model_id=model_id,
            precision=precision,
        )
        if totals["deleted_media"] > 0 or totals["affected_works"] > 0 or totals["deleted_faces"] > 0:
            broadcast = getattr(srv, "broadcast_sync", None)
            if callable(broadcast):
                broadcast(
                    {
                        "type": "work_tags_updated",
                        "data": {
                            "action": "ai_model_purged",
                            "family": family,
                            "model_id": model_id,
                            "precision": precision,
                            **totals,
                        },
                    }
                )
        await ctx.send_json(
            {"ok": True, "family": family, "model_id": model_id, "precision": precision, **totals}
        )
        return True

    if path == "/api/ai-tag/ratings/recompute" and method == "GET":
        recomputer = getattr(ctx.server, "ai_rating_recomputer", None)
        if recomputer is None:
            await ctx.send_json({"ok": False, "error": "内容分级重算服务尚未就绪"}, status=503)
            return True
        await ctx.send_json({"ok": True, "job": recomputer.get_state()})
        return True

    if path == "/api/ai-tag/ratings/recompute" and method == "POST":
        recomputer = getattr(ctx.server, "ai_rating_recomputer", None)
        if recomputer is None:
            await ctx.send_json({"ok": False, "error": "内容分级重算服务尚未就绪"}, status=503)
            return True
        try:
            job = recomputer.start()
        except AiRatingRecomputeConflictError as exc:
            await ctx.send_json(
                {"ok": False, "error": str(exc), "active_job_id": exc.active_job_id},
                status=409,
            )
            return True
        await ctx.send_json({"ok": True, "job": job}, status=202)
        return True

    if path == "/api/ai-tag/ratings/recompute/cancel" and method == "POST":
        recomputer = getattr(ctx.server, "ai_rating_recomputer", None)
        if recomputer is None:
            await ctx.send_json({"ok": False, "error": "内容分级重算服务尚未就绪"}, status=503)
            return True
        job = recomputer.cancel()
        await ctx.send_json({"ok": True, "job": job})
        return True

    return False
