"""
Twitter / X 异步爬虫主实现 (plugins/twitter/spider.py)。

组合本地媒体库索引 (`library_index`) 与序列化/下载落盘管线 (`media_pipeline`)，
提供 `TwitterSpider`、`LikesSpider`、`MediasSpider` 及向后兼容的 `Library` 导出。
"""

from __future__ import annotations

import asyncio
import os
import random
import time
from typing import Any, Callable

from core.creeper import BaseSpider, Request, Response, logger

import config
from utils import makeIfNotExists

try:
    from . import cdp_client, tab_listener
    from .api_client import TwitterAuthError, TwitterRateLimitError, TwitterVerificationRequiredError
    from .chrome import Media, XTab, chrome
    from .graphql_parser import _parsePocketDetail, _parse_user_profile_dict
    from .library_index import Library, sanitize_folder_name
    from .media_pipeline import (
        build_creator_profile_payload,
        plan_media_item,
        process_likes_batch,
        save_media_response,
        serialize_like_for_db,
    )
except ImportError:
    import cdp_client
    import tab_listener
    from api_client import TwitterAuthError, TwitterRateLimitError, TwitterVerificationRequiredError
    from chrome import Media, XTab, chrome
    from graphql_parser import _parsePocketDetail, _parse_user_profile_dict
    from library_index import Library, sanitize_folder_name
    from media_pipeline import (
        build_creator_profile_payload,
        plan_media_item,
        process_likes_batch,
        save_media_response,
        serialize_like_for_db,
    )

__all__ = [
    "Library",
    "LikesSpider",
    "MediasSpider",
    "TwitterSpider",
    "sanitize_folder_name",
    "set_event_emitter",
]

# 由 plugin_runner 注入的标准事件上报钩子 (type, payload)
_EVENT_EMITTER: Callable[[str, dict[str, Any]], None] | None = None


def set_event_emitter(fn: Callable[[str, dict[str, Any]], None] | None) -> None:
    global _EVENT_EMITTER
    _EVENT_EMITTER = fn
    cdp_client.set_event_emitter(fn)
    tab_listener.set_event_emitter(fn)


def _emit(event_type: str, payload: dict[str, Any]) -> None:
    if _EVENT_EMITTER is not None:
        try:
            _EVENT_EMITTER(event_type, payload)
        except Exception:
            pass


class TwitterSpider(BaseSpider):
    target = [
        r"https://(?:api\.)?(?:x|twitter)\.com/(?:i/api/)?graphql/[^/]+/(?:UserTweets|UserOriginalsTimeline|UserMedia\w*|UserVideo\w*|UserPhoto\w*|UserImage\w*|Likes|likesQuery|SearchTimeline)",
    ]

    def __init__(
        self,
        xid: str,
        url: str | list[str],
        max_pages: int | None = None,
        api_client: Any = None,
    ):
        super().__init__()
        self.xid = xid
        self.urls: list[str] = [url] if isinstance(url, str) else list(url)
        if not self.urls:
            raise ValueError("TwitterSpider 至少需要一个目标 URL")
        self.url: str = self.urls[0]
        self.max_pages = max_pages
        self.media_filter = "all"
        self.name = xid
        self.username = xid
        self.subpath = ""
        self.current_page_num = 0
        self._active: bool = False
        self._api_client: Any = api_client
        self._user_id: str = ""
        self._xtab: XTab | None = None
        self._queued: set[str] = set()
        self._start_time: float = 0.0

        self.stats = {
            "tweets": 0,
            "tags": 0,
            "queued": 0,
            "downloaded": 0,
            "copied": 0,
            "skipped": 0,
            "failed": 0,
            "bytes": 0,
            "stubbed_images": 0,
        }

    async def _wait_page_ready(self) -> str:
        assert self._xtab is not None
        max_rl_wait = float(getattr(config, "max_rate_limit_wait", 900.0))
        page_timeout = float(getattr(config, "page_load_timeout", 25.0))
        is_likes_target = any(u.lower().rstrip("/").endswith("/likes") for u in self.urls)
        dom_display_name = ""
        last_dom_info: dict[str, Any] = {}

        for init_attempt in range(3):
            prev_url = (await self._xtab.current_url()).lower()
            same_user_before = f"/{self.xid.lower()}" in prev_url
            await self._xtab.listen(self.target, screen_name=self.xid)
            nav_started = time.monotonic()
            await self._xtab.get(self.url, allow_spa=(init_attempt == 0))

            deadline = time.monotonic() + page_timeout
            error_check_tick = 0
            rl_headers_to_wait: dict[str, str] | None = None

            while True:
                if self._xtab.profile_ready.is_set():
                    if self._xtab.profile_rate_limited is not None:
                        rl_headers_to_wait = self._xtab.profile_rate_limited
                        break
                    if self._xtab.profile_unavailable:
                        raise RuntimeError(f"目标用户 {self.xid} 不可用（已注销/封禁/受保护）")
                    break

                if self._xtab.has_packets or self._xtab.has_inflight_request:
                    try:
                        await asyncio.wait_for(self._xtab.profile_ready.wait(), timeout=1.0)
                    except asyncio.TimeoutError:
                        pass
                    if self._xtab.profile_rate_limited is not None:
                        rl_headers_to_wait = self._xtab.profile_rate_limited
                    break

                elapsed_nav = time.monotonic() - nav_started
                dom_info = await self._xtab.inspect_profile_dom(
                    expected_xid=self.xid,
                    is_likes_page=is_likes_target,
                )
                if dom_info:
                    last_dom_info = dom_info
                    if dom_info.get("displayName"):
                        dom_display_name = str(dom_info["displayName"]).strip()

                    matched_handle = bool(dom_info.get("matchedHandle"))
                    url_matches_target = bool(dom_info.get("urlMatchesTarget"))
                    dom_has_content = int(dom_info.get("cellCount", 0)) > 0 or bool(dom_info.get("hasEmptyState"))

                    if matched_handle and (not same_user_before or elapsed_nav >= 1.2):
                        try:
                            await asyncio.wait_for(self._xtab.profile_ready.wait(), timeout=0.6)
                        except asyncio.TimeoutError:
                            pass
                        if self._xtab.profile_rate_limited is not None:
                            rl_headers_to_wait = self._xtab.profile_rate_limited
                        break

                    if elapsed_nav >= 2.5 and url_matches_target and dom_has_content:
                        logger.debug(
                            self.xid,
                            "init",
                            f"DOM 已渲染目标页内容 (cells={dom_info.get('cellCount', 0)})，跳过等待进入抓取",
                        )
                        break

                if time.monotonic() >= deadline:
                    if init_attempt == 0:
                        logger.warning(self.xid, "init", "首轮导航等待超时，尝试完整刷新重试...")
                        rl_headers_to_wait = {}
                        break
                    cur_u = str(last_dom_info.get("url") or "")
                    cur_h = str(last_dom_info.get("handle") or "")
                    raise TimeoutError(
                        f"等待用户 {self.xid} 页面就绪超时（当前 URL: {cur_u!r}, DOM 账号: {cur_h!r}）"
                    )

                error_check_tick += 1
                if error_check_tick % 10 == 0:
                    err = await self._xtab.check_page_error()
                    if err:
                        err_text = str(err)
                        if "登录" in err_text or "login" in err_text.lower():
                            _emit(
                                "auth_error",
                                {
                                    "kind": "browser",
                                    "reason": "login_required",
                                    "message": err_text,
                                },
                            )
                        raise RuntimeError(f"无法抓取 {self.xid}: {err}")
                await asyncio.sleep(0.15)

            if rl_headers_to_wait is not None:
                if rl_headers_to_wait:
                    await self._xtab._handle_rate_limit_wait(
                        rl_headers_to_wait,
                        max_rl_wait,
                        self.xid,
                        reason="UserByScreenName HTTP 429",
                    )
                else:
                    await asyncio.sleep(3.0)
                continue
            break

        return dom_display_name

    def _is_api_mode(self) -> bool:
        return (
            self._api_client is not None
            and str(getattr(config, "crawl_mode", "browser")).strip().lower() == "api"
        )

    @staticmethod
    async def _sleep_interruptible(seconds: float, stop_event: asyncio.Event | None) -> bool:
        delay = max(0.0, float(seconds))
        if delay <= 0:
            return bool(stop_event is not None and stop_event.is_set())
        if stop_event is None:
            await asyncio.sleep(delay)
            return False
        if stop_event.is_set():
            return True
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
            return True
        except asyncio.TimeoutError:
            return False

    def _prepare_creator_dir(self, profile_data: dict[str, Any] | None) -> None:
        abs_lib = os.path.abspath(config.library_path)
        desired_subpath = os.path.join(abs_lib, f"{self.username}({self.xid})")
        existing_dir = Library.find_user_dir(self.xid)
        if existing_dir and os.path.isdir(existing_dir):
            self.subpath = Library.rename_dir(existing_dir, desired_subpath, self.xid)
        else:
            makeIfNotExists(desired_subpath)
            self.subpath = desired_subpath
            Library.register_dir(self.subpath, self.xid)
        prof_payload = build_creator_profile_payload(
            profile_data,
            xid=self.xid,
            username=self.username,
            abs_lib=abs_lib,
            subpath=self.subpath,
        )
        _emit("creator_profile", prof_payload)

    async def _finish_init_with_tab(self):
        assert self._xtab is not None
        dom_display_name = await self._wait_page_ready()

        if self._xtab.profile_name:
            self.username = sanitize_folder_name(self._xtab.profile_name, fallback=self.xid)
        else:
            if not dom_display_name:
                is_likes_target = any(u.lower().rstrip("/").endswith("/likes") for u in self.urls)
                dom_info = await self._xtab.inspect_profile_dom(
                    expected_xid=self.xid,
                    is_likes_page=is_likes_target,
                )
                dom_display_name = str(dom_info.get("displayName") or "").strip()
            self.username = sanitize_folder_name(dom_display_name or self.xid, fallback=self.xid)

        self.name = f"{self.username}({self.xid})"
        logger.info(self.name, "init", f"页面就绪 (显示名={self.username})")
        self._prepare_creator_dir(self._xtab.profile_data)
        await chrome.sync_cookies_once(self._xtab, emit_fn=_emit)

        return self.getMedias()

    async def _api_paginate(self, user_id: str) -> None:
        api = self._api_client
        is_likes = isinstance(self, LikesSpider)
        op_name = "Likes" if is_likes else "UserMedia"
        fetcher = api.fetch_likes_page if is_likes else api.fetch_user_media_page
        stop_event = getattr(api, "stop_event", None)
        cursor: str | None = None
        seen_cursors: set[str] = set()
        consecutive_empty = 0
        no_new_batches = 0
        rl_attempts = 0
        stop_batches = max(1, int(getattr(config, "update_stop_batches", 1)))
        base_scroll_delay = float(getattr(config, "scroll_delay", 1.6))
        max_rl_wait = float(getattr(config, "max_rate_limit_wait", 900.0))

        logger.info(self.name, "getMedias", f"开始通过接口模式抓取 {op_name} (uid={user_id})")
        while True:
            if stop_event is not None and stop_event.is_set():
                return
            if self.max_pages is not None and self.current_page_num >= self.max_pages:
                return
            try:
                payload, headers = await fetcher(user_id, cursor=cursor, count=20)
            except TwitterRateLimitError as rl_ex:
                if rl_attempts >= 3:
                    logger.error(self.name, "rate_limit", f"{op_name} 连续触发 HTTP 429，终止当前目标")
                    return
                rl_attempts += 1
                wait_s = min(max_rl_wait, max(5.0, rl_ex.wait_sec))
                logger.warning(self.name, "rate_limit", f"{op_name} 触发 HTTP 429，等待 {wait_s:.0f}s 后重试...")
                if await self._sleep_interruptible(wait_s, stop_event):
                    return
                continue

            parsed = _parsePocketDetail(payload)
            if parsed.user_unavailable:
                logger.warning(self.name, "getMedias", f"目标用户 {self.xid} 不可用，跳过抓取")
                return
            if parsed.rate_limited:
                api.quota_tracker.record_rate_limit(
                    f"https://x.com/i/api/graphql/x/{op_name}", headers, 429
                )
                if rl_attempts >= 3:
                    logger.warning(self.name, "rate_limit", f"{op_name} 返回 GraphQL 限流错误 (code 88)，结束翻页")
                    return
                rl_attempts += 1
                _, wait_reset, log_msg = api.quota_tracker.compute_page_pace(
                    headers, base_scroll_delay, max_rl_wait=max_rl_wait
                )
                wait_s = wait_reset if wait_reset > 0 else min(max_rl_wait, 60.0)
                if log_msg:
                    logger.warning(self.name, "rate_limit", log_msg)
                if await self._sleep_interruptible(wait_s, stop_event):
                    return
                continue

            rl_attempts = 0
            likes = parsed.medias
            if likes:
                self.current_page_num += 1
                self.stats["tweets"] += len(likes)
                media_in_batch, new_queued, copied_cnt = await process_likes_batch(self, likes, _emit)
                logger.info(
                    self.name,
                    "getMedias",
                    f"解析 {len(likes)} 条推文 ({media_in_batch} 个媒体): 新下载 {new_queued}, 本地复用 {copied_cnt}",
                )
                consecutive_empty = 0
                if config.load_json_method == config.UPDATE:
                    if new_queued == 0 and copied_cnt == 0 and media_in_batch > 0:
                        no_new_batches += 1
                        if no_new_batches >= stop_batches or media_in_batch >= 10:
                            logger.info(
                                self.name,
                                "getMedias",
                                "增量模式：当前页面媒体已全部在库中（已完成元数据回填），停止翻页",
                            )
                            return
                    else:
                        no_new_batches = 0
            else:
                consecutive_empty += 1

            if parsed.terminated:
                return
            next_cursor = parsed.bottom_cursor
            if not next_cursor or next_cursor == cursor or next_cursor in seen_cursors:
                return
            if consecutive_empty >= 5:
                logger.info(self.name, "getMedias", "连续 5 页未解析到媒体推文，停止翻页")
                return
            seen_cursors.add(next_cursor)
            cursor = next_cursor

            factor, wait_reset_sec, log_msg = api.quota_tracker.compute_page_pace(
                headers, base_scroll_delay, max_rl_wait=max_rl_wait
            )
            if log_msg:
                logger.warning(self.name, "rate_limit", log_msg)
            if wait_reset_sec > 0:
                if await self._sleep_interruptible(wait_reset_sec, stop_event):
                    return
            elif base_scroll_delay >= 0.2:
                pause = random.uniform(0.85, 1.25) * base_scroll_delay * factor
                if await self._sleep_interruptible(pause, stop_event):
                    return

    async def _init_and_crawl_api(self) -> None:
        api = self._api_client
        stop_event = getattr(api, "stop_event", None)
        try:
            await api.switch_pacer.wait_before_next_artist(
                switch_delay=float(getattr(config, "tab_switch_delay", 15.0)),
                artist_rest_every=int(getattr(config, "artist_rest_every", 8)),
                artist_rest_min=float(getattr(config, "artist_rest_min", 15.0)),
                artist_rest_max=float(getattr(config, "artist_rest_max", 26.0)),
                max_rl_wait=float(getattr(config, "max_rate_limit_wait", 900.0)),
                log_fn=lambda msg: logger.info(self.name, "pacing", msg),
            )
            if stop_event is not None and stop_event.is_set():
                return

            profile_data: dict[str, Any] | None = None
            user_id = str(self._user_id or "").strip()
            if self.xid:
                user_res = await api.fetch_user_by_screen_name(self.xid)
                if isinstance(user_res, dict) and user_res.get("__typename") == "UserUnavailable":
                    raise RuntimeError(f"目标用户 {self.xid} 不可用（已注销/封禁/受保护）")
                profile_data = _parse_user_profile_dict(user_res)
                resolved_uid = str(
                    (user_res or {}).get("rest_id")
                    or (profile_data or {}).get("external_id")
                    or ""
                ).strip()
                if resolved_uid:
                    user_id = resolved_uid
            if not user_id:
                raise RuntimeError(f"未能解析用户 {self.xid or 'Likes'} 的数字 ID")

            if profile_data:
                if not self.xid and profile_data.get("handle"):
                    self.xid = str(profile_data["handle"]).strip()
                self.username = sanitize_folder_name(
                    str(profile_data.get("display_name") or self.xid or user_id),
                    fallback=self.xid or user_id,
                )
            else:
                self.username = sanitize_folder_name(self.xid or user_id, fallback="Likes")
            if not self.xid:
                self.xid = user_id
            self.name = f"{self.username}({self.xid})"
            logger.info(self.name, "init", f"接口模式就绪 (uid={user_id}, 显示名={self.username})")
            self._prepare_creator_dir(profile_data)
            await self._api_paginate(user_id)
        except TwitterAuthError as ex:
            _emit(
                "auth_error",
                {"kind": "cookies", "reason": "auth_failed", "message": str(ex)},
            )
            raise
        except TwitterVerificationRequiredError as ex:
            logger.error(self.name, "verify", str(ex))
        except asyncio.CancelledError:
            raise
        finally:
            self._active = False
            api.switch_pacer.mark_artist_finished()

    async def init(self):
        Library.load()
        self._start_time = time.monotonic()
        if self._is_api_mode():
            self._active = True
            return self._init_and_crawl_api()
        self._xtab = await chrome.get_tab()
        try:
            return await self._finish_init_with_tab()
        except BaseException:
            if self._xtab is not None:
                await self._xtab.close()
                self._xtab = None
            raise

    def _serialize_like_for_db(self, like: Media, *, media_filter: str | None = None) -> dict[str, Any]:
        return serialize_like_for_db(
            like,
            xid=self.xid,
            username=self.username,
            subpath=self.subpath,
            media_filter=getattr(self, "media_filter", "all") if media_filter is None else media_filter,
        )

    async def save(self, request: Request, response: Response):
        await save_media_response(self, request, response, _emit)

    async def on_download_error(self, request: Request, exc: Exception):
        self.stats["failed"] += 1
        filename = request.meta.get("filename", "")
        logger.error(
            self.name,
            "download",
            f"重试后仍下载失败 {filename}: <{exc.__class__.__name__}:{exc}>",
        )

    async def _crawl_current_page(self, page_url: str) -> None:
        assert self._xtab is not None
        stop_batches = max(1, int(getattr(config, "update_stop_batches", 1)))
        no_new_batches = 0

        logger.info(self.name, "getMedias", f"开始抓取页面: {page_url}")
        try:
            async for likes in self._xtab.listening(max_pages=self.max_pages, owner=self.name):
                self.current_page_num += 1
                self.stats["tweets"] += len(likes)
                media_in_batch, new_queued, copied_cnt = await process_likes_batch(self, likes, _emit)

                logger.info(
                    self.name,
                    "getMedias",
                    f"解析 {len(likes)} 条推文 ({media_in_batch} 个媒体): 新下载 {new_queued}, 本地复用 {copied_cnt}",
                )

                if config.load_json_method == config.UPDATE:
                    if new_queued == 0 and copied_cnt == 0 and media_in_batch > 0:
                        no_new_batches += 1
                        if no_new_batches >= stop_batches or media_in_batch >= 10:
                            logger.info(
                                self.name,
                                "getMedias",
                                f"增量模式：当前页面媒体已全部在库中（已完成推文元数据无损回填），停止翻页 ({page_url})",
                            )
                            return
                    else:
                        no_new_batches = 0
        finally:
            if hasattr(self._xtab, "pause_listening"):
                self._xtab.pause_listening()

    async def getMedias(self):
        assert self._xtab is not None
        try:
            for idx, page_url in enumerate(self.urls):
                if idx > 0:
                    logger.info(self.name, "getMedias", f"切换至下一个媒体筛选页: {page_url}")
                    scroll_delay = float(getattr(config, "scroll_delay", 1.8))
                    if scroll_delay >= 0.2:
                        base_pause = max(scroll_delay * 2.0, 3.0)
                        pause = random.uniform(base_pause * 0.85, base_pause * 1.2)
                    else:
                        base_pause = 0.05
                        pause = 0.05
                    if hasattr(chrome, "compute_adaptive_switch_wait"):
                        adaptive_w, adaptive_reason = chrome.compute_adaptive_switch_wait(base_pause)
                        if adaptive_w > pause:
                            logger.info(
                                self.name,
                                "pacing",
                                f"{adaptive_reason}，切换筛选页前冷却 {adaptive_w:.1f}s...",
                            )
                            pause = adaptive_w
                    await asyncio.sleep(pause)
                    await self._xtab.listen(self.target, screen_name=self.xid)
                    await self._xtab.get(page_url, allow_spa=True)
                await self._crawl_current_page(page_url)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            import traceback
            logger.error(
                self.name,
                "getMedias",
                f"在爬取时间线数据时发生异常:<{ex.__class__.__name__}:{ex}>\n{traceback.format_exc()}",
            )
        finally:
            if self._xtab is not None:
                self.stats["stubbed_images"] = getattr(self._xtab, "stubbed_image_count", 0)
                await self._xtab.close()
                self._xtab = None

    def _plan_media(
        self,
        url: str,
        filename: str,
        *,
        work_id: str = "",
        media_index: int = 0,
        width: int = 0,
        height: int = 0,
    ) -> tuple[str, str | None]:
        return plan_media_item(
            self,
            url,
            filename,
            work_id=work_id,
            media_index=media_index,
            width=width,
            height=height,
        )

    async def close(self):
        self._active = False
        if self._xtab is not None:
            self.stats["stubbed_images"] = getattr(self._xtab, "stubbed_image_count", 0)
            await self._xtab.close()
            self._xtab = None
        elapsed = time.monotonic() - self._start_time if self._start_time else 0.0
        mb = self.stats["bytes"] / (1024 * 1024)
        speed = mb / elapsed if elapsed > 0 else 0.0
        stub_cnt = self.stats.get("stubbed_images", 0)
        stub_note = f" | 占位省流 {stub_cnt} 图" if stub_cnt > 0 else ""
        logger.info(
            self.name,
            "close",
            (
                f"完成! 耗时 {elapsed:.1f}s | 推文 {self.stats['tweets']} | "
                f"下载 {self.stats['downloaded']} ({mb:.2f} MB, {speed:.2f} MB/s) | "
                f"库复用 {self.stats['copied']} | 跳过 {self.stats['skipped']} | "
                f"失败 {self.stats['failed']}{stub_note}"
            ),
        )


class LikesSpider(TwitterSpider):
    target = [
        r"https://(?:api\.)?(?:x|twitter)\.com/(?:i/api/)?graphql/[^/]+/(?:Likes|likesQuery)",
    ]

    def __init__(
        self,
        xid: str = "",
        max_pages: int | None = None,
        api_client: Any = None,
        self_uid: str = "",
    ):
        clean_xid = config.normalize_xid(xid) if xid else ""
        init_url = f"https://x.com/{clean_xid}/likes" if clean_xid else "https://x.com/home"
        super().__init__(clean_xid, init_url, max_pages=max_pages, api_client=api_client)
        self._user_id = str(self_uid or "").strip()
        if not clean_xid:
            self.name = "Likes"
            self.username = "Likes"

    async def init(self):
        if self.xid or self._is_api_mode():
            return await super().init()
        Library.load()
        self._xtab = await chrome.get_tab()
        self._start_time = time.monotonic()
        try:
            logger.info("Likes", "init", "未缓存当前登录账号句柄，正在通过浏览器识别当前 X 登录账号...")
            detected = await self._xtab.detect_logged_in_handle()
            if not detected:
                msg = "无法自动识别当前登录的 X 账号，请先在 Chrome 登录 X 或点击「更新 Cookies」"
                _emit("auth_error", {"kind": "browser", "reason": "login_required", "message": msg})
                raise RuntimeError(msg)
            self.xid = detected
            self.url = f"https://x.com/{detected}/likes"
            self.urls = [self.url]
            self.name = detected
            self.username = detected
            config.persist_account_name(detected)
            logger.info("Likes", "init", f"已自动识别当前登录账号: @{detected}")
            return await self._finish_init_with_tab()
        except BaseException:
            if self._xtab is not None:
                await self._xtab.close()
                self._xtab = None
            raise


class MediasSpider(TwitterSpider):
    target = [
        r"https://(?:api\.)?(?:x|twitter)\.com/(?:i/api/)?graphql/[^/]+/(?:UserMedia\w*|UserVideo\w*|UserPhoto\w*|UserImage\w*)",
    ]

    def __init__(
        self,
        xid: str,
        max_pages: int | None = None,
        media_filter: str = "all",
        api_client: Any = None,
    ):
        norm_filter = str(media_filter or "all").strip().lower()
        if norm_filter not in ("all", "image", "video"):
            norm_filter = "all"
        # X 改版后直接访问 /media 可能默认落入 ?filter=videos 导致漏抓纯图片推文，因此默认同时抓取 ?filter=photo 与 ?filter=videos
        if norm_filter == "image":
            urls = [f"https://x.com/{xid}/media?filter=photo"]
        elif norm_filter == "video":
            urls = [f"https://x.com/{xid}/media?filter=videos"]
        else:
            urls = [
                f"https://x.com/{xid}/media?filter=photo",
                f"https://x.com/{xid}/media?filter=videos",
            ]
        super().__init__(xid, urls, max_pages=max_pages, api_client=api_client)
        self.media_filter = norm_filter
