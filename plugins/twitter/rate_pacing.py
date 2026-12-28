"""
Twitter / X 配额追踪、全窗口平滑控速与全局跨画师发车节拍器 (plugins/twitter/rate_pacing.py)。

职责：
1. 跨画师全局记录各 X GraphQL 端点的 x-rate-limit-limit / remaining / reset 与同窗口 EMA 单次消耗估算；
2. 基于剩余窗口时长与安全余量执行全窗口比例平滑控速（跨画师与单页翻页复用同一算法），避免前半程狂冲后触发 600s+ 罚站；
3. 提供进程级全局跨画师发车节拍锁（ArtistSwitchPacer），避免多标签页并发或标签页重建绕过 tab_switch_delay。
"""

from __future__ import annotations

import asyncio
import random
import time
from typing import Callable


def extract_graphql_endpoint(url: str) -> str:
    """从 X GraphQL URL 中提取端点名（如 UserPhotoTimeline / UserMedia / Likes）。"""
    if "/graphql/" in url:
        tail = url.split("/graphql/", 1)[1].split("?", 1)[0]
        parts = tail.split("/")
        return parts[1] if len(parts) >= 2 else parts[0]
    return "graphql"


def _compute_reserve(limit: float) -> float:
    """为每个配额窗口保留安全余量（约 6%，夹紧在 2~5 次），避免贴地飞行硬撞 HTTP 429。"""
    return float(max(2, min(5, int(round(max(1.0, limit) * 0.06)))))


class TwitterQuotaTracker:
    """跨画师全局 X GraphQL 配额桶追踪与全窗口平滑控速器。"""

    def __init__(self) -> None:
        self._buckets: dict[str, dict[str, float]] = {}

    @property
    def buckets(self) -> dict[str, dict[str, float]]:
        return self._buckets

    def reset(self) -> None:
        self._buckets.clear()

    def record_rate_limit(
        self,
        url: str,
        headers: dict[str, str],
        status: int | None,
        *,
        now: float | None = None,
    ) -> None:
        """记录单次 GraphQL 响应头中的限流信息，并动态更新同窗口单次消耗 EMA。"""
        ep = extract_graphql_endpoint(url)
        cur_now = time.time() if now is None else float(now)

        bucket = self._buckets.get(ep)
        is_new = bucket is None
        if bucket is None:
            bucket = {
                "remaining": 50.0,
                "limit": 50.0,
                "reset": 0.0,
                "hit_429": 0.0,
                "cost_ema": 1.2,
            }
            self._buckets[ep] = bucket

        prev_rem = bucket["remaining"]
        prev_reset = bucket["reset"]

        rem_raw = headers.get("x-rate-limit-remaining")
        lim_raw = headers.get("x-rate-limit-limit")
        rst_raw = headers.get("x-rate-limit-reset")

        new_rem: float | None = None
        if rem_raw is not None and str(rem_raw).isdigit():
            new_rem = float(int(rem_raw))
            bucket["remaining"] = new_rem

        if lim_raw is not None and str(lim_raw).isdigit():
            bucket["limit"] = max(1.0, float(int(lim_raw)))

        new_reset: float | None = None
        if rst_raw is not None:
            try:
                new_reset = float(rst_raw)
                bucket["reset"] = new_reset
            except ValueError:
                pass

        # 同一 15 分钟窗口内配额下降时，更新单次请求/切换消耗的指数移动平均（EMA）
        if not is_new and new_rem is not None:
            eff_reset = new_reset if new_reset is not None else prev_reset
            same_window = prev_reset > 0 and eff_reset > 0 and abs(eff_reset - prev_reset) <= 10.0
            if same_window and prev_rem > new_rem:
                delta = min(8.0, prev_rem - new_rem)
                bucket["cost_ema"] = max(1.0, min(8.0, 0.6 * bucket["cost_ema"] + 0.4 * delta))
            elif prev_reset > 0 and eff_reset > prev_reset + 10.0:
                # 跨入新重置窗口，温和回落均耗估值但保留近期经验
                bucket["cost_ema"] = max(1.0, min(8.0, 0.7 * bucket["cost_ema"] + 0.3 * 1.2))

        if status == 429:
            bucket["remaining"] = 0.0
            bucket["hit_429"] = cur_now
            if bucket["reset"] <= cur_now:
                bucket["reset"] = cur_now + 75.0

    def compute_adaptive_switch_wait(
        self,
        base_delay: float,
        *,
        max_rl_wait: float = 900.0,
        now: float | None = None,
    ) -> tuple[float, str]:
        """结合全局剩余配额、窗口剩余时间与单次均耗，计算切换下一位画师前的最优平滑等待秒数。"""
        cur_now = time.time() if now is None else float(now)
        best_wait = 0.0
        reason = ""

        for ep, b in self._buckets.items():
            reset_ts = float(b.get("reset") or 0.0)
            if reset_ts <= cur_now:
                continue

            window_left = reset_ts - cur_now
            limit = max(1.0, float(b.get("limit", 50.0)))
            rem = max(0.0, float(b.get("remaining", limit)))
            cost = max(1.0, min(8.0, float(b.get("cost_ema", 1.2))))
            reserve = _compute_reserve(limit)
            ratio = rem / limit

            if rem <= 0:
                w = min(max_rl_wait, max(12.0, window_left + 3.0))
                cand_reason = f"{ep} 配额已耗尽 (0/{int(limit)})，等待窗口重置"
            elif rem <= 1:
                w = min(max_rl_wait, max(15.0, window_left + 3.0))
                cand_reason = f"{ep} 仅余 {int(rem)}/{int(limit)} 配额，提前等待窗口重置防 429"
            else:
                usable_rem = max(1.0, rem - reserve)
                slots_left = max(1.0, usable_rem / cost)
                ideal_pace = window_left / slots_left

                if ratio <= 0.25 or slots_left <= 4.0:
                    if ideal_pace > base_delay * 0.9 or rem <= reserve + cost:
                        cap = min(max_rl_wait, 180.0, window_left + 3.0)
                        w = min(cap, max(base_delay * 1.6, ideal_pace * 1.05))
                        cand_reason = (
                            f"{ep} 剩余配额极低 ({int(rem)}/{int(limit)}，均耗~{cost:.1f})，主动跨主页平滑降速"
                        )
                    else:
                        w = 0.0
                        cand_reason = ""
                elif ratio <= 0.55 or slots_left <= 10.0:
                    if ideal_pace > base_delay * 1.05:
                        cap = min(max_rl_wait, 120.0, window_left + 3.0)
                        w = min(cap, max(base_delay * 1.2, ideal_pace * 0.85))
                        cand_reason = (
                            f"{ep} 剩余配额偏低 ({int(rem)}/{int(limit)}，均耗~{cost:.1f})，全窗口平摊请求间隔"
                        )
                    else:
                        w = 0.0
                        cand_reason = ""
                else:
                    w = 0.0
                    cand_reason = ""

            if w > best_wait:
                best_wait = w
                reason = cand_reason

        return best_wait, reason

    def compute_page_pace(
        self,
        headers: dict[str, str],
        base_scroll_delay: float,
        *,
        max_rl_wait: float = 900.0,
        now: float | None = None,
    ) -> tuple[float, float, str]:
        """
        根据单次时间线响应头计算翻页控速参数。
        返回 (rate_limit_factor, wait_reset_sec, log_message)。
        """
        rem_raw = headers.get("x-rate-limit-remaining")
        if rem_raw is None or not str(rem_raw).isdigit():
            return 1.0, 0.0, ""

        remaining = int(rem_raw)
        lim_raw = headers.get("x-rate-limit-limit")
        limit = int(lim_raw) if (lim_raw is not None and str(lim_raw).isdigit() and int(lim_raw) > 0) else 50

        rst_raw = headers.get("x-rate-limit-reset")
        reset_ts = 0.0
        if rst_raw is not None:
            try:
                reset_ts = float(rst_raw)
            except ValueError:
                reset_ts = 0.0

        cur_now = time.time() if now is None else float(now)
        window_left = max(0.0, reset_ts - cur_now) if reset_ts > cur_now else 0.0
        base = max(0.5, float(base_scroll_delay))
        reserve = _compute_reserve(float(limit))
        ratio = remaining / max(1, limit)

        if remaining <= 1 and window_left > 0:
            wait_sec = min(max_rl_wait, max(5.0, window_left + 3.0))
            return (
                4.0,
                wait_sec,
                f"X API 剩余配额即将耗尽 ({remaining}/{limit})，翻下一页前将等待窗口重置 ({wait_sec:.0f}s)",
            )

        if window_left > 0 and (ratio <= 0.45 or remaining <= 12):
            usable_rem = max(1.0, float(remaining) - reserve)
            ideal_delay = window_left / usable_rem
            if ratio <= 0.20 or remaining <= 5:
                target = min(45.0, max(base * 3.0, ideal_delay * 0.85))
                factor = max(1.0, target / base)
                return factor, 0.0, f"X API 剩余配额极低 ({remaining}/{limit})，翻页间隔平滑降至 ~{target:.1f}s"
            if ideal_delay > base * 1.3 or remaining <= 10:
                target = min(25.0, max(base * 2.0, ideal_delay * 0.65))
                factor = max(1.0, target / base)
                return factor, 0.0, f"X API 剩余配额偏低 ({remaining}/{limit})，翻页间隔平滑放慢至 ~{target:.1f}s"
            return 1.0, 0.0, ""

        if remaining <= 5:
            return 4.0, 0.0, f"X API 剩余配额极低 ({remaining}/{limit})，翻页间隔降速 4 倍"
        if remaining <= 10:
            return 2.5, 0.0, f"X API 剩余配额偏低 ({remaining}/{limit})，自动放慢翻页频率"
        return 1.0, 0.0, ""


class ArtistSwitchPacer:
    """
    进程级全局跨画师发车节拍器：
    - 统一串行化跨画师跳转计时（不依赖单个标签页自身的 last_used），多标签页或标签页重建均无法绕过 tab_switch_delay；
    - 首位画师零等待立即出发，从第 2 位画师起严格执行 基准间隔 + 配额自适应平摊 + 周期性画师中场休息。
    """

    def __init__(self, quota_tracker: TwitterQuotaTracker) -> None:
        self._quota = quota_tracker
        self._lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._artists_started: int = 0
        self._artists_switched: int = 0
        self._last_release_mono: float = 0.0
        self._last_dispatch_mono: float = 0.0

    def _ensure_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._loop is not loop or self._lock is None:
            self._loop = loop
            self._lock = asyncio.Lock()
        return self._lock

    def reset(self) -> None:
        self._artists_started = 0
        self._artists_switched = 0
        self._last_release_mono = 0.0
        self._last_dispatch_mono = 0.0

    def mark_artist_finished(self, *, now_mono: float | None = None) -> None:
        self._last_release_mono = time.monotonic() if now_mono is None else float(now_mono)

    async def wait_before_next_artist(
        self,
        *,
        switch_delay: float,
        artist_rest_every: int = 8,
        artist_rest_min: float = 15.0,
        artist_rest_max: float = 26.0,
        max_rl_wait: float = 900.0,
        log_fn: Callable[[str], None] | None = None,
        sleep_fn: Callable[[float], asyncio.Future | asyncio.Coroutine] | None = None,
    ) -> float:
        """在启动下一位画师前执行全局节拍等待，返回实际等待秒数。"""
        lock = self._ensure_lock()
        do_sleep = sleep_fn or asyncio.sleep

        async with lock:
            if self._artists_started == 0:
                self._artists_started = 1
                self._last_dispatch_mono = time.monotonic()
                return 0.0

            self._artists_started += 1
            self._artists_switched += 1

            base_delay = max(0.0, float(switch_delay))
            target_wait = base_delay * random.uniform(0.85, 1.25) if base_delay > 0 else 0.0
            wait_reason = ""

            adaptive_w, adaptive_reason = self._quota.compute_adaptive_switch_wait(
                base_delay,
                max_rl_wait=max_rl_wait,
            )
            if adaptive_w > target_wait:
                target_wait = adaptive_w
                wait_reason = adaptive_reason

            rest_every = max(0, int(artist_rest_every))
            if rest_every > 0 and self._artists_switched % rest_every == 0:
                r_min = max(0.0, float(artist_rest_min))
                r_max = max(r_min, float(artist_rest_max))
                rest_w = random.uniform(r_min, r_max)
                if rest_w > target_wait:
                    target_wait = rest_w
                    wait_reason = f"已连续跳转 {self._artists_switched} 位画师，执行防 429 拟人中场休息"

            now_mono = time.monotonic()
            anchor = max(self._last_release_mono, self._last_dispatch_mono)
            remaining = target_wait - (now_mono - anchor) if anchor > 0 else target_wait

            waited = 0.0
            if remaining > 0:
                if log_fn is not None and (wait_reason or remaining >= 1.0):
                    msg = (
                        f"{wait_reason}，冷却 {remaining:.1f}s..."
                        if wait_reason
                        else f"跨画师主页拟人跳转冷却 {remaining:.1f}s..."
                    )
                    log_fn(msg)
                await do_sleep(remaining)
                waited = remaining

            self._last_dispatch_mono = time.monotonic()
            return waited
