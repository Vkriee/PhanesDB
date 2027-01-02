"""Bilibili 插件独立子进程运行入口 (plugins/bilibili/plugin_runner.py)。

通过标准 stdout `@@EVENT@@{json}` 与 PluginManager 实时通信，通过 stdin 接收 `STOP` 与 `RESUME`。
"""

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

from core.plugin_sdk import (
  SlidingThroughputMeter,
  configure_utf8_stdio,
  emit_event,
  install_structured_logger,
  start_stdin_control_loop,
)
from plugins.bilibili.config import inspect_bilibili_cookies, load_bilibili_config
from plugins.bilibili.spider import BilibiliSpider


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
  """解析子进程 CLI 参数（模式、单目标与页数上限）。"""
  parser = argparse.ArgumentParser(description="PhanesDB Bilibili Plugin Runner")
  parser.add_argument("--mode", choices=["update", "traverse"], default=None)
  parser.add_argument("--single-creator", type=str, default=None, help="针对单个 UP 主或收藏夹执行抓取")
  parser.add_argument("--max-pages", type=int, default=None)
  return parser.parse_args(argv)


async def _run_round(
  args: argparse.Namespace,
  effective_mode: str,
  *,
  resume_event: asyncio.Event,
  stop_event: asyncio.Event,
) -> dict[str, Any]:
  cfg_data = load_bilibili_config(PLUGIN_DIR)
  cookie_str = str((cfg_data.get("auth") or {}).get("cookies") or "")
  empty = {
    "tweets": 0,
    "tags": 0,
    "downloaded": 0,
    "copied": 0,
    "skipped": 0,
    "failed": 0,
    "bytes": 0,
    "elapsed": 0.0,
    "users": 0,
    "completed_users": 0,
    "active_target": "",
    "active_page": 0,
    "speed_mb_s": 0.0,
  }
  if not inspect_bilibili_cookies(cookie_str).get("logged_in"):
    emit_event(
      "auth_error",
      {
        "kind": "cookie",
        "reason": "missing_cookies",
        "message": "需要包含 SESSDATA 的有效 Bilibili 登录 Cookie，请先同步或手动粘贴",
      },
    )
    emit_event("status", {"state": "running", "mode": effective_mode, "round": 1, **empty})
    return empty

  spider = BilibiliSpider(
    cfg_data,
    PLUGIN_DIR,
    mode=effective_mode,
    single_creator=args.single_creator,
    max_pages=args.max_pages,
    emitter=emit_event,
    resume_event=resume_event,
    stop_event=stop_event,
  )
  start = time.monotonic()
  throughput = SlidingThroughputMeter(window_sec=15.0, started_at=start)
  stop_ticker = asyncio.Event()

  async def _ticker() -> None:
    while not stop_ticker.is_set():
      now = time.monotonic()
      speed = throughput.sample(int(spider.stats.get("bytes") or 0), now=now)
      emit_event(
        "status",
        {
          "state": "running",
          "mode": effective_mode,
          "round": 1,
          "elapsed": round(max(0.001, now - start), 1),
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
    result_stats = await spider.run()
  finally:
    stop_ticker.set()
    try:
      await ticker_task
    except Exception:
      pass

  now_end = time.monotonic()
  result_stats["elapsed"] = round(max(0.001, now_end - start), 1)
  result_stats["speed_mb_s"] = throughput.sample(int(result_stats.get("bytes") or 0), now=now_end)
  return result_stats


async def amain(argv: list[str] | None = None) -> None:
  """启动 Bilibili 子进程控制循环并运行单轮采集。"""
  configure_utf8_stdio()
  install_structured_logger()
  os.chdir(PLUGIN_DIR)

  args = parse_args(argv)
  cfg_data = load_bilibili_config(PLUGIN_DIR)
  effective_mode = str(args.mode or cfg_data.get("run_mode") or "update").strip().lower()
  if args.single_creator and args.mode is None:
    effective_mode = "update"

  loop = asyncio.get_running_loop()
  stop_event = asyncio.Event()
  resume_event = asyncio.Event()
  holder: dict[str, asyncio.Task[Any] | None] = {"task": None}

  def _on_stdin_command(raw_line: str) -> None:
    if raw_line.strip().upper().startswith("RESUME"):
      resume_event.set()

  start_stdin_control_loop(loop, stop_event, holder, command_handler=_on_stdin_command)

  last_stats: dict[str, Any] = {
    "tweets": 0,
    "tags": 0,
    "downloaded": 0,
    "copied": 0,
    "skipped": 0,
    "failed": 0,
    "bytes": 0,
    "speed_mb_s": 0.0,
    "active_target": "",
    "active_page": 0,
    "completed_users": 0,
  }
  try:
    if not stop_event.is_set():
      task = asyncio.create_task(
        _run_round(args, effective_mode, resume_event=resume_event, stop_event=stop_event)
      )
      holder["task"] = task
      try:
        last_stats = await task
      except asyncio.CancelledError:
        if not stop_event.is_set():
          raise
      finally:
        holder["task"] = None
  finally:
    emit_event("status", {"state": "stopped", "mode": effective_mode, "round": 1, **last_stats})


if __name__ == "__main__":
  try:
    asyncio.run(amain())
  except KeyboardInterrupt:
    pass
