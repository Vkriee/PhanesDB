# @role: 跨图集多话系列 REST API 路由处理器
"""跨图集多话系列 REST API 路由处理器（自动关联任务调度、系列详情与手动纠偏管理）。"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from ..llm import LlmConfigError, redact_llm_secrets
from ..series import SeriesAutoLinkConflictError
from .context import RequestContext

_RE_AUTOLINK_JOB = re.compile(r"^/api/series/auto-link/([A-Za-z0-9_-]+)$")
_RE_AUTOLINK_CANCEL = re.compile(r"^/api/series/auto-link/([A-Za-z0-9_-]+)/cancel$")
_RE_SERIES_FAV = re.compile(r"^/api/series/(\d+)/favorite$")
_RE_SERIES_ID = re.compile(r"^/api/series/(\d+)$")


def _parse_bool_flag(val: Any, *, default: bool = True) -> bool:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("0", "false", "no", "off"):
        return False
    if s in ("1", "true", "yes", "on"):
        return True
    return default


def _parse_int_list(raw: Any) -> list[int]:
    if not isinstance(raw, list):
        return []
    out: list[int] = []
    seen: set[int] = set()
    for item in raw:
        try:
            v = int(item)
        except (TypeError, ValueError):
            continue
        if v > 0 and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def _resolve_source_and_validate(
    ctx: RequestContext,
    payload: dict[str, Any] | None = None,
    *,
    require_work_as_folder: bool = False,
) -> tuple[str | None, str | None, int]:
    """校验并返回 source；失败时返回 (None, error_msg, http_status)。"""
    raw = ""
    if payload:
        raw = str(payload.get("source") or "").strip()
    if not raw:
        raw = ctx.q_str("source", "").strip()
    if not raw:
        return None, "missing_source", 400
    try:
        db = ctx.server.db.get_db(raw)
    except KeyError:
        return None, f"unknown_source:{raw}", 404
    if require_work_as_folder:
        caps = db.get_capabilities(raw)
        if not caps.work_as_folder:
            return None, f"source_not_work_as_folder:{raw}", 400
    return raw, None, 200


def _broadcast_series_updated(
    ctx: RequestContext,
    *,
    source: str,
    action: str,
    series_id: int | None = None,
    creator_id: int | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    data: dict[str, Any] = {"source": source, "action": action}
    if series_id is not None:
        data["series_id"] = int(series_id)
    if creator_id is not None:
        data["creator_id"] = int(creator_id)
    if extra:
        data.update(extra)
    ctx.server.broadcast_sync({"type": "series_updated", "data": data})
    if hasattr(ctx.server, "schedule_bootstrap_snapshot_refresh"):
        ctx.server.schedule_bootstrap_snapshot_refresh()


async def handle_series_routes(ctx: RequestContext) -> bool:
    srv = ctx.server
    path = ctx.path
    method = ctx.method

    if not path.startswith("/api/series"):
        return False

    # 1. 启动异步 AI 关联多话任务
    if path == "/api/series/auto-link" and method == "POST":
        try:
            payload = ctx.json_body()
        except (ValueError, json.JSONDecodeError):
            await ctx.send_json({"ok": False, "error": "invalid_json"}, status=400)
            return True

        source, err, status = _resolve_source_and_validate(ctx, payload, require_work_as_folder=True)
        if err or not source:
            await ctx.send_json({"ok": False, "error": err}, status=status)
            return True

        try:
            creator_id = int(payload.get("creator_id") or 0)
        except (TypeError, ValueError):
            creator_id = 0
        if creator_id <= 0:
            await ctx.send_json({"ok": False, "error": "invalid_creator_id"}, status=400)
            return True

        mode = str(payload.get("mode") or "incremental").strip().lower()
        try:
            snap = await srv.series_job_manager.start_job(
                source=source,
                creator_id=creator_id,
                mode=mode,
            )
        except SeriesAutoLinkConflictError as exc:
            await ctx.send_json(
                {
                    "ok": False,
                    "error": "job_already_running",
                    "message": str(exc),
                    "active_job_id": exc.active_job_id,
                },
                status=409,
            )
            return True
        except LlmConfigError as exc:
            await ctx.send_json(
                {"ok": False, "error": "llm_not_configured", "message": redact_llm_secrets(str(exc))},
                status=400,
            )
            return True
        except ValueError as exc:
            await ctx.send_json(
                {"ok": False, "error": "invalid_request", "message": redact_llm_secrets(str(exc))},
                status=400,
            )
            return True

        await ctx.send_json({"ok": True, **snap})
        return True

    # 2. 查询某文件夹当前在途自动关联任务
    if path == "/api/series/auto-link" and method == "GET":
        source, err, status = _resolve_source_and_validate(ctx)
        if err or not source:
            await ctx.send_json({"ok": False, "error": err}, status=status)
            return True
        creator_id = ctx.q_int("creator_id", 0)
        if creator_id <= 0:
            await ctx.send_json({"ok": False, "error": "invalid_creator_id"}, status=400)
            return True
        active_job = srv.series_job_manager.get_active_job_for_folder(source, creator_id)
        await ctx.send_json({"ok": True, "job": active_job})
        return True

    # 3. 取消指定自动关联任务
    m_cancel = _RE_AUTOLINK_CANCEL.match(path)
    if m_cancel and method == "POST":
        job_id = m_cancel.group(1)
        snap = await srv.series_job_manager.cancel_job(job_id)
        if snap is None:
            await ctx.send_json({"ok": False, "error": "job_not_found"}, status=404)
            return True
        await ctx.send_json({"ok": True, **snap})
        return True

    # 4. 查询指定自动关联任务状态
    m_job = _RE_AUTOLINK_JOB.match(path)
    if m_job and method == "GET":
        job_id = m_job.group(1)
        snap = srv.series_job_manager.get_job(job_id)
        if snap is None:
            await ctx.send_json({"ok": False, "error": "job_not_found"}, status=404)
            return True
        await ctx.send_json({"ok": True, **snap})
        return True

    # 5. 列出指定文件夹已有系列摘要（供前端「加入已有系列」等选择弹窗使用）
    if path == "/api/series" and method == "GET":
        source, err, status = _resolve_source_and_validate(ctx)
        if err or not source:
            await ctx.send_json({"ok": False, "error": err}, status=status)
            return True
        creator_id = ctx.q_int("creator_id", 0)
        if creator_id <= 0:
            await ctx.send_json({"ok": False, "error": "invalid_creator_id"}, status=400)
            return True
        items = await asyncio.to_thread(srv.db.list_folder_series_summary, creator_id, source=source)
        await ctx.send_json({"ok": True, "items": items})
        return True

    # 6. 手动合并建组（origin='manual', is_locked=1）
    if path == "/api/series" and method == "POST":
        try:
            payload = ctx.json_body()
        except (ValueError, json.JSONDecodeError):
            await ctx.send_json({"ok": False, "error": "invalid_json"}, status=400)
            return True

        source, err, status = _resolve_source_and_validate(ctx, payload, require_work_as_folder=True)
        if err or not source:
            await ctx.send_json({"ok": False, "error": err}, status=status)
            return True

        try:
            creator_id = int(payload.get("creator_id") or 0)
        except (TypeError, ValueError):
            creator_id = 0
        if creator_id <= 0:
            await ctx.send_json({"ok": False, "error": "invalid_creator_id"}, status=400)
            return True

        work_ids = _parse_int_list(payload.get("work_ids"))
        if len(work_ids) < 2:
            await ctx.send_json({"ok": False, "error": "need_at_least_two_works"}, status=400)
            return True

        title = str(payload.get("title") or "").strip()
        try:
            created = await asyncio.to_thread(
                srv.db.create_series,
                source=source,
                creator_id=creator_id,
                work_ids=work_ids,
                title=title,
                origin="manual",
                is_locked=True,
            )
        except ValueError as exc:
            await ctx.send_json({"ok": False, "error": str(exc)}, status=400)
            return True

        _broadcast_series_updated(
            ctx,
            source=source,
            action="created",
            series_id=int(created["id"]),
            creator_id=creator_id,
        )
        await ctx.send_json({"ok": True, "series_id": int(created["id"]), "series": created})
        return True

    # 7. 系列整组切换收藏
    m_fav = _RE_SERIES_FAV.match(path)
    if m_fav and method == "POST":
        series_id = int(m_fav.group(1))
        try:
            payload = ctx.json_body()
        except (ValueError, json.JSONDecodeError):
            payload = {}

        source, err, status = _resolve_source_and_validate(ctx, payload)
        if err or not source:
            await ctx.send_json({"ok": False, "error": err}, status=status)
            return True

        desired: bool | None = None
        if "is_favorite" in payload and payload.get("is_favorite") is not None:
            desired = bool(payload.get("is_favorite"))
        elif "desired" in payload and payload.get("desired") is not None:
            desired = bool(payload.get("desired"))

        res = await asyncio.to_thread(
            srv.db.toggle_series_favorite,
            series_id,
            source=source,
            desired=desired,
        )
        if res is None:
            await ctx.send_json({"ok": False, "error": "series_not_found"}, status=404)
            return True

        is_fav_val = bool(res["is_favorite"])
        fav_count = int(res.get("favorite_count") or 0)
        work_ids_list = res.get("work_ids") or []
        ext_ids_list = res.get("external_work_ids") or []
        for idx, wid in enumerate(work_ids_list):
            ext_wid = ext_ids_list[idx] if idx < len(ext_ids_list) else ""
            srv.broadcast_sync(
                {
                    "type": "favorite_toggled",
                    "data": {
                        "id": int(wid),
                        "work_id": str(ext_wid),
                        "source": source,
                        "is_favorite": is_fav_val,
                        "favorite_count": fav_count,
                    },
                }
            )
        _broadcast_series_updated(
            ctx,
            source=source,
            action="favorite_toggled",
            series_id=series_id,
            extra={"is_favorite": int(is_fav_val), "work_ids": work_ids_list},
        )
        if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
            srv.schedule_bootstrap_snapshot_refresh()
        await ctx.send_json({"ok": True, **res})
        return True

    # 8. 单系列详情 / 更新 / 解散
    m_sid = _RE_SERIES_ID.match(path)
    if m_sid:
        series_id = int(m_sid.group(1))

        if method == "GET":
            source, err, status = _resolve_source_and_validate(ctx)
            if err or not source:
                await ctx.send_json({"ok": False, "error": err}, status=status)
                return True
            detail = await asyncio.to_thread(srv.db.get_series_detail, series_id, source=source)
            if detail is None:
                await ctx.send_json({"ok": False, "error": "series_not_found"}, status=404)
                return True
            await ctx.send_json(detail)
            return True

        if method == "PATCH":
            try:
                payload = ctx.json_body()
            except (ValueError, json.JSONDecodeError):
                await ctx.send_json({"ok": False, "error": "invalid_json"}, status=400)
                return True

            source, err, status = _resolve_source_and_validate(ctx, payload)
            if err or not source:
                await ctx.send_json({"ok": False, "error": err}, status=status)
                return True

            has_title = "title" in payload and payload.get("title") is not None
            add_work_ids = _parse_int_list(payload.get("add_work_ids"))
            ordered_work_ids = _parse_int_list(payload.get("ordered_work_ids"))
            has_remove = "remove_work_id" in payload and payload.get("remove_work_id") is not None

            if not (has_title or add_work_ids or ordered_work_ids or has_remove):
                await ctx.send_json({"ok": False, "error": "no_changes_specified"}, status=400)
                return True

            result_meta: dict[str, Any] = {"series_id": series_id, "dissolved": False}
            creator_id: int | None = None

            if has_title:
                try:
                    renamed = await asyncio.to_thread(
                        srv.db.rename_series,
                        series_id,
                        str(payload.get("title") or ""),
                        source=source,
                        lock=True,
                    )
                except ValueError as exc:
                    await ctx.send_json({"ok": False, "error": str(exc)}, status=400)
                    return True
                if renamed is None:
                    await ctx.send_json({"ok": False, "error": "series_not_found"}, status=404)
                    return True
                result_meta["title"] = renamed["title"]

            if add_work_ids:
                added = await asyncio.to_thread(
                    srv.db.add_works_to_series,
                    series_id,
                    add_work_ids,
                    source=source,
                    ordered_work_ids=ordered_work_ids or None,
                    lock=True,
                )
                if added is None:
                    await ctx.send_json({"ok": False, "error": "series_not_found"}, status=404)
                    return True
                result_meta["added_work_ids"] = added["added_work_ids"]
                result_meta["work_ids"] = added["work_ids"]
            elif ordered_work_ids:
                reordered = await asyncio.to_thread(
                    srv.db.reorder_series_items,
                    series_id,
                    ordered_work_ids,
                    source=source,
                    lock=True,
                )
                if reordered is None:
                    await ctx.send_json({"ok": False, "error": "series_not_found"}, status=404)
                    return True
                result_meta["work_ids"] = reordered["work_ids"]

            if has_remove:
                try:
                    rem_wid = int(payload.get("remove_work_id"))
                except (TypeError, ValueError):
                    await ctx.send_json({"ok": False, "error": "invalid_remove_work_id"}, status=400)
                    return True
                rec_excl = _parse_bool_flag(payload.get("record_exclusions"), default=True)
                rem_res = await asyncio.to_thread(
                    srv.db.remove_work_from_series,
                    series_id,
                    rem_wid,
                    source=source,
                    record_exclusions=rec_excl,
                )
                if rem_res is None:
                    await ctx.send_json({"ok": False, "error": "series_or_member_not_found"}, status=404)
                    return True
                creator_id = int(rem_res["creator_id"])
                result_meta["removed_work_id"] = rem_res["removed_work_id"]
                result_meta["dissolved"] = bool(rem_res["dissolved"])
                result_meta["remaining_work_ids"] = rem_res["remaining_work_ids"]

            detail = None
            if not result_meta["dissolved"]:
                detail = await asyncio.to_thread(srv.db.get_series_detail, series_id, source=source)
                if detail is not None:
                    creator_id = int(detail["creator_id"])

            _broadcast_series_updated(
                ctx,
                source=source,
                action="dissolved" if result_meta["dissolved"] else "updated",
                series_id=series_id,
                creator_id=creator_id,
                extra={"dissolved": result_meta["dissolved"]},
            )
            resp: dict[str, Any] = {"ok": True, **result_meta}
            if detail is not None:
                resp["series"] = detail
            await ctx.send_json(resp)
            return True

        if method == "DELETE":
            try:
                payload = ctx.json_body() if ctx.body_bytes else {}
            except (ValueError, json.JSONDecodeError):
                payload = {}

            source, err, status = _resolve_source_and_validate(ctx, payload)
            if err or not source:
                await ctx.send_json({"ok": False, "error": err}, status=status)
                return True

            raw_excl = payload.get("record_exclusions") if "record_exclusions" in payload else ctx.q_str("record_exclusions", "")
            rec_excl = _parse_bool_flag(raw_excl, default=True)
            res = await asyncio.to_thread(
                srv.db.dissolve_series,
                series_id,
                source=source,
                record_exclusions=rec_excl,
            )
            if res is None:
                await ctx.send_json({"ok": False, "error": "series_not_found"}, status=404)
                return True

            _broadcast_series_updated(
                ctx,
                source=source,
                action="dissolved",
                series_id=series_id,
                creator_id=int(res["creator_id"]),
                extra={"member_work_ids": res.get("member_work_ids") or []},
            )
            await ctx.send_json({"ok": True, **res})
            return True

    return False
