"""插件 Cookies 与收藏夹分组手动同步操作 (core/plugin_manager/cookie_ops.py)。"""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
import sys
import time
from typing import Any

from ..chrome_profiles import sanitize_chrome_profile_dir
from ..cookie_sync import sync_site_cookies
from ..plugin_sdk import load_plugins_global_config, resolve_plugin_proxy_settings
from .helpers import _get_nested
from .hook_loader import PluginHooks
from .models import ManagedPlugin, PluginInstance


def _call_sync_site_cookies(
    sync_fn: Any,
    source: str,
    domains: list[str],
    *,
    addr: str,
    user_data_dir: str,
    proxy: str | None,
    use_system_proxy: bool = True,
    timeout: float,
    chrome_profile: str = "",
    hooks: PluginHooks | None = None,
):
    kwargs: dict[str, Any] = {
        "addr": addr,
        "user_data_dir": user_data_dir,
        "proxy": proxy,
    }
    try:
        sig = inspect.signature(sync_fn)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if "use_system_proxy" in sig.parameters or has_var_kw:
            kwargs["use_system_proxy"] = bool(use_system_proxy)
        if "timeout" in sig.parameters or has_var_kw:
            kwargs["timeout"] = timeout
        if "chrome_profile" in sig.parameters or has_var_kw:
            kwargs["chrome_profile"] = chrome_profile
        if hooks is not None and ("hooks" in sig.parameters or has_var_kw):
            kwargs["hooks"] = hooks
    except (TypeError, ValueError):
        pass
    return sync_fn(source, domains, **kwargs)


def _call_sync_collects_hook(
    sync_fn: Any,
    cfg: dict[str, Any],
    plugin_dir: Path,
    *,
    timeout: float,
    chrome_profile: str = "",
):
    kwargs: dict[str, Any] = {}
    try:
        sig = inspect.signature(sync_fn)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if "timeout" in sig.parameters or has_var_kw:
            kwargs["timeout"] = timeout
        if "chrome_profile" in sig.parameters or has_var_kw:
            kwargs["chrome_profile"] = chrome_profile
    except (TypeError, ValueError):
        pass
    return sync_fn(cfg, plugin_dir, **kwargs)


def _resolve_effective_chrome_profile(plugin: ManagedPlugin, cfg: dict[str, Any]) -> str:
    prof = sanitize_chrome_profile_dir(_get_nested(cfg, "browser.chrome_profile", ""))
    if prof:
        return prof
    g_cfg = load_plugins_global_config(plugin.project_root)
    return sanitize_chrome_profile_dir((g_cfg.get("chrome") or {}).get("chrome_profile"))


class _PluginCookieOpsMixin:
    def _get_cookie_sync_lock(self, plugin_id: str) -> asyncio.Lock:
        locks: dict[str, asyncio.Lock] = getattr(self, "_cookie_sync_locks", None)
        if locks is None:
            locks = {}
            self._cookie_sync_locks = locks
        lock = locks.get(plugin_id)
        if lock is None:
            lock = asyncio.Lock()
            locks[plugin_id] = lock
        return lock

    async def sync_plugin_cookies(
        self,
        plugin_id: str,
        *,
        timeout: float = 45.0,
        instance: PluginInstance | None = None,
    ) -> dict[str, Any]:
        """短暂连接 Chrome 提取目标域名 Cookie 并保存（绝不输出明文 Cookie）。"""
        plugin: ManagedPlugin = self.get_plugin(plugin_id)
        if not plugin.manifest.get("supports_cookie_sync"):
            raise ValueError(f"插件 {plugin_id} 不支持自动同步 Cookies")

        lock = self._get_cookie_sync_lock(plugin.id)
        async with lock:
            cfg = plugin.load_config()
            hooks = plugin.get_hooks()
            domains = list(plugin.manifest.get("cookie_domains") or [])
            addr = str(_get_nested(cfg, "browser.chrome_debug_addr", "127.0.0.1:9222"))
            user_dir = str(_get_nested(cfg, "paths.chrome_user_path", ""))
            proxy, use_system_proxy = resolve_plugin_proxy_settings(
                cfg,
                project_root=plugin.project_root,
            )
            chrome_profile = _resolve_effective_chrome_profile(plugin, cfg)

            profile_hint = f" [{chrome_profile}]" if chrome_profile else ""
            self._append_log(
                plugin,
                "INFO",
                f"正在连接 Chrome ({addr}{profile_hint}) 提取 {plugin.name} Cookies（若弹出调试授权框请点击允许）...",
                instance=instance,
            )
            pm_pkg = sys.modules.get("core.plugin_manager")
            sync_fn = (
                getattr(pm_pkg, "sync_site_cookies", sync_site_cookies)
                if pm_pkg is not None
                else sync_site_cookies
            )
            res = await _call_sync_site_cookies(
                sync_fn,
                plugin.source,
                domains,
                addr=addr,
                user_data_dir=user_dir,
                proxy=proxy,
                use_system_proxy=use_system_proxy,
                timeout=timeout,
                chrome_profile=chrome_profile,
                hooks=hooks,
            )
            cookie_header = str(res.get("cookie_header") or "")
            meta = dict(res.get("meta") or {})
            status_text = str(res.get("status_text") or "")
            if status_text and "status_text" not in meta:
                meta["status_text"] = status_text

            apply_fn = hooks.get("apply_synced_cookies")
            if apply_fn is not None:
                cfg_patch = apply_fn(cfg, cookie_header, meta)
            else:
                auth_patch: dict[str, Any] = {
                    "cookies": cookie_header,
                    "cookie_updated_at": int(time.time()),
                    "account_status": status_text,
                }
                if meta.get("uid"):
                    auth_patch["uid"] = str(meta["uid"])
                if meta.get("account_name"):
                    auth_patch["account_name"] = str(meta["account_name"])
                cfg_patch = {"auth": auth_patch}

            if isinstance(cfg_patch, dict) and cfg_patch:
                plugin.save_config(cfg_patch)
            self._append_log(
                plugin,
                "SAVE",
                f"Cookies 同步完成：{status_text} (共 {meta.get('cookie_count', 0)} 项)",
                instance=instance,
            )
            serialized = self.serialize_plugin(plugin, probe_env=False)
            return {
                "ok": True,
                "status_text": status_text,
                "meta": meta,
                "plugin": serialized,
            }

    async def sync_plugin_collects(
        self,
        plugin_id: str,
        *,
        timeout: float = 35.0,
        instance: PluginInstance | None = None,
    ) -> dict[str, Any]:
        """调用插件 sync_collects Hook 获取站点收藏夹分组列表并原子保存至插件配置。"""
        plugin: ManagedPlugin = self.get_plugin(plugin_id)
        if not plugin.manifest.get("supports_collects_sync"):
            raise ValueError(f"插件 {plugin_id} 不支持手动获取收藏夹分组")

        hooks = plugin.get_hooks()
        sync_collects_fn = hooks.get("sync_collects")
        if sync_collects_fn is None:
            raise ValueError(f"插件 {plugin_id} 未实现收藏夹同步 Hook")

        lock = self._get_cookie_sync_lock(f"{plugin.id}:collects")
        async with lock:
            cfg = plugin.load_config()
            uses_browser = bool(plugin.manifest.get("supports_browser_probe"))
            if uses_browser:
                addr = str(_get_nested(cfg, "browser.chrome_debug_addr", "127.0.0.1:9222"))
                chrome_profile = _resolve_effective_chrome_profile(plugin, cfg)
                profile_hint = f" [{chrome_profile}]" if chrome_profile else ""
                log_msg = f"正在连接 Chrome ({addr}{profile_hint}) 获取 {plugin.name} 收藏夹分组列表..."
            else:
                chrome_profile = ""
                log_msg = f"正在同步 {plugin.name} 收藏夹分组列表..."
            self._append_log(
                plugin,
                "INFO",
                log_msg,
                instance=instance,
            )
            hook_res = await _call_sync_collects_hook(
                sync_collects_fn,
                cfg,
                Path(plugin.plugin_dir),
                timeout=timeout,
                chrome_profile=chrome_profile,
            )

            if isinstance(hook_res, dict):
                collects = list(hook_res.get("collects") or [])
                status_text = str(hook_res.get("status_text") or "").strip()
                cfg_patch = hook_res.get("config_patch")
            else:
                collects = list(hook_res or [])
                status_text = ""
                cfg_patch = None

            if not status_text:
                status_text = (
                    f"已获取 {len(collects)} 个收藏夹分组"
                    if collects
                    else "未发现自定义收藏夹分组"
                )
            if isinstance(cfg_patch, dict) and cfg_patch:
                plugin.save_config(cfg_patch)
            else:
                plugin.save_config({"crawler": {"known_collects": collects}})

            self._append_log(plugin, "SAVE", f"收藏夹分组同步完成：{status_text}", instance=instance)
            serialized = self.serialize_plugin(plugin, probe_env=False)
            return {
                "ok": True,
                "count": len(collects),
                "collects": collects,
                "status_text": status_text,
                "plugin": serialized,
            }
