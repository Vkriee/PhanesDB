"""通过调试 Chrome CDP 手动拉取抖音自定义收藏夹分组列表 (plugins/douyin/collects_sync.py)。

严格遵守 Chrome 9222 零打扰红线：仅在用户主动点击「获取收藏夹分组」时建立短连接，
优先复用已有 www.douyin.com 页签，否则创建临时页签并在结束后立即关闭。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from urllib.parse import urlencode

from websockets.asyncio.client import connect as ws_connect

from core.cdp_hub import get_active_cdp_hub
from core.chrome_profiles import (
    open_blank_tab_in_context,
    resolve_target_browser_context,
    sanitize_chrome_profile_dir,
)
from core.cookie_sync.cdp import resolve_browser_ws_url_sync
from core.plugin_manager.helpers import probe_chrome_port_passive

_DOUYIN_FAV_PAGE_URL = "https://www.douyin.com/user/self?showTab=favorite_collection"


def parse_douyin_collects_page(body: dict[str, Any] | None) -> tuple[list[dict[str, Any]], bool, int]:
    """解析 `/aweme/v1/web/collects/list/` 响应页为标准收藏夹字典列表。"""
    if not isinstance(body, dict) or int(body.get("status_code", -1)) != 0:
        return [], False, 0
    raw_list = body.get("collects_list") or []
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for it in raw_list:
        if not isinstance(it, dict):
            continue
        cid = str(it.get("collects_id_str") or it.get("collects_id") or "").strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        name = str(it.get("collects_name") or "").strip() or cid
        cover_url = ""
        cover = it.get("collects_cover")
        if isinstance(cover, dict):
            urls = [
                str(u).strip()
                for u in (cover.get("url_list") or [])
                if isinstance(u, str) and u.strip()
            ]
            if urls:
                cover_url = urls[0]
        items.append(
            {
                "id": cid,
                "name": name,
                "total_number": int(it.get("total_number") or 0),
                "cover_url": cover_url,
            }
        )
    has_more = bool(int(body.get("has_more") or 0))
    next_cursor = int(body.get("cursor") or 0)
    return items, has_more, next_cursor


class _DouyinCollectsCDPSession:
    def __init__(
        self,
        *,
        chrome_debug_addr: str = "127.0.0.1:9222",
        chrome_user_path: str = "",
        chrome_profile: str = "",
        timeout: float = 20.0,
        require_connected_hub: bool = False,
        client_label: str = "collects_sync:douyin",
    ) -> None:
        self.chrome_debug_addr = chrome_debug_addr or "127.0.0.1:9222"
        self.chrome_user_path = chrome_user_path or ""
        self.chrome_profile = sanitize_chrome_profile_dir(chrome_profile)
        self.timeout = float(timeout)
        self.require_connected_hub = bool(require_connected_hub)
        self.client_label = client_label
        self._ws: Any = None
        self._lease_cm: Any = None
        self._lease: Any = None
        self._cmd_id: int = 0
        self._session_id: str = ""
        self._target_id: str = ""
        self._created_temp_tab: bool = False

    async def __aenter__(self) -> _DouyinCollectsCDPSession:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    async def _send_cdp(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        eff_timeout = timeout or self.timeout
        if self._lease is not None:
            return await self._lease.send(
                method,
                params,
                session_id=session_id,
                timeout=eff_timeout,
            )
        assert self._ws is not None
        self._cmd_id += 1
        cid = self._cmd_id
        payload: dict[str, Any] = {"id": cid, "method": method}
        if params:
            payload["params"] = params
        if session_id:
            payload["sessionId"] = session_id
        await self._ws.send(json.dumps(payload, separators=(",", ":")))
        while True:
            raw = await asyncio.wait_for(self._ws.recv(), timeout=eff_timeout)
            msg = json.loads(raw)
            if msg.get("id") == cid:
                if "error" in msg:
                    err = msg["error"]
                    raise RuntimeError(str(err.get("message") or err))
                return msg.get("result") or {}

    async def connect(self) -> None:
        hub = get_active_cdp_hub()
        if self.require_connected_hub:
            if hub is None or not hub.has_connected_upstream(
                self.chrome_debug_addr, self.chrome_user_path
            ):
                raise ConnectionError("CDP Hub 当前未连接浏览器")
            self._lease_cm = hub.open_existing_lease(
                self.chrome_debug_addr,
                self.chrome_user_path,
                client_label=self.client_label,
            )
            self._lease = await self._lease_cm.__aenter__()
            ws_url = self._lease.ws_url
        elif hub is not None:
            if not hub.get_status_snapshot().get("connected"):
                probe = await asyncio.to_thread(
                    probe_chrome_port_passive, self.chrome_debug_addr, self.chrome_user_path
                )
                if not probe.get("ready"):
                    raise RuntimeError(
                        f"未检测到调试 Chrome ({self.chrome_debug_addr})，请先启动带调试端口的 Chrome 并登录抖音"
                    )
            self._lease_cm = hub.open_lease(
                self.chrome_debug_addr,
                self.chrome_user_path,
                client_label=self.client_label,
                open_timeout=min(15.0, self.timeout),
            )
            self._lease = await self._lease_cm.__aenter__()
            ws_url = self._lease.ws_url
        else:
            probe = await asyncio.to_thread(
                probe_chrome_port_passive, self.chrome_debug_addr, self.chrome_user_path
            )
            if not probe.get("ready"):
                raise RuntimeError(
                    f"未检测到调试 Chrome ({self.chrome_debug_addr})，请先启动带调试端口的 Chrome 并登录抖音"
                )

            ws_url = await asyncio.to_thread(
                resolve_browser_ws_url_sync, self.chrome_debug_addr, self.chrome_user_path
            )
            self._ws = await ws_connect(
                ws_url,
                max_size=None,
                open_timeout=min(8.0, self.timeout),
                ping_interval=None,
                proxy=None,
            )

        need_navigate = False
        if self.chrome_profile:
            match = await resolve_target_browser_context(
                self._send_cdp,
                ws_url=ws_url,
                target_profile=self.chrome_profile,
                keep_probe_tab=True,
                timeout=min(12.0, self.timeout),
            )
            existing_tid = ""
            for info in match.page_targets:
                if str(info.get("url") or "").startswith("https://www.douyin.com"):
                    existing_tid = str(info.get("targetId") or "")
                    break

            if existing_tid:
                if match.reusable_target_id:
                    try:
                        await self._send_cdp(
                            "Target.closeTarget",
                            {"targetId": match.reusable_target_id},
                            timeout=4.0,
                        )
                    except Exception:
                        pass
                self._target_id = existing_tid
                self._created_temp_tab = False
            else:
                if match.reusable_target_id:
                    self._target_id = match.reusable_target_id
                else:
                    self._target_id = await open_blank_tab_in_context(
                        self._send_cdp,
                        target_bc=match.browser_context_id,
                        page_targets=match.page_targets,
                        timeout=min(10.0, self.timeout),
                    )
                self._created_temp_tab = True
                need_navigate = True
        else:
            targets_res = await self._send_cdp("Target.getTargets", timeout=5.0)
            target_infos = targets_res.get("targetInfos") or []
            existing_tid = ""
            for info in target_infos:
                if not isinstance(info, dict) or info.get("type") != "page":
                    continue
                t_url = str(info.get("url") or "")
                if t_url.startswith("https://www.douyin.com"):
                    existing_tid = str(info.get("targetId") or "")
                    break

            if existing_tid:
                self._target_id = existing_tid
                self._created_temp_tab = False
            else:
                created = await self._send_cdp(
                    "Target.createTarget",
                    {"url": _DOUYIN_FAV_PAGE_URL},
                    timeout=8.0,
                )
                self._target_id = str(created.get("targetId") or "")
                self._created_temp_tab = True

        if not self._target_id:
            raise RuntimeError("无法附加抖音浏览器标签页")

        attached = await self._send_cdp(
            "Target.attachToTarget",
            {"targetId": self._target_id, "flatten": True},
            timeout=6.0,
        )
        self._session_id = str(attached.get("sessionId") or "")
        if not self._session_id:
            raise RuntimeError("附加抖音标签页会话失败")

        await self._send_cdp("Runtime.enable", session_id=self._session_id, timeout=5.0)
        if need_navigate:
            await self._send_cdp("Page.enable", session_id=self._session_id, timeout=5.0)
            await self._send_cdp(
                "Page.navigate",
                {"url": _DOUYIN_FAV_PAGE_URL},
                session_id=self._session_id,
                timeout=8.0,
            )
        if self._created_temp_tab:
            await self._wait_page_ready(max_wait=7.0)

    async def _wait_page_ready(self, *, max_wait: float = 7.0) -> None:
        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline:
            try:
                res = await self._send_cdp(
                    "Runtime.evaluate",
                    {
                        "expression": (
                            "document.readyState === 'complete' && "
                            "location.hostname.indexOf('douyin.com') >= 0"
                        ),
                        "returnByValue": True,
                    },
                    session_id=self._session_id,
                    timeout=3.0,
                )
                if (res.get("result") or {}).get("value") is True:
                    await asyncio.sleep(1.0)
                    return
            except Exception:
                pass
            await asyncio.sleep(0.4)

    async def xhr_json(
        self,
        method: str,
        path: str,
        *,
        form_data: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any] | None, str]:
        m_upper = method.strip().upper()
        body_str = urlencode(form_data) if form_data else ""
        js = (
            "(function(){"
            f"var method={json.dumps(m_upper)};"
            f"var url={json.dumps(path)};"
            f"var body={json.dumps(body_str)};"
            "return new Promise(function(resolve){"
            "  var xhr = new XMLHttpRequest();"
            "  xhr.open(method, url, true);"
            "  xhr.withCredentials = true;"
            "  xhr.timeout = 18000;"
            "  if (method === 'POST') {"
            "    xhr.setRequestHeader('Content-Type', 'application/x-www-form-urlencoded; charset=UTF-8');"
            "  }"
            "  xhr.onload = function(){ resolve({status: xhr.status || 0, text: xhr.responseText || '', error: ''}); };"
            "  xhr.onerror = function(){ resolve({status: 0, text: '', error: 'xhr_network_error'}); };"
            "  xhr.ontimeout = function(){ resolve({status: 0, text: '', error: 'xhr_timeout'}); };"
            "  xhr.send(method === 'POST' ? body : null);"
            "});"
            "})()"
        )
        eval_res = await self._send_cdp(
            "Runtime.evaluate",
            {"expression": js, "awaitPromise": True, "returnByValue": True},
            session_id=self._session_id,
            timeout=self.timeout,
        )
        val = (eval_res.get("result") or {}).get("value")
        if not isinstance(val, dict):
            return 0, None, "invalid_eval_result"
        status = int(val.get("status") or 0)
        err = str(val.get("error") or "")
        text = str(val.get("text") or "")
        if not text:
            return status, None, err or "empty_response"
        try:
            data = json.loads(text)
            return status, data if isinstance(data, dict) else None, err
        except Exception as ex:
            return status, None, f"json_decode_error:{type(ex).__name__}"

    async def xhr_get_json(self, path: str) -> tuple[int, dict[str, Any] | None, str]:
        return await self.xhr_json("GET", path)

    async def xhr_post_json(
        self,
        path: str,
        *,
        form_data: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any] | None, str]:
        return await self.xhr_json("POST", path, form_data=form_data)

    async def aclose(self) -> None:
        lease = self._lease
        lease_cm = self._lease_cm
        self._lease = None
        self._lease_cm = None
        ws = self._ws
        self._ws = None
        tid = self._target_id
        sid = self._session_id
        created = self._created_temp_tab
        self._target_id = ""
        self._session_id = ""
        self._created_temp_tab = False

        if lease is not None:
            try:
                if created and tid:
                    await lease.send("Target.closeTarget", {"targetId": tid}, timeout=3.0)
                elif sid:
                    await lease.send("Target.detachFromTarget", {"sessionId": sid}, timeout=3.0)
            except Exception:
                pass
            if lease_cm is not None:
                try:
                    await lease_cm.__aexit__(None, None, None)
                except Exception:
                    pass
            return

        if ws is None:
            return
        try:
            if created and tid:
                await ws.send(
                    json.dumps(
                        {"id": self._cmd_id + 1, "method": "Target.closeTarget", "params": {"targetId": tid}},
                        separators=(",", ":"),
                    )
                )
            elif sid:
                await ws.send(
                    json.dumps(
                        {"id": self._cmd_id + 1, "method": "Target.detachFromTarget", "params": {"sessionId": sid}},
                        separators=(",", ":"),
                    )
                )
        except Exception:
            pass
        try:
            await ws.close()
        except Exception:
            pass


async def fetch_douyin_collects_via_cdp(
    *,
    chrome_debug_addr: str = "127.0.0.1:9222",
    chrome_user_path: str = "",
    chrome_profile: str = "",
    timeout: float = 25.0,
    max_pages: int = 30,
) -> list[dict[str, Any]]:
    """通过调试 Chrome 同源页面 XHR 分页拉取全部抖音自定义收藏夹分组。"""
    all_collects: list[dict[str, Any]] = []
    seen: set[str] = set()
    cursor = 0

    async with _DouyinCollectsCDPSession(
        chrome_debug_addr=chrome_debug_addr,
        chrome_user_path=chrome_user_path,
        chrome_profile=chrome_profile,
        timeout=timeout,
    ) as sess:
        await sess.connect()
        for page_idx in range(max_pages):
            qs = urlencode({"device_platform": "webapp", "aid": "6383", "cursor": cursor, "count": 10})
            status, body, err = await sess.xhr_get_json(f"/aweme/v1/web/collects/list/?{qs}")
            if status != 200 or body is None:
                if page_idx == 0:
                    raise RuntimeError(
                        f"获取抖音收藏夹分组失败 (HTTP {status}, {err or '请确认已在 Chrome 登录抖音'})"
                    )
                break
            sc = int(body.get("status_code", -1))
            if sc != 0:
                if page_idx == 0:
                    msg = str(body.get("status_msg") or "").strip()
                    raise RuntimeError(
                        f"获取抖音收藏夹分组失败 (status_code={sc}{f': {msg}' if msg else '，请确认已在 Chrome 登录抖音'})"
                    )
                break
            cols, has_more, next_cursor = parse_douyin_collects_page(body)
            for c in cols:
                if c["id"] not in seen:
                    seen.add(c["id"])
                    all_collects.append(c)
            if not has_more or next_cursor <= cursor:
                break
            cursor = next_cursor
            await asyncio.sleep(0.35)

    return all_collects
