"""抖音插件独立子进程运行入口 (plugins/douyin/plugin_runner.py)。

通过标准 stdout `@@EVENT@@{json}` 与 PluginManager 实时通信，通过 stdin 接收 `STOP` 平滑退出。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from typing import Any

from httpx import Timeout

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(PLUGIN_DIR))
os.chdir(PLUGIN_DIR)
for _p in (PROJECT_ROOT, PLUGIN_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from core.creeper import Downloader, Engine, logger, settings as creeper_settings
from core.plugin_sdk import (
    SlidingThroughputMeter,
    configure_utf8_stdio,
    emit_event,
    install_structured_logger,
    resolve_plugin_proxy_settings,
    start_stdin_control_loop,
)

configure_utf8_stdio()

try:
    from .chrome import chrome
    from . import config
    from .api_client import (
        DouyinApiClient,
        DouyinAuthError,
        DouyinVerificationRequiredError,
        inspect_douyin_cookies,
    )
    from .library_index import Library
    from .spider import CreatorSpider, FavoritesSpider, set_event_emitter
except ImportError:
    from chrome import chrome
    import config
    from api_client import (
        DouyinApiClient,
        DouyinAuthError,
        DouyinVerificationRequiredError,
        inspect_douyin_cookies,
    )
    from library_index import Library
    from spider import CreatorSpider, FavoritesSpider, set_event_emitter

_active_api_client: DouyinApiClient | None = None
_chrome_launched: bool = False


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PhanesDB Douyin Cats Plugin Runner")
    parser.add_argument("--mode", choices=[config.MODE_TRAVERSE, config.MODE_UPDATE], default=None)
    parser.add_argument("--single-creator", type=str, default=None, help="针对单个创作者或收藏夹立即执行抓取")
    parser.add_argument("--max-pages", type=int, default=None)
    return parser.parse_args()


def _aggregate_stats(spiders: list[Any]) -> dict[str, Any]:
    active_target = ""
    active_page = 0
    done_users = 0
    for s in spiders:
        if getattr(s, "_tab", None) is not None or getattr(s, "_api_active", False):
            active_target = str(getattr(s, "active_label", "") or getattr(s, "target_label", ""))
            active_page = int(getattr(s, "current_page_num", 0))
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
                getattr(getattr(s, "_tab", None), "blocked_media_count", 0),
            )
            for s in spiders
        ),
        "active_target": active_target,
        "active_page": active_page,
        "completed_users": done_users,
    }


def build_spiders(
    args: argparse.Namespace,
    effective_mode: str,
    *,
    api_client: DouyinApiClient | None = None,
) -> list[Any]:
    """根据运行模式与配置规划本轮需要执行的爬虫列表。"""
    spiders: list[Any] = []
    if args.single_creator:
        raw_target = str(args.single_creator).strip()
        low = raw_target.lower()
        if low == "favorites":
            spiders.append(FavoritesSpider(max_pages=args.max_pages, api_client=api_client))
        elif low.startswith("favorites_"):
            cid = raw_target[len("favorites_") :].strip()
            spiders.append(FavoritesSpider(only_collects_id=cid or None, max_pages=args.max_pages, api_client=api_client))
        else:
            sec_uid = config.normalize_sec_user_id(raw_target) or raw_target
            spiders.append(
                CreatorSpider(sec_uid, max_pages=args.max_pages, flush_pending_first=True, api_client=api_client)
            )
        return spiders

    should_crawl_favs = bool(getattr(config, "crawl_favorites", True))
    if (
        should_crawl_favs
        and effective_mode == config.MODE_TRAVERSE
        and bool(getattr(config, "traverse_skip_favorites", False))
    ):
        logger.info(
            "DouyinPlugin",
            "schedule",
            "已启用【遍历模式跳过收藏夹】，本次跳过收藏夹，仅遍历目标创作者列表",
        )
        should_crawl_favs = False

    if should_crawl_favs:
        spiders.append(FavoritesSpider(max_pages=args.max_pages, api_client=api_client))

    for idx, sec_uid in enumerate(config.creators):
        # 若本轮未开启收藏夹，则由首个创作者爬虫顺带清空待办取消收藏队列
        spiders.append(
            CreatorSpider(
                sec_uid,
                max_pages=args.max_pages,
                flush_pending_first=(not should_crawl_favs and idx == 0),
                api_client=api_client,
            )
        )
    return spiders


async def _run_round(
    args: argparse.Namespace,
    effective_mode: str,
    round_num: int,
    *,
    resume_event: asyncio.Event | None = None,
    stop_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    global _active_api_client, _chrome_launched
    cfg_data = config.reload()
    creeper_settings.apply_dict(cfg_data.get("downloader") or {}, source_name="douyin")
    config.run_mode = effective_mode

    empty = {
        "tweets": 0,
        "tags": 0,
        "downloaded": 0,
        "copied": 0,
        "skipped": 0,
        "failed": 0,
        "bytes": 0,
        "stubbed_images": 0,
        "elapsed": 0.0,
        "users": 0,
        "completed_users": 0,
        "active_target": "",
        "active_page": 0,
        "speed_mb_s": 0.0,
    }

    api_client: DouyinApiClient | None = None
    if getattr(config, "crawl_mode", config.CRAWL_MODE_BROWSER) == config.CRAWL_MODE_API:
        if not inspect_douyin_cookies(config.auth_cookies).get("logged_in"):
            msg = "接口模式需要有效的抖音登录 Cookie，请先从 Chrome 同步或手动粘贴"
            emit_event("auth_error", {"kind": "cookie", "reason": "missing_cookies", "message": msg})
            logger.warning("DouyinPlugin", "auth", msg)
            emit_event("status", {"state": "running", "mode": effective_mode, "round": round_num, **empty})
            return empty
        proxy, use_system_proxy = resolve_plugin_proxy_settings(cfg_data)
        api_client = DouyinApiClient(
            config.auth_cookies,
            proxy=proxy,
            use_system_proxy=use_system_proxy,
            api_delay=config.api_delay,
            resume_event=resume_event,
            stop_event=stop_event,
            cookie_reloader=config.reload_auth_cookies,
            event_emitter=emit_event,
        )
        _active_api_client = api_client
    else:
        _chrome_launched = True

    spiders = build_spiders(args, effective_mode, api_client=api_client)
    if not spiders:
        if api_client is not None:
            _active_api_client = None
            await api_client.aclose()
        logger.warning(
            "DouyinPlugin",
            "start",
            "未开启「下载收藏夹作品」且目标创作者列表为空，请在配置中开启或添加抖音创作者",
        )
        emit_event("status", {"state": "running", "mode": effective_mode, "round": round_num, **empty})
        return empty

    start = time.monotonic()
    throughput = SlidingThroughputMeter(window_sec=15.0, started_at=start)
    Library.load(config.library_path, force=(round_num == 1))

    stop_ticker = asyncio.Event()

    async def _ticker() -> None:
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
    downloader = Downloader(
        http2=False,
        timeout=Timeout(connect=4.0, read=15.0, write=10.0, pool=30.0),
        connect_retry_times=1,
        host_policies={"aweme.snssdk.com": {"concurrency": 2}},
    )
    engine = Engine(downloader=downloader)
    try:
        max_conc = 1 if api_client is not None else max(1, int(getattr(config, "chrome_max_tabs", 2)))
        await engine.run(spiders, max_concurrent_spiders=max_conc)
    except DouyinAuthError as ex:
        msg = str(ex) or "抖音登录态已失效，请重新同步或粘贴 Cookie"
        emit_event("auth_error", {"kind": "cookie", "reason": "login_expired", "message": msg})
        logger.warning("DouyinPlugin", "auth", msg)
    except DouyinVerificationRequiredError as ex:
        emit_event("auth_error", {"kind": "cookie", "reason": ex.reason, "message": ex.message})
        logger.warning("DouyinPlugin", "auth", ex.message)
    finally:
        stop_ticker.set()
        try:
            await ticker_task
        except Exception:
            pass
        if api_client is not None:
            _active_api_client = None
            await api_client.aclose()

    now_end = time.monotonic()
    elapsed = now_end - start
    agg = _aggregate_stats(spiders)
    agg["completed_users"] = len(spiders)
    agg["elapsed"] = round(elapsed, 1)
    agg["users"] = len(spiders)
    agg["speed_mb_s"] = throughput.sample(agg["bytes"], now=now_end)
    return agg


async def _handle_unfavorite_rpc(payload: dict[str, Any]) -> None:
    req_id = str(payload.get("req_id") or "").strip()
    aweme_id = str(payload.get("aweme_id") or "").strip()
    aweme_type = int(payload.get("aweme_type") or 0)
    uid = str(payload.get("uid") or "").strip() or config.auth_uid
    if not req_id:
        return
    try:
        if not aweme_id.isdigit():
            emit_event(
                "douyin_unfavorite_result",
                {"req_id": req_id, "aweme_id": aweme_id, "ok": False, "status_code": -1, "message": "invalid_aweme_id"},
            )
            return
        if _active_api_client is not None:
            ok, sc, msg = await _active_api_client.uncollect_aweme(
                aweme_id,
                aweme_type=aweme_type,
                uid=uid,
            )
        else:
            ok, sc, msg = await chrome.uncollect_via_active_cdp(
                aweme_id,
                aweme_type=aweme_type,
                uid=uid,
            )
        emit_event(
            "douyin_unfavorite_result",
            {"req_id": req_id, "aweme_id": aweme_id, "ok": bool(ok), "status_code": int(sc), "message": str(msg or "")},
        )
    except asyncio.CancelledError:
        emit_event(
            "douyin_unfavorite_result",
            {"req_id": req_id, "aweme_id": aweme_id, "ok": False, "status_code": -1, "message": "crawler_cancelled"},
        )
        raise
    except Exception as ex:
        emit_event(
            "douyin_unfavorite_result",
            {"req_id": req_id, "aweme_id": aweme_id, "ok": False, "status_code": -1, "message": f"rpc_error:{type(ex).__name__}"},
        )


async def _handle_move_favorite_rpc(payload: dict[str, Any]) -> None:
    req_id = str(payload.get("req_id") or "").strip()
    aweme_id = str(payload.get("aweme_id") or "").strip()
    to_cid = str(payload.get("to_collects_id") or "").strip()
    to_name = str(payload.get("to_collects_name") or to_cid).strip() or to_cid
    from_cid = str(payload.get("from_collects_id") or "").strip()
    if not req_id:
        return
    try:
        if not aweme_id.isdigit() or not to_cid:
            emit_event(
                "douyin_move_favorite_result",
                {"req_id": req_id, "aweme_id": aweme_id, "ok": False, "status_code": -1, "message": "invalid_params"},
            )
            return
        if _active_api_client is not None:
            ok, sc, msg = await _active_api_client.move_aweme_to_collect(
                aweme_id,
                to_collects_id=to_cid,
                to_collects_name=to_name,
                from_collects_id=from_cid,
            )
        else:
            ok, sc, msg = await chrome.move_collect_via_active_cdp(
                aweme_id,
                to_collects_id=to_cid,
                to_collects_name=to_name,
                from_collects_id=from_cid,
            )
        emit_event(
            "douyin_move_favorite_result",
            {"req_id": req_id, "aweme_id": aweme_id, "ok": bool(ok), "status_code": int(sc), "message": str(msg or "")},
        )
    except asyncio.CancelledError:
        emit_event(
            "douyin_move_favorite_result",
            {"req_id": req_id, "aweme_id": aweme_id, "ok": False, "status_code": -1, "message": "crawler_cancelled"},
        )
        raise
    except Exception as ex:
        emit_event(
            "douyin_move_favorite_result",
            {"req_id": req_id, "aweme_id": aweme_id, "ok": False, "status_code": -1, "message": f"rpc_error:{type(ex).__name__}"},
        )


async def amain() -> None:
    args = parse_args()
    install_structured_logger()
    set_event_emitter(emit_event)

    cfg_data = config.reload()
    creeper_settings.apply_dict(cfg_data.get("downloader") or {}, source_name="douyin")
    effective_mode = (args.mode or config.run_mode or config.MODE_UPDATE).strip().lower()
    if args.single_creator and args.mode is None:
        effective_mode = config.MODE_UPDATE

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    resume_event = asyncio.Event()
    holder: dict[str, asyncio.Task[Any] | None] = {"task": None}
    rpc_tasks: set[asyncio.Task[Any]] = set()

    def _on_stdin_command(raw_line: str) -> None:
        head, _, rest = raw_line.partition(" ")
        cmd = head.strip().upper()
        if cmd == "RESUME":
            resume_event.set()
            return
        if cmd not in ("UNFAVORITE", "MOVE_FAVORITE") or not rest.strip():
            return
        try:
            payload = json.loads(rest.strip())
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        coro = _handle_unfavorite_rpc(payload) if cmd == "UNFAVORITE" else _handle_move_favorite_rpc(payload)
        task = asyncio.create_task(coro)
        rpc_tasks.add(task)
        task.add_done_callback(rpc_tasks.discard)

    start_stdin_control_loop(loop, stop_event, holder, command_handler=_on_stdin_command)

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
            except asyncio.CancelledError:
                if stop_event.is_set():
                    logger.info("DouyinPlugin", "stop", "收到平滑停止指令，正在安全关闭爬虫...")
                else:
                    raise
            finally:
                holder["task"] = None
    finally:
        for t in list(rpc_tasks):
            if not t.done():
                t.cancel()
        if rpc_tasks:
            await asyncio.gather(*list(rpc_tasks), return_exceptions=True)
        if _chrome_launched:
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
