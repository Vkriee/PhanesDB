"""
EHentai 插件独立子进程入口 (plugins/ehentai/plugin_runner.py)。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from typing import Any

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(PLUGIN_DIR))
for p in (PROJECT_ROOT, PLUGIN_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from core_hooks import inspect_ehentai_cookies
from core.creeper import Downloader, Engine, logger, settings as creeper_settings
from core.plugin_sdk import (
    SlidingThroughputMeter,
    configure_utf8_stdio,
    emit_event,
    install_structured_logger,
    load_plugin_config,
    start_stdin_control_loop,
)
from spider import EHentaiFavoritesSpider, set_event_emitter

DB_PATH = os.path.join(PLUGIN_DIR, "data", "ehentai.db")


def _load_cfg() -> dict[str, Any]:
    return load_plugin_config(PLUGIN_DIR)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PhanesDB EHentai Cats Plugin Runner")
    parser.add_argument("--mode", choices=["traverse", "update"], default=None)
    parser.add_argument("--single-creator", type=str, default=None)
    parser.add_argument("--max-pages", type=int, default=None)
    return parser.parse_args()


async def _run_round(args: argparse.Namespace, effective_mode: str, round_num: int) -> dict[str, Any]:
    cfg = _load_cfg()
    creeper_settings.apply_dict(cfg.get("downloader") or {}, source_name="ehentai")

    cookies_str = str(cfg.get("auth", {}).get("cookies") or "").strip()
    ck_info = inspect_ehentai_cookies(cookies_str)
    if not cookies_str or not ck_info.get("logged_in"):
        logger.error("EHentaiPlugin", "auth", "未配置有效的 EHentai Cookies (缺少 ipb_member_id/ipb_pass_hash)，请点击右上角「更新 Cookies」")
        empty = {
            "tweets": 0, "tags": 0, "downloaded": 0, "copied": 0, "skipped": 0,
            "failed": 0, "bytes": 0, "stubbed_images": 0, "elapsed": 0.0,
            "users": 0, "completed_users": 0, "active_target": "", "active_page": 0, "speed_mb_s": 0.0,
        }
        emit_event("status", {"state": "running", "mode": effective_mode, "round": round_num, **empty})
        return empty

    crawler_cfg = cfg.get("crawler") or {}
    html_conc = max(1, int(crawler_cfg.get("html_concurrency", 2)))
    d_min = max(0.5, float(crawler_cfg.get("html_delay_min", 1.5)))
    d_max = max(d_min, float(crawler_cfg.get("html_delay_max", 3.0)))
    img_conc = max(1, int(crawler_cfg.get("image_concurrency", 4)))
    img_delay = max(0.0, float(crawler_cfg.get("image_delay", 0.2)))
    proxy_val = (cfg.get("downloader") or {}).get("proxy")

    downloader = Downloader(
        proxy=proxy_val if proxy_val else None,
        host_policies={
            "e-hentai.org": {"concurrency": html_conc, "delay_range": (d_min, d_max)},
            "exhentai.org": {"concurrency": html_conc, "delay_range": (d_min, d_max)},
            "__default__": {"concurrency": img_conc, "delay": img_delay},
        },
    )

    crawl_mode = "traverse" if effective_mode == "traverse" else "update"
    spider = EHentaiFavoritesSpider(
        cfg=cfg,
        db_path=DB_PATH,
        downloader=downloader,
        mode=crawl_mode,
        single_creator=args.single_creator,
        max_pages=args.max_pages,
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
                    "users": spider.total_galleries,
                    "completed_users": spider.completed_galleries,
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
    engine = Engine(downloader=downloader)
    try:
        await engine.run([spider], max_concurrent_spiders=1)
    finally:
        stop_ticker.set()
        try:
            await ticker_task
        except Exception:
            pass

    now_end = time.monotonic()
    elapsed = now_end - start
    return {
        "users": spider.total_galleries,
        "completed_users": spider.completed_galleries,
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

    cfg = _load_cfg()
    effective_mode = (args.mode or cfg.get("run_mode") or "update").strip().lower()
    if args.single_creator and args.mode is None:
        effective_mode = "update"

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    holder: dict[str, asyncio.Task | None] = {"task": None}
    start_stdin_control_loop(loop, stop_event, holder)

    round_num = 1
    last_stats: dict[str, Any] = {
        "tweets": 0, "tags": 0, "downloaded": 0, "copied": 0, "skipped": 0,
        "failed": 0, "bytes": 0, "stubbed_images": 0, "speed_mb_s": 0.0,
        "users": 0, "completed_users": 0, "active_target": "", "active_page": 0,
    }

    try:
        if not stop_event.is_set():
            rtask = asyncio.create_task(_run_round(args, effective_mode, round_num))
            holder["task"] = rtask
            try:
                last_stats = await rtask
            except asyncio.CancelledError:
                if stop_event.is_set():
                    logger.info("EHentaiPlugin", "stop", "收到平滑停止指令，正在退出...")
                else:
                    raise
            finally:
                holder["task"] = None
    finally:
        emit_event(
            "status",
            {
                "state": "stopped",
                "mode": effective_mode,
                "round": round_num,
                **last_stats,
            },
        )


if __name__ == "__main__":
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass
