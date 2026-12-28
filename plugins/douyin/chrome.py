"""抖音 Chrome 标签页池管理 (plugins/douyin/chrome.py)。"""

from __future__ import annotations

import asyncio
import random
import time

from core.chrome_profiles import (
    open_blank_tab_in_context,
    resolve_target_browser_context,
    sanitize_chrome_profile_dir,
)
from core.creeper import logger

try:
    from . import config
    from .cdp_client import CDPClient, _TabHandle
    from .chrome_rpc import (
        _DOUYIN_FAV_PAGE_URL,
        _DouyinChromeRpcMixin,
        _build_page_xhr_js,
        _parse_uncollect_response,
        _parse_xhr_eval_result,
    )
    from .tab_controller import DouyinTab
except ImportError:
    import config
    from cdp_client import CDPClient, _TabHandle
    from chrome_rpc import (
        _DOUYIN_FAV_PAGE_URL,
        _DouyinChromeRpcMixin,
        _build_page_xhr_js,
        _parse_uncollect_response,
        _parse_xhr_eval_result,
    )
    from tab_controller import DouyinTab

__all__ = [
    "_DOUYIN_FAV_PAGE_URL",
    "_DouyinChrome",
    "_build_page_xhr_js",
    "_parse_uncollect_response",
    "_parse_xhr_eval_result",
    "chrome",
]


class _DouyinChrome(_DouyinChromeRpcMixin):
    """惰性连接 + 协程安全标签页池（仅在主动运行爬虫时连接 Chrome 9222）。"""

    def __init__(self) -> None:
        self._cdp: CDPClient | None = None
        self._pool: asyncio.Queue[tuple[_TabHandle, float]] | None = None
        self._tab_sem: asyncio.Semaphore | None = None
        self._max_tabs: int = 2
        self._managed_tabs: list[_TabHandle] = []
        self._init_lock: asyncio.Lock | None = None
        self._uncollect_lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._targets_switched: int = 0
        self._closing: bool = False
        self._target_bc: str = ""
        self._target_profile: str = ""
        self._reusable_probe_target_id: str = ""

    def _ensure_loop_primitives(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop = loop
            self._init_lock = asyncio.Lock()
            self._uncollect_lock = asyncio.Lock()
            self._pool = None
            self._tab_sem = None
            self._managed_tabs = []
            self._cdp = None
            self._closing = False
            self._target_bc = ""
            self._target_profile = ""
            self._reusable_probe_target_id = ""

    async def _create_tab_handle(self) -> _TabHandle:
        assert self._cdp is not None
        reused_probe = False
        if self._target_bc:
            if self._reusable_probe_target_id:
                target_id = self._reusable_probe_target_id
                self._reusable_probe_target_id = ""
                reused_probe = True
            else:
                try:
                    target_id = await open_blank_tab_in_context(
                        self._cdp.send,
                        target_bc=self._target_bc,
                    )
                except RuntimeError:
                    if not self._target_profile:
                        raise
                    match = await resolve_target_browser_context(
                        self._cdp.send,
                        ws_url=self._cdp.ws_url,
                        target_profile=self._target_profile,
                        keep_probe_tab=True,
                    )
                    self._target_bc = match.browser_context_id
                    if match.reusable_target_id:
                        target_id = match.reusable_target_id
                        reused_probe = True
                    else:
                        target_id = await open_blank_tab_in_context(
                            self._cdp.send,
                            target_bc=self._target_bc,
                            page_targets=match.page_targets,
                        )
        else:
            created = await self._cdp.send("Target.createTarget", {"url": "about:blank"})
            target_id = created["targetId"]

        attached = await self._cdp.send(
            "Target.attachToTarget",
            {"targetId": target_id, "flatten": True},
        )
        session_id = attached["sessionId"]
        await self._cdp.send("Page.enable", session_id=session_id)
        await self._cdp.send("Runtime.enable", session_id=session_id)
        await self._cdp.send(
            "Network.enable",
            {
                "maxTotalBufferSize": 64 * 1024 * 1024,
                "maxResourceBufferSize": 16 * 1024 * 1024,
            },
            session_id=session_id,
        )
        if reused_probe:
            try:
                await self._cdp.send("Page.navigate", {"url": "about:blank"}, session_id=session_id, timeout=5.0)
            except Exception:
                pass
        try:
            await self._cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True}, session_id=session_id)
        except Exception:
            pass
        return _TabHandle(target_id=target_id, session_id=session_id)

    async def connect(self) -> None:
        self._ensure_loop_primitives()
        assert self._init_lock is not None
        async with self._init_lock:
            if self._closing:
                raise ConnectionError("DouyinChrome 正在关闭")
            if (
                self._pool is not None
                and self._tab_sem is not None
                and self._cdp is not None
                and not self._cdp.is_closed
            ):
                return
            addr = getattr(config, "chrome_debug_addr", "127.0.0.1:9222")
            max_tabs = max(1, int(getattr(config, "chrome_max_tabs", 2)))

            reuse_cdp = False
            if self._cdp is not None and not self._cdp.is_closed:
                try:
                    await self._cdp.send("Browser.getVersion", timeout=5.0)
                    reuse_cdp = True
                except Exception:
                    try:
                        await self._cdp.aclose()
                    except Exception:
                        pass
                    self._cdp = None

            if not reuse_cdp:
                self._cdp = await CDPClient.connect(addr)

            target_profile = sanitize_chrome_profile_dir(getattr(config, "chrome_profile", ""))
            self._target_profile = target_profile
            self._target_bc = ""
            self._reusable_probe_target_id = ""
            if target_profile:
                match = await resolve_target_browser_context(
                    self._cdp.send,
                    ws_url=self._cdp.ws_url,
                    target_profile=target_profile,
                    keep_probe_tab=True,
                )
                self._target_bc = match.browser_context_id
                self._reusable_probe_target_id = match.reusable_target_id

            # 仅初始化并发上限与空闲队列，标签页改为 get_tab() 按需懒创建，避免预建多余 about:blank
            self._max_tabs = max_tabs
            self._pool = asyncio.Queue()
            self._tab_sem = asyncio.Semaphore(max_tabs)
            self._managed_tabs = []
            profile_part = f" [{target_profile}]" if target_profile else ""
            logger.info(
                "DouyinChrome",
                "connect",
                f"已{'复用' if reuse_cdp else '连接'} Chrome ({addr}{profile_part})，标签页池上限: {max_tabs}（按需创建）",
            )

    async def get_tab(self) -> DouyinTab:
        await self.connect()
        assert self._pool is not None and self._tab_sem is not None and self._cdp is not None
        await self._tab_sem.acquire()
        handle: _TabHandle | None = None
        last_used = 0.0
        try:
            try:
                handle, last_used = self._pool.get_nowait()
            except asyncio.QueueEmpty:
                handle = await self._create_tab_handle()
                self._managed_tabs.append(handle)
                last_used = 0.0
            else:
                alive = True
                try:
                    await self._cdp.send(
                        "Runtime.evaluate",
                        {"expression": "1", "returnByValue": True},
                        session_id=handle.session_id,
                        timeout=5.0,
                    )
                except Exception:
                    alive = False

                if not alive and not self._cdp.is_closed:
                    logger.warning("DouyinChrome", "get_tab", "检测到标签页已失效，正在重新创建...")
                    if handle in self._managed_tabs:
                        self._managed_tabs.remove(handle)
                    handle = await self._create_tab_handle()
                    self._managed_tabs.append(handle)
                    last_used = 0.0

            switch_delay = float(getattr(config, "tab_switch_delay", 6.0))
            if last_used > 0:
                self._targets_switched += 1
                target_wait = switch_delay * random.uniform(0.85, 1.35) if switch_delay > 0 else 0.0
                rest_every = max(0, int(getattr(config, "artist_rest_every", 10)))
                if rest_every > 0 and self._targets_switched % rest_every == 0:
                    r_min = float(getattr(config, "artist_rest_min", 12.0))
                    r_max = max(r_min, float(getattr(config, "artist_rest_max", 22.0)))
                    target_wait = max(target_wait, random.uniform(r_min, r_max))
                    logger.info(
                        "DouyinChrome",
                        "pacing",
                        f"已连续切换 {self._targets_switched} 个目标，执行拟人中场休息 {target_wait:.1f}s...",
                    )
                remaining = target_wait - (time.monotonic() - last_used)
                if remaining > 0:
                    await asyncio.sleep(remaining)

            return DouyinTab(self._cdp, handle)
        except BaseException:
            if handle is not None and handle in self._managed_tabs and self._pool is not None:
                self._pool.put_nowait((handle, last_used))
            if self._tab_sem is not None:
                self._tab_sem.release()
            raise

    async def release_tab(self, tab: DouyinTab) -> None:
        if self._pool is None or self._tab_sem is None:
            return
        handle = tab.handle
        try:
            await tab.cleanup()
            if tab.broken:
                if self._cdp is not None and not self._cdp.is_closed:
                    try:
                        await self._cdp.send("Target.closeTarget", {"targetId": handle.target_id}, timeout=5.0)
                    except Exception:
                        pass
                if handle in self._managed_tabs:
                    self._managed_tabs.remove(handle)
                return
            self._pool.put_nowait((handle, time.monotonic()))
        finally:
            self._tab_sem.release()

    async def close_all(self) -> None:
        self._closing = True
        try:
            if self._cdp is not None and not self._cdp.is_closed:
                if self._reusable_probe_target_id:
                    try:
                        await self._cdp.send(
                            "Target.closeTarget",
                            {"targetId": self._reusable_probe_target_id},
                            timeout=4.0,
                        )
                    except Exception:
                        pass
                for handle in list(self._managed_tabs):
                    try:
                        await self._cdp.send("Target.closeTarget", {"targetId": handle.target_id}, timeout=4.0)
                    except Exception:
                        pass
                try:
                    await self._cdp.aclose()
                except Exception:
                    pass
            self._managed_tabs = []
            self._pool = None
            self._tab_sem = None
            self._cdp = None
            self._target_bc = ""
            self._target_profile = ""
            self._reusable_probe_target_id = ""
        finally:
            self._closing = False


chrome = _DouyinChrome()
