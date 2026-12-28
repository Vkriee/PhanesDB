"""
一键连接浏览器更新 Cookies 子包 (core/cookie_sync)。

仅保留纯通用 CDP Cookie 提取底座与基于插件 Hook 的在线登录态校验调度，
不再包含任何站点私有登录态解析或外部 API URL。
"""

from __future__ import annotations

from typing import Any
import inspect

from .cdp import (
    _domain_matches,
    extract_cookies_from_cdp,
    filter_and_dedupe_cookies,
    format_cookie_header,
    parse_cookie_string,
    resolve_browser_ws_url_sync,
)


async def sync_site_cookies(
    site: str,
    domains: list[str],
    *,
    addr: str = "127.0.0.1:9222",
    user_data_dir: str = "",
    proxy: str | None = None,
    use_system_proxy: bool = True,
    timeout: float = 45.0,
    chrome_profile: str = "",
    hooks: Any = None,
) -> dict[str, Any]:
    """
    提取目标站点 Cookie 并委派插件 Hook 完成登录态解析与在线校验（绝不包含明文日志）。
    """
    cookies = await extract_cookies_from_cdp(
        domains,
        addr=addr,
        user_data_dir=user_data_dir,
        timeout=timeout,
        chrome_profile=chrome_profile,
    )
    cookie_header = format_cookie_header(cookies)

    if hooks is None:
        from ..plugin_manager.hook_loader import load_plugin_hooks_by_id

        hooks = load_plugin_hooks_by_id(site)

    inspect_fn = hooks.get("inspect_cookies") if hooks is not None else None
    verify_fn = hooks.get("verify_cookies_online") if hooks is not None else None
    format_status_fn = hooks.get("format_cookie_status") if hooks is not None else None

    meta: dict[str, Any]
    if inspect_fn is not None:
        meta = dict(inspect_fn(cookie_header) or {})
    else:
        meta = {"cookie_count": len(cookies)}

    if verify_fn is not None:
        verify_kwargs: dict[str, Any] = {"proxy": proxy, "meta": meta}
        try:
            sig = inspect.signature(verify_fn)
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if "use_system_proxy" in sig.parameters or has_var_kw:
                verify_kwargs["use_system_proxy"] = bool(use_system_proxy)
        except (TypeError, ValueError):
            pass
        verified = await verify_fn(cookie_header, **verify_kwargs)
        if isinstance(verified, dict):
            meta = dict(verified)

    status_text = str(meta.get("status_text") or "").strip()
    if not status_text and format_status_fn is not None:
        status_text = str(format_status_fn(meta) or "").strip()
    if not status_text:
        status_text = f"已提取 {meta.get('cookie_count', len(cookies))} 项 Cookie"

    return {
        "cookie_header": cookie_header,
        "meta": meta,
        "status_text": status_text,
    }


__all__ = [
    "_domain_matches",
    "extract_cookies_from_cdp",
    "filter_and_dedupe_cookies",
    "format_cookie_header",
    "parse_cookie_string",
    "resolve_browser_ws_url_sync",
    "sync_site_cookies",
]
