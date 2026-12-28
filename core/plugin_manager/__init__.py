"""
Cats 动态插件管理器子包 (core/plugin_manager/)。

向后兼容原有 `from core.plugin_manager import PluginManager, ManagedPlugin` 导入，
并在单插件维度扩展了按 `instance_id` 隔离的多子进程槽位、通用 stdin 控制指令、
通用子进程 RPC、插件协议 Hook 惰性加载、自定义 `@@EVENT@@` 钩子与单行密钥脱敏防覆盖能力。
"""

from ..cookie_sync import sync_site_cookies
from .helpers import (
    DEFAULT_INSTANCE_ID,
    EVENT_PREFIX,
    SECRET_MASK_SENTINEL,
    probe_chrome_port_passive,
)
from .hook_loader import (
    MoveFavoriteContext,
    OnlineActionError,
    PluginHooks,
    UnfavoriteContext,
    clear_hook_cache,
    load_plugin_hooks,
    load_plugin_hooks_by_id,
)
from .manager import PluginManager
from .models import ManagedPlugin, PluginInstance

__all__ = [
    "DEFAULT_INSTANCE_ID",
    "EVENT_PREFIX",
    "SECRET_MASK_SENTINEL",
    "ManagedPlugin",
    "MoveFavoriteContext",
    "OnlineActionError",
    "PluginHooks",
    "PluginInstance",
    "PluginManager",
    "UnfavoriteContext",
    "clear_hook_cache",
    "load_plugin_hooks",
    "load_plugin_hooks_by_id",
    "probe_chrome_port_passive",
    "sync_site_cookies",
]
