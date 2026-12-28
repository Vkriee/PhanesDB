"""Chrome 多账号 / 多 Profile 被动枚举与 CDP 定向窗口定位 (core/chrome_profiles.py)。

严格遵守 Chrome 136~159+ 零打扰与隐私红线：
- 被动枚举仅读取本地 User Data/Local State (profile.info_cache)，绝不发起 CDP 握手；
- 仅在用户主动触发操作时连接 CDP，通过进程内 (ws_url, bcId) 缓存 + window.open / chrome://version
  定位目标 browserContextId，杜绝跨账号串号与错窗口建页；
- 绝不在日志、配置落盘或报错中输出个人邮箱或 Cookie 明文（仅记录 profile_dir 目录名）。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import json
import os
import re
import time
from typing import Any, Awaitable, Callable
from weakref import WeakKeyDictionary

CDPSendFn = Callable[..., Awaitable[dict[str, Any]]]

_MAX_CACHE_ENTRIES = 256
_BC_PROFILE_CACHE: OrderedDict[tuple[str, str], str] = OrderedDict()
_LOOP_PROBE_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = WeakKeyDictionary()

_SYSTEM_PROFILE_DIRS = frozenset({"guest profile", "system profile"})
_RE_PROFILE_NUM = re.compile(r"^profile\s+(\d+)$", re.IGNORECASE)


@dataclass
class TargetContextMatch:
    browser_context_id: str
    profile_dir: str
    page_targets: list[dict[str, Any]]
    reusable_target_id: str = ""


def sanitize_chrome_profile_dir(raw: Any) -> str:
    """规范化并校验 Chrome Profile 目录名（仅允许单段目录名，如 Default / Profile 2）。"""
    val = str(raw or "").strip()
    if not val:
        return ""
    if "/" in val or "\\" in val or "\x00" in val or ".." in val:
        return ""
    return val


def clear_profile_cache() -> None:
    """清空进程内 (ws_url, browserContextId) -> profile_dir 缓存（供单测使用）。"""
    _BC_PROFILE_CACHE.clear()


def invalidate_profile_cache(ws_url: str | None = None) -> None:
    """清除指定上游 ws_url（或全部）对应的 Profile 缓存。"""
    if not ws_url:
        _BC_PROFILE_CACHE.clear()
        return
    dead = [k for k in _BC_PROFILE_CACHE if k[0] == ws_url]
    for k in dead:
        _BC_PROFILE_CACHE.pop(k, None)


def _get_ws_probe_lock(ws_url: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    per_loop = _LOOP_PROBE_LOCKS.get(loop)
    if per_loop is None:
        per_loop = {}
        _LOOP_PROBE_LOCKS[loop] = per_loop
    key = ws_url or "__default__"
    lock = per_loop.get(key)
    if lock is None:
        lock = asyncio.Lock()
        per_loop[key] = lock
    return lock


def _cache_get(ws_url: str, bc_id: str) -> str | None:
    key = (ws_url, bc_id)
    val = _BC_PROFILE_CACHE.get(key)
    if val is not None:
        _BC_PROFILE_CACHE.move_to_end(key)
    return val


def _cache_set(ws_url: str, bc_id: str, profile_dir: str) -> None:
    if not ws_url or not bc_id or not profile_dir:
        return
    key = (ws_url, bc_id)
    _BC_PROFILE_CACHE[key] = profile_dir
    _BC_PROFILE_CACHE.move_to_end(key)
    while len(_BC_PROFILE_CACHE) > _MAX_CACHE_ENTRIES:
        _BC_PROFILE_CACHE.popitem(last=False)


def _evict_dead_contexts(ws_url: str, live_bc_ids: set[str]) -> None:
    if not ws_url:
        return
    dead = [k for k in _BC_PROFILE_CACHE if k[0] == ws_url and k[1] not in live_bc_ids]
    for k in dead:
        _BC_PROFILE_CACHE.pop(k, None)


def _parse_addr_port(addr: str) -> str:
    clean = re.sub(r"^(?:https?|wss?)://", "", (addr or "127.0.0.1:9222").strip()).rstrip("/")
    host_port = clean.split("/", 1)[0]
    _, _, port_str = host_port.partition(":")
    return port_str if port_str.isdigit() else "9222"


def _candidate_user_data_dirs(user_data_dir: str = "") -> list[str]:
    candidates: list[str] = []
    if user_data_dir and str(user_data_dir).strip():
        candidates.append(str(user_data_dir).strip())
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidates.extend(
            [
                os.path.join(local_app, "Google", "Chrome", "User Data"),
                os.path.join(local_app, "Google", "Chrome Beta", "User Data"),
                os.path.join(local_app, "Google", "Chrome Dev", "User Data"),
                os.path.join(local_app, "Microsoft", "Edge", "User Data"),
            ]
        )
    out: list[str] = []
    seen: set[str] = set()
    for p in candidates:
        norm = os.path.normcase(os.path.abspath(p))
        if norm not in seen:
            seen.add(norm)
            out.append(p)
    return out


def _select_user_data_dir(addr: str = "127.0.0.1:9222", user_data_dir: str = "") -> str:
    explicit = str(user_data_dir or "").strip()
    if explicit and os.path.isfile(os.path.join(explicit, "Local State")):
        return explicit

    port_str = _parse_addr_port(addr)
    candidates = _candidate_user_data_dirs(explicit)
    active_any = ""
    first_local_state = ""

    for d in candidates:
        local_state = os.path.join(d, "Local State")
        if not os.path.isfile(local_state):
            continue
        if not first_local_state:
            first_local_state = d
        port_file = os.path.join(d, "DevToolsActivePort")
        if os.path.isfile(port_file):
            if not active_any:
                active_any = d
            try:
                with open(port_file, "r", encoding="utf-8") as f:
                    first_line = f.readline().strip()
                if first_line == port_str:
                    return d
            except OSError:
                pass

    return active_any or first_local_state


def _profile_sort_key(profile_dir: str) -> tuple[int, int, str]:
    low = profile_dir.lower()
    if low == "default":
        return (0, 0, low)
    m = _RE_PROFILE_NUM.match(profile_dir)
    if m:
        return (1, int(m.group(1)), low)
    return (2, 0, low)


def _format_profile_label(profile_dir: str, name: str, gaia_name: str, user_name: str) -> str:
    primary = name or gaia_name or profile_dir
    if user_name and user_name.lower() != primary.lower():
        return f"{primary} ({user_name}) · {profile_dir}"
    if primary.lower() != profile_dir.lower():
        return f"{primary} · {profile_dir}"
    return profile_dir


def list_chrome_profiles_passive(
    addr: str = "127.0.0.1:9222",
    user_data_dir: str = "",
) -> dict[str, Any]:
    """被动读取本机 Chrome User Data/Local State 枚举账号 Profile（零 CDP 握手）。"""
    selected_dir = _select_user_data_dir(addr=addr, user_data_dir=user_data_dir)
    if not selected_dir:
        return {"user_data_dir": "", "profiles": []}

    local_state_path = os.path.join(selected_dir, "Local State")
    try:
        with open(local_state_path, "r", encoding="utf-8", errors="replace") as f:
            raw = json.load(f)
    except Exception:
        return {"user_data_dir": selected_dir, "profiles": []}

    profile_sec = raw.get("profile") if isinstance(raw, dict) else None
    if not isinstance(profile_sec, dict):
        return {"user_data_dir": selected_dir, "profiles": []}

    info_cache = profile_sec.get("info_cache")
    if not isinstance(info_cache, dict):
        return {"user_data_dir": selected_dir, "profiles": []}

    last_used = str(profile_sec.get("last_used") or "").strip()
    profiles: list[dict[str, Any]] = []

    for raw_dir, meta in info_cache.items():
        if not isinstance(meta, dict):
            continue
        pdir = sanitize_chrome_profile_dir(raw_dir)
        if not pdir or pdir.lower() in _SYSTEM_PROFILE_DIRS:
            continue
        if meta.get("is_ephemeral"):
            continue
        name = str(meta.get("name") or "").strip()
        gaia_name = str(meta.get("gaia_name") or "").strip()
        user_name = str(meta.get("user_name") or "").strip()
        profiles.append(
            {
                "profile_dir": pdir,
                "name": name or gaia_name or pdir,
                "gaia_name": gaia_name,
                "user_name": user_name,
                "is_last_used": pdir.lower() == last_used.lower() if last_used else False,
                "display_label": _format_profile_label(pdir, name, gaia_name, user_name),
            }
        )

    profiles.sort(key=lambda item: _profile_sort_key(item["profile_dir"]))
    return {"user_data_dir": selected_dir, "profiles": profiles}


def _group_page_targets_by_context(target_infos: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for info in target_infos:
        if not isinstance(info, dict) or info.get("type") != "page":
            continue
        tid = str(info.get("targetId") or "").strip()
        if not tid:
            continue
        bc_id = str(info.get("browserContextId") or "")
        grouped.setdefault(bc_id, []).append(info)
    return grouped


def _page_anchor_priority(info: dict[str, Any]) -> tuple[int, int]:
    url = str(info.get("url") or "").strip().lower()
    if url.startswith(("https://", "http://")):
        rank = 0
    elif url == "about:blank" or not url:
        rank = 1
    elif url.startswith("chrome://"):
        rank = 2
    else:
        rank = 3
    attached_penalty = 1 if info.get("attached") else 0
    return (rank, attached_penalty)


def _rank_anchor_pages(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(pages, key=_page_anchor_priority)


async def _safe_detach(send_cdp: CDPSendFn, session_id: str) -> None:
    if not session_id:
        return
    try:
        await send_cdp("Target.detachFromTarget", {"sessionId": session_id}, timeout=4.0)
    except Exception:
        pass


async def _safe_close_target(send_cdp: CDPSendFn, target_id: str) -> None:
    if not target_id:
        return
    try:
        await send_cdp("Target.closeTarget", {"targetId": target_id}, timeout=4.0)
    except Exception:
        pass


async def open_blank_tab_in_context(
    send_cdp: CDPSendFn,
    *,
    target_bc: str,
    page_targets: list[dict[str, Any]] | None = None,
    timeout: float = 8.0,
) -> str:
    """在指定 browserContextId 窗口内通过页面 window.open('about:blank') 新建标签页并返回 targetId。"""
    pages = list(page_targets) if page_targets is not None else []
    if not pages:
        res = await send_cdp("Target.getTargets", timeout=min(6.0, timeout))
        grouped = _group_page_targets_by_context(res.get("targetInfos") or [])
        pages = grouped.get(target_bc, [])

    if not pages:
        raise RuntimeError("无法在目标 Chrome 窗口内新建标签页：目标窗口已关闭或无可用标签页")

    ranked = _rank_anchor_pages(pages)
    poll_budget = min(3.5, max(1.2, float(timeout) * 0.45))

    for anchor in ranked:
        anchor_tid = str(anchor.get("targetId") or "").strip()
        if not anchor_tid:
            continue
        before_res = await send_cdp("Target.getTargets", timeout=5.0)
        before_ids = {
            str(t.get("targetId") or "")
            for t in (before_res.get("targetInfos") or [])
            if isinstance(t, dict) and t.get("type") == "page"
        }
        anchor_sid = ""
        try:
            att = await send_cdp(
                "Target.attachToTarget",
                {"targetId": anchor_tid, "flatten": True},
                timeout=5.0,
            )
            anchor_sid = str(att.get("sessionId") or "")
            if not anchor_sid:
                continue
            eval_res = await send_cdp(
                "Runtime.evaluate",
                {
                    "expression": "!!window.open('about:blank', '_blank')",
                    "userGesture": True,
                    "returnByValue": True,
                },
                session_id=anchor_sid,
                timeout=5.0,
            )
            opened = (eval_res.get("result") or {}).get("value") is True
            if not opened:
                continue
        except Exception:
            continue
        finally:
            await _safe_detach(send_cdp, anchor_sid)

        deadline = time.monotonic() + poll_budget
        while time.monotonic() < deadline:
            after_res = await send_cdp("Target.getTargets", timeout=5.0)
            for info in after_res.get("targetInfos") or []:
                if not isinstance(info, dict) or info.get("type") != "page":
                    continue
                tid = str(info.get("targetId") or "").strip()
                if not tid or tid in before_ids:
                    continue
                if str(info.get("browserContextId") or "") == target_bc:
                    return tid
            await asyncio.sleep(0.06)

    raise RuntimeError(
        "无法在目标 Chrome 窗口内新建标签页，请确认该窗口至少有一个正常打开的网页标签"
    )


async def _probe_context_profile_dir(
    send_cdp: CDPSendFn,
    *,
    bc_id: str,
    page_targets: list[dict[str, Any]],
    keep_if_matches: str = "",
    timeout: float = 10.0,
) -> tuple[str, str]:
    """在候选 browserContextId 内打开临时页访问 chrome://version 读取 #profile_path 目录名。"""
    probe_tid = await open_blank_tab_in_context(
        send_cdp,
        target_bc=bc_id,
        page_targets=page_targets,
        timeout=timeout,
    )
    probe_sid = ""
    keep_tab = False
    detected_dir = ""
    try:
        att = await send_cdp(
            "Target.attachToTarget",
            {"targetId": probe_tid, "flatten": True},
            timeout=5.0,
        )
        probe_sid = str(att.get("sessionId") or "")
        if not probe_sid:
            return "", ""

        await send_cdp("Page.enable", session_id=probe_sid, timeout=5.0)
        await send_cdp("Runtime.enable", session_id=probe_sid, timeout=5.0)
        await send_cdp(
            "Page.navigate",
            {"url": "chrome://version"},
            session_id=probe_sid,
            timeout=6.0,
        )

        read_js = (
            "(function(){"
            "var el = document.getElementById('profile_path');"
            "return el ? (el.textContent || el.innerText || '').trim() : '';"
            "})()"
        )
        deadline = time.monotonic() + min(6.0, max(2.0, float(timeout)))
        while time.monotonic() < deadline:
            try:
                ev = await send_cdp(
                    "Runtime.evaluate",
                    {"expression": read_js, "returnByValue": True},
                    session_id=probe_sid,
                    timeout=3.0,
                )
                raw_path = str((ev.get("result") or {}).get("value") or "").strip()
                if raw_path:
                    cleaned = raw_path.rstrip("\\/")
                    detected_dir = sanitize_chrome_profile_dir(os.path.basename(cleaned))
                    if detected_dir:
                        break
            except Exception:
                pass
            await asyncio.sleep(0.08)

        if keep_if_matches and detected_dir and detected_dir.lower() == keep_if_matches.lower():
            keep_tab = True
        return detected_dir, (probe_tid if keep_tab else "")
    finally:
        await _safe_detach(send_cdp, probe_sid)
        if not keep_tab:
            await _safe_close_target(send_cdp, probe_tid)


async def resolve_target_browser_context(
    send_cdp: CDPSendFn,
    *,
    ws_url: str,
    target_profile: str,
    keep_probe_tab: bool = False,
    timeout: float = 10.0,
) -> TargetContextMatch:
    """将目标 Profile 目录名（如 Default / Profile 2）解析为当前运行中的 browserContextId。"""
    target = sanitize_chrome_profile_dir(target_profile)
    if not target:
        raise ValueError("未提供有效的目标 Chrome Profile 目录名")

    targets_res = await send_cdp("Target.getTargets", timeout=min(8.0, timeout))
    bc_pages = _group_page_targets_by_context(targets_res.get("targetInfos") or [])
    if not bc_pages:
        raise RuntimeError(f"未找到目标 Chrome 窗口 ({target})，请先在 Chrome 中打开该账号的窗口后重试")

    _evict_dead_contexts(ws_url, set(bc_pages.keys()))

    # 1. 优先命中进程内 (ws_url, bcId) 缓存
    for bc_id, pages in bc_pages.items():
        cached = _cache_get(ws_url, bc_id)
        if cached and cached.lower() == target.lower():
            return TargetContextMatch(
                browser_context_id=bc_id,
                profile_dir=cached,
                page_targets=pages,
                reusable_target_id="",
            )

    # 2. 对未缓存的候选 bcId 逐一执行 window.open + chrome://version 探测（按 ws_url 加锁防多插件并发重复建页）
    async with _get_ws_probe_lock(ws_url):
        for bc_id, pages in bc_pages.items():
            cached = _cache_get(ws_url, bc_id)
            if cached and cached.lower() == target.lower():
                return TargetContextMatch(
                    browser_context_id=bc_id,
                    profile_dir=cached,
                    page_targets=pages,
                    reusable_target_id="",
                )

        for bc_id, pages in bc_pages.items():
            if _cache_get(ws_url, bc_id) is not None:
                continue
            try:
                detected, kept_tid = await _probe_context_profile_dir(
                    send_cdp,
                    bc_id=bc_id,
                    page_targets=pages,
                    keep_if_matches=target if keep_probe_tab else "",
                    timeout=timeout,
                )
            except Exception:
                continue
            if detected:
                _cache_set(ws_url, bc_id, detected)
                if detected.lower() == target.lower():
                    return TargetContextMatch(
                        browser_context_id=bc_id,
                        profile_dir=detected,
                        page_targets=pages,
                        reusable_target_id=kept_tid,
                    )

    raise RuntimeError(f"未找到目标 Chrome 窗口 ({target})，请先在 Chrome 中打开该账号的窗口后重试")


async def extract_cookies_from_context(
    send_cdp: CDPSendFn,
    *,
    target_bc: str,
    page_targets: list[dict[str, Any]] | None = None,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """附着目标 browserContextId 内任意页面，调用 session 级 Network.getAllCookies 避免跨账号串号。"""
    pages = list(page_targets) if page_targets is not None else []
    if not pages:
        res = await send_cdp("Target.getTargets", timeout=min(6.0, timeout))
        grouped = _group_page_targets_by_context(res.get("targetInfos") or [])
        pages = grouped.get(target_bc, [])

    if not pages:
        raise RuntimeError("目标 Chrome 窗口无可用页面，无法提取 Cookies")

    ranked = _rank_anchor_pages(pages)
    last_err: Exception | None = None
    for page in ranked:
        tid = str(page.get("targetId") or "").strip()
        if not tid:
            continue
        sid = ""
        try:
            att = await send_cdp(
                "Target.attachToTarget",
                {"targetId": tid, "flatten": True},
                timeout=5.0,
            )
            sid = str(att.get("sessionId") or "")
            if not sid:
                continue
            resp = await send_cdp(
                "Network.getAllCookies",
                session_id=sid,
                timeout=timeout,
            )
            cookies = resp.get("cookies") if isinstance(resp, dict) else None
            if isinstance(cookies, list):
                return cookies
        except Exception as ex:
            last_err = ex
            continue
        finally:
            await _safe_detach(send_cdp, sid)

    if last_err is not None:
        raise RuntimeError(f"CDP 提取目标窗口 Cookies 失败: {last_err}") from last_err
    raise RuntimeError("CDP 提取目标窗口 Cookies 失败：无法附着目标窗口页面")
