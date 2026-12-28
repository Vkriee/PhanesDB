"""回收站（垃圾桶）REST API 路由与 30 天到期清理执行器 (core/routes/trash.py)。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from ..db.trash_ops import DEFAULT_TRASH_RETENTION_DAYS, VALID_TRASH_ACTIONS
from ..plugin_manager.hook_loader import OnlineActionError
from .context import RequestContext
from .work_actions import (
    _parse_work_ids,
    _should_abort_batch,
    execute_plugin_unfavorite,
    resolve_creator_folder_capabilities,
)


def _parse_series_targets(payload: dict[str, Any], default_source: str = "") -> dict[str, list[int]]:
    """解析 series_ids / series_id 或 items 中的 series_id 归属。"""
    by_source: dict[str, list[int]] = {}
    seen: dict[str, set[int]] = {}

    def _add(src: str, sid: int) -> None:
        if sid > 0 and src:
            s = seen.setdefault(src, set())
            if sid not in s:
                s.add(sid)
                by_source.setdefault(src, []).append(sid)

    raw_items = payload.get("items")
    if isinstance(raw_items, list):
        for entry in raw_items:
            if not isinstance(entry, dict) or entry.get("series_id") is None:
                continue
            try:
                sid = int(entry.get("series_id") or 0)
            except (TypeError, ValueError):
                continue
            src = str(entry.get("source") or default_source or "").strip().lower()
            _add(src, sid)

    raw_sids = payload.get("series_ids")
    if raw_sids is None and payload.get("series_id") is not None:
        raw_sids = [payload.get("series_id")]
    if isinstance(raw_sids, list):
        src = str(payload.get("source") or default_source or "").strip().lower()
        for item in raw_sids:
            try:
                _add(src, int(item))
            except (TypeError, ValueError):
                continue

    return by_source


def _parse_grouped_targets(payload: dict[str, Any], default_source: str = "") -> dict[str, list[int]]:
    """支持 items=[{id, source}]（跨源批量）或 ids=[...]+source（单源批量）两种入参。"""
    by_source: dict[str, list[int]] = {}
    seen: dict[str, set[int]] = {}

    raw_items = payload.get("items")
    if isinstance(raw_items, list) and raw_items:
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            try:
                wid = int(entry.get("id") or 0)
            except (TypeError, ValueError):
                continue
            src = str(entry.get("source") or default_source or "").strip().lower()
            if wid > 0 and src:
                s = seen.setdefault(src, set())
                if wid not in s:
                    s.add(wid)
                    by_source.setdefault(src, []).append(wid)
        return by_source

    ids = _parse_work_ids(payload)
    src = str(payload.get("source") or default_source or "").strip().lower()
    if ids and src:
        by_source[src] = ids
    return by_source


def _default_unfav_actions_for_source(srv: Any, source: str) -> list[str]:
    try:
        plugin = srv.plugin_manager.get_plugin(source)
        manifest = plugin.manifest if plugin is not None else {}
        ui_cfg = manifest.get("online_unfav_ui") if isinstance(manifest, dict) else None
        if isinstance(ui_cfg, dict) and isinstance(ui_cfg.get("default_actions"), list):
            acts = [str(a).strip() for a in ui_cfg["default_actions"] if str(a).strip()]
            if acts:
                return acts
    except Exception:
        pass
    return ["like", "bookmark"]


def _total_trash_count(srv: Any, *, source: str | None = None) -> int:
    work_cnt = int(srv.db.count_trash_items(source=source))
    folder_fn = getattr(srv.db, "count_trash_folders", None)
    return work_cnt + (int(folder_fn(source=source)) if callable(folder_fn) else 0)


async def execute_trash_purge(
    srv: Any,
    groups: list[dict[str, Any]],
    *,
    force_local: bool = False,
    defer_on_unfav_failure: bool = False,
    throttle_sec: float = 0.25,
) -> dict[str, Any]:
    """执行回收站条目彻底清除（含远端取消收藏单次合并执行、熔断保护与磁盘+DB 清理）。"""
    purged_work_ids: list[int] = []
    purged_items: list[dict[str, Any]] = []
    removed_disk_files = 0
    failed: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    aborted_sources: set[str] = set()
    unfav_attempted_sources: dict[str, int] = {}

    for group in groups:
        source = str(group.get("source") or "").strip().lower()
        work_id_str = str(group.get("work_id") or "").strip()
        work_row_ids = [int(w) for w in (group.get("work_row_ids") or []) if int(w) > 0]
        primary_wid = int(group.get("primary_work_row_id") or (work_row_ids[0] if work_row_ids else 0))
        action_type = str(group.get("action_type") or "delete").strip().lower()
        action_payload = group.get("action_payload") if isinstance(group.get("action_payload"), dict) else {}

        if not source or not work_row_ids or primary_wid <= 0:
            continue

        if action_type == "unfavorite" and not force_local:
            if source in aborted_sources:
                err_msg = "同站点前序在线取消收藏触发熔断，已跳过"
                if defer_on_unfav_failure:
                    await asyncio.to_thread(
                        srv.db.defer_trash_expiry,
                        work_row_ids,
                        source=source,
                        last_error=err_msg,
                    )
                    deferred.append({"id": primary_wid, "source": source, "work_id": work_id_str, "error": err_msg})
                else:
                    failed.append({"id": primary_wid, "source": source, "work_id": work_id_str, "error": err_msg})
                continue

            if unfav_attempted_sources.get(source, 0) > 0 and throttle_sec > 0:
                await asyncio.sleep(throttle_sec)
            unfav_attempted_sources[source] = unfav_attempted_sources.get(source, 0) + 1

            detail = await asyncio.to_thread(srv.db.get_work_detail, primary_wid, source=source)
            if detail is not None:
                raw_actions = action_payload.get("actions")
                actions = (
                    [str(a).strip() for a in raw_actions if str(a).strip()]
                    if isinstance(raw_actions, list) and raw_actions
                    else _default_unfav_actions_for_source(srv, source)
                )
                try:
                    await execute_plugin_unfavorite(
                        srv,
                        source,
                        detail,
                        actions=actions,
                        payload=action_payload,
                    )
                except OnlineActionError as ex:
                    err_msg = str(ex)
                    if _should_abort_batch(err_msg):
                        aborted_sources.add(source)
                    if defer_on_unfav_failure:
                        await asyncio.to_thread(
                            srv.db.defer_trash_expiry,
                            work_row_ids,
                            source=source,
                            last_error=err_msg,
                        )
                        deferred.append(
                            {"id": primary_wid, "source": source, "work_id": work_id_str, "error": err_msg}
                        )
                    else:
                        failed.append(
                            {"id": primary_wid, "source": source, "work_id": work_id_str, "error": err_msg}
                        )
                    continue
                except Exception as ex:
                    err_msg = f"在线取消收藏失败: {type(ex).__name__}"
                    if defer_on_unfav_failure:
                        await asyncio.to_thread(
                            srv.db.defer_trash_expiry,
                            work_row_ids,
                            source=source,
                            last_error=err_msg,
                        )
                        deferred.append(
                            {"id": primary_wid, "source": source, "work_id": work_id_str, "error": err_msg}
                        )
                    else:
                        failed.append(
                            {"id": primary_wid, "source": source, "work_id": work_id_str, "error": err_msg}
                        )
                    continue

        for wid in work_row_ids:
            try:
                del_res = await asyncio.to_thread(
                    srv.db.delete_work, wid, delete_disk_files=True, source=source
                )
                removed_disk_files += int(del_res.get("removed_disk_files") or 0)
                purged_work_ids.append(wid)
                purged_items.append({"id": wid, "source": source})
            except KeyError:
                continue

    trash_count = await asyncio.to_thread(_total_trash_count, srv)
    if purged_work_ids:
        srv.broadcast_sync(
            {
                "type": "trash_updated",
                "data": {
                    "action": "purged",
                    "trash_count": trash_count,
                    "purged_work_ids": purged_work_ids,
                    "purged_items": purged_items,
                },
            }
        )
        if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
            srv.schedule_bootstrap_snapshot_refresh()

    return {
        "ok": len(failed) == 0,
        "purged_work_ids": purged_work_ids,
        "purged_items": purged_items,
        "purged_count": len(purged_work_ids),
        "removed_disk_files": removed_disk_files,
        "failed": failed,
        "deferred": deferred,
        "trash_count": trash_count,
    }


async def run_expired_trash_cleanup(srv: Any, *, now_ts: int | None = None) -> dict[str, Any]:
    """后台错峰清理已满 30 天到期的回收站条目与文件夹。"""
    from .trash_folders import run_expired_trash_folder_cleanup

    ts = int(now_ts if now_ts is not None else time.time())
    groups = await asyncio.to_thread(
        srv.db.collect_purge_groups,
        None,
        only_expired=True,
        now_ts=ts,
    )
    if not groups:
        work_res: dict[str, Any] = {
            "ok": True,
            "purged_work_ids": [],
            "purged_count": 0,
            "removed_disk_files": 0,
            "failed": [],
            "deferred": [],
        }
    else:
        work_res = await execute_trash_purge(
            srv,
            groups,
            force_local=False,
            defer_on_unfav_failure=True,
            throttle_sec=0.35,
        )
    folder_res = await run_expired_trash_folder_cleanup(srv, now_ts=ts)
    return {
        **work_res,
        "ok": bool(work_res.get("ok")) and bool(folder_res.get("ok")),
        "removed_disk_files": int(work_res.get("removed_disk_files") or 0) + int(folder_res.get("removed_disk_files") or 0),
        "purged_folders": folder_res.get("purged_folders") or [],
        "purged_folder_count": int(folder_res.get("purged_count") or 0),
        "failed": list(work_res.get("failed") or []) + list(folder_res.get("failed") or []),
        "deferred": list(work_res.get("deferred") or []) + list(folder_res.get("deferred") or []),
    }


async def handle_trash_routes(ctx: RequestContext) -> bool:
    """处理 /api/trash* 回收站相关路由。"""
    path = ctx.path
    if not path.startswith("/api/trash"):
        return False
    if path.startswith("/api/trash/folders"):
        from .trash_folders import handle_trash_folder_routes
        return await handle_trash_folder_routes(ctx)

    srv = ctx.server
    method = ctx.method

    if path == "/api/trash" and method == "GET":
        source = ctx.q_str("source", "").strip().lower() or None
        action_type = ctx.q_str("action_type", "").strip().lower()
        if action_type in ("", "all"):
            action_type_arg = None
            include_works = True
            include_folders = True
        elif action_type == "folder":
            action_type_arg = None
            include_works = False
            include_folders = True
        elif action_type in VALID_TRASH_ACTIONS:
            action_type_arg = action_type
            include_works = True
            include_folders = False
        else:
            await ctx.send_json({"ok": False, "error": f"不支持的筛选类型: {action_type}"}, status=400)
            return True

        offset = max(0, ctx.q_int("offset", 0))
        limit = min(3000, max(1, ctx.q_int("limit", 300)))
        if include_works:
            data = await asyncio.to_thread(
                srv.db.list_trash_items,
                source=source,
                action_type=action_type_arg,
                offset=offset,
                limit=limit,
            )
        else:
            data = {"total": 0, "offset": offset, "limit": limit, "items": []}
        folders = (
            await asyncio.to_thread(srv.db.list_trash_folders, source=source)
            if include_folders
            else []
        )
        folder_count = await asyncio.to_thread(srv.db.count_trash_folders, source=source)
        work_total_all = await asyncio.to_thread(srv.db.count_trash_items)
        folder_total_all = await asyncio.to_thread(srv.db.count_trash_folders)
        await ctx.send_json(
            {
                **data,
                "folders": folders,
                "folder_count": folder_count,
                "trash_count": work_total_all + folder_total_all,
            }
        )
        return True

    if path == "/api/trash" and method == "POST":
        payload = ctx.json_body()
        action_type = str(payload.get("action_type") or "delete").strip().lower()
        if action_type not in VALID_TRASH_ACTIONS:
            await ctx.send_json({"ok": False, "error": f"不支持的回收站操作类型: {action_type}"}, status=400)
            return True

        grouped = _parse_grouped_targets(payload, ctx.q_str("source", ""))
        series_targets = _parse_series_targets(payload, ctx.q_str("source", ""))
        for src, sids in series_targets.items():
            existing = grouped.setdefault(src, [])
            seen_w = set(existing)
            for sid in sids:
                try:
                    m_wids = await asyncio.to_thread(srv.db.get_series_work_ids, sid, source=src)
                except KeyError:
                    m_wids = []
                for wid in m_wids:
                    if wid not in seen_w:
                        seen_w.add(wid)
                        existing.append(wid)
        grouped = {src: wids for src, wids in grouped.items() if wids}
        if not grouped:
            await ctx.send_json({"ok": False, "error": "缺少有效的作品列表与 source 参数"}, status=400)
            return True

        retention_days = max(1, int(payload.get("retention_days") or DEFAULT_TRASH_RETENTION_DAYS))
        reason = str(payload.get("reason") or "").strip()
        raw_actions = payload.get("actions")

        all_trashed: list[dict[str, Any]] = []
        trashed_work_ids: list[int] = []
        not_found_ids: list[int] = []
        series_affected_sources: set[str] = set()

        for src, ids in grouped.items():
            had_series_before = bool(series_targets.get(src)) or await asyncio.to_thread(
                srv.db.has_any_series, src
            )
            action_payload: dict[str, Any] = {}
            if action_type == "unfavorite":
                acts = (
                    [str(a).strip() for a in raw_actions if str(a).strip()]
                    if isinstance(raw_actions, list) and raw_actions
                    else _default_unfav_actions_for_source(srv, src)
                )
                action_payload["actions"] = acts
            elif action_type == "blacklist" and reason:
                action_payload["reason"] = reason

            def _role_check(creator_dict: dict[str, Any], _src: str = src) -> bool:
                return bool(
                    resolve_creator_folder_capabilities(
                        srv, {**creator_dict, "source": _src}
                    ).get("is_likes_folder")
                )

            res = await asyncio.to_thread(
                srv.db.move_works_to_trash,
                ids,
                source=src,
                action_type=action_type,
                action_payload=action_payload,
                retention_days=retention_days,
                folder_role_checker=_role_check,
            )
            src_trashed = res.get("trashed_work_ids") or []
            if src_trashed and had_series_before:
                series_affected_sources.add(src)
            for wid in src_trashed:
                trashed_work_ids.append(wid)
                all_trashed.append({"id": wid, "source": src})
                srv.broadcast_sync(
                    {
                        "type": "work_deleted",
                        "data": {
                            "id": wid,
                            "source": src,
                            "deleted_work_id": wid,
                            "removed_disk_files": 0,
                            "trashed": True,
                            "action_type": action_type,
                        },
                    }
                )
            not_found_ids.extend(res.get("not_found_ids") or [])

        trash_count = await asyncio.to_thread(_total_trash_count, srv)
        if trashed_work_ids:
            srv.broadcast_sync(
                {
                    "type": "trash_updated",
                    "data": {
                        "action": "trashed",
                        "action_type": action_type,
                        "trash_count": trash_count,
                        "items": all_trashed,
                    },
                }
            )
            for s_src in sorted(series_affected_sources):
                srv.broadcast_sync(
                    {
                        "type": "series_updated",
                        "data": {
                            "source": s_src,
                            "action": "trashed",
                            "series_ids": series_targets.get(s_src) or [],
                        },
                    }
                )
            if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
                srv.schedule_bootstrap_snapshot_refresh()

        await ctx.send_json(
            {
                "ok": True,
                "action_type": action_type,
                "trashed_work_ids": trashed_work_ids,
                "trashed_items": all_trashed,
                "trashed_count": len(trashed_work_ids),
                "not_found_ids": not_found_ids,
                "trash_count": trash_count,
            }
        )
        return True

    if path == "/api/trash/restore" and method == "POST":
        payload = ctx.json_body()
        grouped = _parse_grouped_targets(payload, ctx.q_str("source", ""))
        if not grouped:
            await ctx.send_json({"ok": False, "error": "缺少待还原的作品列表"}, status=400)
            return True

        restored_work_ids: list[int] = []
        restored_items: list[dict[str, Any]] = []
        unblacklisted: list[str] = []
        for src, ids in grouped.items():
            res = await asyncio.to_thread(srv.db.restore_trash_items, ids, source=src)
            for wid in res.get("restored_work_ids") or []:
                restored_work_ids.append(wid)
                restored_items.append({"id": wid, "source": src})
            unblacklisted.extend(res.get("unblacklisted_work_ids") or [])

        trash_count = await asyncio.to_thread(_total_trash_count, srv)
        if restored_work_ids:
            srv.broadcast_sync(
                {
                    "type": "trash_updated",
                    "data": {
                        "action": "restored",
                        "trash_count": trash_count,
                        "items": restored_items,
                    },
                }
            )
            srv.broadcast_sync({"type": "library_updated", "data": {}})
            if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
                srv.schedule_bootstrap_snapshot_refresh()

        await ctx.send_json(
            {
                "ok": True,
                "restored_work_ids": restored_work_ids,
                "restored_items": restored_items,
                "restored_count": len(restored_work_ids),
                "unblacklisted_work_ids": unblacklisted,
                "trash_count": trash_count,
            }
        )
        return True

    if path == "/api/trash/purge" and method == "POST":
        payload = ctx.json_body()
        grouped = _parse_grouped_targets(payload, ctx.q_str("source", ""))
        if not grouped:
            await ctx.send_json({"ok": False, "error": "缺少待彻底删除的作品列表"}, status=400)
            return True

        force_local = bool(payload.get("force_local", False))
        groups: list[dict[str, Any]] = []
        for src, ids in grouped.items():
            g = await asyncio.to_thread(srv.db.collect_purge_groups, ids, source=src)
            groups.extend(g)
        res = await execute_trash_purge(
            srv,
            groups,
            force_local=force_local,
            defer_on_unfav_failure=False,
        )
        await ctx.send_json(res)
        return True

    if path == "/api/trash/empty" and method == "POST":
        from .trash_folders import execute_trash_folder_purge

        payload = ctx.json_body()
        force_local = bool(payload.get("force_local", False))
        source = str(payload.get("source") or ctx.q_str("source", "")).strip().lower() or None
        groups = await asyncio.to_thread(
            srv.db.collect_purge_groups,
            None,
            source=source,
            only_expired=False,
        )
        res = await execute_trash_purge(
            srv,
            groups,
            force_local=force_local,
            defer_on_unfav_failure=False,
        )
        folder_cands = await asyncio.to_thread(
            srv.db.collect_folder_purge_candidates,
            None,
            source=source,
            only_expired=False,
        )
        folder_res = await execute_trash_folder_purge(
            srv,
            folder_cands,
            force_local=force_local,
            defer_on_unfav_failure=False,
        )
        await ctx.send_json(
            {
                **res,
                "ok": bool(res.get("ok")) and bool(folder_res.get("ok")),
                "removed_disk_files": int(res.get("removed_disk_files") or 0) + int(folder_res.get("removed_disk_files") or 0),
                "purged_folders": folder_res.get("purged_folders") or [],
                "purged_folder_count": int(folder_res.get("purged_count") or 0),
                "failed": list(res.get("failed") or []) + list(folder_res.get("failed") or []),
                "trash_count": int(folder_res.get("trash_count") or 0),
            }
        )
        return True

    return False
