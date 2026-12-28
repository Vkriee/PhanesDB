"""
Twitter / X 插件独立子进程运行入口 (plugins/twitter/plugin_runner.py)。

通过标准 stdout 输出 `@@EVENT@@{json}` 与主进程 PluginManager 实时通信：
- status: 实时进度、速度、入库推文数/标签数、1×1 省流计数、当前活动画师与页码
- log: 结构化彩色终端日志 (INFO / SAVE / PACE / WARN / ERROR)
- creator_profile: 画师完整无损档案 (bio / 外链 / 头像 / 粉丝数 / 归档目录)
- works_batch: 完整无损推文元数据批次 (含 note_tweet / 展开外链 / #标签 / 互动指标 / 原推作者 / 媒体宽高与时长)
- file_saved: 单个文件下载落盘完成通知

通过 stdin 接收控制指令：
- STOP: 平滑终止并安全释放爬虫创建的浏览器标签页
- RESUME: 人工验证完成后热重载 Cookies 并恢复暂停中的接口请求
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import io
import json
import os
import sys
import threading
import time
from typing import Any

# 强制 stdout/stderr UTF-8 无缓冲输出，确保中文画师名与 Emoji 跨进程零乱码
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(PLUGIN_DIR))
os.chdir(PLUGIN_DIR)
for _p in (PROJECT_ROOT, PLUGIN_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from api_client import TwitterApiClient, TwitterAuthError
from chrome import chrome
import config
from core_hooks import inspect_twitter_cookies, verify_twitter_login
from core.creeper import Engine, logger, settings as creeper_settings
from core.creeper._log import _LEVEL_TO_NAME, logLevel
from core.plugin_sdk import SlidingThroughputMeter, resolve_plugin_proxy_settings
from spider import Library, LikesSpider, MediasSpider, set_event_emitter

EVENT_PREFIX = "@@EVENT@@"
_STDOUT_LOCK = threading.Lock()
_ORIG_STDOUT: io.TextIOBase = sys.stdout


def emit_event(event_type: str, data: dict[str, Any]) -> None:
    line = EVENT_PREFIX + json.dumps({"type": event_type, "data": data}, ensure_ascii=False) + "\n"
    with _STDOUT_LOCK:
        try:
            _ORIG_STDOUT.write(line)
            _ORIG_STDOUT.flush()
        except Exception:
            pass


def _install_structured_logger() -> None:
    """接管 creeper.logger，将其转换为前端工作台彩色日志流 (INFO / SAVE / PACE / WARN / ERROR)。"""
    def _custom_log(log_level: int, component: str, timing: str, message: Any) -> None:
        if logLevel(creeper_settings.log_level) > log_level:
            return
        raw_lvl = _LEVEL_TO_NAME.get(log_level, "INFO")
        if timing == "save":
            badge = "SAVE"
        elif timing in ("pacing", "rate_limit", "schedule"):
            badge = "PACE"
        elif raw_lvl == "WARNING":
            badge = "WARN"
        elif raw_lvl in ("ERROR", "FATAL"):
            badge = "ERROR"
        else:
            badge = "INFO"

        now_str = datetime.now().strftime("%H:%M:%S")
        emit_event(
            "log",
            {
                "time": now_str,
                "level": badge,
                "component": str(component),
                "timing": str(timing),
                "message": f"{component} -> {message}",
            },
        )

    logger._log = staticmethod(_custom_log)


def parse_args():
    parser = argparse.ArgumentParser(description="PhanesDB Twitter / X Cats Plugin Runner")
    parser.add_argument("--mode", choices=[config.MODE_TRAVERSE, config.MODE_UPDATE], default=None)
    parser.add_argument("--single-creator", type=str, default=None, help="针对单个画师文件夹立即执行抓取")
    parser.add_argument("--max-pages", type=int, default=None)
    return parser.parse_args()


def _aggregate_stats(spiders: list) -> dict[str, Any]:
    active_target = ""
    active_page = 0
    done_users = 0
    for s in spiders:
        if getattr(s, "_active", False) or getattr(s, "_xtab", None) is not None:
            kind = "Likes" if isinstance(s, LikesSpider) else "Medias"
            active_target = f"{kind}: @{s.xid}" if s.xid else f"{kind}: 当前账号"
            active_page = getattr(s, "current_page_num", 0)
        elif getattr(s, "_start_time", 0.0) > 0:
            done_users += 1

    return {
        "tweets": sum(s.stats.get("tweets", 0) for s in spiders),
        "tags": sum(s.stats.get("tags", 0) for s in spiders),
        "downloaded": sum(s.stats.get("downloaded", 0) for s in spiders),
        "copied": sum(s.stats.get("copied", 0) for s in spiders),
        "skipped": sum(s.stats.get("skipped", 0) for s in spiders),
        "failed": sum(s.stats.get("failed", 0) for s in spiders),
        "bytes": sum(s.stats.get("bytes", 0) for s in spiders),
        "stubbed_images": sum(
            max(
                s.stats.get("stubbed_images", 0),
                getattr(getattr(s, "_xtab", None), "stubbed_image_count", 0),
            )
            for s in spiders
        ),
        "active_target": active_target,
        "active_page": active_page,
        "completed_users": done_users,
    }


async def _resolve_self_account_name(cfg_data: dict[str, Any]) -> str:
    """获取当前登录账号的 @screen_name：优先读配置缓存，缺失时利用已同步 Cookies 自动校验并回写。"""
    cached = config.normalize_xid(config.auth_account_name)
    if cached:
        return cached
    cookies_str = str(config.auth_cookies or "").strip()
    if not cookies_str:
        return ""
    proxy, use_system_proxy = resolve_plugin_proxy_settings(cfg_data)
    try:
        meta = await verify_twitter_login(
            cookies_str,
            proxy=proxy,
            use_system_proxy=use_system_proxy,
        )
    except Exception:
        return ""
    acct = config.normalize_xid(str(meta.get("account_name") or ""))
    if acct:
        config.persist_account_name(acct)
        logger.info("TwitterPlugin", "auth", f"已从 Cookies 自动识别当前登录账号: @{acct}")
    return acct


async def _resolve_self_uid(cfg_data: dict[str, Any]) -> str:
    """解析当前登录账号的数字 UID：优先配置缓存 -> twid Cookie -> verify_twitter_login。"""
    cached_uid = str(config.auth_uid or "").strip()
    if cached_uid.isdigit():
        return cached_uid
    cookies_str = str(config.auth_cookies or "").strip()
    if not cookies_str:
        return ""
    info = inspect_twitter_cookies(cookies_str)
    cookie_uid = str(info.get("uid") or "").strip()
    if cookie_uid.isdigit():
        return cookie_uid
    proxy, use_system_proxy = resolve_plugin_proxy_settings(cfg_data)
    try:
        meta = await verify_twitter_login(
            cookies_str,
            proxy=proxy,
            use_system_proxy=use_system_proxy,
        )
    except Exception:
        return ""
    acct = config.normalize_xid(str(meta.get("account_name") or ""))
    if acct and not config.auth_account_name:
        config.persist_account_name(acct)
    return str(meta.get("uid") or "").strip()


async def _run_round(
    args,
    effective_mode: str,
    round_num: int,
    *,
    resume_event: asyncio.Event | None = None,
    stop_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    cfg_data = config.reload()
    creeper_settings.apply_dict(cfg_data.get("downloader") or {}, source_name="twitter")
    config.run_mode = effective_mode
    config.load_json_method = config.TRAVERSE if effective_mode == config.MODE_TRAVERSE else config.UPDATE

    is_api_mode = str(getattr(config, "crawl_mode", config.CRAWL_MODE_BROWSER)).strip().lower() == config.CRAWL_MODE_API
    api_client: TwitterApiClient | None = None
    if is_api_mode:
        proxy, use_system_proxy = resolve_plugin_proxy_settings(cfg_data)
        api_client = TwitterApiClient(
            cookie_str=str(config.auth_cookies or ""),
            proxy=proxy,
            use_system_proxy=use_system_proxy,
            resume_event=resume_event,
            stop_event=stop_event,
            cookie_reloader=config.reload_auth_cookies,
            emit_fn=emit_event,
        )
        if not api_client.has_valid_auth:
            msg = "接口模式缺少有效的 auth_token / ct0 Cookies，请先同步或粘贴 Cookies"
            emit_event("auth_error", {"kind": "cookies", "reason": "missing_cookies", "message": msg})
            await api_client.close()
            raise TwitterAuthError(msg)

    try:
        spiders: list[Any] = []
        if args.single_creator:
            target_xid = config.normalize_xid(args.single_creator)
            self_account = await _resolve_self_account_name(cfg_data)
            if self_account and target_xid.lower() == self_account.lower():
                self_uid = await _resolve_self_uid(cfg_data) if is_api_mode else ""
                spiders.append(
                    LikesSpider(
                        target_xid,
                        max_pages=args.max_pages,
                        api_client=api_client,
                        self_uid=self_uid,
                    )
                )
            else:
                spiders.append(
                    MediasSpider(
                        target_xid,
                        max_pages=args.max_pages,
                        media_filter=config.get_target_media_filter(target_xid),
                        api_client=api_client,
                    )
                )
        else:
            should_crawl_likes = bool(getattr(config, "crawl_likes", True))
            if should_crawl_likes and effective_mode == config.MODE_TRAVERSE and bool(getattr(config, "traverse_skip_likes", False)):
                logger.info(
                    "TwitterPlugin",
                    "schedule",
                    "已启用【遍历模式跳过喜欢的作品】，本次跳过喜欢列表，仅遍历 Medias 画师名单",
                )
                should_crawl_likes = False

            if should_crawl_likes:
                self_account = await _resolve_self_account_name(cfg_data)
                self_uid = await _resolve_self_uid(cfg_data) if is_api_mode else ""
                spiders.append(
                    LikesSpider(
                        self_account,
                        max_pages=args.max_pages,
                        api_client=api_client,
                        self_uid=self_uid,
                    )
                )

            for x in config.medias:
                spiders.append(
                    MediasSpider(
                        x,
                        max_pages=args.max_pages,
                        media_filter=config.get_target_media_filter(x),
                        api_client=api_client,
                    )
                )

        if not spiders:
            logger.warning("TwitterPlugin", "start", "未开启「下载喜欢列表」且 Medias 画师名单为空，请在配置中开启或添加目标画师")
            empty = {
                "tweets": 0, "tags": 0, "downloaded": 0, "copied": 0, "skipped": 0,
                "failed": 0, "bytes": 0, "stubbed_images": 0, "elapsed": 0.0,
                "users": 0, "completed_users": 0, "active_target": "", "active_page": 0, "speed_mb_s": 0.0,
            }
            emit_event("status", {"state": "running", "mode": effective_mode, "round": round_num, **empty})
            return empty

        start = time.monotonic()
        throughput = SlidingThroughputMeter(window_sec=15.0, started_at=start)
        Library.load(config.library_path, force=(round_num == 1))

        stop_ticker = asyncio.Event()

        async def _ticker():
            while not stop_ticker.is_set():
                now = time.monotonic()
                agg = _aggregate_stats(spiders)
                elapsed = max(0.001, now - start)
                speed = throughput.sample(agg["bytes"], now=now)
                emit_event(
                    "status",
                    {
                        "state": "running",
                        "mode": effective_mode,
                        "round": round_num,
                        "users": len(spiders),
                        "elapsed": round(elapsed, 1),
                        "speed_mb_s": speed,
                        **agg,
                    },
                )
                try:
                    await asyncio.wait_for(stop_ticker.wait(), timeout=0.7)
                except asyncio.TimeoutError:
                    pass

        ticker_task = asyncio.create_task(_ticker())
        engine = Engine()
        try:
            max_conc = 1 if is_api_mode else max(1, int(getattr(config, "chrome_max_tabs", 1)))
            await engine.run(spiders, max_concurrent_spiders=max_conc)
        finally:
            stop_ticker.set()
            try:
                await ticker_task
            except Exception:
                pass

        now_end = time.monotonic()
        elapsed = now_end - start
        agg = _aggregate_stats(spiders)
        agg["completed_users"] = len(spiders)
        agg["elapsed"] = round(elapsed, 1)
        agg["users"] = len(spiders)
        agg["speed_mb_s"] = throughput.sample(agg["bytes"], now=now_end)
        return agg
    finally:
        if api_client is not None:
            await api_client.close()


async def amain() -> None:
    args = parse_args()
    _install_structured_logger()
    set_event_emitter(emit_event)

    cfg_data = config.reload()
    creeper_settings.apply_dict(cfg_data.get("downloader") or {}, source_name="twitter")
    effective_mode = (args.mode or config.run_mode or config.MODE_UPDATE).strip().lower()
    if args.single_creator and args.mode is None:
        effective_mode = config.MODE_UPDATE

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    resume_event = asyncio.Event()
    holder: dict[str, asyncio.Task | None] = {"task": None}

    def _stdin_loop():
        try:
            for raw in sys.stdin:
                cmd = raw.strip().upper()
                if cmd == "STOP":
                    def _do_stop():
                        stop_event.set()
                        resume_event.set()
                        t = holder.get("task")
                        if t is not None and not t.done():
                            t.cancel()
                    loop.call_soon_threadsafe(_do_stop)
                    break
                if cmd == "RESUME":
                    loop.call_soon_threadsafe(resume_event.set)
        except Exception:
            pass

    threading.Thread(target=_stdin_loop, daemon=True, name="plugin-stdin").start()

    round_num = 1
    is_api_mode = str(getattr(config, "crawl_mode", config.CRAWL_MODE_BROWSER)).strip().lower() == config.CRAWL_MODE_API
    last_stats: dict[str, Any] = {
        "tweets": 0, "tags": 0, "downloaded": 0, "copied": 0, "skipped": 0,
        "failed": 0, "bytes": 0, "stubbed_images": 0, "speed_mb_s": 0.0,
        "users": 0, "completed_users": 0, "active_target": "", "active_page": 0,
    }

    try:
        if not stop_event.is_set():
            rtask = asyncio.create_task(
                _run_round(
                    args,
                    effective_mode=effective_mode,
                    round_num=round_num,
                    resume_event=resume_event,
                    stop_event=stop_event,
                )
            )
            holder["task"] = rtask
            try:
                last_stats = await rtask
            except TwitterAuthError as auth_ex:
                logger.error("TwitterPlugin", "auth", str(auth_ex))
                emit_event(
                    "auth_error",
                    {"kind": "cookies", "reason": "auth_failed", "message": str(auth_ex)},
                )
            except asyncio.CancelledError:
                if stop_event.is_set():
                    logger.info("TwitterPlugin", "stop", "收到平滑停止指令，正在安全退出...")
                else:
                    raise
            finally:
                holder["task"] = None
    finally:
        if not is_api_mode:
            await chrome.close_all()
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
