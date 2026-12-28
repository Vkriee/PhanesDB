"""推理子进程防卡顿档位与休眠参数辅助"""

from __future__ import annotations

import os
from typing import Any, Callable


def _max_prefetch_workers() -> int:
    return min(4, max(2, (os.cpu_count() or 4) // 2))


PACING_PROFILES: dict[str, dict[str, Any]] = {
    "eco": {"num_workers": 1, "max_queue_size": 2, "gpu_batch_size": 1, "lower_priority": True, "per_item_sleep_ms": 50.0, "ui_busy_sleep_ms": 150.0},
    "balanced": {"num_workers": 1, "max_queue_size": 3, "gpu_batch_size": 1, "lower_priority": True, "per_item_sleep_ms": 20.0, "ui_busy_sleep_ms": 90.0},
    "fast": {"num_workers": 2, "max_queue_size": 4, "gpu_batch_size": 1, "lower_priority": True, "per_item_sleep_ms": 5.0, "ui_busy_sleep_ms": 60.0},
    "max": {"num_workers": _max_prefetch_workers(), "max_queue_size": 24, "gpu_batch_size": 16, "lower_priority": False, "per_item_sleep_ms": 0.0, "ui_busy_sleep_ms": 0.0},
}
PACING_MODE_MS: dict[str, float] = {mode: float(prof["per_item_sleep_ms"]) for mode, prof in PACING_PROFILES.items()}
DEFAULT_UI_BUSY_PACING_MS = 60.0
MAX_PACING_MS = 500.0
_SLEEP_SLICE_S = 0.025


def _resolve_pacing_ms(mode_or_ms: Any, default_ms: float = 20.0) -> float:
    if isinstance(mode_or_ms, (int, float)) and not isinstance(mode_or_ms, bool):
        return max(0.0, min(MAX_PACING_MS, float(mode_or_ms)))
    key = str(mode_or_ms or "").strip().lower()
    return PACING_MODE_MS.get(key, default_ms)


def compute_effective_pacing_ms(
    cur_mode: str,
    cur_base: float,
    busy_until: float,
    busy_ms: float,
    now: float,
    *,
    mode_override: str | None = None,
    strict_profile: bool = False,
) -> float:
    """结合当前档位、覆盖档位与前台忙碌心跳窗口计算实际批间休眠毫秒数。"""
    mode = mode_override if (mode_override and mode_override in PACING_PROFILES) else cur_mode
    if mode == "max":
        return 0.0
    base_ms = float(PACING_PROFILES[mode]["per_item_sleep_ms"]) if (strict_profile or mode != cur_mode) else cur_base
    if now < busy_until:
        return max(base_ms, float(PACING_PROFILES[mode]["ui_busy_sleep_ms"]), busy_ms)
    return base_ms


def run_sliced_pacing_sleep(
    ms: float,
    *,
    sleep_fn: Callable[[float], None],
    should_abort: Callable[[], bool],
    history: list[float],
) -> float:
    """按固定时间片分段休眠，支持随时响应停机或档位切换至 max。"""
    if ms <= 0:
        return 0.0
    remaining_s, slept_s = ms / 1000.0, 0.0
    while remaining_s > 0.0:
        if should_abort():
            break
        step = min(remaining_s, _SLEEP_SLICE_S)
        sleep_fn(step)
        slept_s += step
        remaining_s -= step
    slept_ms = round(slept_s * 1000.0, 2)
    if slept_ms > 0:
        history.append(slept_ms)
        if len(history) > 200:
            del history[:-200]
    return slept_ms
