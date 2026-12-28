"""首屏快照、总览、图库、搜索、作品详情、收藏/删除与标签词典路由。"""

from __future__ import annotations

import asyncio
import os
import re
import time

from ..app_config import load_app_settings, mask_app_settings_for_display
from ..autostart import reconcile_autostart_setting
from ..db.helpers import normalize_gallery_sort_by
from ..db.rating_filter import resolve_effective_allowed_ratings
from ..llm.client import VALID_REASONING_EFFORTS
from ..nl_search import NlTagSearchError
from ..plugin_manager.hook_loader import OnlineActionError
from ..tag_dict import default_tag_dict
from .context import RequestContext
from .folder_role import (
    annotate_creators_list,
    annotate_creators_tree,
    annotate_single_creator,
    handle_link_creator_config,
)
from .move_actions import handle_move_favorite_works
from .work_actions import (
    execute_plugin_unfavorite,
    handle_batch_online_unfavorite,
    handle_works_blacklist,
    resolve_creator_folder_capabilities,
    resolve_work_folder_capabilities,
)

_RE_WORK_FAV = re.compile(r"^/api/works/(\d+)/favorite$")
_RE_WORK_ONLINE_UNFAV = re.compile(r"^/api/works/(\d+)/online-unfavorite$")
_RE_WORK = re.compile(r"^/api/works/(\d+)$")
_RE_CREATOR_LINK_CONFIG = re.compile(r"^/api/creators/(\d+)/link-config$")
_RE_CREATOR = re.compile(r"^/api/creators/(\d+)$")
_BOOTSTRAP_SNAPSHOT_REFRESH_DELAY_SEC = 1.5


async def _delayed_snapshot_refresh(
    srv: object,
    gallery_sort_by: str,
    delay_sec: float,
) -> None:
    """延后触发快照实时校对，让首屏收藏流独占 DB 线程池快速出图。"""
    try:
        if delay_sec > 0:
            await asyncio.sleep(delay_sec)
        await srv._refresh_live_snapshot_and_broadcast(gallery_sort_by)  # type: ignore[attr-defined]
    except asyncio.CancelledError:
        raise
    except Exception:
        pass


async def handle_library_routes(ctx: RequestContext) -> bool:
    srv = ctx.server
    path = ctx.path
    method = ctx.method

    if path == "/api/bootstrap" and method == "GET":
        srv.settings = reconcile_autostart_setting(load_app_settings())
        gal_sort = normalize_gallery_sort_by(srv.settings.get("ui_state", {}).get("gallery_sort_by"))
        prefs = srv.settings.get("preferences") or {}
        filter_active = (
            resolve_effective_allowed_ratings(
                bool(prefs.get("teen_mode", False)),
                prefs.get("content_filter_ratings"),
            )
            is not None
        )

        if not filter_active and not srv._bootstrap_live_ready and srv._bootstrap_snapshot is not None:
            snap = srv._bootstrap_snapshot
            summary = snap["summary"]
            tree = snap.get("creators_tree") or {}
            init_gal = (
                snap.get("initial_gallery")
                if normalize_gallery_sort_by(snap.get("gallery_sort_by")) == gal_sort
                else None
            )
            from_snapshot = True
            if srv._snapshot_refresh_task is None or srv._snapshot_refresh_task.done():
                srv._snapshot_refresh_task = asyncio.create_task(
                    _delayed_snapshot_refresh(
                        srv, gal_sort, _BOOTSTRAP_SNAPSHOT_REFRESH_DELAY_SEC
                    )
                )
        else:
            snap = await srv._build_live_bootstrap_data(gal_sort)
            summary = snap["summary"]
            tree = snap["creators_tree"]
            init_gal = snap["initial_gallery"]
            from_snapshot = False

        tree = await asyncio.to_thread(annotate_creators_tree, tree, srv)
        if isinstance(init_gal, dict) and isinstance(init_gal.get("items"), list):
            annotated_init_items = await asyncio.to_thread(annotate_creators_list, init_gal["items"], srv)
            init_gal = {**init_gal, "items": annotated_init_items}

        await ctx.send_json(
            {
                "ws_url": srv.ws_url,
                "summary": summary,
                "creators_tree": tree,
                "initial_gallery": init_gal,
                "from_snapshot": from_snapshot,
                "plugins": srv.plugin_manager.list_plugins(probe_env=False),
                "plugins_dir": srv.plugin_manager.plugins_root,
                "settings": mask_app_settings_for_display(srv.settings),
                "source_meta": srv.get_source_meta(),
                "cache_stats": srv._cached_cache_stats,
                "scan_state": srv.scan_state,
                "update_status": srv.updater.get_status(),
            }
        )
        return True

    if path == "/api/overview" and method == "GET":
        only = ctx.q_str("only", "").strip().lower()
        if only == "cache_stats":
            cache_stats = await asyncio.to_thread(srv.thumbs.get_cache_stats)
            srv._cached_cache_stats = cache_stats
            await ctx.send_json({"cache_stats": cache_stats})
            return True
        summary, tree, cache_stats = await asyncio.gather(
            asyncio.to_thread(srv.db.get_summary_counts),
            asyncio.to_thread(srv.db.list_creators_tree),
            asyncio.to_thread(srv.thumbs.get_cache_stats),
        )
        tree = await asyncio.to_thread(annotate_creators_tree, tree, srv)
        srv._cached_cache_stats = cache_stats
        if getattr(srv, "_bootstrap_snapshot_dirty", False) and hasattr(
            srv, "schedule_bootstrap_snapshot_refresh"
        ):
            srv.schedule_bootstrap_snapshot_refresh(delay_sec=0.2)
        await ctx.send_json(
            {
                "summary": summary,
                "creators_tree": tree,
                "source_meta": srv.get_source_meta(),
                "cache_stats": cache_stats,
            }
        )
        return True

    if path == "/api/gallery" and method == "GET":
        src_param = ctx.q_str("source", "").strip().lower() or None
        preview_limit = min(12, max(1, ctx.q_int("preview_limit", 4)))
        if "creator_ids" in ctx.qs:
            if not src_param:
                await ctx.send_json({"error": "定向查询 creator_ids 必须提供 source 参数"}, status=400)
                return True
            raw_cids = ctx.q_str("creator_ids", "").strip()
            parsed_cids: list[int] = []
            seen_cids: set[int] = set()
            for tok in raw_cids.split(","):
                tok = tok.strip()
                if not tok:
                    continue
                if tok.lstrip("-").isdigit():
                    val = int(tok)
                    if val > 0 and val not in seen_cids:
                        seen_cids.add(val)
                        parsed_cids.append(val)
                        if len(parsed_cids) >= 100:
                            break
            if not parsed_cids:
                await ctx.send_json(
                    {
                        "items": [],
                        "total": 0,
                        "offset": 0,
                        "limit": 0,
                        "has_more": False,
                        "targeted": True,
                    }
                )
                return True
            try:
                target_db = srv.db.get_db(src_param)
            except KeyError:
                await ctx.send_json({"error": f"未知数据源: {src_param}"}, status=404)
                return True
            data = await asyncio.to_thread(
                target_db.query_gallery_creators,
                offset=0,
                limit=len(parsed_cids),
                sort_by=normalize_gallery_sort_by(ctx.q_str("sort_by", "works_desc")),
                source=src_param,
                preview_limit=preview_limit,
                creator_ids=parsed_cids,
            )
            items = data.get("items") if isinstance(data, dict) and isinstance(data.get("items"), list) else []
            items = await asyncio.to_thread(annotate_creators_list, items, srv)
            await ctx.send_json(
                {
                    "items": items,
                    "total": len(items),
                    "offset": 0,
                    "limit": len(parsed_cids),
                    "has_more": False,
                    "targeted": True,
                }
            )
            return True
        try:
            data = await asyncio.to_thread(
                srv.db.query_gallery_creators,
                offset=max(0, ctx.q_int("offset", 0)),
                limit=min(200, max(1, ctx.q_int("limit", 40))),
                search=ctx.q_str("search", ""),
                sort_by=normalize_gallery_sort_by(ctx.q_str("sort_by", "works_desc")),
                source=src_param,
                preview_limit=preview_limit,
            )
        except KeyError:
            await ctx.send_json({"error": f"未知数据源: {src_param}"}, status=404)
            return True
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            data = {**data, "items": await asyncio.to_thread(annotate_creators_list, data["items"], srv)}
        await ctx.send_json(data)
        return True

    if path == "/api/search/suggest" and method == "GET":
        data = await asyncio.to_thread(
            srv.db.query_search_suggestions,
            ctx.q_str("q", ""),
            min(24, max(2, ctx.q_int("limit", 10))),
        )
        await ctx.send_json(data)
        return True

    if path == "/api/search/nl-tags" and method == "POST":
        try:
            payload = ctx.json_body()
        except Exception:
            await ctx.send_json({"ok": False, "error_code": "invalid_json", "error": "请求体 JSON 格式无效"}, status=400)
            return True
        raw_q = str((payload or {}).get("query") or "").strip()
        src_param = str((payload or {}).get("source") or "").strip() or None
        config_override: dict[str, str] = {}
        raw_model = (payload or {}).get("model")
        if isinstance(raw_model, str) and raw_model.strip():
            config_override["model"] = raw_model.strip()
        raw_effort = (payload or {}).get("reasoning_effort")
        if isinstance(raw_effort, str):
            clean_effort = raw_effort.strip().lower()
            if clean_effort in VALID_REASONING_EFFORTS:
                config_override["reasoning_effort"] = clean_effort
        cancel_ev = asyncio.Event()

        async def _watch_disconnect() -> None:
            try:
                while not cancel_ev.is_set():
                    if ctx.is_disconnected():
                        cancel_ev.set()
                        return
                    await asyncio.sleep(0.15)
            except asyncio.CancelledError:
                return

        watcher = asyncio.create_task(_watch_disconnect())
        try:
            res = await srv.nl_tag_search.translate_query(
                raw_q,
                source=src_param,
                cancel_event=cancel_ev,
                config_override=config_override or None,
            )
            if not ctx.writer.is_closing():
                await ctx.send_json(res.to_dict())
        except NlTagSearchError as exc:
            if not ctx.writer.is_closing():
                await ctx.send_json(
                    {"ok": False, "error_code": exc.error_code, "error": str(exc)},
                    status=exc.status_code,
                )
        except asyncio.CancelledError:
            pass
        finally:
            cancel_ev.set()
            watcher.cancel()
        return True

    if path == "/api/works" and method == "GET":
        cid_raw = ctx.q_str("creator_id", "")
        cid = int(cid_raw) if cid_raw.isdigit() else None
        fav_only = ctx.q_str("favorites_only", "").lower() in ("1", "true", "yes")
        has_faces_raw = ctx.q_str("has_faces", "").strip().lower()
        has_faces_val: bool | None = (
            True if has_faces_raw in ("1", "true", "yes") else (False if has_faces_raw in ("0", "false", "no") else None)
        )
        data = await asyncio.to_thread(
            srv.db.query_works_stream,
            creator_id=cid,
            favorites_only=fav_only,
            source=ctx.q_str("source", "") or None,
            media_type=ctx.q_str("media_type", "all"),
            query=ctx.q_str("query", ""),
            author_handle=ctx.q_str("author_handle", "") or None,
            sort_by=ctx.q_str("sort_by", "published_desc"),
            offset=ctx.q_int("offset", 0),
            limit=min(15000, max(1, ctx.q_int("limit", 3000))),
            rating_level=ctx.q_str("rating_level", "").strip().lower() or None,
            has_faces=has_faces_val,
            work_kind=ctx.q_str("work_kind", "all"),
        )
        await ctx.send_json(data)
        return True

    if path == "/api/works/blacklist" and method == "POST":
        await handle_works_blacklist(ctx)
        return True

    if path == "/api/works/batch-online-unfavorite" and method == "POST":
        await handle_batch_online_unfavorite(ctx)
        return True

    if path == "/api/works/move-favorite" and method == "POST":
        await handle_move_favorite_works(ctx)
        return True

    m_work_fav = _RE_WORK_FAV.match(path)
    if m_work_fav and method == "POST":
        wid = int(m_work_fav.group(1))
        payload = ctx.json_body()
        desired = payload.get("is_favorite") if "is_favorite" in payload else None
        src_param = str(payload.get("source") or ctx.q_str("source", "")).strip() or None
        res = await asyncio.to_thread(srv.db.toggle_work_favorite, wid, desired, source=src_param)
        srv.broadcast_sync({"type": "favorite_toggled", "data": res})
        if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
            srv.schedule_bootstrap_snapshot_refresh()
        await ctx.send_json(res)
        return True

    m_work_online = _RE_WORK_ONLINE_UNFAV.match(path)
    if m_work_online and method == "POST":
        wid = int(m_work_online.group(1))
        payload = ctx.json_body()
        src_param = str(payload.get("source") or ctx.q_str("source", "")).strip().lower() or None
        detail = await asyncio.to_thread(srv.db.get_work_detail, wid, source=src_param)
        if detail is None:
            await ctx.send_json({"error": "作品不存在"}, status=404)
            return True

        eff_source = str(detail.get("source") or src_param or "").strip().lower()
        work_id_str = str(detail.get("work_id") or "").strip()
        also_delete_local = bool(payload.get("also_delete_local", False))

        raw_actions = payload.get("actions")
        actions = raw_actions if isinstance(raw_actions, list) else ["like", "bookmark"]
        try:
            action_res = await execute_plugin_unfavorite(
                srv,
                eff_source,
                detail,
                actions=actions,
                payload=payload,
            )
        except OnlineActionError as ex:
            await ctx.send_json({"ok": False, "error": str(ex)}, status=400)
            return True
        except Exception as ex:
            await ctx.send_json({"ok": False, "error": f"在线操作失败: {type(ex).__name__}"}, status=502)
            return True

        deleted_local = False
        removed_disk_files = 0
        if also_delete_local:
            del_res = await asyncio.to_thread(
                srv.db.delete_work, wid, delete_disk_files=True, source=eff_source
            )
            deleted_local = True
            removed_disk_files = int(del_res.get("removed_disk_files") or 0)
            srv.broadcast_sync(
                {
                    "type": "work_deleted",
                    "data": {"id": wid, "source": eff_source, **del_res},
                }
            )
            srv.broadcast_sync(
                {
                    "type": "series_updated",
                    "data": {
                        "source": eff_source,
                        "action": "work_deleted",
                        "work_ids": [wid],
                    },
                }
            )
            if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
                srv.schedule_bootstrap_snapshot_refresh()
        else:
            extra_patch = {
                "online_unfavorited": {
                    "at": int(time.time()),
                    "results": action_res.get("results") or {},
                }
            }
            updated_meta = await asyncio.to_thread(
                srv.db.patch_work_extra_metadata, wid, extra_patch, source=eff_source
            )
            srv.broadcast_sync(
                {
                    "type": "work_online_updated",
                    "data": {
                        "id": wid,
                        "source": eff_source,
                        "work_id": work_id_str,
                        "extra_metadata": updated_meta,
                    },
                }
            )

        await ctx.send_json(
            {
                **action_res,
                "id": wid,
                "deleted_local": deleted_local,
                "removed_disk_files": removed_disk_files,
            }
        )
        return True

    m_work = _RE_WORK.match(path)
    if m_work:
        wid = int(m_work.group(1))
        src_param = ctx.q_str("source", "") or None
        if method == "GET":
            detail = await asyncio.to_thread(srv.db.get_work_detail, wid, source=src_param)
            if detail is None:
                await ctx.send_json({"error": "作品不存在"}, status=404)
            else:
                caps = resolve_work_folder_capabilities(srv, detail)
                await ctx.send_json({**detail, **caps})
            return True
        if method == "DELETE":
            del_disk = ctx.q_str("delete_files", "1").lower() in ("1", "true", "yes")
            res = await asyncio.to_thread(
                srv.db.delete_work, wid, delete_disk_files=del_disk, source=src_param
            )
            srv.broadcast_sync(
                {
                    "type": "work_deleted",
                    "data": {"id": wid, "source": src_param or "", **res},
                }
            )
            srv.broadcast_sync(
                {
                    "type": "series_updated",
                    "data": {
                        "source": src_param or "",
                        "action": "work_deleted",
                        "work_ids": [wid],
                    },
                }
            )
            if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
                srv.schedule_bootstrap_snapshot_refresh()
            await ctx.send_json(res)
            return True

    m_creator_link = _RE_CREATOR_LINK_CONFIG.match(path)
    if m_creator_link and method == "POST":
        await handle_link_creator_config(ctx, int(m_creator_link.group(1)))
        return True

    m_creator = _RE_CREATOR.match(path)
    if m_creator and method == "GET":
        cid = int(m_creator.group(1))
        src_param = ctx.q_str("source", "") or None
        detail = await asyncio.to_thread(srv.db.get_creator_detail, cid, source=src_param)
        if detail is None:
            await ctx.send_json({"error": "画师不存在"}, status=404)
        else:
            caps = resolve_creator_folder_capabilities(srv, detail)
            role_ann = await asyncio.to_thread(annotate_single_creator, srv, detail)
            await ctx.send_json({**detail, **caps, **role_ann})
        return True

    if path == "/api/tag-translations" and method == "GET":
        q = ctx.q_str("q")
        lim = max(1, min(500, ctx.q_int("limit", 50)))
        tdict = default_tag_dict()
        items = await asyncio.to_thread(tdict.lookup, q, lim)
        stats = await asyncio.to_thread(tdict.get_stats)
        await ctx.send_json({"stats": stats, "items": items})
        return True

    return False
