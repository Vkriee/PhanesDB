"""哈基米（多会话、策略对话、手动触发与 Rive 资产）REST API 路由子包。"""

from __future__ import annotations

from ..context import RequestContext
from .context import _get_hunter_store, cleanup_session_folders
from .media_routes import handle_hunter_media_routes
from .session_routes import handle_hunter_session_routes


async def handle_hunter_routes(ctx: RequestContext) -> bool:
    if not ctx.path.startswith("/api/plugins/hunter/"):
        return False
    try:
        plugin, store = _get_hunter_store(ctx.server)
    except KeyError:
        await ctx.send_json({"error": "哈基米插件未安装"}, status=404)
        return True

    if await handle_hunter_media_routes(ctx, plugin, store):
        return True
    if await handle_hunter_session_routes(ctx, plugin, store):
        return True
    return False


__all__ = ["cleanup_session_folders", "handle_hunter_routes"]
