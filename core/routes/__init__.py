"""HTTP API 路由子包：按业务领域拆分，保持既有前后端接口契约完全不变。"""

from __future__ import annotations

from .ai_tagger import handle_ai_tagger_routes
from .context import RequestContext
from .hunter import handle_hunter_routes
from .internal import handle_internal_routes
from .library import handle_library_routes
from .local_folders import handle_local_folders_routes
from .media import handle_media_routes
from .plugin_jobs import handle_plugin_jobs_routes
from .plugins import handle_plugin_routes
from .series import handle_series_routes
from .system import handle_system_routes
from .theme import handle_theme_routes
from .trash import handle_trash_routes
from .wallpaper import handle_wallpaper_routes


_UI_BUSY_PREFIXES = (
    "/api/thumb/",
    "/api/media/",
    "/api/works",
    "/api/gallery",
    "/api/creators/",
)


async def dispatch_api_request(ctx: RequestContext) -> bool:
    """按领域顺序分发 /api/* 请求；命中返回 True，未命中返回 False。"""
    if ctx.path.startswith(_UI_BUSY_PREFIXES):
        ai_jm = getattr(ctx.server, "ai_job_manager", None)
        notify = getattr(ai_jm, "notify_ui_busy", None)
        if callable(notify):
            try:
                notify()
            except Exception:
                pass
    for handler in (
        handle_internal_routes,
        handle_hunter_routes,
        handle_system_routes,
        handle_wallpaper_routes,
        handle_theme_routes,
        handle_trash_routes,
        handle_series_routes,
        handle_ai_tagger_routes,
        handle_local_folders_routes,
        handle_library_routes,
        handle_media_routes,
        handle_plugin_jobs_routes,
        handle_plugin_routes,
    ):
        if await handler(ctx):
            return True
    return False


__all__ = ["RequestContext", "dispatch_api_request"]
