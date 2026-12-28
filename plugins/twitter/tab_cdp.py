"""
Twitter / X 标签页 CDP 网络抓包、Fetch 1×1 图片省流拦截与响应体读取混入 (plugins/twitter/tab_cdp.py)。
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any

from core.creeper import logger
from utils import try_paths

try:
    from .cdp_client import _USER_BY_SCREEN_NAME_RE
    from .graphql_parser import CapturedPacket, _parse_user_profile_dict
except ImportError:
    from cdp_client import _USER_BY_SCREEN_NAME_RE
    from graphql_parser import CapturedPacket, _parse_user_profile_dict

# 仅在当前爬虫标签页屏蔽自动预加载的大体积视频流
_BLOCKED_MEDIA_URLS = [
    "*://video.twimg.com/*",
]

# 屏蔽与媒体抓取无关的旁路推荐/侧边栏/Highlights/遥测请求，减少额外 GraphQL 消耗
_BLOCKED_NOISE_URLS = [
    "*://*/i/api/1.1/jot/client_event.json*",
    "*://*/i/api/graphql/*/ExploreSidebar*",
    "*://*/i/api/graphql/*/SidebarUserRecommendations*",
    "*://*/i/api/graphql/*/ConnectTabTimeline*",
    "*://*/i/api/graphql/*/UserHighlightsTweets*",
    "*://*/i/api/graphql/*/NotificationsTimeline*",
    "*://*/graphql/*/exploreSidebarQuery*",
    "*://*/graphql/*/whoToFollowListQuery*",
    "*://*/graphql/*/grokTabEducationQuery*",
    "*://*/graphql/*/grokAccountJwtQuery*",
]

# 单标签页 CDP Fetch 拦截图片流并本地秒回 68 字节 1×1 透明 PNG（0 网络图片流量且不触发 X 布局卡顿）
_STUB_IMAGE_URL_PATTERNS = [
    "*://pbs.twimg.com/media/*",
]
_TRANSPARENT_1X1_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAAC0lEQVQI12NgAAIAAAUAAeImBZsAAAAASUVORK5CYII="
)


class _TabCDPMixin:
    @property
    def has_packets(self) -> bool:
        return not self._packet_queue.empty()

    def oldest_inflight_age(self, max_age: float = 120.0) -> float | None:
        """返回当前最久未完成的匹配 GraphQL 请求已等待秒数，若无在途请求则返回 None"""
        now = time.monotonic()
        oldest: float | None = None

        for store in (self._inflight_requests, self._matched_requests):
            stale_ids = []
            for req_id, meta in store.items():
                age = now - float(meta.get("started_at", now))
                if age > max_age:
                    stale_ids.append(req_id)
                elif oldest is None or age > oldest:
                    oldest = age
            for req_id in stale_ids:
                store.pop(req_id, None)

        stale_bodies = []
        for req_id, started_at in self._fetching_bodies.items():
            age = now - started_at
            if age > max_age:
                stale_bodies.append(req_id)
            elif oldest is None or age > oldest:
                oldest = age
        for req_id in stale_bodies:
            self._fetching_bodies.pop(req_id, None)

        return oldest

    @property
    def has_inflight_request(self) -> bool:
        return self.oldest_inflight_age() is not None

    def _on_cdp_event(self, method: str, params: dict) -> None:
        # Fetch.requestPaused 必须在监听判断之前处理，否则标签页内未开启/暂停监听时的图片请求会被永久挂起
        if method == "Fetch.requestPaused":
            if self._closed:
                return
            task = asyncio.create_task(self._handle_fetch_paused(params))
            self._fetch_tasks.add(task)
            task.add_done_callback(self._fetch_tasks.discard)
            return

        if not self._listening:
            return

        if method == "Network.requestWillBeSent":
            self._on_request_will_be_sent(params)
        elif method == "Network.responseReceivedExtraInfo":
            self._on_response_extra_info(params)
        elif method == "Network.responseReceived":
            self._on_response_received(params)
        elif method == "Network.loadingFinished":
            self._on_loading_finished(params)
        elif method == "Network.loadingFailed":
            self._on_loading_failed(params)

    def _on_request_will_be_sent(self, params: dict) -> None:
        req_id = params.get("requestId")
        req = params.get("request") or {}
        url = req.get("url", "")
        http_method = str(req.get("method", "GET")).upper()
        res_type = params.get("type")
        if not req_id or not url or http_method == "OPTIONS" or res_type == "Preflight":
            return
        if any(p.search(url) for p in self._patterns):
            self._inflight_requests[req_id] = {
                "url": url,
                "started_at": time.monotonic(),
            }

    def _on_response_extra_info(self, params: dict) -> None:
        req_id = params.get("requestId")
        raw_headers = params.get("headers") or {}
        if req_id and isinstance(raw_headers, dict):
            lowered = {str(k).lower(): str(v) for k, v in raw_headers.items()}
            has_rl = any(k.startswith("x-rate-limit-") for k in lowered)
            if req_id in self._matched_requests:
                meta = self._matched_requests[req_id]
                meta["headers"].update(lowered)
                if has_rl:
                    self._pool.record_rate_limit(meta["url"], meta["headers"], meta.get("status"))
                return
            profile_rl_meta = getattr(self, "_profile_rl_meta", None)
            if isinstance(profile_rl_meta, dict) and req_id in profile_rl_meta:
                pmeta = profile_rl_meta[req_id]
                pmeta["headers"].update(lowered)
                if pmeta.get("status") == 429:
                    self.profile_rate_limited = pmeta["headers"]
                if has_rl:
                    self._pool.record_rate_limit(pmeta["url"], pmeta["headers"], pmeta.get("status"))
                return
            if len(self._extra_headers) > 256:
                self._extra_headers.clear()
            self._extra_headers[req_id] = lowered

    def _on_response_received(self, params: dict) -> None:
        req_id = params.get("requestId")
        resp = params.get("response") or {}
        url = resp.get("url", "")
        status = resp.get("status")
        res_type = params.get("type")
        if not req_id or not url:
            return
        if res_type == "Preflight" or status == 204:
            self._inflight_requests.pop(req_id, None)
            self._extra_headers.pop(req_id, None)
            return
        is_profile_ep = bool(_USER_BY_SCREEN_NAME_RE.search(url))
        is_timeline_ep = any(p.search(url) for p in self._patterns)
        if is_profile_ep or is_timeline_ep:
            headers = {str(k).lower(): str(v) for k, v in (resp.get("headers") or {}).items()}
            extra = self._extra_headers.pop(req_id, None)
            if extra:
                for k, v in extra.items():
                    headers.setdefault(k, v)
            self._pool.record_rate_limit(url, headers, status)

            if is_profile_ep:
                self._inflight_requests.pop(req_id, None)
                profile_rl_meta = getattr(self, "_profile_rl_meta", None)
                if not isinstance(profile_rl_meta, dict):
                    profile_rl_meta = {}
                    self._profile_rl_meta = profile_rl_meta
                if len(profile_rl_meta) > 64:
                    profile_rl_meta.clear()
                profile_rl_meta[req_id] = {
                    "url": url,
                    "status": status,
                    "headers": headers,
                }
                if status == 200:
                    self._profile_requests.add(req_id)
                elif status == 429:
                    self.profile_rate_limited = headers
                    self.profile_ready.set()
                return

            inflight = self._inflight_requests.pop(req_id, None)
            self._matched_requests[req_id] = {
                "url": url,
                "status": status,
                "headers": headers,
                "started_at": inflight["started_at"] if inflight else time.monotonic(),
            }
        else:
            self._inflight_requests.pop(req_id, None)
            self._extra_headers.pop(req_id, None)

    def _on_loading_finished(self, params: dict) -> None:
        req_id = params.get("requestId")
        if req_id:
            self._inflight_requests.pop(req_id, None)
        if req_id and req_id in self._profile_requests:
            self._profile_requests.discard(req_id)
            task = asyncio.create_task(self._fetch_profile_name(req_id))
            self._body_tasks.add(task)
            task.add_done_callback(self._body_tasks.discard)
            return
        meta = self._matched_requests.pop(req_id, None) if req_id else None
        if meta is not None and req_id:
            epoch = self._listen_epoch
            self._fetching_bodies[req_id] = float(meta.get("started_at", time.monotonic()))
            task = asyncio.create_task(self._fetch_body_and_enqueue(req_id, meta, epoch))
            self._body_tasks.add(task)
            task.add_done_callback(self._body_tasks.discard)

    def _on_loading_failed(self, params: dict) -> None:
        req_id = params.get("requestId")
        if req_id:
            self._profile_requests.discard(req_id)
        meta = self._matched_requests.pop(req_id, None) if req_id else None
        inflight = self._inflight_requests.pop(req_id, None) if req_id else None
        self._extra_headers.pop(req_id, None)
        target_meta = meta or inflight
        if target_meta is None:
            return
        status = target_meta.get("status")
        canceled = bool(params.get("canceled"))
        error_text = str(params.get("errorText") or "loadingFailed")
        if status in (401, 403, 429):
            self._packet_queue.put_nowait(
                CapturedPacket(
                    url=target_meta["url"],
                    status=status,
                    headers=target_meta.get("headers") or {},
                    body=None,
                    error=error_text,
                )
            )
        elif not canceled:
            self._packet_queue.put_nowait(
                CapturedPacket(
                    url=target_meta["url"],
                    status=status if status is not None else 0,
                    headers=target_meta.get("headers") or {},
                    body=None,
                    error=error_text,
                )
            )

    async def _fetch_profile_name(self, request_id: str) -> None:
        try:
            res = await self._cdp.send(
                "Network.getResponseBody",
                {"requestId": request_id},
                session_id=self.session_id,
                timeout=10.0,
            )
            raw_body = res.get("body", "")
            if res.get("base64Encoded"):
                raw_body = base64.b64decode(raw_body).decode("utf-8", errors="ignore")
            data = json.loads(raw_body)
            user_res = try_paths(
                data,
                ("data", "user", "result"),
                ("data", "user_result_by_screen_name", "result"),
                ("data", "user_result_by_rest_id", "result"),
            )
            if not isinstance(user_res, dict):
                return
            if user_res.get("__typename") == "UserUnavailable":
                self.profile_unavailable = True
                self.profile_ready.set()
                return
            parsed_prof = _parse_user_profile_dict(user_res)
            screen_name = (
                parsed_prof["handle"]
                if parsed_prof
                else try_paths(user_res, ("core", "screen_name"), ("legacy", "screen_name"))
            )
            raw_display_name = try_paths(user_res, ("core", "name"), ("legacy", "name"))
            display_name = (
                raw_display_name
                if isinstance(raw_display_name, str) and raw_display_name.strip()
                else (parsed_prof["display_name"] if parsed_prof else None)
            )
            if (
                self._expected_screen_name
                and isinstance(screen_name, str)
                and screen_name
                and screen_name.lower() != self._expected_screen_name.lower()
            ):
                return
            new_is_rich = False
            if parsed_prof:
                # X 新版可能并发返回两次 UserByScreenName（一次轻量 stub + 一次完整档案），禁止轻量包覆盖完整档案
                existing = self.profile_data if isinstance(self.profile_data, dict) else None
                new_is_rich = bool(
                    parsed_prof.get("avatar_url")
                    or parsed_prof.get("banner_url")
                    or parsed_prof.get("followers_count")
                    or (raw_display_name and str(raw_display_name).strip())
                )
                old_is_rich = bool(
                    existing
                    and (
                        existing.get("avatar_url")
                        or existing.get("banner_url")
                        or existing.get("followers_count")
                    )
                )
                if not existing or new_is_rich or not old_is_rich:
                    self.profile_data = parsed_prof
            if isinstance(raw_display_name, str) and raw_display_name.strip():
                self.profile_name = raw_display_name.strip()
            elif not self.profile_name and isinstance(display_name, str) and display_name.strip():
                self.profile_name = display_name.strip()
            # 轻量 stub 先到时不提前触发 profile_ready，留出 1s 窗口等待并发的完整 UserByScreenName 到达
            if new_is_rich or not parsed_prof:
                self.profile_ready.set()
        except Exception as ex:
            logger.debug("XTab", "profile", f"解析 UserByScreenName 失败(忽略): {ex}")

    async def _fetch_body_and_enqueue(
        self, request_id: str, meta: dict[str, Any], epoch: int
    ) -> None:
        body: Any = None
        fetch_error: str | None = None
        try:
            if meta.get("status") == 200:
                try:
                    res = await self._cdp.send(
                        "Network.getResponseBody",
                        {"requestId": request_id},
                        session_id=self.session_id,
                        timeout=15.0,
                    )
                    raw_body = res.get("body", "")
                    if res.get("base64Encoded"):
                        raw_bytes = base64.b64decode(raw_body)
                        try:
                            body = json.loads(raw_bytes.decode("utf-8", errors="ignore"))
                        except Exception:
                            body = raw_bytes
                    else:
                        try:
                            body = json.loads(raw_body)
                        except Exception:
                            body = raw_body
                except Exception as ex:
                    fetch_error = f"getResponseBody 失败: {ex}"
                    logger.debug("XTab", "getResponseBody", f"读取响应体失败({meta.get('url')}): {ex}")

            if self._listening and not self._closed and epoch == self._listen_epoch:
                self._packet_queue.put_nowait(
                    CapturedPacket(
                        url=meta["url"],
                        status=meta["status"],
                        headers=meta["headers"],
                        body=body,
                        error=fetch_error,
                    )
                )
        finally:
            self._fetching_bodies.pop(request_id, None)

    async def _handle_fetch_paused(self, params: dict) -> None:
        """对 pbs.twimg.com/media/* 本地秒回 1×1 透明 PNG，避免浏览器重复下载图片流量且不破坏 X 瀑布流触发"""
        req_id = params.get("requestId")
        if not req_id or self._closed or self._cdp.is_closed:
            return
        req = params.get("request") or {}
        url = str(req.get("url") or "")
        http_method = str(req.get("method") or "GET").upper()
        try:
            if http_method == "GET" and "pbs.twimg.com/media/" in url:
                await self._cdp.send(
                    "Fetch.fulfillRequest",
                    {
                        "requestId": req_id,
                        "responseCode": 200,
                        "responsePhrase": "OK",
                        "responseHeaders": [
                            {"name": "Content-Type", "value": "image/png"},
                            {"name": "Access-Control-Allow-Origin", "value": "*"},
                            {"name": "Cache-Control", "value": "public, max-age=31536000"},
                        ],
                        "body": _TRANSPARENT_1X1_PNG_B64,
                    },
                    session_id=self.session_id,
                    timeout=5.0,
                )
                self.stubbed_image_count += 1
            else:
                await self._cdp.send(
                    "Fetch.continueRequest",
                    {"requestId": req_id},
                    session_id=self.session_id,
                    timeout=5.0,
                )
        except Exception:
            # 页面切换或关闭时偶发 Invalid InterceptionId，安全忽略
            pass

    async def configure_media_blocking(
        self, enable: bool = True, *, stub_images: bool | None = None
    ) -> None:
        """
        单标签页隔离的省流策略（不影响浏览器内其他任何标签页）：
        - enable=True: 通过 Network.setBlockedURLs 屏蔽视频流 (*://video.twimg.com/*)
        - stub_images=True: 通过 Fetch.enable 拦截 *://pbs.twimg.com/media/* 并从本地内存秒回 1×1 透明 PNG
        """
        try:
            urls = list(_BLOCKED_NOISE_URLS)
            if enable:
                urls.extend(_BLOCKED_MEDIA_URLS)
            await self._cdp.send(
                "Network.setBlockedURLs",
                {"urls": urls},
                session_id=self.session_id,
                timeout=10.0,
            )
        except Exception as ex:
            logger.debug("XTab", "media_block", f"设置标签页视频屏蔽失败(忽略): {ex}")

        if stub_images is None:
            return

        if stub_images and not self._fetch_enabled:
            try:
                await self._cdp.send(
                    "Fetch.enable",
                    {
                        "patterns": [
                            {"urlPattern": pat, "requestStage": "Request"}
                            for pat in _STUB_IMAGE_URL_PATTERNS
                        ]
                    },
                    session_id=self.session_id,
                    timeout=10.0,
                )
                self._fetch_enabled = True
            except Exception as ex:
                logger.debug("XTab", "fetch_stub", f"开启单标签页 1×1 图片占位拦截失败(忽略): {ex}")
        elif not stub_images and self._fetch_enabled:
            self._fetch_enabled = False
            try:
                await self._cdp.send("Fetch.disable", session_id=self.session_id, timeout=5.0)
            except Exception:
                pass
