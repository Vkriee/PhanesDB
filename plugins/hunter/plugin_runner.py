"""
哈基米独立子进程入口 (plugins/hunter/plugin_runner.py)。

职责：
1. 接收 stdin 控制指令：PAUSE / RESUME / STOP（仅用户显式按下停止时才完全停止）
2. 启动 HuntSessionRunner 执行多图站漫游、初筛排序与待审核暂存管线
3. 兼容导出 LibraryDedupIndex 与 _run_hunt_session
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import threading

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.plugin_sdk import configure_utf8_stdio, emit_event
from plugins.hunter.dedup_index import LibraryDedupIndex
from plugins.hunter.hunt_loop import PLUGIN_DIR, run_hunt_session as _run_hunt_session

__all__ = [
    "LibraryDedupIndex",
    "PLUGIN_DIR",
    "PROJECT_ROOT",
    "_run_hunt_session",
    "main",
]


def main() -> None:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="once")
    parser.add_argument("--session-id", default="default")
    args, _ = parser.parse_known_args()

    sid = args.session_id
    stop_ev = threading.Event()
    paused_ev = threading.Event()

    def _stdin_loop() -> None:
        for raw in sys.stdin:
            cmd = raw.strip()
            if not cmd:
                continue
            if cmd == "STOP":
                emit_event("hunt_mascot_state", {"session_id": sid, "mascot_state": "aborted"})
                stop_ev.set()
                break
            if cmd == "PAUSE":
                paused_ev.set()
                emit_event("hunt_mascot_state", {"session_id": sid, "mascot_state": "paused"})
            elif cmd == "RESUME":
                paused_ev.clear()
                emit_event("hunt_mascot_state", {"session_id": sid, "mascot_state": "hunting"})

    threading.Thread(target=_stdin_loop, daemon=True).start()
    asyncio.run(
        _run_hunt_session(
            sid=sid,
            stop_ev=stop_ev,
            paused_ev=paused_ev,
        )
    )


if __name__ == "__main__":
    main()
