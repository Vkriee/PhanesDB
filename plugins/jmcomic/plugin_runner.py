"""JMComic 插件独立子进程入口 (plugins/jmcomic/plugin_runner.py)。"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from typing import Any

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(PLUGIN_DIR))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.creeper import logger
from core.plugin_sdk import (
    SlidingThroughputMeter,
    configure_utf8_stdio,
    emit_event,
    install_structured_logger,
    start_stdin_control_loop,
)
from plugins.jmcomic.config import DB_PATH, load_jmcomic_config, redact_secrets
from plugins.jmcomic.spider import JMComicSpider, set_event_emitter


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PhanesDB JMComic Cats Plugin Runner")
    parser.add_argument("--mode", choices=["traverse", "update"], default=None)
    parser.add_argument("--single-creator", type=str, default=None)
    parser.add_argument("--max-pages", type=int, default=None)
    return parser.parse_args()


async def _run_round(
    args: argparse.Namespace,
    effective_mode: str,
    round_num: int,
    stop_event: asyncio.Event,
) -> dict[str, Any]:
    cfg = load_jmcomic_config(PLUGIN_DIR, resolve_global=True)

    spider = JMComicSpider(
        cfg=cfg,
        db_path=DB_PATH,
        plugin_dir=PLUGIN_DIR,
        mode=effective_mode,
        single_creator=args.single_creator,
        max_pages=args.max_pages,
        stop_event=stop_event,
        emit_fn=emit_event,
    )

    start = time.monotonic()
    throughput = SlidingThroughputMeter(window_sec=15.0, started_at=start)
    stop_ticker = asyncio.Event()

    async def _ticker() -> None:
        while not stop_ticker.is_set():
            now = time.monotonic()
            elapsed = max(0.001, now - start)
            speed = throughput.sample(spider.stats["bytes"], now=now)
            emit_event(
                "status",
                {
                    "state": "running",
                    "mode": effective_mode,
                    "round": round_num,
                    "users": spider.total_albums,
                    "completed_users": spider.completed_albums,
                    "active_target": spider.active_target,
                    "active_page": spider.current_page_num,
                    "elapsed": round(elapsed, 1),
                    "speed_mb_s": speed,
                    **spider.stats,
                },
            )
            try:
                await asyncio.wait_for(stop_ticker.wait(), timeout=0.7)
            except asyncio.TimeoutError:
                pass

    ticker_task = asyncio.create_task(_ticker())
    try:
        await spider.run()
    finally:
        stop_ticker.set()
        try:
            await ticker_task
        except Exception:
            pass
        spider.close()

    now_end = time.monotonic()
    elapsed = now_end - start
    return {
        "users": spider.total_albums,
        "completed_users": spider.completed_albums,
        "active_target": spider.active_target,
        "active_page": spider.current_page_num,
        "elapsed": round(elapsed, 1),
        "speed_mb_s": throughput.sample(spider.stats["bytes"], now=now_end),
        **spider.stats,
    }


async def amain() -> None:
    configure_utf8_stdio()
    args = parse_args()
    install_structured_logger()
    set_event_emitter(emit_event)

    cfg = load_jmcomic_config(PLUGIN_DIR, resolve_global=True)
    effective_mode = (args.mode or cfg.get("run_mode") or "update").strip().lower()
    if effective_mode not in ("traverse", "update"):
        effective_mode = "update"
    if args.single_creator and args.mode is None:
        effective_mode = "update"

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    holder: dict[str, asyncio.Task | None] = {"task": None}
    start_stdin_control_loop(loop, stop_event, holder)

    round_num = 1
    last_stats: dict[str, Any] = {
        "tweets": 0,
        "tags": 0,
        "downloaded": 0,
        "copied": 0,
        "skipped": 0,
        "failed": 0,
        "bytes": 0,
        "stubbed_images": 0,
        "speed_mb_s": 0.0,
        "users": 0,
        "completed_users": 0,
        "active_target": "",
        "active_page": 0,
        "elapsed": 0.0,
    }

    try:
        if not stop_event.is_set():
            rtask = asyncio.create_task(_run_round(args, effective_mode, round_num, stop_event))
            holder["task"] = rtask
            last_stats = await rtask
    except asyncio.CancelledError:
        logger.info("JMComic", "lifecycle", "收到停止信号，正在优雅撤退并清理临时文件...")
    except Exception as exc:
        logger.error("JMComic", "lifecycle", f"运行异常: {redact_secrets(exc, cfg)}")
    finally:
        holder["task"] = None
        emit_event(
            "status",
            {
                "state": "stopped",
                "mode": effective_mode,
                "round": round_num,
                **last_stats,
            },
        )


def main() -> None:
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
