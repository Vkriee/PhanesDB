"""抖音 CDP 数据包流式消费与翻页状态机 (plugins/douyin/tab_listener.py)。"""

from __future__ import annotations

import asyncio
import random
import time
from typing import Any, AsyncGenerator, Awaitable, Callable

from core.creeper import logger

try:
    from . import config
    from .parser import AwemePageResult, DouyinWork, parse_aweme_list_response
    from .tab_controller import DouyinTab
except ImportError:
    import config
    from parser import AwemePageResult, DouyinWork, parse_aweme_list_response
    from tab_controller import DouyinTab


_EVENT_EMITTER: Callable[[str, dict[str, Any]], None] | None = None


def set_event_emitter(fn: Callable[[str, dict[str, Any]], None] | None) -> None:
    global _EVENT_EMITTER
    _EVENT_EMITTER = fn


def _emit(event_type: str, payload: dict[str, Any]) -> None:
    if _EVENT_EMITTER is not None:
        try:
            _EVENT_EMITTER(event_type, payload)
        except Exception:
            pass


async def run_listening_loop(
    tab: DouyinTab,
    *,
    video_quality: str | None = None,
    allow_quality_downgrade: bool | None = None,
    max_pages: int | None = None,
    owner: str = "DouyinTab",
    before_next_page: Callable[[], Awaitable[Any]] | None = None,
) -> AsyncGenerator[tuple[list[DouyinWork], AwemePageResult], None]:
    """
    流式消费当前标签页捕获的抖音列表响应包（aweme/post 或 aweme/listcollection）：
    - HTTP 403 / 429 或非 0 status_code 触发退避与上限熔断，绝不死循环；
    - has_more == False 立即权威结束；
    - 页间按 scroll_delay 拟人等待并滚动触发下一页。
    """
    vq = video_quality or getattr(config, "video_quality", "orig")
    allow_downgrade = (
        bool(getattr(config, "allow_quality_downgrade", True))
        if allow_quality_downgrade is None
        else bool(allow_quality_downgrade)
    )
    base_scroll = max(0.3, float(getattr(config, "scroll_delay", 1.8)))
    stall_timeout = max(10.0, float(getattr(config, "stall_timeout", 28.0)))
    end_confirm_timeout = max(4.0, float(getattr(config, "end_confirm_timeout", 8.0)))

    pages_received = 0
    has_more = True
    consecutive_errors = 0
    seen_aweme_ids: set[str] = set()
    last_packet_time = time.monotonic()
    last_scroll_height = 0
    same_height_streak = 0
    zero_scroll_streak = 0
    stall_activated_tab = False

    while True:
        budget = stall_timeout if (has_more or pages_received == 0) else end_confirm_timeout
        wait_step = min(2.0, max(0.2, budget / 4.0))
        try:
            packets = await tab.wait_packets(wait_step)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            tab.broken = True
            if isinstance(ex, ConnectionError):
                _emit(
                    "auth_error",
                    {
                        "kind": "browser",
                        "reason": "cdp_disconnected",
                        "message": "抖音调试浏览器 CDP 连接已断开",
                    },
                )
            logger.error(owner, "listening", f"监听数据包异常: <{ex.__class__.__name__}:{ex}>")
            return

        got_valid = False
        rate_limited = False

        for pkt in packets:
            if pkt.status in (401, 403):
                msg = f"抖音接口返回 HTTP {pkt.status}（登录失效或触发风控），中止当前目标抓取"
                _emit("auth_error", {"kind": "browser", "reason": f"http_{pkt.status}", "message": msg})
                logger.warning(
                    owner,
                    "rate_limit",
                    msg,
                )
                return

            if pkt.status == 429:
                rate_limited = True
                continue

            if pkt.status != 200 or pkt.error or pkt.body is None:
                consecutive_errors += 1
                err_desc = pkt.error or f"HTTP {pkt.status}"
                logger.warning(
                    owner,
                    "listening",
                    f"列表接口异常 ({err_desc})，第 {consecutive_errors}/4 次...",
                )
                if consecutive_errors >= 4:
                    logger.error(owner, "listening", f"连续 {consecutive_errors} 次异常，中止当前目标抓取")
                    return
                continue

            page = parse_aweme_list_response(pkt.body, video_quality=vq, allow_quality_downgrade=allow_downgrade)
            if not page.ok:
                consecutive_errors += 1
                logger.warning(
                    owner,
                    "rate_limit",
                    f"接口返回非 0 status_code={page.status_code} ({page.status_msg})，第 {consecutive_errors}/4 次",
                )
                if consecutive_errors >= 4:
                    logger.error(owner, "rate_limit", "连续收到风控/错误响应，中止当前目标抓取")
                    return
                rate_limited = True
                continue

            got_valid = True
            consecutive_errors = 0
            pages_received += 1
            last_packet_time = time.monotonic()
            same_height_streak = 0
            zero_scroll_streak = 0
            stall_activated_tab = False
            has_more = page.has_more

            fresh: list[DouyinWork] = []
            for w in page.works:
                if w.aweme_id not in seen_aweme_ids:
                    seen_aweme_ids.add(w.aweme_id)
                    fresh.append(w)

            yield fresh, page

            if not has_more:
                logger.info(owner, "listening", f"接口返回 has_more=0，已完成当前列表抓取（共 {pages_received} 页）")
                return

            if max_pages is not None and pages_received >= max_pages:
                logger.info(owner, "listening", f"已达到最大页数限制 ({max_pages} 页)，停止翻页")
                return

        if rate_limited:
            backoff = min(30.0, 5.0 * (consecutive_errors + 1))
            logger.warning(owner, "pacing", f"触发限流/风控保护，退避等待 {backoff:.1f}s...")
            await asyncio.sleep(backoff)
            last_packet_time = time.monotonic()
            continue

        if got_valid:
            if before_next_page is not None:
                await before_next_page()
                last_packet_time = time.monotonic()
            if not tab.has_packets:
                await asyncio.sleep(random.uniform(0.75 * base_scroll, 1.35 * base_scroll))
                pos = await tab.scroll_human_step()
                if pos is not None:
                    last_scroll_height = pos[1]
                    last_delta = getattr(tab, "last_scroll_delta", None)
                    last_scrollable = getattr(tab, "last_scroll_scrollable", True)
                    zero_scroll_streak = 1 if (last_delta == 0 and not last_scrollable) else 0
            continue

        # 无新包时的停滞推进与收尾检测
        idle_sec = time.monotonic() - last_packet_time
        if tab.has_inflight_request and idle_sec < budget * 1.5:
            continue

        if idle_sec >= budget:
            if zero_scroll_streak >= 2:
                logger.warning(
                    owner,
                    "listening",
                    f"{owner} -> 连续 {idle_sec:.1f}s 未收到新列表包且页面未能滚动，提前结束（共解析 {pages_received} 页）",
                )
            else:
                logger.info(
                    owner,
                    "listening",
                    f"连续 {idle_sec:.1f}s 未收到新列表包，确认已到达底部（共解析 {pages_received} 页）",
                )
            return

        use_retry = (
            has_more
            and (
                same_height_streak > 0
                or zero_scroll_streak > 0
                or bool(getattr(tab, "last_scroll_at_bottom", False))
            )
            and not tab.has_inflight_request
        )
        retry_fn = getattr(tab, "scroll_to_bottom_retry", None)
        pos = await (retry_fn() if (use_retry and callable(retry_fn)) else tab.scroll_human_step())
        if pos is not None:
            last_delta = getattr(tab, "last_scroll_delta", None)
            last_scrollable = getattr(tab, "last_scroll_scrollable", True)
            no_effective_scroll = last_delta == 0 and not last_scrollable
            if no_effective_scroll:
                zero_scroll_streak += 1
                if zero_scroll_streak in (2, 4, 6) or zero_scroll_streak % 4 == 0:
                    logger.warning(
                        owner,
                        "listening",
                        f"{owner} -> has_more=1 但页面未发生有效滚动（连续 {zero_scroll_streak} 次，容器={getattr(tab, 'last_scroll_container', '') or 'unknown'}，已等待 {idle_sec:.1f}/{stall_timeout:.0f}s）",
                    )
            elif last_delta is None or last_delta > 0 or last_scrollable:
                zero_scroll_streak = 0

            at_bottom = getattr(tab, "last_scroll_at_bottom", None)
            if no_effective_scroll:
                pass
            elif pos[1] == last_scroll_height and pages_received > 0:
                if at_bottom is False:
                    same_height_streak = 0
                else:
                    same_height_streak += 1
                    if (
                        not has_more
                        and at_bottom is True
                        and same_height_streak >= 4
                        and not tab.has_inflight_request
                    ):
                        logger.info(
                            owner,
                            "listening",
                            f"页面已触底且高度连续 {same_height_streak} 次未增长，确认已到达底部（共解析 {pages_received} 页）",
                        )
                        return
                    if (
                        has_more
                        and same_height_streak in (2, 4, 6)
                        and not tab.has_inflight_request
                    ):
                        logger.info(
                            owner,
                            "listening",
                            f"has_more=1 但高度连续 {same_height_streak} 次未增长，继续触底重试（已等待 {idle_sec:.1f}/{budget:.0f}s）",
                        )
            else:
                same_height_streak = 0
                last_scroll_height = pos[1]

            if (
                has_more
                and (same_height_streak >= 2 or zero_scroll_streak >= 2)
                and not stall_activated_tab
                and bool(getattr(config, "activate_tab_on_stall", False))
            ):
                bring_fn = getattr(tab, "bring_to_front", None)
                if callable(bring_fn):
                    await bring_fn()
                    stall_activated_tab = True
                    logger.info(owner, "listening", f"{owner} -> 翻页停滞，已置前标签页尝试恢复加载")
