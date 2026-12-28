"""Hunter Rive 舞台资产、暂存候选图直出与候选收编/丢弃路由 (core/routes/hunter/media_routes.py)。"""

from __future__ import annotations

import asyncio
import mimetypes
import os
import re
from typing import Any

from ..context import RequestContext
from .context import _attach_runtime_state, _load_hunter_modules

_RE_RESULT_ACTION = re.compile(r"^/api/plugins/hunter/sessions/([^/]+)/results/(\d+)/(accept|reject)$")
_RE_STAGING_IMG = re.compile(r"^/api/plugins/hunter/staging/([^/]+)/(\d+)$")


async def handle_hunter_media_routes(
    ctx: RequestContext,
    plugin: Any,
    store: Any,
) -> bool:
    srv = ctx.server
    path = ctx.path
    method = ctx.method

    # 1. Rive 舞台二进制资产读取（固定默认目录 plugins/hunter/assets/，优先 hajimi.riv，否则取首个 .riv；缺失时返回 404）
    if path == "/api/plugins/hunter/mascot-asset" and method in ("GET", "HEAD"):
        assets_dir = os.path.join(plugin.plugin_dir, "assets")
        riv_path = os.path.join(assets_dir, "hajimi.riv")
        if not os.path.isfile(riv_path) and os.path.isdir(assets_dir):
            for fname in sorted(os.listdir(assets_dir)):
                if fname.lower().endswith(".riv"):
                    cand_riv = os.path.join(assets_dir, fname)
                    if os.path.isfile(cand_riv):
                        riv_path = cand_riv
                        break
        if not os.path.isfile(riv_path):
            await ctx.send_json({"error": "尚未在默认 assets 目录放置 .riv 动画文件", "missing": True}, status=404)
            return True
        with open(riv_path, "rb") as f:
            data = f.read()
        await ctx.send_response(
            200,
            data,
            content_type="application/octet-stream",
            extra_headers={"Cache-Control": "no-cache"},
            head_only=(method == "HEAD"),
        )
        return True

    # 2. 暂存/已入库候选图片预览直出
    m_stg = _RE_STAGING_IMG.match(path)
    if m_stg and method in ("GET", "HEAD"):
        sid, cid = m_stg.group(1), int(m_stg.group(2))
        cand = await asyncio.to_thread(store.get_candidate, cid)
        if not cand or cand["session_id"] != sid:
            await ctx.send_json({"error": "候选不存在"}, status=404)
            return True
        fpath = str(cand.get("staging_path") or "")
        # 已入库作品若 staging_path 失效，兜底从 hunter.db 查询正式图库路径
        if (not fpath or not os.path.isfile(fpath)) and cand.get("work_row_id"):
            try:
                detail = await asyncio.to_thread(
                    srv.db.get_work_detail, int(cand["work_row_id"]), source="hunter"
                )
                if detail:
                    for mf in detail.get("media_files") or []:
                        fp = str(mf.get("full_path") or "")
                        if fp and os.path.isfile(fp):
                            fpath = fp
                            break
            except Exception:
                pass
        if not fpath or not os.path.isfile(fpath):
            await ctx.send_json({"error": "暂存文件不存在"}, status=404)
            return True
        with open(fpath, "rb") as f:
            raw = f.read()
        ctype = mimetypes.guess_type(fpath)[0] or "image/jpeg"
        await ctx.send_response(
            200,
            raw,
            content_type=ctype,
            extra_headers={"Cache-Control": "public, max-age=3600"},
            head_only=(method == "HEAD"),
        )
        return True

    # 3. 候选收编（accept）与丢弃（reject）
    m_act = _RE_RESULT_ACTION.match(path)
    if m_act and method == "POST":
        sid, cid, act = m_act.group(1), int(m_act.group(2)), m_act.group(3)
        sess = await asyncio.to_thread(store.get_session, sid)
        cand = await asyncio.to_thread(store.get_candidate, cid)
        if sess is None or cand is None or cand["session_id"] != sid:
            await ctx.send_json({"error": "会话或候选不存在"}, status=404)
            return True
        _, _, promote_mod = _load_hunter_modules(plugin.plugin_dir)
        cfg = plugin.load_config()
        if act == "accept":
            body = ctx.json_body()
            also_fav = bool(body.get("also_favorite"))
            orig_bytes, orig_ext = await promote_mod.download_original_for_candidate(cand, cfg)
            try:
                hunter_db_path = os.path.join(plugin.plugin_dir, "data", "hunter.db")
                hunter_db = srv.db.register_db("hunter", hunter_db_path)
                out = await asyncio.to_thread(
                    promote_mod.promote_candidate_to_library,
                    store=store,
                    session=sess,
                    candidate=cand,
                    plugin_dir=plugin.plugin_dir,
                    plugin_cfg=cfg,
                    hunter_db=hunter_db,
                    also_favorite=also_fav,
                    original_bytes=orig_bytes,
                    original_ext=orig_ext,
                )
            except FileNotFoundError as ex:
                await ctx.send_json({"error": str(ex)}, status=404)
                return True
            enriched = _attach_runtime_state(plugin, out["session"] or sess)
            srv.broadcast_sync(
                {
                    "type": "hunt_session_updated",
                    "plugin_id": "hunter",
                    "session_id": sid,
                    "data": {"action": "updated", "session": enriched},
                }
            )
            srv.broadcast_sync({"type": "library_updated", "plugin_id": "hunter", "data": {}})
            if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
                srv.schedule_bootstrap_snapshot_refresh()
            await ctx.send_json(
                {
                    "ok": True,
                    "candidate": out["candidate"],
                    "session": enriched,
                    "work_row_id": out["work_row_id"],
                    "downloaded_original": bool(out.get("downloaded_original")),
                }
            )
            return True
        out = await asyncio.to_thread(
            promote_mod.reject_candidate,
            store=store,
            session=sess,
            candidate=cand,
            decision="rejected",
        )
        enriched = _attach_runtime_state(plugin, out["session"] or sess)
        srv.broadcast_sync(
            {
                "type": "hunt_session_updated",
                "plugin_id": "hunter",
                "session_id": sid,
                "data": {"action": "updated", "session": enriched},
            }
        )
        await ctx.send_json(
            {
                "ok": True,
                "candidate": out["candidate"],
                "session": enriched,
                "removed_file": out["removed_file"],
            }
        )
        return True

    return False
