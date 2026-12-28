from __future__ import annotations
import asyncio
import time
from typing import Any, Callable
import config
from core.chrome_profiles import (
    extract_cookies_from_context,
    open_blank_tab_in_context,
    resolve_target_browser_context,
    sanitize_chrome_profile_dir,
)
from core.cookie_sync import (
    filter_and_dedupe_cookies,
    format_cookie_header,
)
try:
    from .core_hooks import inspect_twitter_cookies
except ImportError:
    from core_hooks import inspect_twitter_cookies
from core.creeper import logger
try:
    from .cdp_client import CDPClient, CDPError, _TabHandle
    from .graphql_parser import (
        CapturedPacket,
        Media,
        PacketResult,
        _extract_best_video_url,
        _extract_best_video_variant,
        _extract_media_dimensions,
        _format_image_url,
        _parseMedia,
        _parsePocket,
        _parsePocketDetail,
        _parse_twitter_created_at,
        _parse_user_profile_dict,
        _unwrap_tweet_result,
    )
    from .rate_pacing import ArtistSwitchPacer, TwitterQuotaTracker
    from .tab_controller import XTab
except ImportError:
    from cdp_client import CDPClient, CDPError, _TabHandle
    from graphql_parser import (
        CapturedPacket,
        Media,
        PacketResult,
        _extract_best_video_url,
        _extract_best_video_variant,
        _extract_media_dimensions,
        _format_image_url,
        _parseMedia,
        _parsePocket,
        _parsePocketDetail,
        _parse_twitter_created_at,
        _parse_user_profile_dict,
        _unwrap_tweet_result,
    )
    from rate_pacing import ArtistSwitchPacer, TwitterQuotaTracker
    from tab_controller import XTab

class _Chrome:
    """
    惰性连接 + 协程安全标签页池（基于原生 asyncio CDP 客户端）：
    - 彻底消除多爬虫抢占同一标签页的竞态 Bug
    - 原生兼容 Chrome 136~158+ 的 chrome://inspect/#remote-debugging 与传统 --remote-debugging-port
    - 移除原先硬编码的 60 秒无意义等待，改为可配置的短冷却（默认 2 秒）
    - 支持配置标签页池上限（config.chrome_max_tabs）
    """

    def __init__(self):
        self._cdp: CDPClient | None = None
        self._pool: asyncio.Queue[tuple[_TabHandle, float]] | None = None
        self._tab_sem: asyncio.Semaphore | None = None
        self._max_tabs: int = 1
        self._managed_tabs: list[_TabHandle] = []
        self._init_lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._quota_tracker = TwitterQuotaTracker()
        self._switch_pacer = ArtistSwitchPacer(self._quota_tracker)
        self._cookies_synced_in_run: bool = False
        self._target_bc: str = ""
        self._target_profile: str = ""
        self._reusable_probe_target_id: str = ""

    def record_rate_limit(self, url: str, headers: dict[str, str], status: int | None) -> None:
        """跨画师全局记录 X GraphQL 各接口剩余配额与重置时间，提前平摊请求速率防 429。"""
        self._quota_tracker.record_rate_limit(url, headers, status)

    def compute_adaptive_switch_wait(self, base_delay: float) -> tuple[float, str]:
        """结合全局剩余配额动态计算切换到下一位画师前的最优等待秒数。"""
        max_rl_wait = float(getattr(config, "max_rate_limit_wait", 900.0))
        return self._quota_tracker.compute_adaptive_switch_wait(base_delay, max_rl_wait=max_rl_wait)

    def compute_page_pace(
        self, headers: dict[str, str], base_scroll_delay: float, *, max_rl_wait: float | None = None
    ) -> tuple[float, float, str]:
        """供时间线翻页状态机复用的全窗口比例平滑控速计算。"""
        rl_cap = float(getattr(config, "max_rate_limit_wait", 900.0)) if max_rl_wait is None else float(max_rl_wait)
        return self._quota_tracker.compute_page_pace(headers, base_scroll_delay, max_rl_wait=rl_cap)

    def _ensure_loop_primitives(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop = loop
            self._init_lock = asyncio.Lock()
            self._pool = None
            self._tab_sem = None
            self._managed_tabs = []
            self._cdp = None
            self._cookies_synced_in_run = False
            self._target_bc = ""
            self._target_profile = ""
            self._reusable_probe_target_id = ""
            self._switch_pacer.reset()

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
            if (
                self._pool is not None
                and self._tab_sem is not None
                and self._cdp is not None
                and not self._cdp.is_closed
            ):
                return
            addr = getattr(config, "chrome_debug_addr", "127.0.0.1:9222")
            max_tabs = max(1, int(getattr(config, "chrome_max_tabs", 1)))

            # 若已有存活的 CDP 连接，先探活复用，避免 Chrome 158 重复弹出授权提示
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
                "Chrome",
                "connect",
                f"已{'复用' if reuse_cdp else '连接'} Chrome ({addr}{profile_part})，标签页池上限: {max_tabs}（按需创建）",
            )

    async def get_tab(self) -> XTab:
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
                # 校验复用的空闲标签页是否仍存活，异常则自动重建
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
                    logger.warning("Chrome", "get_tab", "检测到标签页已失效，正在重新创建...")
                    if handle in self._managed_tabs:
                        self._managed_tabs.remove(handle)
                    handle = await self._create_tab_handle()
                    self._managed_tabs.append(handle)
                    last_used = 0.0

            # 全局跨画师发车节拍：无论单标签页、多标签页或标签页重建均严格执行 tab_switch_delay + 全窗口配额平滑控速
            await self._switch_pacer.wait_before_next_artist(
                switch_delay=float(getattr(config, "tab_switch_delay", 15.0)),
                artist_rest_every=max(0, int(getattr(config, "artist_rest_every", 8))),
                artist_rest_min=float(getattr(config, "artist_rest_min", 15.0)),
                artist_rest_max=float(getattr(config, "artist_rest_max", 26.0)),
                max_rl_wait=float(getattr(config, "max_rate_limit_wait", 900.0)),
                log_fn=lambda msg: logger.info("Chrome", "pacing", msg),
            )

            xtab = XTab(self._cdp, handle, self)
            block_videos = bool(
                getattr(config, "block_browser_videos", getattr(config, "block_browser_media", True))
            )
            stub_images = bool(getattr(config, "stub_browser_images", True))
            await xtab.configure_media_blocking(block_videos, stub_images=stub_images)
            return xtab
        except BaseException:
            if handle is not None and handle in self._managed_tabs and self._pool is not None:
                self._pool.put_nowait((handle, last_used))
            if self._tab_sem is not None:
                self._tab_sem.release()
            raise

    async def release_tab(self, handle: _TabHandle, broken: bool = False) -> None:
        if self._pool is None or self._tab_sem is None:
            return
        self._switch_pacer.mark_artist_finished()
        try:
            if broken:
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

    async def sync_cookies_once(
        self,
        tab: XTab | None = None,
        *,
        emit_fn: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> bool:
        """在正常爬取任务中复用当前已建立的 CDP 连接顺便刷新本地 Twitter/X Cookies（单次任务仅执行一次，零额外连接与 HTTP 请求）。"""
        if self._cookies_synced_in_run or self._cdp is None or self._cdp.is_closed:
            return False
        self._cookies_synced_in_run = True
        try:
            raw_cookies: list[dict[str, Any]] | None = None
            tab_sid = getattr(getattr(tab, "_handle", None), "session_id", "") if tab is not None else ""
            if tab_sid:
                resp = await self._cdp.send("Network.getAllCookies", session_id=tab_sid, timeout=10.0)
                raw_cookies = resp.get("cookies") if isinstance(resp, dict) else None
            elif self._target_bc:
                raw_cookies = await extract_cookies_from_context(
                    self._cdp.send,
                    target_bc=self._target_bc,
                    timeout=10.0,
                )
            else:
                try:
                    resp = await self._cdp.send("Storage.getCookies", timeout=10.0)
                except Exception:
                    resp = await self._cdp.send("Network.getAllCookies", timeout=10.0)
                raw_cookies = resp.get("cookies") if isinstance(resp, dict) else None
            if not isinstance(raw_cookies, list):
                return False

            filtered = filter_and_dedupe_cookies(raw_cookies, ["x.com", "twitter.com"])
            cookie_header = format_cookie_header(filtered)
            meta = inspect_twitter_cookies(cookie_header)
            if not meta.get("logged_in") or not cookie_header.strip():
                logger.debug(
                    "Chrome",
                    "cookies",
                    "当前浏览器未检测到有效 Twitter/X 登录态，沿用本地已保存 Cookies",
                )
                return False

            uid = str(meta.get("uid") or "").strip()
            acct = ""
            if tab is not None:
                acct = await tab.peek_logged_in_handle()
            if not acct:
                cached_acct = config.normalize_xid(getattr(config, "auth_account_name", "") or "")
                cached_uid = str(getattr(config, "auth_uid", "") or "").strip()
                if cached_acct and (not uid or not cached_uid or uid == cached_uid):
                    acct = cached_acct

            uid_part = f" (@{acct})" if acct else (f" UID {uid}" if uid else "")
            status_text = f"已登录 Twitter / X{uid_part}"
            config.persist_auth_cookies(
                cookie_header,
                uid=uid,
                account_name=acct,
                account_status=status_text,
            )
            if emit_fn is not None:
                emit_fn(
                    "cookies_synced",
                    {
                        "status_text": status_text,
                        "cookie_count": int(meta.get("cookie_count") or len(filtered)),
                        "uid": uid,
                        "account_name": acct,
                    },
                )
            return True
        except Exception as ex:
            logger.debug("Chrome", "cookies", f"爬取任务顺便更新 Cookies 跳过: {ex}")
            return False

    async def close_all(self) -> None:
        """安全关闭本程序创建的标签页并断开 CDP 连接（不关闭用户浏览器进程）"""
        if self._cdp is not None and not self._cdp.is_closed:
            if self._reusable_probe_target_id:
                try:
                    await self._cdp.send(
                        "Target.closeTarget",
                        {"targetId": self._reusable_probe_target_id},
                        timeout=3.0,
                    )
                except Exception:
                    pass
            for handle in list(self._managed_tabs):
                try:
                    await self._cdp.send(
                        "Target.closeTarget",
                        {"targetId": handle.target_id},
                        timeout=3.0,
                    )
                except Exception:
                    pass
            await self._cdp.aclose()
        self._managed_tabs.clear()
        self._pool = None
        self._tab_sem = None
        self._cdp = None
        self._cookies_synced_in_run = False
        self._target_bc = ""
        self._target_profile = ""
        self._reusable_probe_target_id = ""
        self._switch_pacer.reset()


chrome = _Chrome()
