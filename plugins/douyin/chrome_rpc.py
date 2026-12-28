"""抖音 Chrome 页面上下文同源 XHR 与在线取消收藏 RPC 辅助 (plugins/douyin/chrome_rpc.py)。"""

from __future__ import annotations

import asyncio
import json
import random
import time
from typing import Any
from urllib.parse import urlencode

from core.chrome_profiles import open_blank_tab_in_context
from core.creeper import logger

try:
    from .parser import DouyinCollection, parse_collects_list
    from .tab_controller import DouyinTab
except ImportError:
    from parser import DouyinCollection, parse_collects_list
    from tab_controller import DouyinTab

_DOUYIN_FAV_PAGE_URL = "https://www.douyin.com/user/self?showTab=favorite_collection"


def _build_page_xhr_js(
    method: str,
    path: str,
    form_data: dict[str, Any] | None = None,
) -> str:
    m_upper = method.strip().upper()
    body_str = urlencode(form_data) if form_data else ""
    return (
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
        "  xhr.onload = function(){"
        "    resolve({status: xhr.status || 0, text: xhr.responseText || '', error: ''});"
        "  };"
        "  xhr.onerror = function(){ resolve({status: 0, text: '', error: 'xhr_network_error'}); };"
        "  xhr.ontimeout = function(){ resolve({status: 0, text: '', error: 'xhr_timeout'}); };"
        "  xhr.send(method === 'POST' ? body : null);"
        "});"
        "})()"
    )


def _parse_xhr_eval_result(res: Any) -> tuple[int, dict[str, Any] | None, str]:
    if not isinstance(res, dict):
        return 0, None, "invalid_eval_result"
    status = int(res.get("status") or 0)
    err = str(res.get("error") or "")
    text = str(res.get("text") or "")
    if not text:
        return status, None, err or "empty_response"
    try:
        data = json.loads(text)
        return status, data if isinstance(data, dict) else None, err
    except Exception as ex:
        return status, None, f"json_decode_error:{ex}"


def _parse_uncollect_response(
    status: int,
    body: dict[str, Any] | None,
    err: str,
) -> tuple[bool, int, str]:
    if status == 200 and isinstance(body, dict) and int(body.get("status_code", -1)) == 0:
        return True, 0, ""
    sc = int(body.get("status_code", -1)) if isinstance(body, dict) else -1
    msg = (
        str(body.get("status_msg") or err or f"HTTP {status}")
        if isinstance(body, dict)
        else (err or f"HTTP {status}")
    )
    return False, sc, msg


class _DouyinChromeRpcMixin:
    async def page_xhr_json(
        self,
        tab: DouyinTab,
        method: str,
        path: str,
        *,
        form_data: dict[str, Any] | None = None,
        timeout: float = 20.0,
    ) -> tuple[int, dict[str, Any] | None, str]:
        """在已打开的 www.douyin.com 页面上下文中发起同源 XHR（由页面原生 SDK 自动补全签名）。"""
        js = _build_page_xhr_js(method, path, form_data)
        res = await tab.evaluate_js(js, await_promise=True, timeout=timeout)
        return _parse_xhr_eval_result(res)

    async def _session_xhr_json(
        self,
        session_id: str,
        method: str,
        path: str,
        *,
        form_data: dict[str, Any] | None = None,
        timeout: float = 20.0,
    ) -> tuple[int, dict[str, Any] | None, str]:
        assert self._cdp is not None
        js = _build_page_xhr_js(method, path, form_data)
        eval_res = await self._cdp.send(
            "Runtime.evaluate",
            {"expression": js, "awaitPromise": True, "returnByValue": True},
            session_id=session_id,
            timeout=timeout,
        )
        return _parse_xhr_eval_result((eval_res.get("result") or {}).get("value"))

    async def _wait_session_douyin_ready(self, session_id: str, *, max_wait: float = 6.0) -> None:
        assert self._cdp is not None
        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline:
            try:
                res = await self._cdp.send(
                    "Runtime.evaluate",
                    {
                        "expression": "document.readyState === 'complete' && location.hostname.indexOf('douyin.com') >= 0",
                        "returnByValue": True,
                    },
                    session_id=session_id,
                    timeout=3.0,
                )
                if (res.get("result") or {}).get("value") is True:
                    await asyncio.sleep(0.8)
                    return
            except Exception:
                pass
            await asyncio.sleep(0.35)

    async def fetch_all_collections(
        self,
        tab: DouyinTab,
        *,
        max_pages: int = 30,
    ) -> list[DouyinCollection]:
        """分页拉取当前登录账号的全部自定义收藏夹分组。"""
        all_cols: list[DouyinCollection] = []
        seen: set[str] = set()
        cursor = 0
        for page_idx in range(max_pages):
            qs = urlencode({"device_platform": "webapp", "aid": "6383", "cursor": cursor, "count": 10})
            status, body, err = await self.page_xhr_json(tab, "GET", f"/aweme/v1/web/collects/list/?{qs}")
            if status != 200 or body is None:
                logger.warning("DouyinChrome", "collects", f"获取收藏夹列表失败 (HTTP {status}, {err})")
                break
            cols, has_more, next_cursor = parse_collects_list(body)
            for c in cols:
                if c.collects_id not in seen:
                    seen.add(c.collects_id)
                    all_cols.append(c)
            if not has_more or next_cursor <= cursor:
                break
            cursor = next_cursor
            if page_idx >= 0:
                await asyncio.sleep(random.uniform(0.4, 0.9))
        return all_cols

    async def fetch_collection_videos_page(
        self,
        tab: DouyinTab,
        collects_id: str,
        *,
        cursor: int = 0,
        count: int = 10,
    ) -> tuple[int, dict[str, Any] | None, str]:
        qs = urlencode(
            {
                "device_platform": "webapp",
                "aid": "6383",
                "collects_id": collects_id,
                "cursor": cursor,
                "count": count,
            }
        )
        return await self.page_xhr_json(tab, "GET", f"/aweme/v1/web/collects/video/list/?{qs}")

    async def uncollect_aweme(
        self,
        tab: DouyinTab,
        aweme_id: str,
        *,
        aweme_type: int = 0,
        uid: str = "",
    ) -> tuple[bool, int, str]:
        """在已登录 www.douyin.com 页面上下文中调用 POST /aweme/v1/web/aweme/collect/ (action=0)。"""
        q_params: dict[str, Any] = {"device_platform": "webapp", "aid": "6383"}
        if uid:
            q_params["uid"] = uid
        path = f"/aweme/v1/web/aweme/collect/?{urlencode(q_params)}"
        status, body, err = await self.page_xhr_json(
            tab,
            "POST",
            path,
            form_data={"action": "0", "aweme_id": str(aweme_id), "aweme_type": str(int(aweme_type or 0))},
        )
        return _parse_uncollect_response(status, body, err)

    async def move_aweme_to_collect(
        self,
        tab: DouyinTab,
        aweme_id: str,
        *,
        to_collects_id: str,
        to_collects_name: str,
        from_collects_id: str = "",
    ) -> tuple[bool, int, str]:
        """在已登录 www.douyin.com 页面上下文中调用 POST /aweme/v1/web/collects/video/move/。"""
        q_params: dict[str, Any] = {
            "device_platform": "webapp",
            "aid": "6383",
            "collects_name": str(to_collects_name or to_collects_id),
            "item_ids": str(aweme_id),
            "item_type": "2",
            "move_collects_list": str(to_collects_id),
            "to_collects_id": str(to_collects_id),
            "update_collects_sort": "true",
        }
        if from_collects_id and str(from_collects_id) != str(to_collects_id):
            q_params["from_collects_id"] = str(from_collects_id)
        path = f"/aweme/v1/web/collects/video/move/?{urlencode(q_params)}"
        status, body, err = await self.page_xhr_json(tab, "POST", path)
        return _parse_uncollect_response(status, body, err)

    async def _post_via_active_cdp(
        self,
        path: str,
        *,
        form_data: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> tuple[bool, int, str]:
        """复用爬虫子进程现有 CDP 连接执行同源 POST XHR，避免主后端二次建连触发 Chrome 调试弹窗。"""
        self._ensure_loop_primitives()
        assert self._uncollect_lock is not None
        if self._closing:
            return False, -1, "crawler_closing"

        async with self._uncollect_lock:
            if self._closing:
                return False, -1, "crawler_closing"
            if self._cdp is None or self._cdp.is_closed:
                try:
                    await self.connect()
                except Exception as ex:
                    return False, -1, f"cdp_connect_failed:{type(ex).__name__}"
            if self._cdp is None or self._cdp.is_closed:
                return False, -1, "cdp_not_ready"

            # 1. 优先复用已在 douyin.com 的受管爬虫会话（零新建标签页、不干扰翻页抓包）
            for handle in list(self._managed_tabs):
                try:
                    chk = await self._cdp.send(
                        "Runtime.evaluate",
                        {
                            "expression": "location.hostname.indexOf('douyin.com') >= 0",
                            "returnByValue": True,
                        },
                        session_id=handle.session_id,
                        timeout=3.0,
                    )
                    if (chk.get("result") or {}).get("value") is True:
                        status, body, err = await self._session_xhr_json(
                            handle.session_id,
                            "POST",
                            path,
                            form_data=form_data,
                            timeout=timeout,
                        )
                        return _parse_uncollect_response(status, body, err)
                except Exception:
                    continue

            # 2. 否则在同一 CDP 连接（限定 target_bc）复用已打开的 douyin.com 标签页，均无时才开临时页并关闭
            temp_target_id = ""
            temp_session_id = ""
            created_temp = False
            need_navigate = False
            try:
                targets_res = await self._cdp.send("Target.getTargets", timeout=5.0)
                existing_tid = ""
                for info in targets_res.get("targetInfos") or []:
                    if not isinstance(info, dict) or info.get("type") != "page":
                        continue
                    if self._target_bc and str(info.get("browserContextId") or "") != self._target_bc:
                        continue
                    if str(info.get("url") or "").startswith("https://www.douyin.com"):
                        existing_tid = str(info.get("targetId") or "")
                        break
                if existing_tid:
                    temp_target_id = existing_tid
                elif self._target_bc:
                    temp_target_id = await open_blank_tab_in_context(
                        self._cdp.send,
                        target_bc=self._target_bc,
                        timeout=8.0,
                    )
                    created_temp = bool(temp_target_id)
                    need_navigate = created_temp
                else:
                    created = await self._cdp.send(
                        "Target.createTarget",
                        {"url": _DOUYIN_FAV_PAGE_URL},
                        timeout=8.0,
                    )
                    temp_target_id = str(created.get("targetId") or "")
                    created_temp = bool(temp_target_id)

                if not temp_target_id:
                    return False, -1, "no_target_id"

                attached = await self._cdp.send(
                    "Target.attachToTarget",
                    {"targetId": temp_target_id, "flatten": True},
                    timeout=6.0,
                )
                temp_session_id = str(attached.get("sessionId") or "")
                if not temp_session_id:
                    return False, -1, "no_session_id"

                await self._cdp.send("Runtime.enable", session_id=temp_session_id, timeout=5.0)
                if need_navigate:
                    await self._cdp.send("Page.enable", session_id=temp_session_id, timeout=5.0)
                    await self._cdp.send(
                        "Page.navigate",
                        {"url": _DOUYIN_FAV_PAGE_URL},
                        session_id=temp_session_id,
                        timeout=8.0,
                    )
                if created_temp:
                    await self._wait_session_douyin_ready(temp_session_id, max_wait=6.0)
                status, body, err = await self._session_xhr_json(
                    temp_session_id,
                    "POST",
                    path,
                    form_data=form_data,
                    timeout=timeout,
                )
                return _parse_uncollect_response(status, body, err)
            except Exception as ex:
                return False, -1, f"cdp_error:{type(ex).__name__}"
            finally:
                if self._cdp is not None and not self._cdp.is_closed:
                    try:
                        if created_temp and temp_target_id:
                            await self._cdp.send("Target.closeTarget", {"targetId": temp_target_id}, timeout=4.0)
                        elif temp_session_id:
                            await self._cdp.send(
                                "Target.detachFromTarget",
                                {"sessionId": temp_session_id},
                                timeout=4.0,
                            )
                    except Exception:
                        pass

    async def uncollect_via_active_cdp(
        self,
        aweme_id: str,
        *,
        aweme_type: int = 0,
        uid: str = "",
        timeout: float = 15.0,
    ) -> tuple[bool, int, str]:
        """复用爬虫子进程现有 CDP 连接执行取消收藏。"""
        q_params: dict[str, Any] = {"device_platform": "webapp", "aid": "6383"}
        if uid:
            q_params["uid"] = uid
        path = f"/aweme/v1/web/aweme/collect/?{urlencode(q_params)}"
        form_data = {"action": "0", "aweme_id": str(aweme_id), "aweme_type": str(int(aweme_type or 0))}
        return await self._post_via_active_cdp(path, form_data=form_data, timeout=timeout)

    async def move_collect_via_active_cdp(
        self,
        aweme_id: str,
        *,
        to_collects_id: str,
        to_collects_name: str,
        from_collects_id: str = "",
        timeout: float = 15.0,
    ) -> tuple[bool, int, str]:
        """复用爬虫子进程现有 CDP 连接执行移入目标收藏夹。"""
        q_params: dict[str, Any] = {
            "device_platform": "webapp",
            "aid": "6383",
            "collects_name": str(to_collects_name or to_collects_id),
            "item_ids": str(aweme_id),
            "item_type": "2",
            "move_collects_list": str(to_collects_id),
            "to_collects_id": str(to_collects_id),
            "update_collects_sort": "true",
        }
        if from_collects_id and str(from_collects_id) != str(to_collects_id):
            q_params["from_collects_id"] = str(from_collects_id)
        path = f"/aweme/v1/web/collects/video/move/?{urlencode(q_params)}"
        return await self._post_via_active_cdp(path, timeout=timeout)
