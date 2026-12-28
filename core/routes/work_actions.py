"""文件夹角色判定、作品黑名单与批量在线取消收藏路由处理器 (core/routes/work_actions.py)。"""

from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import TYPE_CHECKING, Any

from ..plugin_manager.hook_loader import OnlineActionError, UnfavoriteContext
from .context import RequestContext

if TYPE_CHECKING:
    from ..server import PhanesDBCoreServer

_CIRCUIT_BREAKER_HINTS = ("429", "登录态", "Cookies", "会话令牌", "频率限制")


def resolve_creator_folder_capabilities(
    srv: PhanesDBCoreServer,
    detail: dict[str, Any],
) -> dict[str, bool]:
    """
    依据插件 manifest 与协议 Hook 权威判定当前文件夹是否为 Likes/收藏文件夹，
    以及该站点插件是否支持在线取消收藏。
    """
    source = str(detail.get("source") or "").strip().lower()
    plugin = None
    try:
        plugin = srv.plugin_manager.get_plugin(source)
    except Exception:
        plugin = None

    manifest = getattr(plugin, "manifest", None) or {}
    hooks = plugin.get_hooks() if (plugin is not None and hasattr(plugin, "get_hooks")) else None
    if "supports_online_unfavorite" in manifest:
        supports_online_unfavorite = bool(manifest.get("supports_online_unfavorite"))
    else:
        supports_online_unfavorite = bool(hooks is not None and hooks.has("unfavorite_work"))

    if "supports_move_favorite" in manifest:
        supports_move_favorite = bool(
            manifest.get("supports_move_favorite")
            and hooks is not None
            and hooks.has("list_favorite_folders")
            and hooks.has("move_favorite_work")
        )
    else:
        supports_move_favorite = bool(
            hooks is not None
            and hooks.has("list_favorite_folders")
            and hooks.has("move_favorite_work")
        )

    is_likes_folder = False
    role_can_move_favorite: bool | None = None
    if plugin is not None and hooks is not None:
        role_fn = hooks.get("resolve_folder_role")
        if role_fn is not None:
            try:
                cfg = plugin.load_config() or {}
            except Exception:
                cfg = {}
            try:
                role_res = role_fn(detail, cfg) or {}
                is_likes_folder = bool(role_res.get("is_likes_folder"))
                if "can_move_favorite" in role_res:
                    role_can_move_favorite = bool(role_res.get("can_move_favorite"))
            except Exception:
                is_likes_folder = False
                role_can_move_favorite = None

    can_move_favorite = bool(
        (is_likes_folder if role_can_move_favorite is None else role_can_move_favorite)
        and supports_move_favorite
    )

    return {
        "is_likes_folder": is_likes_folder,
        "can_move_favorite": can_move_favorite,
        "supports_online_unfavorite": supports_online_unfavorite,
        "supports_move_favorite": supports_move_favorite,
    }


def resolve_work_folder_capabilities(
    srv: PhanesDBCoreServer,
    work_detail: dict[str, Any],
) -> dict[str, bool]:
    """根据 WorkDetail 中的创作者字段构造 creator 上下文并复用文件夹角色与能力判定。"""
    creator_proxy = {
        "source": work_detail.get("source"),
        "id": work_detail.get("creator_id"),
        "handle": work_detail.get("creator_handle"),
        "display_name": work_detail.get("creator_display_name"),
        "external_id": work_detail.get("creator_external_id"),
        "folder_rel_path": work_detail.get("creator_folder_rel_path"),
        "group_name": work_detail.get("creator_group_name"),
        "group_type": work_detail.get("creator_group_type"),
        "favcat": work_detail.get("creator_favcat"),
        "favcat_name": work_detail.get("creator_favcat_name"),
    }
    return resolve_creator_folder_capabilities(srv, creator_proxy)


async def execute_plugin_unfavorite(
    srv: PhanesDBCoreServer,
    source: str,
    work_detail: dict[str, Any],
    *,
    plugin: Any = None,
    config: dict[str, Any] | None = None,
    actions: list[str] | None = None,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """统一通过插件 `unfavorite_work` Hook 执行在线取消收藏。"""
    eff_source = str(source or "").strip().lower()
    if plugin is None:
        try:
            plugin = srv.plugin_manager.get_plugin(eff_source)
        except Exception:
            plugin = None
    if plugin is None or not hasattr(plugin, "get_hooks"):
        raise OnlineActionError(f"站点 {eff_source or 'unknown'} 暂不支持在线取消收藏")

    manifest = getattr(plugin, "manifest", None) or {}
    if "supports_online_unfavorite" in manifest and not bool(manifest.get("supports_online_unfavorite")):
        raise OnlineActionError(f"站点 {eff_source or 'unknown'} 暂不支持在线取消收藏")

    unfav_fn = plugin.get_hooks().get("unfavorite_work")
    if unfav_fn is None:
        raise OnlineActionError(f"站点 {eff_source or 'unknown'} 暂不支持在线取消收藏")

    if config is None:
        try:
            config = plugin.load_config() or {}
        except Exception:
            config = {}

    plugin_id = str(getattr(plugin, "id", eff_source) or eff_source)
    plugin_dir_raw = getattr(plugin, "plugin_dir", "") or ""

    def _has_running() -> bool:
        fn = getattr(srv.plugin_manager, "has_running_instance", None)
        return bool(fn and fn(plugin_id))

    async def _request_rpc(
        command: str,
        rpc_payload: dict[str, Any],
        result_event: str,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        rpc_fn = getattr(srv.plugin_manager, "request_plugin_rpc", None)
        if rpc_fn is None:
            return {"ok": False, "status_code": -1, "message": "rpc_unavailable", "error": "rpc_unavailable"}
        return await rpc_fn(
            plugin_id,
            command,
            rpc_payload,
            result_event,
            timeout=timeout,
        )

    ctx = UnfavoriteContext(
        plugin_id=plugin_id,
        source=eff_source,
        plugin_dir=Path(plugin_dir_raw) if plugin_dir_raw else Path("."),
        actions=list(actions) if isinstance(actions, list) else [],
        payload=dict(payload) if isinstance(payload, dict) else {},
        has_running_instance=_has_running,
        request_rpc=_request_rpc,
    )
    return await unfav_fn(work_detail, config, ctx)


def _parse_work_ids(payload: dict[str, Any]) -> list[int]:
    raw_ids = payload.get("ids")
    if raw_ids is None and "id" in payload:
        raw_ids = [payload.get("id")]
    if not isinstance(raw_ids, list):
        return []
    out: list[int] = []
    seen: set[int] = set()
    for item in raw_ids:
        try:
            wid = int(item)
        except (TypeError, ValueError):
            continue
        if wid > 0 and wid not in seen:
            seen.add(wid)
            out.append(wid)
    return out


async def handle_works_blacklist(ctx: RequestContext) -> None:
    """POST /api/works/blacklist：单条或批量将作品加入分库黑名单并同步删除本地文件。"""
    srv = ctx.server
    payload = ctx.json_body()
    source = str(payload.get("source") or ctx.q_str("source", "")).strip().lower()
    if not source:
        await ctx.send_json({"ok": False, "error": "缺少必填的 source 参数"}, status=400)
        return

    ids = _parse_work_ids(payload)
    raw_series_ids = payload.get("series_ids")
    if raw_series_ids is None and payload.get("series_id") is not None:
        raw_series_ids = [payload.get("series_id")]
    series_ids: list[int] = []
    if isinstance(raw_series_ids, list):
        seen_w = set(ids)
        for item in raw_series_ids:
            try:
                sid = int(item)
            except (TypeError, ValueError):
                continue
            if sid <= 0:
                continue
            series_ids.append(sid)
            try:
                member_wids = await asyncio.to_thread(srv.db.get_series_work_ids, sid, source=source)
            except KeyError:
                member_wids = []
            for wid in member_wids:
                if wid not in seen_w:
                    seen_w.add(wid)
                    ids.append(wid)

    if not ids:
        await ctx.send_json({"ok": False, "error": "缺少有效的作品 ID 列表"}, status=400)
        return

    delete_files = bool(payload.get("delete_files", True))
    reason = str(payload.get("reason") or "").strip()

    res = await asyncio.to_thread(
        srv.db.blacklist_works,
        ids,
        source=source,
        delete_disk_files=delete_files,
        reason=reason,
    )

    for wid in res.get("deleted_work_ids") or []:
        srv.broadcast_sync(
            {
                "type": "work_deleted",
                "data": {
                    "id": wid,
                    "source": source,
                    "deleted_work_id": wid,
                    "removed_disk_files": 0,
                    "blacklisted": True,
                },
            }
        )

    if res.get("deleted_work_ids"):
        srv.broadcast_sync(
            {
                "type": "series_updated",
                "data": {
                    "source": source,
                    "action": "works_blacklisted",
                    "work_ids": list(res.get("deleted_work_ids") or []),
                    "series_ids": list(series_ids),
                },
            }
        )
        if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
            srv.schedule_bootstrap_snapshot_refresh()

    await ctx.send_json({"ok": True, "source": source, **res})


def _should_abort_batch(err_msg: str) -> bool:
    return any(hint in err_msg for hint in _CIRCUIT_BREAKER_HINTS)


async def handle_batch_online_unfavorite(ctx: RequestContext) -> None:
    """POST /api/works/batch-online-unfavorite：按序节流批量在线取消收藏并可选删本地。"""
    srv = ctx.server
    payload = ctx.json_body()
    source = str(payload.get("source") or ctx.q_str("source", "")).strip().lower()
    if not source:
        await ctx.send_json({"ok": False, "error": "缺少必填的 source 参数"}, status=400)
        return

    ids = _parse_work_ids(payload)
    raw_series_ids = payload.get("series_ids")
    if raw_series_ids is None and payload.get("series_id") is not None:
        raw_series_ids = [payload.get("series_id")]
    series_ids: list[int] = []
    if isinstance(raw_series_ids, list):
        seen_w = set(ids)
        for item in raw_series_ids:
            try:
                sid = int(item)
            except (TypeError, ValueError):
                continue
            if sid <= 0:
                continue
            series_ids.append(sid)
            try:
                member_wids = await asyncio.to_thread(srv.db.get_series_work_ids, sid, source=source)
            except KeyError:
                member_wids = []
            for wid in member_wids:
                if wid not in seen_w:
                    seen_w.add(wid)
                    ids.append(wid)

    if not ids:
        await ctx.send_json({"ok": False, "error": "缺少有效的作品 ID 列表"}, status=400)
        return

    caps = resolve_creator_folder_capabilities(srv, {"source": source})
    plugin = None
    try:
        plugin = srv.plugin_manager.get_plugin(source)
        cfg = plugin.load_config() or {}
    except Exception:
        cfg = {}

    has_hook = bool(plugin is not None and hasattr(plugin, "get_hooks") and plugin.get_hooks().has("unfavorite_work"))
    if not caps["supports_online_unfavorite"] or not has_hook:
        await ctx.send_json(
            {"ok": False, "error": f"站点 {source} 暂不支持在线取消收藏"},
            status=400,
        )
        return

    try:
        had_series_before = bool(series_ids) or await asyncio.to_thread(srv.db.has_any_series, source)
    except KeyError:
        had_series_before = bool(series_ids)

    also_delete_local = bool(payload.get("also_delete_local", True))
    raw_actions = payload.get("actions")
    actions = raw_actions if isinstance(raw_actions, list) else ["like", "bookmark"]
    try:
        throttle_sec = min(2.0, max(0.0, float(payload.get("throttle_sec", 0.25))))
    except (TypeError, ValueError):
        throttle_sec = 0.25

    succeeded: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    deleted_work_ids: list[int] = []
    total_removed_files = 0
    aborted_early = False

    for idx, wid in enumerate(ids):
        detail = await asyncio.to_thread(srv.db.get_work_detail, wid, source=source)
        if detail is None:
            failed.append({"id": wid, "error": "作品不存在"})
            continue

        work_id_str = str(detail.get("work_id") or "").strip()
        try:
            action_res = await execute_plugin_unfavorite(
                srv,
                source,
                detail,
                plugin=plugin,
                config=cfg,
                actions=actions,
                payload=payload,
            )
        except OnlineActionError as ex:
            err_msg = str(ex)
            failed.append({"id": wid, "work_id": work_id_str, "error": err_msg})
            if _should_abort_batch(err_msg):
                aborted_early = True
                for rem_wid in ids[idx + 1 :]:
                    failed.append({"id": rem_wid, "error": f"已中止后续请求: {err_msg}"})
                break
            continue
        except Exception as ex:
            failed.append(
                {"id": wid, "work_id": work_id_str, "error": f"在线操作失败: {type(ex).__name__}"}
            )
            continue

        deleted_local = False
        removed_disk_files = 0
        if also_delete_local:
            del_res = await asyncio.to_thread(
                srv.db.delete_work, wid, delete_disk_files=True, source=source
            )
            deleted_local = True
            removed_disk_files = int(del_res.get("removed_disk_files") or 0)
            total_removed_files += removed_disk_files
            deleted_work_ids.append(wid)
            srv.broadcast_sync(
                {
                    "type": "work_deleted",
                    "data": {"id": wid, "source": source, **del_res},
                }
            )
        else:
            extra_patch = {
                "online_unfavorited": {
                    "at": int(time.time()),
                    "results": action_res.get("results") or {},
                }
            }
            updated_meta = await asyncio.to_thread(
                srv.db.patch_work_extra_metadata, wid, extra_patch, source=source
            )
            srv.broadcast_sync(
                {
                    "type": "work_online_updated",
                    "data": {
                        "id": wid,
                        "source": source,
                        "work_id": work_id_str,
                        "extra_metadata": updated_meta,
                    },
                }
            )

        succeeded.append(
            {
                "id": wid,
                "work_id": work_id_str,
                "results": action_res.get("results") or {},
                "queued": bool(action_res.get("queued", False)),
                "deleted_local": deleted_local,
                "removed_disk_files": removed_disk_files,
            }
        )

        if throttle_sec > 0 and idx < len(ids) - 1 and not action_res.get("queued"):
            await asyncio.sleep(throttle_sec)

    if deleted_work_ids:
        if had_series_before:
            srv.broadcast_sync(
                {
                    "type": "series_updated",
                    "data": {
                        "source": source,
                        "action": "online_unfavorited",
                        "series_ids": series_ids,
                        "deleted_work_ids": deleted_work_ids,
                    },
                }
            )
        if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
            srv.schedule_bootstrap_snapshot_refresh()

    await ctx.send_json(
        {
            "ok": len(failed) == 0,
            "partial": bool(succeeded and failed),
            "source": source,
            "succeeded": succeeded,
            "failed": failed,
            "deleted_work_ids": deleted_work_ids,
            "removed_disk_files": total_removed_files,
            "aborted_early": aborted_early,
        }
    )
