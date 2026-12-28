"""插件文件夹回收站 REST 路由与清理执行器。"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from typing import Any

from ..db.trash_folder_ops import DEFAULT_FOLDER_TRASH_RETENTION_DAYS, FolderTrashConflictError
from ..plugin_manager.hook_loader import OnlineActionError
from .context import RequestContext
from .work_actions import (
    _should_abort_batch,
    execute_plugin_unfavorite,
    resolve_creator_folder_capabilities,
)

logger = logging.getLogger(__name__)
_RE_TRASH_FOLDER_WORKS = re.compile(r"^/api/trash/folders/(\d+)/works$")


def _get_plugin_safe(srv: Any, source: str) -> Any | None:
    pm = getattr(srv, "plugin_manager", None)
    if pm is None:
        return None
    try:
        return pm.get_plugin(source)
    except Exception:
        return None


def _is_crawler_running(srv: Any, source: str) -> bool:
    pm = getattr(srv, "plugin_manager", None)
    if pm is None:
        return False
    fn = getattr(pm, "has_running_instance", None)
    if not callable(fn):
        return False
    try:
        return bool(fn(source))
    except Exception:
        return False


def _total_trash_count(srv: Any, *, source: str | None = None) -> int:
    work_cnt = int(srv.db.count_trash_items(source=source))
    folder_fn = getattr(srv.db, "count_trash_folders", None)
    folder_cnt = int(folder_fn(source=source)) if callable(folder_fn) else 0
    return work_cnt + folder_cnt


def _default_unfav_actions(plugin: Any | None) -> list[str]:
    try:
        manifest = plugin.manifest if plugin is not None else {}
        ui_cfg = manifest.get("online_unfav_ui") if isinstance(manifest, dict) else None
        if isinstance(ui_cfg, dict) and isinstance(ui_cfg.get("default_actions"), list):
            acts = [str(a).strip() for a in ui_cfg["default_actions"] if str(a).strip()]
            if acts:
                return acts
    except Exception:
        pass
    return ["like", "bookmark"]


def _inspect_config_link(plugin: Any | None, creator_info: dict[str, Any]) -> dict[str, Any]:
    if plugin is None:
        return {"in_target_list": False, "summary": "", "kind": "none"}
    try:
        fn = plugin.get_hooks().get("inspect_folder_config_link")
        if fn is None:
            return {"in_target_list": False, "summary": "", "kind": "none"}
        res = fn(creator_info, plugin.load_raw_config())
        if isinstance(res, dict):
            return {
                "in_target_list": bool(res.get("in_target_list")),
                "summary": str(res.get("summary") or ""),
                "kind": str(res.get("kind") or "none"),
            }
    except Exception as exc:
        logger.warning("检查插件文件夹配置联动失败 (%s): %s", getattr(plugin, "id", "?"), exc)
    return {"in_target_list": False, "summary": "", "kind": "none"}


def _prepare_config_unlink(plugin: Any | None, creator_info: dict[str, Any]) -> dict[str, Any]:
    if plugin is None:
        return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}
    try:
        fn = plugin.get_hooks().get("unlink_folder_from_config")
        if fn is None:
            return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}
        res = fn(creator_info, plugin.load_raw_config())
        if isinstance(res, dict):
            return {
                "changed": bool(res.get("changed")),
                "config_patch": res.get("config_patch") if isinstance(res.get("config_patch"), dict) else {},
                "restore_payload": res.get("restore_payload") if isinstance(res.get("restore_payload"), dict) else {},
                "summary": str(res.get("summary") or ""),
            }
    except Exception as exc:
        logger.warning("计算插件文件夹解绑配置失败 (%s): %s", getattr(plugin, "id", "?"), exc)
    return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}


def _apply_config_relink(plugin: Any | None, restore_payload: dict[str, Any]) -> dict[str, Any]:
    if plugin is None or not isinstance(restore_payload, dict) or not restore_payload:
        return {"changed": False, "summary": ""}
    try:
        fn = plugin.get_hooks().get("relink_folder_to_config")
        if fn is None:
            return {"changed": False, "summary": ""}
        res = fn(restore_payload, plugin.load_raw_config())
        if isinstance(res, dict) and res.get("changed") and isinstance(res.get("config_patch"), dict):
            plugin.save_config(res["config_patch"])
            return {"changed": True, "summary": str(res.get("summary") or "")}
    except Exception as exc:
        logger.warning("还原插件文件夹配置联动失败 (%s): %s", getattr(plugin, "id", "?"), exc)
    return {"changed": False, "summary": ""}


def _broadcast_plugin_updated(srv: Any, plugin: Any) -> None:
    try:
        serialized = srv.plugin_manager.serialize_plugin(plugin, probe_env=False)
        srv.broadcast_sync({"type": "plugin_updated", "data": serialized})
    except Exception:
        pass


async def _cancel_folder_background_jobs(srv: Any, source: str, creator_id: int) -> None:
    """自动中止该文件夹正在进行的 AI 打标与自动关联任务。"""
    for attr in ("ai_job_manager", "series_job_manager"):
        jm = getattr(srv, attr, None)
        if jm is None:
            continue
        get_fn = getattr(jm, "get_active_job_for_folder", None)
        cancel_fn = getattr(jm, "cancel_job", None)
        if not callable(get_fn) or not callable(cancel_fn):
            continue
        try:
            active = get_fn(source, creator_id)
            if isinstance(active, dict) and active.get("job_id"):
                ret = cancel_fn(str(active["job_id"]))
                if inspect.isawaitable(ret):
                    await ret
        except Exception as exc:
            logger.warning("取消文件夹后台任务失败 (%s, %s/%s): %s", attr, source, creator_id, exc)


async def _remove_queued_crawler_tasks(srv: Any, source: str, creator_info: dict[str, Any]) -> None:
    pm = getattr(srv, "plugin_manager", None)
    fn = getattr(pm, "remove_queued_tasks_for_folder", None) if pm is not None else None
    if callable(fn):
        try:
            await fn(source, creator_info)
        except Exception as exc:
            logger.warning("移除排队爬虫任务失败 (%s): %s", source, exc)


def _parse_folder_items(payload: dict[str, Any], default_source: str = "") -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    raw_items = payload.get("items")
    if isinstance(raw_items, list) and raw_items:
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            try:
                fid = int(entry.get("id") or 0)
            except (TypeError, ValueError):
                continue
            src = str(entry.get("source") or default_source or "").strip().lower()
            if fid > 0 and src and (src, fid) not in seen:
                seen.add((src, fid))
                out.append((src, fid))
        return out
    try:
        single_id = int(payload.get("id") or 0)
    except (TypeError, ValueError):
        single_id = 0
    src = str(payload.get("source") or default_source or "").strip().lower()
    if single_id > 0 and src:
        out.append((src, single_id))
    return out


async def execute_trash_folder_purge(
    srv: Any,
    candidates: list[dict[str, Any]],
    *,
    force_local: bool = False,
    defer_on_unfav_failure: bool = False,
    throttle_sec: float = 0.25,
) -> dict[str, Any]:
    """彻底清除回收站文件夹（可选远端取消收藏仅处理无他夹副本的作品，失败保留并顺延）。"""
    purged_folders: list[dict[str, Any]] = []
    removed_disk_files = 0
    failed: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    aborted_sources: set[str] = set()
    unfav_calls_by_source: dict[str, int] = {}

    for cand in candidates:
        fid = int(cand.get("id") or 0)
        source = str(cand.get("source") or "").strip().lower()
        if fid <= 0 or not source:
            continue

        unfav_works = list(cand.get("unfav_works") or [])
        should_unfav = bool(cand.get("online_unfavorite")) and not force_local and bool(unfav_works)
        unfav_error: str = ""
        failed_work_id: str = ""

        if should_unfav:
            plugin = _get_plugin_safe(srv, source)
            actions = _default_unfav_actions(plugin)
            for work in unfav_works:
                wid_str = str(work.get("work_id") or "").strip()
                if source in aborted_sources:
                    unfav_error = "同站点前序在线取消收藏触发熔断，已跳过"
                    failed_work_id = wid_str
                    break
                if unfav_calls_by_source.get(source, 0) > 0 and throttle_sec > 0:
                    await asyncio.sleep(throttle_sec)
                unfav_calls_by_source[source] = unfav_calls_by_source.get(source, 0) + 1
                try:
                    await execute_plugin_unfavorite(
                        srv,
                        source,
                        work,
                        actions=actions,
                        payload={"from_folder_purge": True, "folder_trash_id": fid},
                    )
                except OnlineActionError as ex:
                    unfav_error = str(ex)
                    failed_work_id = wid_str
                    if _should_abort_batch(unfav_error):
                        aborted_sources.add(source)
                    break
                except Exception as ex:
                    unfav_error = f"在线取消收藏失败: {type(ex).__name__}"
                    failed_work_id = wid_str
                    break

        if unfav_error:
            if defer_on_unfav_failure:
                await asyncio.to_thread(srv.db.defer_trash_folder_expiry, fid, source=source)
                deferred.append(
                    {"id": fid, "source": source, "work_id": failed_work_id, "error": unfav_error}
                )
            failed.append(
                {"id": fid, "source": source, "work_id": failed_work_id, "error": unfav_error}
            )
            continue

        try:
            res = await asyncio.to_thread(
                srv.db.purge_trash_folder, fid, source=source, delete_disk=True
            )
            removed_disk_files += int(res.get("removed_disk_files") or 0)
            purged_folders.append({"id": fid, "source": source, "creator_id": int(res.get("creator_id") or 0)})
        except KeyError:
            continue
        except Exception as ex:
            failed.append({"id": fid, "source": source, "error": str(ex)})

    trash_count = await asyncio.to_thread(_total_trash_count, srv)
    if purged_folders:
        srv.broadcast_sync(
            {
                "type": "trash_updated",
                "data": {
                    "action": "purged_folders",
                    "trash_count": trash_count,
                    "purged_folders": purged_folders,
                },
            }
        )
        srv.broadcast_sync({"type": "library_updated", "data": {}})
        if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
            srv.schedule_bootstrap_snapshot_refresh()

    return {
        "ok": len(failed) == 0,
        "purged_folders": purged_folders,
        "purged_count": len(purged_folders),
        "removed_disk_files": removed_disk_files,
        "failed": failed,
        "deferred": deferred,
        "trash_count": trash_count,
    }


async def run_expired_trash_folder_cleanup(srv: Any, *, now_ts: int | None = None) -> dict[str, Any]:
    """后台错峰清理已满 30 天到期的回收站文件夹。"""
    ts = int(now_ts if now_ts is not None else time.time())
    candidates = await asyncio.to_thread(
        srv.db.collect_folder_purge_candidates, None, only_expired=True, now_ts=ts
    )
    if not candidates:
        return {
            "ok": True,
            "purged_folders": [],
            "purged_count": 0,
            "removed_disk_files": 0,
            "failed": [],
            "deferred": [],
        }
    return await execute_trash_folder_purge(
        srv,
        candidates,
        force_local=False,
        defer_on_unfav_failure=True,
        throttle_sec=0.35,
    )


async def handle_trash_folder_routes(ctx: RequestContext) -> bool:
    """处理 /api/trash/folders* 路由。"""
    path = ctx.path
    if not path.startswith("/api/trash/folders"):
        return False

    srv = ctx.server
    method = ctx.method

    m_works = _RE_TRASH_FOLDER_WORKS.match(path)
    if m_works and method == "GET":
        folder_id = int(m_works.group(1))
        source = ctx.q_str("source", "").strip().lower()
        if not source:
            await ctx.send_json({"ok": False, "error": "缺少有效的 source 参数"}, status=400)
            return True
        offset = max(0, ctx.q_int("offset", 0))
        limit = min(200, max(1, ctx.q_int("limit", 60)))
        try:
            res = await asyncio.to_thread(
                srv.db.get_trash_folder_works,
                folder_id,
                source=source,
                offset=offset,
                limit=limit,
            )
        except (KeyError, ValueError):
            await ctx.send_json({"ok": False, "error": "未知数据源或回收站文件夹不存在"}, status=404)
            return True
        if res is None:
            await ctx.send_json({"ok": False, "error": "回收站文件夹不存在"}, status=404)
            return True
        await ctx.send_json({"ok": True, **res})
        return True

    if path == "/api/trash/folders/preview" and method == "GET":
        source = ctx.q_str("source", "").strip().lower()
        creator_id = ctx.q_int("creator_id", 0)
        if not source or creator_id <= 0:
            await ctx.send_json({"ok": False, "error": "缺少有效的 source 或 creator_id 参数"}, status=400)
            return True
        info = await asyncio.to_thread(srv.db.get_folder_trash_preview, creator_id, source=source)
        if info is None:
            await ctx.send_json({"ok": False, "error": "文件夹不存在或已在回收站中"}, status=404)
            return True
        is_local = source == "local"
        caps = resolve_creator_folder_capabilities(srv, {**info, "source": source})
        plugin = None if is_local else _get_plugin_safe(srv, source)
        link = await asyncio.to_thread(_inspect_config_link, plugin, info)
        await ctx.send_json(
            {
                "ok": True,
                "source": source,
                "creator_id": creator_id,
                "display_name": str(info.get("display_name") or ""),
                "handle": str(info.get("handle") or ""),
                "folder_rel_path": str(info.get("folder_rel_path") or ""),
                "in_target_list": bool(link["in_target_list"]),
                "target_summary": str(link["summary"]),
                "is_likes_folder": bool(caps.get("is_likes_folder")),
                "supports_online_unfavorite": bool(caps.get("can_unfavorite")),
                "local_favorite_count": int(info.get("local_favorite_count") or 0),
                "work_count": int(info.get("work_count") or 0),
                "media_count": int(info.get("media_count") or 0),
                "photo_count": int(info.get("photo_count") or 0),
                "video_count": int(info.get("video_count") or 0),
                "total_bytes": int(info.get("total_bytes") or 0),
                "crawler_running": False if is_local else _is_crawler_running(srv, source),
                "is_local_source": is_local,
            }
        )
        return True

    if path == "/api/trash/folders" and method == "POST":
        payload = ctx.json_body()
        source = str(payload.get("source") or ctx.q_str("source", "")).strip().lower()
        try:
            creator_id = int(payload.get("creator_id") or 0)
        except (TypeError, ValueError):
            creator_id = 0
        if not source or creator_id <= 0:
            await ctx.send_json({"ok": False, "error": "缺少有效的 source 或 creator_id 参数"}, status=400)
            return True
        if source == "local":
            await ctx.send_json({"ok": False, "error": "本地图库不支持删除文件夹到回收站"}, status=400)
            return True

        info = await asyncio.to_thread(srv.db.get_folder_trash_preview, creator_id, source=source)
        if info is None:
            await ctx.send_json({"ok": False, "error": "文件夹不存在或已在回收站中"}, status=404)
            return True

        if _is_crawler_running(srv, source):
            await ctx.send_json(
                {"ok": False, "error": "该插件爬虫正在运行中，请先停止爬虫后再删除文件夹"},
                status=409,
            )
            return True

        await _cancel_folder_background_jobs(srv, source, creator_id)
        await _remove_queued_crawler_tasks(srv, source, {**info, "creator_id": creator_id})

        online_unfavorite = bool(payload.get("online_unfavorite", False))
        skip_config_unlink = bool(payload.get("skip_config_unlink", False))
        raw_removed_payload = payload.get("removed_target_payload")
        caps = resolve_creator_folder_capabilities(srv, {**info, "source": source})
        is_likes = bool(caps.get("is_likes_folder"))
        plugin = _get_plugin_safe(srv, source)

        unlink_plan = {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}
        if skip_config_unlink:
            restore_payload = dict(raw_removed_payload) if isinstance(raw_removed_payload, dict) else {}
        else:
            unlink_plan = await asyncio.to_thread(_prepare_config_unlink, plugin, info)
            restore_payload = unlink_plan["restore_payload"]

        retention_days = max(1, int(payload.get("retention_days") or DEFAULT_FOLDER_TRASH_RETENTION_DAYS))
        try:
            folder_item = await asyncio.to_thread(
                srv.db.move_folder_to_trash,
                creator_id,
                source=source,
                is_likes_folder=is_likes,
                online_unfavorite=online_unfavorite,
                config_restore=restore_payload,
                retention_days=retention_days,
            )
        except KeyError as ex:
            await ctx.send_json({"ok": False, "error": str(ex)}, status=404)
            return True
        except FolderTrashConflictError as ex:
            await ctx.send_json({"ok": False, "error": str(ex)}, status=409)
            return True
        except ValueError as ex:
            await ctx.send_json({"ok": False, "error": str(ex)}, status=400)
            return True

        config_unlinked = False
        config_summary = ""
        if not skip_config_unlink and unlink_plan["changed"] and plugin is not None:
            try:
                await asyncio.to_thread(plugin.save_config, unlink_plan["config_patch"])
                config_unlinked = True
                config_summary = unlink_plan["summary"]
                _broadcast_plugin_updated(srv, plugin)
            except Exception as exc:
                logger.warning("移出目标列表写配置失败 (%s): %s", source, exc)

        trash_count = await asyncio.to_thread(_total_trash_count, srv)
        srv.broadcast_sync(
            {
                "type": "trash_updated",
                "data": {"action": "folder_trashed", "trash_count": trash_count, "folder": folder_item},
            }
        )
        srv.broadcast_sync({"type": "library_updated", "data": {}})
        if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
            srv.schedule_bootstrap_snapshot_refresh()

        await ctx.send_json(
            {
                "ok": True,
                "folder": folder_item,
                "config_unlinked": config_unlinked,
                "config_summary": config_summary,
                "trash_count": trash_count,
            }
        )
        return True

    if path == "/api/trash/folders/restore" and method == "POST":
        payload = ctx.json_body()
        items = _parse_folder_items(payload, ctx.q_str("source", ""))
        if not items:
            await ctx.send_json({"ok": False, "error": "缺少待还原的文件夹列表"}, status=400)
            return True

        restored_folders: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        config_restored_count = 0
        config_summaries: list[str] = []
        updated_plugins: dict[str, Any] = {}

        for src, fid in items:
            try:
                res = await asyncio.to_thread(srv.db.restore_trash_folder, fid, source=src)
            except KeyError as ex:
                failed.append({"id": fid, "source": src, "error": str(ex)})
                continue
            except (FolderTrashConflictError, ValueError) as ex:
                failed.append({"id": fid, "source": src, "error": str(ex)})
                continue

            cfg_restore = res.get("config_restore") if isinstance(res.get("config_restore"), dict) else {}
            if cfg_restore:
                plugin = _get_plugin_safe(srv, src)
                relink = await asyncio.to_thread(_apply_config_relink, plugin, cfg_restore)
                if relink["changed"]:
                    config_restored_count += 1
                    if relink["summary"]:
                        config_summaries.append(relink["summary"])
                    if plugin is not None:
                        updated_plugins[src] = plugin
            restored_folders.append(res)

        for plugin in updated_plugins.values():
            _broadcast_plugin_updated(srv, plugin)

        trash_count = await asyncio.to_thread(_total_trash_count, srv)
        if restored_folders:
            srv.broadcast_sync(
                {
                    "type": "trash_updated",
                    "data": {
                        "action": "folders_restored",
                        "trash_count": trash_count,
                        "restored_folders": restored_folders,
                    },
                }
            )
            srv.broadcast_sync({"type": "library_updated", "data": {}})
            if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
                srv.schedule_bootstrap_snapshot_refresh()

        await ctx.send_json(
            {
                "ok": len(failed) == 0,
                "restored_folders": restored_folders,
                "restored_count": len(restored_folders),
                "config_restored_count": config_restored_count,
                "config_summaries": config_summaries,
                "failed": failed,
                "trash_count": trash_count,
            }
        )
        return True

    if path == "/api/trash/folders/purge" and method == "POST":
        payload = ctx.json_body()
        items = _parse_folder_items(payload, ctx.q_str("source", ""))
        if not items:
            await ctx.send_json({"ok": False, "error": "缺少待彻底删除的文件夹列表"}, status=400)
            return True

        force_local = bool(payload.get("force_local", False))
        by_source: dict[str, list[int]] = {}
        for src, fid in items:
            by_source.setdefault(src, []).append(fid)
        candidates: list[dict[str, Any]] = []
        for src, fids in by_source.items():
            candidates.extend(
                await asyncio.to_thread(srv.db.collect_folder_purge_candidates, fids, source=src)
            )
        res = await execute_trash_folder_purge(
            srv, candidates, force_local=force_local, defer_on_unfav_failure=False
        )
        await ctx.send_json(res)
        return True

    return False
