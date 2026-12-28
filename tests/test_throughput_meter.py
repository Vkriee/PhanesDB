"""近 15 秒滑动窗口下载吞吐量统计器与插件接入回归测试。"""

from __future__ import annotations

import os
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.plugin_sdk import SlidingThroughputMeter
from plugins.hunter import hunt_pipeline


MB = 1024 * 1024


class SlidingThroughputMeterTests(unittest.TestCase):
    def test_startup_and_steady_rate(self) -> None:
        meter = SlidingThroughputMeter(window_sec=15.0, started_at=100.0)

        self.assertEqual(meter.sample(0, now=100.0), 0.0)
        self.assertEqual(meter.sample(0, now=102.0), 0.0)

        # 启动后 5 秒下载 10 MB -> 2.0 MB/s
        self.assertEqual(meter.sample(10 * MB, now=105.0), 2.0)

        # 持续以 2 MB/s 下载至第 25 秒（总计 50 MB）
        spd = 0.0
        for sec in range(6, 26):
            spd = meter.sample(sec * 2 * MB, now=100.0 + sec)
        self.assertEqual(spd, 2.0)

    def test_reflects_recent_15s_not_all_time(self) -> None:
        meter = SlidingThroughputMeter(window_sec=15.0, started_at=0.0)

        # 前 60 秒低速下载（0.5 MB/s，共 30 MB）
        total = 0
        for sec in range(1, 61):
            total += int(0.5 * MB)
            meter.sample(total, now=float(sec))

        # 最近 15 秒提速到 6 MB/s（新增 90 MB），若按全时间均速只有 (30+90)/75 = 1.6 MB/s
        spd = 0.0
        for sec in range(61, 76):
            total += 6 * MB
            spd = meter.sample(total, now=float(sec))

        self.assertEqual(spd, 6.0)

    def test_decays_to_zero_after_15s_idle(self) -> None:
        meter = SlidingThroughputMeter(window_sec=15.0, started_at=0.0)

        # 第 5 秒一次性落盘 30 MB
        self.assertEqual(meter.sample(30 * MB, now=5.0), 6.0)

        # 第 10 秒仍在 15 秒窗口内
        self.assertEqual(meter.sample(30 * MB, now=10.0), 3.0)

        # 持续采样到第 20 秒（距第 5 秒已满 15 秒且无新字节）
        for sec in range(11, 21):
            meter.sample(30 * MB, now=float(sec))
        self.assertEqual(meter.sample(30 * MB, now=20.7), 0.0)

    def test_resets_when_bytes_decrease(self) -> None:
        meter = SlidingThroughputMeter(window_sec=15.0, started_at=0.0)
        self.assertEqual(meter.sample(20 * MB, now=4.0), 5.0)

        # 新一轮重置 bytes 归零后不出现负数并重新计数
        self.assertEqual(meter.sample(0, now=5.0), 0.0)
        self.assertEqual(meter.sample(8 * MB, now=9.0), 2.0)

    def test_hunter_emit_status_uses_15s_sliding_window(self) -> None:
        emitted: list[tuple[str, dict]] = []
        clock = {"now": 100.0}

        runner = SimpleNamespace(
            sid="sess_123456",
            started_at=100.0,
            last_status_emit=0.0,
            pool_limit=20,
            seen_this_run=10,
            staged_this_run=4,
            wanderer=SimpleNamespace(total_bytes=0, downloaded_files=0, failed_requests=0),
            rank_pool=SimpleNamespace(total_size=lambda: 3),
            accepted_this_run=lambda: 2,
            pending_count=lambda: 4,
        )

        with (
            patch.object(hunt_pipeline, "emit_event", side_effect=lambda et, data: emitted.append((et, data))),
            patch.object(time, "monotonic", side_effect=lambda: clock["now"]),
        ):
            # 前 20 秒下载 20 MB（1 MB/s）
            for sec in range(1, 21):
                clock["now"] = 100.0 + sec
                runner.wanderer.total_bytes = sec * MB
                hunt_pipeline.emit_hunter_status(runner, force=True)

            # 随后 16 秒无新下载，近 15 秒吞吐应衰减归零（而非全时间均速 20/36 ≈ 0.56）
            for sec in range(21, 37):
                clock["now"] = 100.0 + sec
                runner.wanderer.total_bytes = 20 * MB
                hunt_pipeline.emit_hunter_status(runner, force=True)

        self.assertEqual(emitted[-1][0], "status")
        self.assertEqual(emitted[-1][1]["speed_mb_s"], 0.0)


if __name__ == "__main__":
    unittest.main()
