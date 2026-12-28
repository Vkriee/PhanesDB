"""抖音插件核心协议 Hook (plugins/douyin/core_hooks.py)。

职责：
- 创作者目标与 `v.douyin.com` 短链安全重定向解析
- 配置归一化（校验 crawl_mode / api_delay，保留接口模式 auth.cookies，规范 creators 列表）
- Cookie 同步与在线校验 Hook（inspect_cookies / verify_cookies_online / format_cookie_status / apply_synced_cookies）
- 收藏夹目录角色判定
- 手动同步自定义收藏夹分组（接口模式走 DouyinApiClient，浏览器模式委派同包 `collects_sync.py`）
- 混合在线取消收藏（运行中走通用子进程 RPC，未运行时原子入队 `pending_unfavorite.json`）
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Awaitable, Callable
import urllib.parse
import uuid

import httpx

from core.plugin_manager.helpers import _get_nested

from .api_client import (
    DouyinApiClient,
    DouyinAuthError,
    DouyinVerificationRequiredError,
    inspect_douyin_cookies,
)
from .collects_sync import fetch_douyin_collects_via_cdp, parse_douyin_collects_page
from .config import (
    inspect_folder_config_link,
    relink_folder_to_config,
    unlink_folder_from_config,
)
from .parser import parse_self_profile
from .online_actions import (
    DEFAULT_DOUYIN_PENDING_MOVE_PATH,
    DEFAULT_DOUYIN_PENDING_QUEUE_PATH,
    enqueue_douyin_pending_move,
    enqueue_douyin_pending_unfavorite,
    list_favorite_folders,
    load_douyin_pending_moves,
    load_douyin_pending_unfavorites,
    move_favorite_work,
    unfavorite_douyin_work,
    unfavorite_work,
)

_DOUYIN_USER_URL_RE = re.compile(
    r"(?:https?://)?(?:(?:www|m|v)\.)?(?:douyin|iesdouyin)\.com/"
    r"(?:share/)?user/([A-Za-z0-9_\-]{12,160})(?:[/?#\s]|$)",
    re.IGNORECASE,
)
_DOUYIN_SEC_UID_QUERY_RE = re.compile(
    r"[?&]sec_u(?:ser_)?id=([A-Za-z0-9_\-]{12,160})(?:&|#|$)",
    re.IGNORECASE,
)
_DOUYIN_SEC_UID_RE = re.compile(r"^(MS4wLjABAAAA[A-Za-z0-9_\-]{8,148})$")
_DOUYIN_RAW_ID_FALLBACK_RE = re.compile(r"^[A-Za-z0-9_\-]{16,160}$")
_DOUYIN_SHORT_URL_RE = re.compile(
    r"(?:https?://)?v\.douyin\.com/([A-Za-z0-9_\-]{4,32})/?(?=[/?#\s，。；,;!！?？]|$)",
    re.IGNORECASE,
)
_DOUYIN_SHORT_RESERVED = frozenset({"user", "share", "video", "note", "discover", "hot"})
_DOUYIN_NON_CREATOR_PATH_RE = re.compile(
    r"/(?:share/)?(?:video|note|slides|music|challenge|tag|live)/",
    re.IGNORECASE,
)
_DOUYIN_ALLOWED_REDIRECT_HOSTS = ("douyin.com", "iesdouyin.com")
_DOUYIN_SHORT_RESOLVE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
_DOUYIN_MAX_SHORT_URLS = 20
_DOUYIN_SHORT_CONCURRENCY = 4


def extract_douyin_sec_user_id(raw: str) -> str:
    text = str(raw or "").strip()
    if not text or text.startswith("#"):
        return ""
    m_url = _DOUYIN_USER_URL_RE.search(text)
    if m_url:
        uid = m_url.group(1).strip()
        return "" if uid.lower() == "self" else uid
    m_q = _DOUYIN_SEC_UID_QUERY_RE.search(text)
    if m_q:
        uid = m_q.group(1).strip()
        return "" if uid.lower() == "self" else uid
    m_raw = _DOUYIN_SEC_UID_RE.match(text)
    if m_raw:
        return m_raw.group(1)
    if _DOUYIN_RAW_ID_FALLBACK_RE.match(text) and text.lower() != "self":
        return text
    return ""


def normalize_douyin_target_list(items: Any) -> list[str]:
    """从抖音主页链接、分享文案或裸 sec_user_id 中提取标准化目标列表并保序去重（区分大小写）。"""
    raw_entries: list[str] = []
    if isinstance(items, str):
        raw_entries = [t.strip() for t in re.split(r"[\r\n,;，；\s]+", items) if t.strip()]
    elif isinstance(items, list):
        for entry in items:
            s = str(entry or "").strip()
            if not s:
                continue
            extracted = extract_douyin_sec_user_id(s)
            if extracted:
                raw_entries.append(extracted)
            else:
                raw_entries.extend(t.strip() for t in re.split(r"[\r\n,;，；\s]+", s) if t.strip())

    out: list[str] = []
    seen: set[str] = set()
    for tok in raw_entries:
        uid = extract_douyin_sec_user_id(tok)
        if uid and uid not in seen:
            seen.add(uid)
            out.append(uid)
    return out


def extract_douyin_short_urls(raw: str) -> list[str]:
    """从粘贴文本或抖音分享口令中提取去重后的 v.douyin.com 短链列表。"""
    text = str(raw or "")
    if not text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for m in _DOUYIN_SHORT_URL_RE.finditer(text):
        code = m.group(1).strip()
        if not code or code.lower() in _DOUYIN_SHORT_RESERVED:
            continue
        url = f"https://v.douyin.com/{code}/"
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def _is_allowed_douyin_host(hostname: str | None) -> bool:
    h = str(hostname or "").strip().lower().rstrip(".")
    if not h:
        return False
    return any(h == dom or h.endswith(f".{dom}") for dom in _DOUYIN_ALLOWED_REDIRECT_HOSTS)


async def _resolve_single_douyin_short_url(
    url: str,
    client: httpx.AsyncClient,
    *,
    max_hops: int = 3,
) -> dict[str, Any]:
    current_url = url
    for _ in range(max(1, max_hops)):
        parsed = urllib.parse.urlparse(current_url)
        if parsed.scheme not in ("http", "https") or not _is_allowed_douyin_host(parsed.hostname):
            return {
                "ok": False,
                "url": url,
                "reason": "untrusted_redirect",
                "message": "短链跳转至非抖音域名",
            }
        try:
            resp = await client.get(current_url, follow_redirects=False)
        except httpx.TimeoutException:
            return {
                "ok": False,
                "url": url,
                "reason": "timeout",
                "message": "短链解析超时，请检查网络或代理",
            }
        except httpx.HTTPError:
            return {
                "ok": False,
                "url": url,
                "reason": "network_error",
                "message": "短链网络请求失败，请检查网络或代理",
            }

        if resp.status_code in (301, 302, 303, 307, 308):
            location = (resp.headers.get("location") or "").strip()
            if not location:
                break
            next_url = urllib.parse.urljoin(current_url, location)
            uid = extract_douyin_sec_user_id(next_url)
            if uid:
                return {"ok": True, "url": url, "sec_user_id": uid}
            parsed_next = urllib.parse.urlparse(next_url)
            if _DOUYIN_NON_CREATOR_PATH_RE.search(parsed_next.path or ""):
                return {
                    "ok": False,
                    "url": url,
                    "reason": "not_creator_link",
                    "message": "该短链不是创作者主页链接",
                }
            if parsed_next.scheme not in ("http", "https") or not _is_allowed_douyin_host(parsed_next.hostname):
                return {
                    "ok": False,
                    "url": url,
                    "reason": "untrusted_redirect",
                    "message": "短链跳转至非抖音域名",
                }
            current_url = next_url
            continue

        uid = extract_douyin_sec_user_id(str(resp.url))
        if uid:
            return {"ok": True, "url": url, "sec_user_id": uid}
        break

    return {
        "ok": False,
        "url": url,
        "reason": "unrecognized",
        "message": "未能从短链解析出创作者主页",
    }


async def resolve_douyin_target_input(
    raw: str,
    *,
    proxy: str | None = None,
    use_system_proxy: bool = True,
    client: httpx.AsyncClient | None = None,
    max_hops: int = 3,
) -> dict[str, Any]:
    """解析抖音目标输入（支持主页链接、裸 sec_user_id 及含 v.douyin.com 短链的分享口令）。"""
    direct_uids = normalize_douyin_target_list(raw)
    short_urls = extract_douyin_short_urls(raw)

    resolved: list[dict[str, str]] = []
    failed: list[dict[str, str]] = []

    if short_urls:
        to_resolve = short_urls[:_DOUYIN_MAX_SHORT_URLS]
        overflow = short_urls[_DOUYIN_MAX_SHORT_URLS:]
        for extra_url in overflow:
            failed.append(
                {
                    "url": extra_url,
                    "reason": "limit_exceeded",
                    "message": f"单次最多解析 {_DOUYIN_MAX_SHORT_URLS} 条短链",
                }
            )

        sem = asyncio.Semaphore(_DOUYIN_SHORT_CONCURRENCY)

        async def _run_one(u: str, cli: httpx.AsyncClient) -> dict[str, Any]:
            async with sem:
                return await _resolve_single_douyin_short_url(u, cli, max_hops=max_hops)

        if client is not None:
            results = await asyncio.gather(*(_run_one(u, client) for u in to_resolve))
        else:
            from core.plugin_sdk import build_httpx_proxy_kwargs

            client_kwargs: dict[str, Any] = {
                "headers": {"User-Agent": _DOUYIN_SHORT_RESOLVE_UA},
                "timeout": httpx.Timeout(connect=5.0, read=8.0, write=5.0, pool=5.0),
                "http2": False,
                "follow_redirects": False,
                **build_httpx_proxy_kwargs(proxy, use_system_proxy),
            }
            async with httpx.AsyncClient(**client_kwargs) as owned_client:
                results = await asyncio.gather(*(_run_one(u, owned_client) for u in to_resolve))

        for item in results:
            if item.get("ok") and item.get("sec_user_id"):
                resolved.append({"url": str(item["url"]), "sec_user_id": str(item["sec_user_id"])})
            else:
                failed.append(
                    {
                        "url": str(item.get("url") or ""),
                        "reason": str(item.get("reason") or "unrecognized"),
                        "message": str(item.get("message") or "短链解析失败"),
                    }
                )

    targets: list[str] = []
    seen: set[str] = set()
    for uid in direct_uids:
        if uid not in seen:
            seen.add(uid)
            targets.append(uid)
    for item in resolved:
        uid = item["sec_user_id"]
        if uid not in seen:
            seen.add(uid)
            targets.append(uid)

    return {"targets": targets, "resolved": resolved, "failed": failed}


def inspect_cookies(cookie_str: str) -> dict[str, Any]:
    return inspect_douyin_cookies(cookie_str)


def format_cookie_status(meta: dict[str, Any]) -> str:
    if meta.get("logged_in"):
        acct = str(meta.get("account_name") or "").strip()
        uid = str(meta.get("uid") or "").strip()
        suffix = f" ({acct})" if acct else (f" (UID {uid})" if uid else "")
        return f"已登录 Douyin{suffix}"
    return "未检测到有效抖音登录 Cookie（接口模式需同步或粘贴）"


async def verify_cookies_online(
    cookie_str: str,
    proxy: str | None = None,
    meta: dict[str, Any] | None = None,
    *,
    use_system_proxy: bool = True,
) -> dict[str, Any]:
    info = dict(meta) if isinstance(meta, dict) else inspect_douyin_cookies(cookie_str)
    if info.get("logged_in"):
        client = DouyinApiClient(
            cookie_str,
            proxy=proxy,
            use_system_proxy=use_system_proxy,
            api_delay=0.0,
            timeout=10.0,
        )
        try:
            status, body, _err = await client.get_self_profile()
            if status == 200 and body is not None:
                prof = parse_self_profile(body)
                if prof is not None and (prof.uid or prof.nickname):
                    info["verified"] = True
                    info["logged_in"] = True
                    if prof.uid:
                        info["uid"] = prof.uid
                    if prof.sec_uid:
                        info["sec_uid"] = prof.sec_uid
                    if prof.nickname:
                        info["account_name"] = prof.nickname
        except DouyinAuthError:
            info["logged_in"] = False
            info["verified"] = True
        except DouyinVerificationRequiredError:
            info["verified"] = False
            info["verification_required"] = True
        except Exception:
            info["verified"] = False
        finally:
            await client.aclose()
    info["status_text"] = format_cookie_status(info)
    return info


def apply_synced_cookies(cfg: dict[str, Any], cookie_str: str, meta: dict[str, Any]) -> dict[str, Any]:
    del cfg
    status_text = str(meta.get("status_text") or format_cookie_status(meta))
    auth_patch: dict[str, Any] = {
        "cookies": str(cookie_str or "").strip(),
        "cookie_updated_at": int(time.time()),
        "account_status": status_text,
    }
    if meta.get("uid"):
        auth_patch["uid"] = str(meta["uid"])
    if meta.get("sec_uid"):
        auth_patch["sec_uid"] = str(meta["sec_uid"])
    if meta.get("account_name"):
        auth_patch["account_name"] = str(meta["account_name"])
    return {"auth": auth_patch}


def normalize_config(merged: dict[str, Any], default_cfg: dict[str, Any]) -> dict[str, Any]:
    del default_cfg
    if isinstance(merged.get("targets"), dict) and "creators" in merged["targets"]:
        merged["targets"]["creators"] = normalize_douyin_target_list(merged["targets"]["creators"])
    crawler = merged.get("crawler")
    if isinstance(crawler, dict):
        raw_mode = str(crawler.get("crawl_mode") or "browser").strip().lower()
        crawler["crawl_mode"] = raw_mode if raw_mode in ("browser", "api") else "browser"
        try:
            delay = float(crawler.get("api_delay", 1.2))
        except (TypeError, ValueError):
            delay = 1.2
        crawler["api_delay"] = max(0.2, min(15.0, delay))
    return merged


async def resolve_targets(raw_text: str, config: dict[str, Any]) -> dict[str, Any]:
    from core.plugin_sdk import resolve_plugin_proxy_settings

    proxy, use_system_proxy = resolve_plugin_proxy_settings(config if isinstance(config, dict) else None)
    return await resolve_douyin_target_input(
        raw_text,
        proxy=proxy,
        use_system_proxy=use_system_proxy,
    )


def resolve_folder_role(creator_detail: dict[str, Any], config: dict[str, Any]) -> dict[str, bool]:
    handle = str(creator_detail.get("handle") or "").strip().lower()
    group_type = str(creator_detail.get("group_type") or "").strip().lower()
    group_name = str(creator_detail.get("group_name") or "").strip()
    folder_rel = str(creator_detail.get("folder_rel_path") or "").replace("\\", "/").strip("/")
    is_likes = bool(
        group_type == "favorites"
        or group_name == "收藏夹"
        or handle == "favorites"
        or handle.startswith("favorites_")
        or folder_rel.startswith("收藏夹/")
    )
    return {"is_likes_folder": is_likes}


def link_folder_to_config(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """将现存抖音文件夹幂等加入创作者监控列表或重新开启收藏/收藏夹同步。"""
    def _res(ok: bool, *, changed: bool = False, already: bool = False, patch: dict[str, Any] | None = None, summary: str = "", reason: str = "") -> dict[str, Any]:
        out: dict[str, Any] = {"ok": ok, "changed": changed, "already_linked": already, "config_patch": patch or {}, "summary": summary}
        if not ok:
            out["reason"] = reason
        return out

    cfg = config if isinstance(config, dict) else {}
    crawler = cfg.get("crawler") if isinstance(cfg.get("crawler"), dict) else {}
    targets = cfg.get("targets") if isinstance(cfg.get("targets"), dict) else {}
    handle = str(creator_info.get("handle") or "").strip()
    low = handle.lower()
    label = str(creator_info.get("display_name") or handle).strip()

    if low == "favorites":
        if bool(crawler.get("crawl_uncategorized_favorites", True)):
            return _res(True, already=True, summary="默认收藏已开启自动同步")
        rl = relink_folder_to_config({"kind": "uncategorized_favorites", "disabled_uncategorized": True}, cfg)
        ch = bool(rl.get("changed"))
        return _res(True, changed=ch, already=not ch, patch=rl.get("config_patch"), summary="已开启默认收藏自动同步")

    if low.startswith("favorites_"):
        cid = handle[len("favorites_") :].strip()
        if not cid:
            return _res(False, reason="缺少有效的抖音收藏夹 ID，无法加入同步")
        disabled = {str(x).strip() for x in (crawler.get("disabled_collects_ids") or []) if str(x).strip()}
        if cid not in disabled:
            return _res(True, already=True, summary=f"收藏夹「{label or cid}」已在同步中")
        rl = relink_folder_to_config({"kind": "collect", "collect_id": cid, "label": label}, cfg)
        ch = bool(rl.get("changed"))
        return _res(True, changed=ch, already=not ch, patch=rl.get("config_patch"), summary=f"已开启收藏夹「{label or cid}」同步")

    sec_uid = extract_douyin_sec_user_id(str(creator_info.get("external_id") or "")) or extract_douyin_sec_user_id(handle)
    if not sec_uid:
        return _res(False, reason="缺少有效的抖音创作者 sec_user_id，无法加入监控列表")
    keys = {k.lower() for k in (sec_uid, handle, str(creator_info.get("external_id") or "").strip()) if k}
    for entry in (targets.get("creators") or []):
        raw_e = str(entry or "").strip()
        if raw_e.lower() in keys or (extract_douyin_sec_user_id(raw_e) or raw_e).lower() in keys:
            return _res(True, already=True, summary=f"已在创作者监控列表 ({label})")
    rl = relink_folder_to_config({"kind": "creator", "removed_entries": [sec_uid]}, cfg)
    ch = bool(rl.get("changed"))
    return _res(True, changed=ch, already=not ch, patch=rl.get("config_patch"), summary=f"已加入创作者监控列表 ({label})")


async def sync_collects(
    config: dict[str, Any],
    plugin_dir: Path,
    *,
    timeout: float = 35.0,
    chrome_profile: str = "",
) -> dict[str, Any]:
    del plugin_dir
    crawl_mode = str(_get_nested(config, "crawler.crawl_mode", "browser") or "browser").strip().lower()
    raw_collects: list[dict[str, Any]] = []
    if crawl_mode == "api":
        from core.plugin_sdk import resolve_plugin_proxy_settings

        cookie_str = str(_get_nested(config, "auth.cookies", "") or "").strip()
        if not inspect_cookies(cookie_str).get("logged_in"):
            raise RuntimeError("接口模式同步收藏夹需要有效的抖音登录 Cookie，请先同步或手动粘贴")
        proxy, use_system_proxy = resolve_plugin_proxy_settings(config if isinstance(config, dict) else None)
        try:
            api_delay = max(0.2, min(15.0, float(_get_nested(config, "crawler.api_delay", 1.2))))
        except (TypeError, ValueError):
            api_delay = 1.2
        client = DouyinApiClient(
            cookie_str,
            proxy=proxy,
            use_system_proxy=use_system_proxy,
            api_delay=api_delay,
            timeout=max(5.0, min(30.0, float(timeout))),
        )
        try:
            cols = await client.fetch_all_collections()
        except DouyinVerificationRequiredError as ex:
            raise RuntimeError(f"抖音触发人机验证，请在浏览器打开 {ex.url} 完成验证并重新同步 Cookie 后重试") from None
        except DouyinAuthError as ex:
            raise RuntimeError(str(ex) or "抖音登录态已失效，请重新同步或粘贴 Cookie") from None
        finally:
            await client.aclose()
        raw_collects = [
            {
                "id": c.collects_id,
                "name": c.name,
                "total_number": c.total_number,
                "cover_url": c.cover_url,
            }
            for c in cols
        ]
    else:
        addr = str(_get_nested(config, "browser.chrome_debug_addr", "127.0.0.1:9222"))
        user_dir = str(_get_nested(config, "paths.chrome_user_path", ""))
        raw_collects = await fetch_douyin_collects_via_cdp(
            chrome_debug_addr=addr,
            chrome_user_path=user_dir,
            timeout=timeout,
            chrome_profile=chrome_profile,
        )
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_collects or []:
        if not isinstance(item, dict):
            continue
        cid = str(
            item.get("id") or item.get("collects_id_str") or item.get("collects_id") or ""
        ).strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        normalized.append(
            {
                "id": cid,
                "name": str(item.get("name") or item.get("collects_name") or cid).strip() or cid,
                "total_number": int(item.get("total_number") or 0),
                "cover_url": str(item.get("cover_url") or ""),
            }
        )
    status_text = (
        f"已获取 {len(normalized)} 个收藏夹分组"
        if normalized
        else "未发现自定义收藏夹分组（仍可下载默认收藏）"
    )
    return {
        "collects": normalized,
        "status_text": status_text,
        "config_patch": {"crawler": {"known_collects": normalized}},
    }


def inspect_crawl_readiness(
    config: dict[str, Any],
    *,
    cdp_connected: bool = False,
    chrome_probed: bool = False,
    target_kind: str = "",
) -> dict[str, Any]:
    del target_kind
    crawl_mode = str(_get_nested(config, "crawler.crawl_mode", "browser") or "browser").strip().lower()
    if crawl_mode == "api":
        cookie_str = str(_get_nested(config, "auth.cookies", "") or "").strip()
        info = inspect_cookies(cookie_str)
        if info.get("logged_in"):
            return {
                "ready": True,
                "auth_kind": "cookie",
                "reason": "已配置抖音登录 Cookie（接口模式）",
            }
        return {
            "ready": False,
            "auth_kind": "none",
            "reason": "接口模式需要登录 Cookie，请先从 Chrome 同步或手动粘贴",
        }
    if cdp_connected:
        return {
            "ready": True,
            "auth_kind": "browser",
            "reason": "已连接到调试浏览器",
        }
    if chrome_probed:
        return {
            "ready": True,
            "auth_kind": "browser",
            "reason": "检测到调试浏览器端口在线",
        }
    return {
        "ready": False,
        "auth_kind": "none",
        "reason": "抖音爬取依赖调试浏览器，请先启动并连接 Chrome",
    }


def resolve_single_crawl_target(
    config: dict[str, Any],
    target_ref: dict[str, Any],
    *,
    creator_row: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    ref_kind = str(target_ref.get("kind") or "").strip().lower()
    raw = str(
        target_ref.get("value")
        if target_ref.get("value") is not None
        else (creator_row.get("handle") if isinstance(creator_row, dict) else "")
    ).strip()

    low = raw.lower()
    if ref_kind == "collection" or low == "favorites" or low.startswith("favorites_"):
        if not raw or low in ("favorites", "default"):
            label = (
                str(target_ref.get("label") or "").strip()
                or (str(creator_row.get("display_name") or "").strip() if isinstance(creator_row, dict) else "")
                or "默认收藏"
            )
            return {
                "cli_token": "favorites",
                "dedup_key": "collection:favorites",
                "display_label": label,
                "target_kind": "collection",
            }
        cid = raw[len("favorites_") :].strip() if low.startswith("favorites_") else raw
        if not cid:
            return None
        token = f"favorites_{cid}"
        known = ((config or {}).get("crawler") or {}).get("known_collects") or []
        known_name = ""
        for item in known:
            if isinstance(item, dict) and str(item.get("id") or "").strip() == cid:
                known_name = str(item.get("name") or "").strip()
                break
        label = (
            str(target_ref.get("label") or "").strip()
            or (
                str(creator_row.get("display_name") or creator_row.get("favcat_name") or "").strip()
                if isinstance(creator_row, dict)
                else ""
            )
            or known_name
            or f"收藏夹 {cid}"
        )
        return {
            "cli_token": token,
            "dedup_key": f"collection:{token}",
            "display_label": label,
            "target_kind": "collection",
        }

    if not raw:
        return None
    normalized = normalize_douyin_target_list([raw])
    sec_uid = normalized[0] if normalized else raw
    label = (
        str(target_ref.get("label") or "").strip()
        or (str(creator_row.get("display_name") or "").strip() if isinstance(creator_row, dict) else "")
        or sec_uid
    )
    return {
        "cli_token": sec_uid,
        "dedup_key": f"creator:{sec_uid}",
        "display_label": label,
        "target_kind": "creator",
    }


__all__ = [
    "DEFAULT_DOUYIN_PENDING_MOVE_PATH",
    "DEFAULT_DOUYIN_PENDING_QUEUE_PATH",
    "apply_synced_cookies",
    "enqueue_douyin_pending_move",
    "enqueue_douyin_pending_unfavorite",
    "extract_douyin_sec_user_id",
    "extract_douyin_short_urls",
    "fetch_douyin_collects_via_cdp",
    "format_cookie_status",
    "inspect_cookies",
    "inspect_crawl_readiness",
    "inspect_folder_config_link",
    "link_folder_to_config",
    "list_favorite_folders",
    "load_douyin_pending_moves",
    "load_douyin_pending_unfavorites",
    "move_favorite_work",
    "normalize_config",
    "normalize_douyin_target_list",
    "parse_douyin_collects_page",
    "relink_folder_to_config",
    "resolve_douyin_target_input",
    "resolve_folder_role",
    "resolve_single_crawl_target",
    "resolve_targets",
    "sync_collects",
    "unfavorite_douyin_work",
    "unfavorite_work",
    "unlink_folder_from_config",
    "verify_cookies_online",
]
