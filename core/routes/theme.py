"""全局主题配置 REST 路由（GET/PUT /api/theme 与 POST /api/theme/reset）。"""

from __future__ import annotations

import asyncio

from ..theme_config import (
    get_theme_sync_version,
    load_theme_config,
    reset_theme_config,
    save_theme_config,
)
from .context import RequestContext


async def handle_theme_routes(ctx: RequestContext) -> bool:
    srv = ctx.server
    path = ctx.path
    method = ctx.method

    if path == "/api/theme":
        if method == "GET":
            cfg = await asyncio.to_thread(load_theme_config)
            await ctx.send_json(cfg)
            return True
        if method == "PUT":
            payload = ctx.json_body()
            if not isinstance(payload, dict):
                await ctx.send_json({"ok": False, "error": "主题配置必须是 JSON 对象"}, status=400)
                return True
            saved = await asyncio.to_thread(save_theme_config, payload)
            srv.broadcast_sync(
                {
                    "type": "theme_changed",
                    "version": get_theme_sync_version(),
                    "data": saved,
                }
            )
            await ctx.send_json(saved)
            return True

    if path == "/api/theme/reset" and method == "POST":
        saved = await asyncio.to_thread(reset_theme_config)
        srv.broadcast_sync(
            {
                "type": "theme_changed",
                "version": get_theme_sync_version(),
                "data": saved,
            }
        )
        await ctx.send_json({"ok": True, "theme": saved})
        return True

    return False
