"""本地文件夹图库管理 REST 路由。"""

from __future__ import annotations

import asyncio

from .context import RequestContext


async def handle_local_folders_routes(ctx: RequestContext) -> bool:
    """处理 /api/local-folders* 列表、添加、移除与恢复自动发现请求。"""
    srv = ctx.server
    path = ctx.path
    method = ctx.method

    if path == "/api/local-folders" and method == "GET":
        data = await asyncio.to_thread(srv.list_local_folders)
        await ctx.send_json(data)
        return True

    if path == "/api/local-folders/add" and method == "POST":
        try:
            payload = ctx.json_body()
        except Exception:
            await ctx.send_json({"ok": False, "error": "请求体 JSON 格式无效"}, status=400)
            return True
        target = str((payload or {}).get("path") or "").strip()
        try:
            res = await srv.add_local_folder(target)
        except ValueError as exc:
            await ctx.send_json({"ok": False, "error": str(exc)}, status=400)
            return True
        await ctx.send_json(res)
        return True

    if path == "/api/local-folders/remove" and method == "POST":
        try:
            payload = ctx.json_body()
        except Exception:
            await ctx.send_json({"ok": False, "error": "请求体 JSON 格式无效"}, status=400)
            return True
        target = str((payload or {}).get("path") or "").strip()
        try:
            res = await srv.remove_local_folder(target)
        except ValueError as exc:
            await ctx.send_json({"ok": False, "error": str(exc)}, status=400)
            return True
        await ctx.send_json(res)
        return True

    if path == "/api/local-folders/restore-auto" and method == "POST":
        try:
            payload = ctx.json_body()
        except Exception:
            await ctx.send_json({"ok": False, "error": "请求体 JSON 格式无效"}, status=400)
            return True
        target = str((payload or {}).get("path") or "").strip()
        try:
            res = await srv.restore_auto_local_folders(target)
        except ValueError as exc:
            await ctx.send_json({"ok": False, "error": str(exc)}, status=400)
            return True
        await ctx.send_json(res)
        return True

    return False
