"""收藏夹分组列表查询与跨收藏夹移动路由处理器 (core/routes/move_actions.py)。"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..plugin_manager.hook_loader import MoveFavoriteContext, OnlineActionError
from .context import RequestContext
from .work_actions import _should_abort_batch, resolve_creator_folder_capabilities

if TYPE_CHECKING:
    from ..server import PhanesDBCoreServer


def list_plugin_favorite_folders(
    srv: PhanesDBCoreServer,
    source: str,
) -> list[dict[str, Any]]:
    """通过插件 `list_favorite_folders` Hook 获取该站点可用的目标收藏夹列表（零网络阻塞）。"""
    eff_source = str(source or "").strip().lower()
    if not eff_source:
        raise ValueError("缺少必填的 source 参数")

    plugin = srv.plugin_manager.get_plugin(eff_source)
    if plugin is None or not hasattr(plugin, "get_hooks"):
        raise OnlineActionError(f"未找到插件 {eff_source}")

    manifest = getattr(plugin, "manifest", None) or {}
    hooks = plugin.get_hooks()
    list_fn = hooks.get("list_favorite_folders") if hooks is not None else None
    if not manifest.get("supports_move_favorite") or list_fn is None:
        return []

    cfg = plugin.load_config() or {}
    db_creators = srv.db.list_creators_for_source(eff_source)
    raw_folders = list_fn(cfg, db_creators) or []
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_folders:
        if not isinstance(item, dict):
            continue
        fid = str(item.get("folder_id") or "").strip()
        if not fid or fid in seen_ids:
            continue
        seen_ids.add(fid)
        out.append(
            {
                "folder_id": fid,
                "name": str(item.get("name") or fid).strip() or fid,
                "handle": str(item.get("handle") or "").strip(),
                "folder_rel_path": str(item.get("folder_rel_path") or "").replace("\\", "/").strip("/"),
                "external_id": str(item.get("external_id") or fid).strip(),
                "group_name": str(item.get("group_name") or item.get("name") or fid).strip(),
                "group_type": str(item.get("group_type") or "favorites").strip() or "favorites",
                "favcat": int(item["favcat"]) if item.get("favcat") is not None else -1,
                "favcat_name": str(item.get("favcat_name") or "").strip(),
                "creator_id": int(item["creator_id"]) if item.get("creator_id") else None,
                "can_be_target": bool(item.get("can_be_target", True)),
                "work_count": int(item.get("work_count") or 0),
            }
        )
    return out


async def handle_list_favorite_folders(ctx: RequestContext, plugin_id: str) -> None:
    """`GET /api/plugins/{id}/favorite-folders`：返回插件可用于移动的目标收藏夹列表。"""
    srv = ctx.server
    pid = str(plugin_id or "").strip().lower()
    if not pid:
        await ctx.send_json({"ok": False, "error": "缺少插件标识"}, status=400)
        return
    try:
        folders = await asyncio.to_thread(list_plugin_favorite_folders, srv, pid)
    except (OnlineActionError, ValueError, KeyError) as exc:
        await ctx.send_json({"ok": False, "error": str(exc)}, status=400)
        return
    await ctx.send_json({"ok": True, "source": pid, "folders": folders})


async def execute_plugin_move_favorite(
    srv: PhanesDBCoreServer,
    source: str,
    work_detail: dict[str, Any],
    target_folder: dict[str, Any],
    *,
    plugin: Any = None,
    config: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    batch_stack: AsyncExitStack | None = None,
    batch_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """统一通过插件 `move_favorite_work` Hook 执行远端移动收藏夹。"""
    eff_source = str(source or "").strip().lower()
    if plugin is None:
        try:
            plugin = srv.plugin_manager.get_plugin(eff_source)
        except Exception:
            plugin = None
    if plugin is None or not hasattr(plugin, "get_hooks"):
        raise OnlineActionError(f"站点 {eff_source or 'unknown'} 暂不支持移动收藏夹")

    manifest = getattr(plugin, "manifest", None) or {}
    if not bool(manifest.get("supports_move_favorite")):
        raise OnlineActionError(f"站点 {eff_source or 'unknown'} 暂不支持移动收藏夹")

    move_fn = plugin.get_hooks().get("move_favorite_work")
    if move_fn is None:
        raise OnlineActionError(f"站点 {eff_source or 'unknown'} 暂不支持移动收藏夹")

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
        fn = getattr(srv.plugin_manager, "request_plugin_rpc", None)
        if fn is None:
            raise OnlineActionError("当前核心后端不支持插件 RPC")
        return await fn(
            plugin_id,
            command,
            rpc_payload,
            result_event=result_event,
            timeout=timeout,
        )

    hook_ctx = MoveFavoriteContext(
        plugin_id=plugin_id,
        source=eff_source,
        plugin_dir=Path(plugin_dir_raw) if plugin_dir_raw else Path("."),
        payload=dict(payload or {}),
        has_running_instance=_has_running,
        request_rpc=_request_rpc,
        batch_stack=batch_stack,
        batch_state=batch_state if batch_state is not None else {},
    )
    res = await move_fn(work_detail, target_folder, config, hook_ctx)
    return dict(res or {})


async def handle_move_favorite_works(ctx: RequestContext) -> None:
    """
    `POST /api/works/move-favorite`：
    将单条或批量作品从当前收藏夹移动到同站点的另一个收藏夹。
    严格「先远端、后本地」：远端成功或安全入队后，再执行本地文件/图集目录原子迁移与 DB 原地对账，
    遇 429/登录态失效自动熔断剩余条目，完成后广播 WS `work_moved`。
    """
    srv = ctx.server
    payload = ctx.json_body()
    raw_ids = payload.get("ids")
    if raw_ids is None and payload.get("id") is not None:
        raw_ids = [payload.get("id")]
    raw_series_ids = payload.get("series_ids")
    if raw_series_ids is None and payload.get("series_id") is not None:
        raw_series_ids = [payload.get("series_id")]

    ids: list[int] = []
    seen_ids: set[int] = set()
    if isinstance(raw_ids, list):
        for item in raw_ids:
            try:
                wid = int(item)
                if wid > 0 and wid not in seen_ids:
                    seen_ids.add(wid)
                    ids.append(wid)
            except (TypeError, ValueError):
                continue

    series_ids: list[int] = []
    seen_sids: set[int] = set()
    if isinstance(raw_series_ids, list):
        for item in raw_series_ids:
            try:
                sid = int(item)
                if sid > 0 and sid not in seen_sids:
                    seen_sids.add(sid)
                    series_ids.append(sid)
            except (TypeError, ValueError):
                continue

    if not ids and not series_ids:
        await ctx.send_json({"ok": False, "error": "缺少要移动的作品或系列 ID 列表"}, status=400)
        return

    source = str(payload.get("source") or ctx.q_str("source", "")).strip().lower()
    target_folder_id = str(payload.get("target_folder_id") or "").strip()
    if not source:
        await ctx.send_json({"ok": False, "error": "缺少必填的 source 参数"}, status=400)
        return
    if not target_folder_id:
        await ctx.send_json({"ok": False, "error": "缺少目标收藏夹标识 target_folder_id"}, status=400)
        return

    plugin = srv.plugin_manager.get_plugin(source)
    caps = resolve_creator_folder_capabilities(srv, {"source": source})
    if plugin is None or not caps.get("supports_move_favorite"):
        await ctx.send_json({"ok": False, "error": f"站点 {source} 暂不支持移动收藏夹"}, status=400)
        return

    try:
        folders = await asyncio.to_thread(list_plugin_favorite_folders, srv, source)
    except Exception as exc:
        await ctx.send_json({"ok": False, "error": str(exc)}, status=400)
        return

    target_folder = next((f for f in folders if f["folder_id"] == target_folder_id), None)
    if target_folder is None:
        await ctx.send_json({"ok": False, "error": f"目标收藏夹不存在: {target_folder_id}"}, status=404)
        return
    if not target_folder.get("can_be_target", True):
        await ctx.send_json({"ok": False, "error": f"目标收藏夹「{target_folder['name']}」不支持直接移入"}, status=400)
        return

    try:
        cfg = plugin.load_config() or {}
    except Exception:
        cfg = {}
    try:
        throttle_sec = min(2.0, max(0.0, float(payload.get("throttle_sec", 0.25))))
    except (TypeError, ValueError):
        throttle_sec = 0.25

    moved: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    moved_series: list[dict[str, Any]] = []
    series_touched = False
    queued_count = 0
    aborted_early = False
    to_creator_id_final: int | None = target_folder.get("creator_id")
    from_creator_ids: set[int] = set()
    covered_by_series: set[int] = set()

    batch_state: dict[str, Any] = {}
    async with AsyncExitStack() as batch_stack:
        # 1. 优先整组迁移 series_ids，保留目标夹内系列结构
        for s_idx, sid in enumerate(series_ids):
            if aborted_early:
                failed.append({"series_id": sid, "error": "已中止后续请求"})
                continue
            member_ids = await asyncio.to_thread(srv.db.get_series_work_ids, sid, source=source)
            if not member_ids:
                failed.append({"series_id": sid, "error": "系列不存在或无有效成员"})
                continue
            covered_by_series.update(member_ids)

            remote_ok_wids: list[int] = []
            per_work_patches: dict[int, dict[str, Any]] = {}
            remote_meta: dict[int, dict[str, Any]] = {}
            for m_idx, wid in enumerate(member_ids):
                detail = await asyncio.to_thread(srv.db.get_work_detail, wid, source=source)
                if detail is None:
                    failed.append({"id": wid, "series_id": sid, "error": "作品不存在"})
                    continue
                work_id_str = str(detail.get("work_id") or "").strip()
                cur_creator_id = int(detail.get("creator_id") or 0)
                cur_handle = str(detail.get("creator_handle") or "").strip()
                cur_folder_rel = str(detail.get("creator_folder_rel_path") or "").replace("\\", "/").strip("/")
                if (
                    (target_folder.get("creator_id") and cur_creator_id == int(target_folder["creator_id"]))
                    or (target_folder.get("handle") and cur_handle == target_folder["handle"])
                    or (target_folder.get("folder_rel_path") and cur_folder_rel.lower() == target_folder["folder_rel_path"].lower())
                ):
                    skipped.append({"id": wid, "series_id": sid, "work_id": work_id_str, "reason": "已在目标收藏夹中"})
                    continue

                try:
                    remote_res = await execute_plugin_move_favorite(
                        srv,
                        source,
                        detail,
                        target_folder,
                        plugin=plugin,
                        config=cfg,
                        payload=payload,
                        batch_stack=batch_stack,
                        batch_state=batch_state,
                    )
                except OnlineActionError as ex:
                    err_msg = str(ex)
                    failed.append({"id": wid, "series_id": sid, "work_id": work_id_str, "error": err_msg})
                    if _should_abort_batch(err_msg):
                        aborted_early = True
                        for rem_wid in member_ids[m_idx + 1 :]:
                            failed.append({"id": rem_wid, "series_id": sid, "error": f"已中止后续请求: {err_msg}"})
                        break
                    continue
                except Exception as ex:
                    failed.append({"id": wid, "series_id": sid, "work_id": work_id_str, "error": f"远端移动失败: {type(ex).__name__}"})
                    continue

                is_queued = bool(remote_res.get("queued", False))
                extra_patch = remote_res.get("extra_metadata_patch")
                if isinstance(extra_patch, dict):
                    per_work_patches[wid] = extra_patch
                remote_ok_wids.append(wid)
                remote_meta[wid] = {
                    "work_id": work_id_str,
                    "from_creator_id": cur_creator_id,
                    "queued": is_queued,
                    "message": str(remote_res.get("message") or ""),
                }
                if throttle_sec > 0 and (m_idx < len(member_ids) - 1 or s_idx < len(series_ids) - 1) and not is_queued:
                    await asyncio.sleep(throttle_sec)

            if remote_ok_wids:
                try:
                    local_res = await asyncio.to_thread(
                        srv.db.move_series_to_creator,
                        sid,
                        target_folder,
                        source=source,
                        extra_metadata_patches=per_work_patches or None,
                        only_work_ids=set(remote_ok_wids),
                    )
                except Exception as ex:
                    failed.append({"series_id": sid, "error": f"本地系列移动失败: {ex}"})
                    continue

                series_touched = True
                to_cid = int(local_res.get("to_creator_id") or 0)
                from_cid = int(local_res.get("from_creator_id") or 0)
                if to_cid > 0:
                    to_creator_id_final = to_cid
                    if not target_folder.get("creator_id"):
                        target_folder = {**target_folder, "creator_id": to_cid}
                if from_cid > 0:
                    from_creator_ids.add(from_cid)

                for fw in local_res.get("failed_works") or []:
                    failed.append(
                        {
                            "id": int(fw.get("work_row_id") or 0),
                            "series_id": sid,
                            "error": f"本地文件移动失败: {fw.get('error') or ''}",
                        }
                    )
                for mwid in local_res.get("moved_work_ids") or []:
                    rm = remote_meta.get(int(mwid)) or {}
                    if rm.get("queued"):
                        queued_count += 1
                    moved.append(
                        {
                            "id": int(mwid),
                            "series_id": local_res.get("target_series_id") or sid,
                            "work_id": str(rm.get("work_id") or ""),
                            "from_creator_id": from_cid,
                            "to_creator_id": to_cid,
                            "merged_into_work_id": None,
                            "moved_files": 0,
                            "queued": bool(rm.get("queued", False)),
                            "message": str(rm.get("message") or ""),
                        }
                    )
                moved_series.append(
                    {
                        "series_id": sid,
                        "target_series_id": local_res.get("target_series_id"),
                        "preserved_series": bool(local_res.get("preserved_series")),
                        "moved_work_ids": local_res.get("moved_work_ids") or [],
                    }
                )

        # 2. 逐条迁移剩余独立作品（若属于某系列，底层 move_work_to_creator 自动剥离并在 <2 时解散）
        standalone_ids = [wid for wid in ids if wid not in covered_by_series]
        for idx, wid in enumerate(standalone_ids):
            if aborted_early:
                failed.append({"id": wid, "error": "已中止后续请求"})
                continue
            detail = await asyncio.to_thread(srv.db.get_work_detail, wid, source=source)
            if detail is None:
                failed.append({"id": wid, "error": "作品不存在"})
                continue

            had_series = await asyncio.to_thread(srv.db.get_work_series_info, wid, source=source) is not None
            work_id_str = str(detail.get("work_id") or "").strip()
            cur_creator_id = int(detail.get("creator_id") or 0)
            cur_handle = str(detail.get("creator_handle") or "").strip()
            cur_folder_rel = str(detail.get("creator_folder_rel_path") or "").replace("\\", "/").strip("/")
            if (
                (target_folder.get("creator_id") and cur_creator_id == int(target_folder["creator_id"]))
                or (target_folder.get("handle") and cur_handle == target_folder["handle"])
                or (target_folder.get("folder_rel_path") and cur_folder_rel.lower() == target_folder["folder_rel_path"].lower())
            ):
                skipped.append({"id": wid, "work_id": work_id_str, "reason": "已在目标收藏夹中"})
                continue

            try:
                remote_res = await execute_plugin_move_favorite(
                    srv,
                    source,
                    detail,
                    target_folder,
                    plugin=plugin,
                    config=cfg,
                    payload=payload,
                    batch_stack=batch_stack,
                    batch_state=batch_state,
                )
            except OnlineActionError as ex:
                err_msg = str(ex)
                failed.append({"id": wid, "work_id": work_id_str, "error": err_msg})
                if _should_abort_batch(err_msg):
                    aborted_early = True
                    for rem_wid in standalone_ids[idx + 1 :]:
                        failed.append({"id": rem_wid, "error": f"已中止后续请求: {err_msg}"})
                    break
                continue
            except Exception as ex:
                failed.append({"id": wid, "work_id": work_id_str, "error": f"远端移动失败: {type(ex).__name__}"})
                continue

            is_queued = bool(remote_res.get("queued", False))
            extra_patch = remote_res.get("extra_metadata_patch")
            if not isinstance(extra_patch, dict):
                extra_patch = None

            try:
                local_res = await asyncio.to_thread(
                    srv.db.move_work_to_creator,
                    wid,
                    target_folder,
                    source=source,
                    extra_metadata_patch=extra_patch,
                )
            except Exception as ex:
                failed.append({"id": wid, "work_id": work_id_str, "error": f"本地文件移动失败: {ex}"})
                continue

            if had_series:
                series_touched = True
            if is_queued:
                queued_count += 1
            to_creator_id_final = int(local_res.get("to_creator_id") or to_creator_id_final or 0) or None
            if cur_creator_id > 0:
                from_creator_ids.add(cur_creator_id)
            if to_creator_id_final and not target_folder.get("creator_id"):
                target_folder = {**target_folder, "creator_id": to_creator_id_final}

            moved.append(
                {
                    "id": wid,
                    "work_id": work_id_str,
                    "from_creator_id": int(local_res.get("from_creator_id") or cur_creator_id),
                    "to_creator_id": int(local_res.get("to_creator_id") or 0),
                    "merged_into_work_id": local_res.get("merged_into_work_id"),
                    "moved_files": int(local_res.get("moved_files") or 0),
                    "queued": is_queued,
                    "message": str(remote_res.get("message") or ""),
                }
            )

            if throttle_sec > 0 and idx < len(standalone_ids) - 1 and not is_queued:
                await asyncio.sleep(throttle_sec)

    if moved:
        srv.broadcast_sync(
            {
                "type": "work_moved",
                "data": {
                    "source": source,
                    "work_ids": [m["id"] for m in moved],
                    "from_creator_ids": sorted(from_creator_ids),
                    "to_creator_id": to_creator_id_final,
                    "to_creator_name": target_folder["name"],
                    "queued_count": queued_count,
                },
            }
        )
        if series_touched:
            srv.broadcast_sync(
                {
                    "type": "series_updated",
                    "data": {
                        "source": source,
                        "action": "moved",
                        "from_creator_ids": sorted(from_creator_ids),
                        "to_creator_id": to_creator_id_final,
                        "moved_series": moved_series,
                    },
                }
            )
        if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
            srv.schedule_bootstrap_snapshot_refresh()

    await ctx.send_json(
        {
            "ok": len(failed) == 0,
            "partial": bool(moved and failed),
            "source": source,
            "target_folder": {
                "folder_id": target_folder["folder_id"],
                "name": target_folder["name"],
                "creator_id": to_creator_id_final,
            },
            "moved": moved,
            "moved_series": moved_series,
            "skipped": skipped,
            "failed": failed,
            "moved_count": len(moved),
            "queued_count": queued_count,
            "aborted_early": aborted_early,
        }
    )
