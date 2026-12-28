"""Hunter (哈基米) 插件核心协议 Hook (plugins/hunter/core_hooks.py)。

负责 Danbooru Cookie 登录态校验与配置回写。
"""

from __future__ import annotations

import time
from typing import Any

import httpx

from core.cookie_sync.cdp import parse_cookie_string


def inspect_danbooru_cookies(cookie_str: str) -> dict[str, Any]:
    parsed = parse_cookie_string(cookie_str)
    session_val = parsed.get("_danbooru2_session", "").strip()
    remember_val = parsed.get("remember", "").strip()
    has_cookie = bool(session_val or remember_val)
    return {
        "logged_in": has_cookie,
        "has_session": bool(session_val),
        "has_remember": bool(remember_val),
        "cookie_count": len(parsed),
        "account_name": "",
        "level_string": "",
        "tag_query_limit": 2,
    }


def inspect_cookies(cookie_str: str) -> dict[str, Any]:
    return inspect_danbooru_cookies(cookie_str)


async def verify_danbooru_login(
    cookie_str: str,
    proxy: str | None = None,
    *,
    use_system_proxy: bool = True,
) -> dict[str, Any]:
    info = inspect_danbooru_cookies(cookie_str)
    if not cookie_str.strip():
        return {**info, "logged_in": False, "verified": False}

    headers = {
        "User-Agent": "PhanesDB-Hunter/1.0 (+https://github.com/phanesdb)",
        "Accept": "application/json",
        "Cookie": cookie_str.strip(),
    }
    try:
        from core.plugin_sdk import build_httpx_proxy_kwargs

        kwargs: dict[str, Any] = {
            "timeout": 8.0,
            "follow_redirects": True,
            **build_httpx_proxy_kwargs(proxy, use_system_proxy),
        }
        async with httpx.AsyncClient(**kwargs) as client:
            r = await client.get("https://danbooru.donmai.us/profile.json", headers=headers)
            if r.status_code == 200:
                payload = r.json()
                if isinstance(payload, dict) and payload.get("id"):
                    name = str(payload.get("name") or "")
                    level = str(payload.get("level_string") or "Member")
                    raw_limit = payload.get("tag_query_limit")
                    try:
                        tag_limit = (
                            max(2, int(raw_limit))
                            if raw_limit is not None
                            else (
                                6
                                if level.lower()
                                in ("gold", "platinum", "builder", "moderator", "admin")
                                else 2
                            )
                        )
                    except Exception:
                        tag_limit = 2
                    return {
                        **info,
                        "logged_in": True,
                        "verified": True,
                        "uid": str(payload.get("id")),
                        "account_name": name,
                        "level_string": level,
                        "tag_query_limit": tag_limit,
                    }
                return {**info, "logged_in": False, "verified": True}
    except Exception:
        pass
    return {**info, "verified": False}


def format_cookie_status(meta: dict[str, Any]) -> str:
    if meta.get("logged_in") and meta.get("account_name"):
        level_part = f" · {meta['level_string']}" if meta.get("level_string") else ""
        limit_part = f" · 标签上限 {meta.get('tag_query_limit', 2)}"
        return f"已登录 Danbooru ({meta['account_name']}{level_part}{limit_part})"
    if meta.get("logged_in"):
        return "已同步 Danbooru Cookies（未完成在线校验，将在抓取时自动携带）"
    return "未检测到有效 Danbooru 登录态（请先在 Chrome 登录 danbooru.donmai.us）"


async def verify_cookies_online(
    cookie_str: str,
    proxy: str | None = None,
    meta: dict[str, Any] | None = None,
    *,
    use_system_proxy: bool = True,
) -> dict[str, Any]:
    info = await verify_danbooru_login(cookie_str, proxy=proxy, use_system_proxy=use_system_proxy)
    info["status_text"] = format_cookie_status(info)
    return info


def apply_synced_cookies(cfg: dict[str, Any], cookie_str: str, meta: dict[str, Any]) -> dict[str, Any]:
    status_text = str(meta.get("status_text") or format_cookie_status(meta))
    auth_patch: dict[str, Any] = {
        "cookies": cookie_str,
        "cookie_updated_at": int(time.time()),
        "account_status": status_text,
    }
    if meta.get("account_name"):
        auth_patch["account_name"] = str(meta["account_name"])
    if meta.get("level_string"):
        auth_patch["danbooru_level"] = str(meta["level_string"])
    if meta.get("tag_query_limit"):
        auth_patch["tag_query_limit"] = int(meta["tag_query_limit"])

    cfg_patch: dict[str, Any] = {"auth": auth_patch}
    if meta.get("account_name"):
        existing_user = str(((cfg.get("sources") or {}).get("danbooru_username")) or "").strip()
        if not existing_user:
            cfg_patch["sources"] = {"danbooru_username": str(meta["account_name"])}
    return cfg_patch


def inspect_folder_config_link(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    del creator_info, config
    return {"in_target_list": False, "summary": "", "kind": "none"}


def unlink_folder_from_config(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    del creator_info, config
    return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}


def relink_folder_to_config(restore_payload: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    del restore_payload, config
    return {"changed": False, "config_patch": {}, "summary": ""}


def link_folder_to_config(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    del creator_info, config
    return {
        "ok": False,
        "changed": False,
        "already_linked": False,
        "config_patch": {},
        "summary": "",
        "reason": "哈基米捕猎图集不支持加入长期同步目标",
    }
