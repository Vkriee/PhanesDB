"""
Twitter / X 时间线数据包流式消费与翻页状态机 (plugins/twitter/tab_listener.py)。
"""

from __future__ import annotations

import asyncio
import random
import time
from typing import Any, AsyncGenerator, Callable

from core.creeper import logger

try:
    from .graphql_parser import Media, _parsePocketDetail
    from .rate_pacing import TwitterQuotaTracker
    from .tab_recovery import _ListeningConfig, _ListeningState, handle_no_packets_stall
except ImportError:
    from graphql_parser import Media, _parsePocketDetail
    from rate_pacing import TwitterQuotaTracker
    from tab_recovery import _ListeningConfig, _ListeningState, handle_no_packets_stall

_FALLBACK_QUOTA_TRACKER = TwitterQuotaTracker()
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


def _update_rate_limit_factor(
    tab: Any,
    headers: dict[str, str],
    cfg: _ListeningConfig,
    st: _ListeningState,
    owner: str,
) -> None:
    """结合窗口剩余时长与配额比例，平滑抬升翻页间隔或标记翻下一页前等待重置。"""
    pool = getattr(tab, "_pool", None)
    if pool is not None and hasattr(pool, "compute_page_pace"):
        factor, wait_reset_sec, log_msg = pool.compute_page_pace(
            headers,
            cfg.base_scroll_delay,
            max_rl_wait=cfg.max_rl_wait,
        )
    else:
        factor, wait_reset_sec, log_msg = _FALLBACK_QUOTA_TRACKER.compute_page_pace(
            headers,
            cfg.base_scroll_delay,
            max_rl_wait=cfg.max_rl_wait,
        )
    st.rate_limit_factor = factor
    st.pending_reset_wait = wait_reset_sec
    if log_msg:
        logger.warning(owner, "rate_limit", log_msg)


async def _pace_and_scroll_next(tab: Any, cfg: _ListeningConfig, st: _ListeningState, owner: str) -> None:
    if st.pending_reset_wait > 0:
        wait_sec = st.pending_reset_wait
        st.pending_reset_wait = 0.0
        logger.warning(
            owner,
            "rate_limit",
            f"配额即将见底，翻下一页前主动等待窗口重置 {wait_sec:.0f}s（避免触发 HTTP 429）...",
        )
        await asyncio.sleep(wait_sec)
        now_after_wait = time.monotonic()
        st.last_packet_time = now_after_wait
        st.last_progress_time = now_after_wait
        st.rate_limit_factor = 1.0
    else:
        delay = cfg.base_scroll_delay * st.rate_limit_factor
        if delay > 0:
            await asyncio.sleep(random.uniform(0.8 * delay, 1.3 * delay))
    # 周期性拟人微停顿（翻页间隙休息几秒，后台 httpx 下载器不受影响继续全速跑）
    if st.next_human_rest_page > 0 and st.pages_received >= st.next_human_rest_page:
        rest_sec = random.uniform(cfg.human_rest_min, cfg.human_rest_max)
        logger.info(
            owner,
            "pacing",
            f"拟人防风控停顿: 已翻 {st.pages_received} 页，随机休息 {rest_sec:.1f}s（后台图片下载继续进行）...",
        )
        await asyncio.sleep(rest_sec)
        now_after_rest = time.monotonic()
        st.last_packet_time = now_after_rest
        st.last_progress_time = now_after_rest
        st.next_human_rest_page = st.pages_received + max(4, cfg.human_rest_every + random.randint(-2, 3))
    sh = await tab._scroll_human_step(fast_mode=(cfg.base_scroll_delay < 0.2))
    if sh is not None:
        st.last_scroll_height = sh


async def run_listening_loop(
    tab: Any,
    max_pages: int | None = None,
    owner: str = "XTab",
) -> AsyncGenerator[list[Media], None]:
    cfg = _ListeningConfig.from_config()
    st = _ListeningState.create(cfg)

    while True:
        cur_budget = cfg.stall_timeout if (st.has_next_cursor or st.pages_received == 0) else cfg.end_confirm_timeout
        wait_step = min(2.0, max(0.15, cur_budget / 4.0))
        try:
            packets = await tab._wait_packets(wait_step)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            tab._broken = True
            if isinstance(ex, ConnectionError):
                _emit(
                    "auth_error",
                    {
                        "kind": "browser",
                        "reason": "cdp_disconnected",
                        "message": "Twitter 调试浏览器 CDP 连接已断开",
                    },
                )
            logger.error(owner, "listening", f"监听数据包异常: <{ex.__class__.__name__}:{ex}>")
            return

        last_outcome = "none"  # "none" | "valid" | "rate_limit" | "error"
        pending_rate_limit: tuple[dict[str, str], str] | None = None

        for packet in packets:
            status = packet.status
            headers = packet.headers or {}

            if status == 429:
                last_outcome = "rate_limit"
                pending_rate_limit = (headers, "HTTP 429")
                continue

            if status in (401, 403):
                msg = f"接口返回状态码 {status}（可能需要重新登录或账号受限），停止抓取"
                _emit("auth_error", {"kind": "browser", "reason": f"http_{status}", "message": msg})
                logger.warning(owner, "listening", msg)
                return

            if status != 200 or packet.error:
                st.consecutive_errors += 1
                err_desc = packet.error or f"HTTP {status}"
                logger.warning(
                    owner,
                    "listening",
                    f"时间线接口异常 ({err_desc})，第 {st.consecutive_errors}/6 次，准备自动重试...",
                )
                if st.consecutive_errors >= 6:
                    logger.error(
                        owner,
                        "listening",
                        f"连续 {st.consecutive_errors} 次时间线接口失败，中止抓取（共解析 {st.pages_received} 页）",
                    )
                    return
                last_outcome = "error"
                pending_rate_limit = None
                continue

            detail = _parsePocketDetail(packet.body)
            if detail.user_unavailable:
                logger.warning(owner, "listening", "目标用户不可用（已注销/封禁/受保护），停止抓取")
                return

            if detail.rate_limited and not detail.has_timeline:
                last_outcome = "rate_limit"
                pending_rate_limit = (headers, "GraphQL RateLimit")
                continue

            if not detail.has_timeline:
                # 响应体为空、解析失败或服务端返回 GraphQL 错误包 —— 绝不能误判为到达底部
                if detail.graphql_errors or packet.body is None:
                    st.consecutive_errors += 1
                    err_info = (
                        "; ".join(detail.graphql_errors[:2])
                        if detail.graphql_errors
                        else "响应体为空或无法解析"
                    )
                    logger.warning(
                        owner,
                        "listening",
                        f"收到异常响应 ({err_info})，第 {st.consecutive_errors}/6 次，跳过误判并尝试恢复...",
                    )
                    if st.consecutive_errors >= 6:
                        logger.error(
                            owner,
                            "listening",
                            f"连续 {st.consecutive_errors} 次收到异常响应，中止抓取（共解析 {st.pages_received} 页）",
                        )
                        return
                    last_outcome = "error"
                    pending_rate_limit = None
                    continue
                logger.debug(owner, "listening", f"忽略非时间线响应: {packet.url}")
                continue

            last_outcome = "valid"
            pending_rate_limit = None
            now = time.monotonic()
            st.last_packet_time = now
            st.last_progress_time = now
            st.no_packet_streak = 0
            st.stall_recovery_stage = 0
            st.consecutive_errors = 0
            st.inflight_logged = False
            st.spinner_since = None
            st.activated_for_stall = False
            st.pages_received += 1

            if st.pages_received == 1:
                ep_name = packet.url.split("/graphql/")[-1].split("?")[0] if "/graphql/" in packet.url else packet.url
                logger.debug(owner, "listening", f"命中时间线接口: {ep_name}")

            _update_rate_limit_factor(tab, headers, cfg, st, owner)

            # 过滤本次运行已处理过的重复推文（如置顶或窗口重叠）
            fresh_medias: list[Media] = []
            for media in detail.medias:
                if media.entryId not in st.seen_tweet_ids:
                    st.seen_tweet_ids.add(media.entryId)
                    fresh_medias.append(media)

            if fresh_medias:
                yield fresh_medias

            # 权威信号 1：X 官方下发时间线终止指令
            if detail.terminated:
                logger.info(
                    owner,
                    "listening",
                    f"收到时间线结束标记 (TimelineTerminateTimeline)，共解析 {st.pages_received} 页",
                )
                return

            cursor_is_new = bool(detail.bottom_cursor and detail.bottom_cursor not in st.seen_bottom_cursors)
            if detail.bottom_cursor:
                st.seen_bottom_cursors.add(detail.bottom_cursor)

            # 权威信号 2：有效空页（纯文字推文 raw_entry_count > 0，不会误判）
            if detail.raw_entry_count == 0:
                st.empty_packet_streak += 1
                if not cursor_is_new:
                    logger.info(
                        owner,
                        "listening",
                        f"收到空时间线页且无推进游标，确认已到达底部（共解析 {st.pages_received} 页）",
                    )
                    return
                st.has_next_cursor = True
                if st.empty_packet_streak >= 5:
                    logger.info(
                        owner,
                        "listening",
                        f"连续 {st.empty_packet_streak} 页无可见推文，判定已到达有效内容底部（共解析 {st.pages_received} 页）",
                    )
                    return
                logger.debug(
                    owner,
                    "listening",
                    f"第 {st.pages_received} 页无可见推文但存在新游标，继续向下翻页 ({st.empty_packet_streak}/5)",
                )
            else:
                st.empty_packet_streak = 0
                st.has_next_cursor = cursor_is_new

            if max_pages is not None and st.pages_received >= max_pages:
                logger.info(owner, "listening", f"已达到最大页数限制 ({max_pages} 页)，停止翻页")
                return

        if last_outcome == "rate_limit" and pending_rate_limit is not None:
            rl_headers, rl_reason = pending_rate_limit
            await tab._handle_rate_limit_wait(rl_headers, cfg.max_rl_wait, owner, reason=rl_reason)
            now = time.monotonic()
            st.last_packet_time = now
            st.last_progress_time = now
            st.no_packet_streak = 0
            st.stall_recovery_stage = 0
            st.consecutive_errors = 0
            st.spinner_since = None
            st.inflight_logged = False
            continue

        if last_outcome == "error":
            await asyncio.sleep(min(2.0 * st.consecutive_errors, 10.0))
            st.last_progress_time = time.monotonic()
            st.no_packet_streak = 0
            st.stall_recovery_stage = 0
            await tab.click_retry_if_present()
            await tab._scroll_stepped_recovery(up_px=2000, steps=3, pause_sec=0.4, step_delay=0.15)
            continue

        if last_outcome == "valid":
            await _pace_and_scroll_next(tab, cfg, st, owner)
            continue

        if await handle_no_packets_stall(tab, cfg, st, owner):
            return
