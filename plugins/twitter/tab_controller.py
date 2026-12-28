"""
Twitter / X 爬虫标签页主控器 (plugins/twitter/tab_controller.py)。

组合 CDP 抓包/省流拦截 (`tab_cdp`)、导航/DOM 巡检 (`tab_dom`)、拟人滚动/回拉 (`tab_scroll`)
与时间线消费状态机 (`tab_listener` / `tab_recovery`)，对外保持原有 `XTab` 完整接口兼容。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, AsyncGenerator

try:
    from .cdp_client import CDPClient, CDPError, _TabHandle
    from .graphql_parser import CapturedPacket, Media
    from .tab_cdp import (
        _BLOCKED_MEDIA_URLS,
        _STUB_IMAGE_URL_PATTERNS,
        _TRANSPARENT_1X1_PNG_B64,
        _TabCDPMixin,
    )
    from .tab_dom import _TabDOMMixin
    from .tab_listener import run_listening_loop
    from .tab_scroll import _TabScrollMixin
except ImportError:
    from cdp_client import CDPClient, CDPError, _TabHandle
    from graphql_parser import CapturedPacket, Media
    from tab_cdp import (
        _BLOCKED_MEDIA_URLS,
        _STUB_IMAGE_URL_PATTERNS,
        _TRANSPARENT_1X1_PNG_B64,
        _TabCDPMixin,
    )
    from tab_dom import _TabDOMMixin
    from tab_listener import run_listening_loop
    from tab_scroll import _TabScrollMixin

__all__ = [
    "XTab",
    "_BLOCKED_MEDIA_URLS",
    "_STUB_IMAGE_URL_PATTERNS",
    "_TRANSPARENT_1X1_PNG_B64",
]


class XTab(_TabCDPMixin, _TabDOMMixin, _TabScrollMixin):
    def __init__(self, cdp: CDPClient, handle: _TabHandle, pool: Any):
        self._cdp = cdp
        self._handle = handle
        self._pool = pool
        self._closed = False
        self._broken = False

        self._listening = False
        self._listen_epoch = 0
        self._fetch_enabled = False
        self._fetch_tasks: set[asyncio.Task] = set()
        self.stubbed_image_count = 0
        self._patterns: list[re.Pattern] = []
        self._inflight_requests: dict[str, dict[str, Any]] = {}
        self._matched_requests: dict[str, dict[str, Any]] = {}
        self._fetching_bodies: dict[str, float] = {}
        self._profile_requests: set[str] = set()
        self._extra_headers: dict[str, dict[str, str]] = {}
        self._packet_queue: asyncio.Queue[CapturedPacket] = asyncio.Queue()
        self._body_tasks: set[asyncio.Task] = set()

        # 从 UserByScreenName 自动捕获的目标用户真实显示名与完整无损档案
        self._expected_screen_name: str | None = None
        self.profile_name: str | None = None
        self.profile_data: dict[str, Any] | None = None
        self.profile_unavailable: bool = False
        self.profile_rate_limited: dict[str, str] | None = None
        self.profile_ready: asyncio.Event = asyncio.Event()

        self._cdp.register_session(self._handle.session_id, self._on_cdp_event)

    @property
    def session_id(self) -> str:
        return self._handle.session_id

    async def listen(self, target, screen_name: str | None = None) -> None:
        if isinstance(target, str):
            targets = [target]
        else:
            targets = list(target)
        self._listen_epoch += 1
        self._patterns = [re.compile(t) for t in targets]
        self._expected_screen_name = screen_name
        self.profile_name = None
        self.profile_data = None
        self.profile_unavailable = False
        self.profile_rate_limited = None
        self.profile_ready.clear()
        self._inflight_requests.clear()
        self._matched_requests.clear()
        self._fetching_bodies.clear()
        self._profile_requests.clear()
        self._extra_headers.clear()
        while not self._packet_queue.empty():
            try:
                self._packet_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._listening = True

    def pause_listening(self) -> None:
        """提前停止当前页面监听并清空残余队列（用于增量命中停止后立即止损，避免后续预取串包）。"""
        self._listening = False
        self._listen_epoch += 1
        self._inflight_requests.clear()
        self._matched_requests.clear()
        self._extra_headers.clear()
        while not self._packet_queue.empty():
            try:
                self._packet_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def _wait_packets(self, wait_timeout: float) -> list[CapturedPacket]:
        """纯异步事件等待：首个数据包到达即刻唤醒（0ms 轮询），再顺手排空同批到达的包"""
        try:
            first = await asyncio.wait_for(self._packet_queue.get(), timeout=wait_timeout)
        except asyncio.TimeoutError:
            return []

        packets = [first]
        # 稍微让出一次调度收集紧随到达的同批包
        await asyncio.sleep(0.02)
        while not self._packet_queue.empty():
            try:
                packets.append(self._packet_queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return packets

    async def listening(
        self,
        max_pages: int | None = None,
        owner: str = "XTab",
    ) -> AsyncGenerator[list[Media], None]:
        async for batch in run_listening_loop(self, max_pages=max_pages, owner=owner):
            yield batch

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._listening = False
        if self._fetch_enabled and not self._cdp.is_closed:
            self._fetch_enabled = False
            try:
                await self._cdp.send("Fetch.disable", session_id=self.session_id, timeout=3.0)
            except Exception:
                pass
        self._cdp.unregister_session(self._handle.session_id)
        for task in list(self._fetch_tasks):
            if not task.done():
                task.cancel()
        self._fetch_tasks.clear()
        for task in list(self._body_tasks):
            if not task.done():
                task.cancel()
        self._body_tasks.clear()
        self._inflight_requests.clear()
        self._matched_requests.clear()
        self._fetching_bodies.clear()
        self._extra_headers.clear()
        # 正常释放标签页时保持驻留在 x.com SPA 内（不跳回 about:blank），消除下一位画师冷启动整站 GraphQL 请求风暴；
        # broken=True 时直接交由 release_tab 关闭目标标签页，不再额外跳转 about:blank。
        await self._pool.release_tab(self._handle, broken=self._broken)
