"""
Chrome / Edge CDP Cookie 提取与通用 Cookie 解析辅助 (core/cookie_sync/cdp.py)。

严格遵守 Chrome 158 零打扰红线：
- 仅在用户主动触发时短暂连接 CDP，提取完毕立即关闭连接；
- 访问 127.0.0.1 显式绕过系统代理 (ProxyHandler({}))；
- 绝不在返回值摘要或日志中输出任何明文敏感 Cookie 值。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any
import urllib.request

from websockets.asyncio.client import connect as ws_connect

from ..chrome_profiles import (
    extract_cookies_from_context,
    resolve_target_browser_context,
    sanitize_chrome_profile_dir,
)


def resolve_browser_ws_url_sync(addr: str = "127.0.0.1:9222", user_data_dir: str = "") -> str:
    """
    解析 Chrome CDP WebSocket 地址：
    1. ws:// / wss:// 直传
    2. 无代理请求 http://{addr}/json/version
    3. 回退读取 DevToolsActivePort (Chrome 136~158+ remote-debugging)
    """
    raw = (addr or "127.0.0.1:9222").strip()
    if raw.startswith(("ws://", "wss://")):
        return raw

    clean = re.sub(r"^https?://", "", raw).rstrip("/")
    clean = clean.replace("localhost", "127.0.0.1")
    host, _, port_str = clean.partition(":")
    if not port_str:
        port_str = "9222"
        clean = f"{host}:{port_str}"

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{clean}/json/version", timeout=3) as resp:
            info = json.loads(resp.read().decode("utf-8", errors="ignore"))
            ws_url = info.get("webSocketDebuggerUrl")
            if ws_url:
                return ws_url
    except Exception:
        pass

    candidates: list[str] = []
    if user_data_dir:
        candidates.append(os.path.join(user_data_dir, "DevToolsActivePort"))
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidates.extend(
            [
                os.path.join(local_app, "Google", "Chrome", "User Data", "DevToolsActivePort"),
                os.path.join(local_app, "Google", "Chrome Beta", "User Data", "DevToolsActivePort"),
                os.path.join(local_app, "Google", "Chrome Dev", "User Data", "DevToolsActivePort"),
                os.path.join(local_app, "Microsoft", "Edge", "User Data", "DevToolsActivePort"),
            ]
        )

    fallback_url: str | None = None
    seen_paths: set[str] = set()
    for path in candidates:
        norm = os.path.normcase(os.path.abspath(path))
        if norm in seen_paths or not os.path.isfile(path):
            continue
        seen_paths.add(norm)
        try:
            with open(path, "r", encoding="utf-8") as f:
                lines = [ln.strip() for ln in f if ln.strip()]
            if len(lines) >= 2:
                active_port, ws_path = lines[0], lines[1]
                candidate_ws = f"ws://{host}:{active_port}{ws_path}"
                if active_port == port_str:
                    return candidate_ws
                if fallback_url is None:
                    fallback_url = candidate_ws
        except OSError:
            continue

    if fallback_url:
        return fallback_url

    raise ConnectionError(
        f"无法连接 Chrome 调试端口 ({addr})：请先在浏览器 chrome://inspect/#remote-debugging 开启远程调试，"
        f"或使用 --remote-debugging-port={port_str} 启动 Chrome"
    )


def _domain_matches(cookie_domain: str, target_domains: list[str]) -> bool:
    cd = (cookie_domain or "").strip().lower().lstrip(".")
    if not cd:
        return False
    for td in target_domains:
        clean_td = td.strip().lower().lstrip(".")
        if not clean_td:
            continue
        if cd == clean_td or cd.endswith("." + clean_td) or clean_td.endswith("." + cd):
            return True
    return False


def filter_and_dedupe_cookies(
    raw_cookies: list[dict[str, Any]],
    domains: list[str],
) -> list[dict[str, Any]]:
    """按目标域名过滤并去重（同名优先非空值与更具体域名）。"""
    best_by_name: dict[str, dict[str, Any]] = {}
    for ck in raw_cookies:
        if not isinstance(ck, dict):
            continue
        name = str(ck.get("name") or "").strip()
        if not name:
            continue
        dom = str(ck.get("domain") or "").strip()
        if not _domain_matches(dom, domains):
            continue
        val = str(ck.get("value") or "")
        prev = best_by_name.get(name)
        if prev is None:
            best_by_name[name] = ck
            continue
        prev_val = str(prev.get("value") or "")
        prev_dom = str(prev.get("domain") or "")
        if (val and not prev_val) or (len(dom.lstrip(".")) > len(prev_dom.lstrip(".")) and val):
            best_by_name[name] = ck
    return list(best_by_name.values())


def format_cookie_header(cookies: list[dict[str, Any]]) -> str:
    pairs: list[str] = []
    for ck in cookies:
        name = str(ck.get("name") or "").strip()
        val = str(ck.get("value") or "")
        if name:
            pairs.append(f"{name}={val}")
    return "; ".join(pairs)


def parse_cookie_string(cookie_str: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (cookie_str or "").split(";"):
        seg = part.strip()
        if not seg or "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


async def _extract_cookies_via_send(
    send_cdp: Any,
    *,
    domains: list[str],
    ws_url: str,
    target_profile: str,
    recv_timeout: float,
) -> list[dict[str, Any]]:
    if target_profile:
        match = await resolve_target_browser_context(
            send_cdp,
            ws_url=ws_url,
            target_profile=target_profile,
            keep_probe_tab=False,
            timeout=recv_timeout,
        )
        cookies = await extract_cookies_from_context(
            send_cdp,
            target_bc=match.browser_context_id,
            page_targets=match.page_targets,
            timeout=recv_timeout,
        )
        return filter_and_dedupe_cookies(cookies, domains)

    try:
        res = await send_cdp("Storage.getCookies")
    except RuntimeError:
        try:
            res = await send_cdp("Network.getAllCookies")
        except RuntimeError as ex:
            raise RuntimeError(f"CDP 获取 Cookie 失败: {ex}") from ex

    cookies = (res or {}).get("cookies") or []
    return filter_and_dedupe_cookies(cookies, domains)


async def extract_cookies_from_cdp(
    domains: list[str],
    *,
    addr: str = "127.0.0.1:9222",
    user_data_dir: str = "",
    timeout: float = 45.0,
    chrome_profile: str = "",
    cdp_hub: Any | None = None,
) -> list[dict[str, Any]]:
    """
    通过核心 CDP Hub（若活跃则复用保活连接，避免重复触发授权弹窗）提取指定域名 Cookie；
    无活跃 Hub 时回退单次短暂直连并在提取后立即关闭连接。
    当 chrome_profile 非空时，定向定位目标 Profile 的 browserContextId 并通过
    页面 session 级 Network.getAllCookies 提取，避免多账号串号。
    """
    target_profile = sanitize_chrome_profile_dir(chrome_profile)
    recv_timeout = min(15.0, max(2.0, float(timeout)))

    hub = cdp_hub
    if hub is None:
        from ..cdp_hub import get_active_cdp_hub

        hub = get_active_cdp_hub()

    if hub is not None:
        async with hub.open_lease(
            addr,
            user_data_dir,
            client_label="cookie_sync",
            open_timeout=timeout,
        ) as lease:
            return await _extract_cookies_via_send(
                lease.send,
                domains=domains,
                ws_url=lease.ws_url,
                target_profile=target_profile,
                recv_timeout=recv_timeout,
            )

    ws_url = await asyncio.to_thread(resolve_browser_ws_url_sync, addr, user_data_dir)
    ws = await ws_connect(
        ws_url,
        max_size=None,
        open_timeout=timeout,
        ping_interval=None,
        proxy=None,
    )
    try:
        next_cmd_id = 0

        async def _send_cdp(
            method: str,
            params: dict[str, Any] | None = None,
            *,
            session_id: str | None = None,
            timeout: float | None = None,
        ) -> dict[str, Any]:
            nonlocal next_cmd_id
            next_cmd_id += 1
            cid = next_cmd_id
            payload: dict[str, Any] = {"id": cid, "method": method}
            if params:
                payload["params"] = params
            if session_id:
                payload["sessionId"] = session_id
            await ws.send(json.dumps(payload, separators=(",", ":")))
            eff_to = float(timeout) if timeout is not None else recv_timeout
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=eff_to)
                msg = json.loads(raw)
                if msg.get("id") == cid:
                    if "error" in msg:
                        err = msg["error"]
                        raise RuntimeError(str(err.get("message") or err))
                    return msg.get("result") or {}

        return await _extract_cookies_via_send(
            _send_cdp,
            domains=domains,
            ws_url=ws_url,
            target_profile=target_profile,
            recv_timeout=recv_timeout,
        )
    finally:
        try:
            await ws.close()
        except Exception:
            pass
