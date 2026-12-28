"""Pixiv 插件核心协议 Hook (plugins/pixiv/core_hooks.py)。

父进程通过 `plugins.pixiv.core_hooks` 惰性加载，子进程通过 `import core_hooks` 复用 Cookie 校验；
严禁在此模块中修改 `sys.path`。
"""

from __future__ import annotations

import html
import re
import time
from typing import Any

import httpx

from core.cookie_sync.cdp import parse_cookie_string
from core.plugin_manager.hook_loader import OnlineActionError, UnfavoriteContext

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)

_PIXIV_UID_RE = re.compile(
    r"(?:https?://)?(?:www\.)?pixiv\.net/(?:(?:en|zh|ja)/)?(?:users|u)/(\d+)"
    r"|(?:https?://)?(?:www\.)?pixiv\.net/member(?:_illust)?\.php\?[^#\s]*?\bid=(\d+)",
    re.IGNORECASE,
)

_PIXIV_CSRF_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'\\?"token\\?"\s*:\s*\\?"([a-fA-F0-9]{16,64})\\?"'),
    re.compile(r'\\?"csrf_token\\?"\s*:\s*\\?"([a-fA-F0-9]{16,64})\\?"'),
    re.compile(r'pixiv\.context\.token\s*=\s*["\']([a-fA-F0-9]{16,64})["\']'),
    re.compile(r'name=["\']tt["\'][^>]{0,120}value=["\']([a-fA-F0-9]{16,64})["\']'),
    re.compile(r'value=["\']([a-fA-F0-9]{16,64})["\'][^>]{0,120}name=["\']tt["\']'),
)

_PIXIV_CSRF_CACHE: dict[str, str] = {}


def normalize_pixiv_uid_list(items: Any) -> list[str]:
    tokens: list[str] = []
    if isinstance(items, str):
        tokens = [t.strip() for t in re.split(r"[\r\n,;，；\s]+", items) if t.strip()]
    elif isinstance(items, list):
        tokens = [str(t).strip() for t in items if str(t).strip()]

    out: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        if tok.startswith("#"):
            continue
        m = _PIXIV_UID_RE.search(tok)
        if m:
            tok = m.group(1) or m.group(2) or ""
        elif not tok.isdigit():
            m_tail = re.search(r"\((\d+)\)$", tok)
            if m_tail:
                tok = m_tail.group(1)
        if not tok.isdigit():
            continue
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def inspect_pixiv_cookies(cookie_str: str) -> dict[str, Any]:
    parsed = parse_cookie_string(cookie_str)
    phpsessid = parsed.get("PHPSESSID", "")
    uid = ""
    if phpsessid:
        prefix = phpsessid.split("_", 1)[0].strip()
        if prefix.isdigit():
            uid = prefix
    logged_in = bool(phpsessid and uid)
    return {
        "logged_in": logged_in,
        "uid": uid,
        "has_phpsessid": bool(phpsessid),
        "cookie_count": len(parsed),
    }


def inspect_cookies(cookie_str: str) -> dict[str, Any]:
    return inspect_pixiv_cookies(cookie_str)


async def verify_pixiv_login(
    cookie_str: str,
    uid: str,
    proxy: str | None = None,
    *,
    use_system_proxy: bool = True,
) -> dict[str, Any]:
    info = inspect_pixiv_cookies(cookie_str)
    eff_uid = uid or info.get("uid", "")
    if not eff_uid or not cookie_str.strip():
        return {**info, "verified": False, "account_name": ""}

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.pixiv.net/",
        "Cookie": cookie_str.strip(),
    }
    try:
        kwargs = _build_client_kwargs(proxy=proxy, use_system_proxy=use_system_proxy, timeout=6.0)
        async with httpx.AsyncClient(**kwargs) as client:
            r = await client.get(
                f"https://www.pixiv.net/ajax/user/{eff_uid}?lang=zh",
                headers=headers,
            )
            if r.status_code == 200:
                payload = r.json()
                if not payload.get("error") and isinstance(payload.get("body"), dict):
                    name = str(payload["body"].get("name") or "")
                    return {
                        **info,
                        "uid": eff_uid,
                        "verified": True,
                        "account_name": name,
                    }
    except Exception:
        pass
    return {**info, "uid": eff_uid, "verified": False, "account_name": ""}


def format_cookie_status(meta: dict[str, Any]) -> str:
    if meta.get("logged_in"):
        acct = f" ({meta['account_name']})" if meta.get("account_name") else ""
        return f"已登录 UID {meta.get('uid', '')}{acct}"
    return "未检测到有效 PHPSESSID 登录态"


async def verify_cookies_online(
    cookie_str: str,
    proxy: str | None = None,
    meta: dict[str, Any] | None = None,
    *,
    use_system_proxy: bool = True,
) -> dict[str, Any]:
    info = dict(meta) if isinstance(meta, dict) else inspect_pixiv_cookies(cookie_str)
    if info.get("logged_in"):
        info = await verify_pixiv_login(
            cookie_str,
            str(info.get("uid") or ""),
            proxy=proxy,
            use_system_proxy=use_system_proxy,
        )
    info["status_text"] = format_cookie_status(info)
    return info


def apply_synced_cookies(cfg: dict[str, Any], cookie_str: str, meta: dict[str, Any]) -> dict[str, Any]:
    status_text = str(meta.get("status_text") or format_cookie_status(meta))
    auth_patch: dict[str, Any] = {
        "cookies": cookie_str,
        "cookie_updated_at": int(time.time()),
        "account_status": status_text,
    }
    if meta.get("uid"):
        auth_patch["uid"] = meta["uid"]
    if meta.get("account_name"):
        auth_patch["account_name"] = meta["account_name"]
    return {"auth": auth_patch}


def normalize_config(merged: dict[str, Any], default_cfg: dict[str, Any]) -> dict[str, Any]:
    if isinstance(merged.get("targets"), dict):
        if "artist_uids" in merged["targets"]:
            merged["targets"]["artist_uids"] = normalize_pixiv_uid_list(merged["targets"]["artist_uids"])
        merged["targets"].pop("bookmark_uids", None)

    if isinstance(merged.get("auth"), dict) and "cookies" in merged["auth"]:
        cookie_val = str(merged["auth"].get("cookies") or "").strip()
        info = inspect_pixiv_cookies(cookie_val)
        if info["uid"]:
            merged["auth"]["uid"] = info["uid"]
        if not merged["auth"].get("account_status"):
            merged["auth"]["account_status"] = (
                f"已登录 UID {info['uid']}" if info["logged_in"] else "未登录"
            )
    return merged


async def resolve_targets(raw_text: str, config: dict[str, Any]) -> dict[str, Any]:
    return {"targets": normalize_pixiv_uid_list(raw_text), "resolved": [], "failed": []}


def resolve_folder_role(creator_detail: dict[str, Any], config: dict[str, Any]) -> dict[str, bool]:
    targets = config.get("targets") or {}
    auth = config.get("auth") or {}
    bm_uids: set[str] = set()
    if bool(targets.get("crawl_my_bookmarks", True)):
        my_uid = str(auth.get("uid") or "").strip()
        if my_uid:
            bm_uids.add(my_uid)
    ext_id = str(creator_detail.get("external_id") or "").strip()
    handle = str(creator_detail.get("handle") or "").strip()
    is_likes = bool((ext_id and ext_id in bm_uids) or (handle and handle in bm_uids))
    return {"is_likes_folder": is_likes}


def _build_client_kwargs(
    proxy: str | None = None,
    timeout: float = 15.0,
    *,
    use_system_proxy: bool = True,
) -> dict[str, Any]:
    from core.plugin_sdk import build_httpx_proxy_kwargs

    return {
        "timeout": timeout,
        "follow_redirects": True,
        **build_httpx_proxy_kwargs(proxy, use_system_proxy),
    }


def _extract_pixiv_csrf_token(html_text: str) -> str | None:
    """从 Pixiv 页面 HTML 中提取 CSRF Token（兼容 &quot; 实体转义、Next.js RSC 转义、pixiv.context.token 与隐藏表单 tt）。"""
    if not html_text:
        return None
    decoded = html.unescape(html_text)
    for pat in _PIXIV_CSRF_PATTERNS:
        m = pat.search(decoded)
        if m:
            return m.group(1)
    return None


async def _fetch_pixiv_csrf_token(
    client: httpx.AsyncClient,
    cookie_str: str,
    *,
    pid: str = "",
) -> str:
    candidate_urls = ["https://www.pixiv.net/"]
    if pid and pid.isdigit():
        candidate_urls.append(f"https://www.pixiv.net/artworks/{pid}")
    candidate_urls.extend(
        [
            "https://www.pixiv.net/bookmark.php",
            "https://www.pixiv.net/setting_user.php",
        ]
    )
    headers = {
        "User-Agent": _DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://www.pixiv.net/",
        "Cookie": cookie_str,
    }
    last_status = 0
    for url in candidate_urls:
        resp = await client.get(url, headers=headers)
        last_status = resp.status_code
        if resp.status_code != 200:
            continue
        tok = _extract_pixiv_csrf_token(resp.text or "")
        if tok:
            return tok

    if last_status and last_status != 200:
        raise OnlineActionError(f"获取 Pixiv 会话令牌失败 (HTTP {last_status})，请重新更新 Cookies")
    raise OnlineActionError("无法从 Pixiv 页面解析会话令牌，可能登录态已过期，请先点击「更新 Cookies」")


async def unfavorite_pixiv_work(
    work_id: str,
    *,
    cookie_str: str,
    proxy: str | None = None,
    use_system_proxy: bool = True,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """取消单条 Pixiv 作品的在线收藏。"""
    pid = str(work_id or "").strip()
    if not pid.isdigit():
        raise OnlineActionError(f"无效的 Pixiv 作品 ID: {pid}")

    cookie_clean = (cookie_str or "").strip()
    ck_info = inspect_pixiv_cookies(cookie_clean)
    if not cookie_clean or not ck_info.get("logged_in"):
        raise OnlineActionError("未配置有效的 Pixiv Cookies，请先前往 Cats → Pixiv 点击「更新 Cookies」")

    uid = str(ck_info.get("uid") or "default")
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(**_build_client_kwargs(proxy=proxy, use_system_proxy=use_system_proxy))

    try:
        base_headers = {
            "User-Agent": _DEFAULT_UA,
            "Referer": f"https://www.pixiv.net/artworks/{pid}",
            "Accept": "application/json",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Cookie": cookie_clean,
        }
        r_info = await client.get(
            f"https://www.pixiv.net/ajax/illust/{pid}?lang=zh",
            headers=base_headers,
        )
        if r_info.status_code == 404:
            return {
                "ok": True,
                "source": "pixiv",
                "work_id": pid,
                "results": {"bookmark": "not_found"},
                "message": "该 Pixiv 作品在线上已不存在，无需取消收藏",
            }
        if r_info.status_code in (401, 403):
            raise OnlineActionError("Pixiv 登录态已失效，请前往 Cats → Pixiv 重新点击「更新 Cookies」")
        if r_info.status_code != 200:
            raise OnlineActionError(f"查询 Pixiv 作品收藏状态失败 (HTTP {r_info.status_code})")

        payload = r_info.json()
        if payload.get("error"):
            msg = str(payload.get("message") or "接口返回错误")
            if "not found" in msg.lower() or "存在" in msg:
                return {
                    "ok": True,
                    "source": "pixiv",
                    "work_id": pid,
                    "results": {"bookmark": "not_found"},
                    "message": "该 Pixiv 作品在线上已不存在",
                }
            raise OnlineActionError(f"查询 Pixiv 作品失败: {msg}")

        body = payload.get("body") or {}
        bm_data = body.get("bookmarkData")
        bm_id = str(bm_data.get("id") or "").strip() if isinstance(bm_data, dict) else ""
        if not bm_id:
            return {
                "ok": True,
                "source": "pixiv",
                "work_id": pid,
                "results": {"bookmark": "not_found"},
                "message": "该 Pixiv 作品在线上未收藏",
            }

        token = _PIXIV_CSRF_CACHE.get(uid) or ""
        if not token:
            token = await _fetch_pixiv_csrf_token(client, cookie_clean, pid=pid)
            _PIXIV_CSRF_CACHE[uid] = token

        for attempt in range(2):
            del_headers = {
                **base_headers,
                "Origin": "https://www.pixiv.net",
                "X-Requested-With": "XMLHttpRequest",
                "x-csrf-token": token,
            }
            r_del = await client.post(
                "https://www.pixiv.net/ajax/illusts/bookmarks/delete",
                headers=del_headers,
                data={"bookmark_id": bm_id},
            )
            if r_del.status_code in (400, 403) and attempt == 0:
                token = await _fetch_pixiv_csrf_token(client, cookie_clean, pid=pid)
                _PIXIV_CSRF_CACHE[uid] = token
                continue
            if r_del.status_code in (401, 403):
                raise OnlineActionError("Pixiv 取消收藏鉴权失败，请重新点击「更新 Cookies」")
            if r_del.status_code != 200:
                raise OnlineActionError(f"Pixiv 取消收藏请求失败 (HTTP {r_del.status_code})")

            del_json = r_del.json()
            if del_json.get("error"):
                if attempt == 0:
                    token = await _fetch_pixiv_csrf_token(client, cookie_clean, pid=pid)
                    _PIXIV_CSRF_CACHE[uid] = token
                    continue
                raise OnlineActionError(f"Pixiv 取消收藏失败: {del_json.get('message') or '未知错误'}")
            return {
                "ok": True,
                "source": "pixiv",
                "work_id": pid,
                "results": {"bookmark": "removed"},
                "message": "已取消 Pixiv 在线收藏",
            }

        raise OnlineActionError("Pixiv 取消收藏重试后仍失败")
    finally:
        if owns_client:
            await client.aclose()


async def unfavorite_work(
    work_detail: dict[str, Any],
    config: dict[str, Any],
    ctx: UnfavoriteContext,
) -> dict[str, Any]:
    from core.plugin_sdk import resolve_plugin_proxy_settings

    cookie_str = str((config.get("auth") or {}).get("cookies") or "")
    proxy, use_system_proxy = resolve_plugin_proxy_settings(config)
    return await unfavorite_pixiv_work(
        str(work_detail.get("work_id") or "").strip(),
        cookie_str=cookie_str,
        proxy=proxy,
        use_system_proxy=use_system_proxy,
    )


def inspect_crawl_readiness(
    config: dict[str, Any],
    *,
    cdp_connected: bool = False,
    chrome_probed: bool = False,
    target_kind: str = "",
) -> dict[str, Any]:
    del cdp_connected, chrome_probed, target_kind
    cookie_str = str(((config or {}).get("auth") or {}).get("cookies") or "").strip()
    info = inspect_cookies(cookie_str) if cookie_str else {}
    if info.get("logged_in"):
        return {
            "ready": True,
            "auth_kind": "cookies",
            "reason": "已配置 Pixiv Cookies",
        }
    return {
        "ready": False,
        "auth_kind": "none",
        "reason": "请先配置或同步 Pixiv Cookies (PHPSESSID)",
    }


def _extract_my_uid(config: dict[str, Any] | None) -> str:
    auth = (config or {}).get("auth") or {}
    uid = str(auth.get("uid") or "").strip()
    if not uid:
        cookie_str = str(auth.get("cookies") or "").strip()
        uid = str((inspect_cookies(cookie_str) if cookie_str else {}).get("uid") or "").strip()
    return uid


def resolve_single_crawl_target(
    config: dict[str, Any],
    target_ref: dict[str, Any],
    *,
    creator_row: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    kind = str(target_ref.get("kind") or "").strip().lower()
    raw_value = str(target_ref.get("value") or "").strip()
    raw_lower = raw_value.lower()
    is_bookmarks = (
        kind == "collection"
        or raw_lower == "bookmarks"
        or raw_lower.startswith("bookmarks:")
    )
    if isinstance(creator_row, dict):
        role = resolve_folder_role(creator_row, config or {})
        is_bookmarks = is_bookmarks or bool(
            role.get("is_likes_folder")
            or str(creator_row.get("group_type") or "").strip().lower() == "favorites"
        )

    if raw_lower.startswith("bookmarks:"):
        raw = raw_value.split(":", 1)[1].strip()
    elif raw_lower == "bookmarks":
        raw = ""
    else:
        raw = str(
            raw_value
            or (creator_row.get("external_id") if isinstance(creator_row, dict) else "")
            or (creator_row.get("handle") if isinstance(creator_row, dict) else "")
            or ""
        ).strip()

    uids = normalize_pixiv_uid_list([raw]) if raw else []
    uid = uids[0] if uids else ""
    if not uid and is_bookmarks:
        uid = _extract_my_uid(config)
    if not uid:
        return None

    display_name = (
        str(target_ref.get("label") or "").strip()
        or (str(creator_row.get("display_name") or "").strip() if isinstance(creator_row, dict) else "")
        or (f"我的收藏 (UID {uid})" if is_bookmarks else f"UID {uid}")
    )
    if is_bookmarks:
        return {
            "cli_token": f"bookmarks:{uid}",
            "dedup_key": f"bookmarks:{uid}",
            "display_label": display_name,
            "target_kind": "collection",
        }
    return {
        "cli_token": uid,
        "dedup_key": f"creator:{uid}",
        "display_label": display_name,
        "target_kind": "creator",
    }
