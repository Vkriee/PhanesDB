"""
Twitter / X 时间线监听状态数据结构与无新包停滞诊断/4 阶段渐进回拉恢复 (plugins/twitter/tab_recovery.py)。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import random
import time
from typing import Any

import config
from core.creeper import logger


@dataclass
class _ListeningConfig:
    stall_timeout: float
    end_confirm_timeout: float
    inflight_timeout: float
    page_load_timeout: float
    base_scroll_delay: float
    human_rest_every: int
    human_rest_min: float
    human_rest_max: float
    max_rl_wait: float
    activate_on_stall: bool

    @classmethod
    def from_config(cls) -> "_ListeningConfig":
        human_rest_min = float(getattr(config, "human_rest_min", 4.0))
        return cls(
            stall_timeout=float(getattr(config, "scroll_timeout", 35.0)),
            end_confirm_timeout=float(getattr(config, "end_confirm_timeout", 8.0)),
            inflight_timeout=float(getattr(config, "inflight_timeout", 45.0)),
            page_load_timeout=float(getattr(config, "page_load_timeout", 25.0)),
            base_scroll_delay=float(getattr(config, "scroll_delay", 1.8)),
            human_rest_every=max(0, int(getattr(config, "human_rest_every_pages", 12))),
            human_rest_min=human_rest_min,
            human_rest_max=max(human_rest_min, float(getattr(config, "human_rest_max", 8.0))),
            max_rl_wait=float(getattr(config, "max_rate_limit_wait", 900.0)),
            activate_on_stall=bool(getattr(config, "activate_tab_on_stall", True)),
        )


@dataclass
class _ListeningState:
    seen_tweet_ids: set[str] = field(default_factory=set)
    seen_bottom_cursors: set[str] = field(default_factory=set)
    has_next_cursor: bool = False
    last_packet_time: float = field(default_factory=time.monotonic)
    last_progress_time: float = 0.0
    last_scroll_height: int = 0
    empty_packet_streak: int = 0
    no_packet_streak: int = 0
    stall_recovery_stage: int = 0
    consecutive_errors: int = 0
    inflight_logged: bool = False
    spinner_since: float | None = None
    activated_for_stall: bool = False
    reloaded_for_first_page: bool = False
    pages_received: int = 0
    rate_limit_factor: float = 1.0
    pending_reset_wait: float = 0.0
    next_human_rest_page: int = 0

    def __post_init__(self) -> None:
        if self.last_progress_time == 0.0:
            self.last_progress_time = self.last_packet_time

    @classmethod
    def create(cls, cfg: _ListeningConfig) -> "_ListeningState":
        now = time.monotonic()
        next_rest = (
            max(4, cfg.human_rest_every + random.randint(-2, 2))
            if (cfg.human_rest_every > 0 and cfg.base_scroll_delay >= 0.2)
            else 0
        )
        return cls(
            last_packet_time=now,
            last_progress_time=now,
            next_human_rest_page=next_rest,
        )


async def handle_no_packets_stall(
    tab: Any,
    cfg: _ListeningConfig,
    st: _ListeningState,
    owner: str,
) -> bool:
    """
    无新包到达时的停滞诊断与 4 阶段渐进回拉恢复。
    返回 True 表示确认已到达底部或超时应当终止监听，返回 False 表示继续下一轮等待。
    """
    st.no_packet_streak += 1
    now = time.monotonic()
    elapsed_since_packet = now - st.last_packet_time
    elapsed_since_progress = now - st.last_progress_time

    # 1. 若已有匹配的 GraphQL 请求在途，耐心等待其返回，不盲目超时或反复回拉
    inflight_age = tab.oldest_inflight_age()
    if inflight_age is not None and inflight_age < cfg.inflight_timeout:
        if inflight_age >= 8.0 and not st.inflight_logged:
            st.inflight_logged = True
            logger.info(
                owner,
                "listening",
                f"下一页 GraphQL 请求仍在传输中 (已等待 {inflight_age:.1f}s)，继续等待响应...",
            )
        return False

    # 2. 采样页面真实 DOM 状态
    state = await tab._inspect_page_state()
    viewport_w = int(state.get("innerWidth", 1000)) if state else 1000
    viewport_h = int(state.get("innerHeight", 800)) if state else 800
    is_hidden = bool(state.get("hidden", False)) if state else False
    has_spinner = bool(state.get("hasSpinner", False)) if state else False

    if state:
        # 2a. 出现重试 / 加载更多按钮 -> 立即点击恢复
        if state.get("hasRetry"):
            clicked = await tab.click_retry_if_present()
            if clicked:
                logger.info(
                    owner,
                    "listening",
                    f"检测到页面恢复按钮 ({state.get('retryText') or 'Retry'}) 并已点击，继续等待...",
                )
                st.last_progress_time = time.monotonic()
                st.no_packet_streak = 0
                st.stall_recovery_stage = 0
                st.spinner_since = None
                return False

        # 2b. 首屏即为明确空状态（如用户无视频/无点赞）-> 快速结束
        if (
            st.pages_received == 0
            and state.get("hasEmptyState")
            and elapsed_since_packet >= min(4.0, cfg.stall_timeout)
        ):
            logger.info(
                owner,
                "listening",
                f"页面显示空状态 ({state.get('emptyText') or '无内容'})，确认无需继续翻页",
            )
            return True

        # 2b-2. 首屏未捕获到任何 GraphQL 包，但浏览器已渲染出内容（常因 SPA 内存缓存/竞态）-> 强制刷新一次重新抓包
        if st.pages_received == 0:
            if (
                is_hidden
                and cfg.activate_on_stall
                and not st.activated_for_stall
                and elapsed_since_packet >= min(4.0, cfg.stall_timeout * 0.2)
            ):
                logger.info(owner, "listening", "首屏等待期间标签页位于后台，提前激活前台以解除渲染节流...")
                await tab._bring_to_front()
                st.activated_for_stall = True
                await asyncio.sleep(0.25)

            cell_count = int(state.get("cellCount", 0))
            reload_threshold = min(8.0, max(4.0, cfg.stall_timeout * 0.30))
            if (
                not st.reloaded_for_first_page
                and elapsed_since_packet >= reload_threshold
                and cell_count > 0
                and tab.oldest_inflight_age() is None
            ):
                st.reloaded_for_first_page = True
                logger.warning(
                    owner,
                    "listening",
                    f"检测到页面已加载 (DOM 单元={cell_count}) 但未捕获首屏时间线数据包，正在刷新页面重新捕获...",
                )
                try:
                    if hasattr(tab, "refresh_for_capture"):
                        await tab.refresh_for_capture()
                    else:
                        await tab.reload(ignore_cache=False)
                except Exception as ex:
                    logger.debug(owner, "listening", f"刷新首屏失败(忽略): {ex}")
                now_reloaded = time.monotonic()
                st.last_packet_time = now_reloaded
                st.last_progress_time = now_reloaded
                st.last_scroll_height = 0
                st.no_packet_streak = 0
                st.stall_recovery_stage = 0
                st.spinner_since = None
                return False

    # 页面刚导航尚未收到第 1 页时，先给首屏加载一点时间再开始主动滚动
    if st.pages_received == 0 and st.no_packet_streak < 2:
        return False

    hard_packet_cap = max(cfg.stall_timeout * 1.8, cfg.inflight_timeout + 15.0)
    if state and elapsed_since_packet < hard_packet_cap:
        cur_sh = int(state.get("scrollHeight", 0))
        dist_bottom = int(state.get("distanceToBottom", 0))

        # 2c. 页面高度仍在增长，或当前根本还没滚到底部 -> 先滚到底部，不计作卡死
        if cur_sh > st.last_scroll_height + 50:
            st.last_scroll_height = cur_sh
            st.last_progress_time = now
            await tab._scroll_bottom()
            return False
        if dist_bottom > 150 and st.stall_recovery_stage == 0 and st.no_packet_streak <= 2:
            await tab._scroll_bottom()
            return False

        # 2d. 时间线底部存在可见加载旋转动画 -> 前端仍在加载，先耐心观察再决定是否回拉
        if has_spinner:
            if st.spinner_since is None:
                st.spinner_since = now
            if st.stall_recovery_stage == 0 and (now - st.spinner_since) < min(10.0, cfg.stall_timeout * 0.35):
                if dist_bottom > 20:
                    await tab._scroll_bottom()
                return False
        else:
            st.spinner_since = None

    # 3. 按“是否有后续游标”区分有效超时阈值
    if st.pages_received == 0:
        effective_timeout = min(cfg.stall_timeout, cfg.page_load_timeout)
    elif st.has_next_cursor:
        effective_timeout = max(cfg.stall_timeout, cfg.inflight_timeout) if has_spinner else cfg.stall_timeout
    else:
        effective_timeout = (
            min(cfg.stall_timeout, 20.0) if has_spinner else min(cfg.end_confirm_timeout, cfg.stall_timeout)
        )

    min_recovery_stages = 3 if st.has_next_cursor else 1
    timed_out = (
        (elapsed_since_progress >= effective_timeout or elapsed_since_packet >= hard_packet_cap)
        and st.no_packet_streak >= 3
        and (st.stall_recovery_stage >= min_recovery_stages or elapsed_since_packet >= hard_packet_cap)
    )
    if timed_out:
        if await tab.click_retry_if_present():
            logger.info(owner, "listening", "退出前检测到页面重试按钮并已点击，继续等待...")
            st.last_progress_time = time.monotonic()
            st.no_packet_streak = 0
            st.stall_recovery_stage = 0
            return False

        if st.pages_received > 0 and not st.has_next_cursor:
            logger.info(
                owner,
                "listening",
                f"末页无后续游标且连续 {elapsed_since_packet:.1f}s 未收到新数据包，确认已到达底部（共解析 {st.pages_received} 页）",
            )
        elif st.pages_received == 0:
            logger.info(
                owner,
                "listening",
                f"连续 {elapsed_since_packet:.1f}s 未收到任何时间线数据包，停止当前页面（共解析 0 页）",
            )
        else:
            logger.warning(
                owner,
                "listening",
                (
                    f"连续 {elapsed_since_packet:.1f}s 未收到新数据包且多轮回拉恢复未果，停止当前页面"
                    f"（共解析 {st.pages_received} 页；末页仍有下一页游标，可能触发 X 前端加载限制/网络波动/后台节流，"
                    f"hidden={is_hidden}, spinner={has_spinner}）"
                ),
            )
        return True

    # 4. 渐进式多阶段回拉恢复（确保回拉距离超过 X 虚拟列表 rootMargin 触发区）
    await _run_progressive_recovery_stage(
        tab=tab,
        cfg=cfg,
        st=st,
        owner=owner,
        effective_timeout=effective_timeout,
        elapsed_since_packet=elapsed_since_packet,
        elapsed_since_progress=elapsed_since_progress,
        viewport_w=viewport_w,
        viewport_h=viewport_h,
        is_hidden=is_hidden,
    )
    return False


async def _run_progressive_recovery_stage(
    *,
    tab: Any,
    cfg: _ListeningConfig,
    st: _ListeningState,
    owner: str,
    effective_timeout: float,
    elapsed_since_packet: float,
    elapsed_since_progress: float,
    viewport_w: int,
    viewport_h: int,
    is_hidden: bool,
) -> None:
    stage2_at = min(6.0, effective_timeout * 0.20)
    stage3_at = min(13.0, effective_timeout * 0.40)
    stage4_at = min(23.0, effective_timeout * 0.65)
    fast_mode = effective_timeout < 5.0

    if st.stall_recovery_stage == 0:
        st.stall_recovery_stage = 1
        await tab._scroll_stepped_recovery(
            up_px=max(1500, int(viewport_h * 1.8)),
            steps=2,
            pause_sec=0.05 if fast_mode else 0.4,
            step_delay=0.03 if fast_mode else 0.16,
            viewport_w=viewport_w,
            viewport_h=viewport_h,
        )
    elif st.stall_recovery_stage == 1 and elapsed_since_progress >= stage2_at:
        st.stall_recovery_stage = 2
        logger.debug(owner, "listening", f"停顿 {elapsed_since_packet:.1f}s，执行深度回拉恢复 (Stage 2)")
        await tab._scroll_stepped_recovery(
            up_px=max(3500, int(viewport_h * 3.5)),
            steps=4,
            pause_sec=0.05 if fast_mode else 0.6,
            step_delay=0.03 if fast_mode else 0.2,
            viewport_w=viewport_w,
            viewport_h=viewport_h,
        )
    elif st.stall_recovery_stage == 2 and elapsed_since_progress >= stage3_at:
        st.stall_recovery_stage = 3
        if is_hidden and cfg.activate_on_stall and not st.activated_for_stall:
            logger.warning(
                owner,
                "listening",
                "检测到抓取标签页处于后台可能被 Chrome 节流，尝试激活标签页恢复加载...",
            )
            await tab._bring_to_front()
            st.activated_for_stall = True
            await asyncio.sleep(0.05 if fast_mode else 0.5)
        if st.has_next_cursor and not fast_mode:
            logger.info(
                owner,
                "listening",
                f"页面停顿 {elapsed_since_packet:.1f}s（仍有下一页游标），执行大跨度回拉恢复 (Stage 3)...",
            )
        await tab.click_retry_if_present()
        await tab._scroll_stepped_recovery(
            up_px=max(5000, int(viewport_h * 5.0)),
            steps=5,
            pause_sec=0.05 if fast_mode else 0.7,
            step_delay=0.03 if fast_mode else 0.22,
            viewport_w=viewport_w,
            viewport_h=viewport_h,
            send_end_key=True,
        )
    elif st.stall_recovery_stage == 3 and st.has_next_cursor and elapsed_since_progress >= stage4_at:
        st.stall_recovery_stage = 4
        if not fast_mode:
            logger.info(
                owner,
                "listening",
                f"页面停顿 {elapsed_since_packet:.1f}s，执行最终回拉恢复 (Stage 4)，继续等待至 {effective_timeout:.0f}s...",
            )
        await tab.click_retry_if_present()
        await tab._scroll_stepped_recovery(
            up_px=max(6500, int(viewport_h * 6.0)),
            steps=6,
            pause_sec=0.05 if fast_mode else 0.85,
            step_delay=0.03 if fast_mode else 0.24,
            viewport_w=viewport_w,
            viewport_h=viewport_h,
            send_end_key=True,
        )
    else:
        # 各阶段间隔内仅做轻触底 + 滚轮，避免频繁打断前端正在触发的请求
        await tab._scroll_bottom()
        await tab._dispatch_mouse_wheel(delta_y=600, x=viewport_w // 2, y=viewport_h // 2)
