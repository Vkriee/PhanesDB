"""
Pixiv 插件独立子进程入口 (plugins/pixiv/plugin_runner.py)。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
import time
from typing import Any

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(PLUGIN_DIR))
for p in (PROJECT_ROOT, PLUGIN_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from plugins.pixiv.core_hooks import inspect_pixiv_cookies, normalize_pixiv_uid_list
from core.creeper import Downloader, Engine, logger, settings as creeper_settings
from core.plugin_sdk import (
    SlidingThroughputMeter,
    configure_utf8_stdio,
    emit_event,
    install_structured_logger,
    load_plugin_config,
    resolve_plugin_library_path,
    start_stdin_control_loop,
)
from plugins.pixiv.dedup import DEFAULT_DEDUP_CACHE_PATH
from plugins.pixiv.spider import (
    PixivBookmarksSpider,
    PixivDedupIndex,
    PixivIllustsSpider,
    fetch_following_uids,
    set_event_emitter,
)


DEFAULT_CONFIG_PATH = os.path.join(PLUGIN_DIR, "config.json")


def _load_cfg() -> dict[str, Any]:
    return load_plugin_config(PLUGIN_DIR)


def _persist_following_uids_to_config(
    new_uids: list[str],
    *,
    config_path: str | None = None,
) -> int:
    """将运行期新发现的关注画师 UID 幂等、原子回写到 config.json，绝不覆盖其它配置字段。"""
    normalized_new = normalize_pixiv_uid_list(new_uids)
    if not normalized_new:
        return 0
    path = config_path or DEFAULT_CONFIG_PATH
    raw_cfg: dict[str, Any] = {}
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if not isinstance(loaded, dict):
                logger.warning("PixivPlugin", "following", "config.json 根节点非对象，已跳过关注列表回写")
                return 0
            raw_cfg = loaded
        except Exception as exc:
            logger.warning("PixivPlugin", "following", f"读取 config.json 失败，已跳过关注列表回写: {exc}")
            return 0

    targets = raw_cfg.get("targets")
    if not isinstance(targets, dict):
        targets = {}
        raw_cfg["targets"] = targets

    existing = normalize_pixiv_uid_list(targets.get("artist_uids") or [])
    existing_set = set(existing)
    added = 0
    for uid in normalized_new:
        if uid not in existing_set:
            existing_set.add(uid)
            existing.append(uid)
            added += 1
    if added == 0:
        return 0

    targets["artist_uids"] = existing
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(raw_cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, path)
    return added


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PhanesDB Pixiv Cats Plugin Runner")
    parser.add_argument("--mode", choices=["traverse", "update"], default=None)
    parser.add_argument("--single-creator", type=str, default=None)
    parser.add_argument("--max-pages", type=int, default=None)
    return parser.parse_args()


def _aggregate_stats(spiders: list[Any]) -> dict[str, Any]:
    active_target = ""
    active_page = 0
    done_users = 0
    for s in spiders:
        if getattr(s, "task", None) is not None and not s.task.done():
            active_target = s.name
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
        "stubbed_images": 0,
        "active_target": active_target,
        "active_page": active_page,
        "completed_users": done_users,
    }


def build_single_creator_spiders(
    single_creator: str,
    *,
    my_uid: str,
    cfg: dict[str, Any],
    dedup: Any,
    crawl_mode: str,
    max_pages: int | None,
) -> list[Any]:
    """解析 `--single-creator` 参数并构造对应的 Pixiv Spider 列表。"""
    raw = str(single_creator or "").strip()
    if not raw:
        return []
    targets = cfg.get("targets") or {}
    include_private = bool(targets.get("crawl_private_bookmarks", False))
    low = raw.lower()
    if low == "bookmarks" or low.startswith("bookmarks:"):
        bm_uid = raw.split(":", 1)[1].strip() if ":" in raw else ""
        bm_uid = bm_uid or str(my_uid or "").strip()
        if not bm_uid:
            return []
        out: list[Any] = [
            PixivBookmarksSpider(bm_uid, rest="show", cfg=cfg, dedup=dedup, mode=crawl_mode, max_pages=max_pages)
        ]
        if include_private:
            out.append(
                PixivBookmarksSpider(bm_uid, rest="hide", cfg=cfg, dedup=dedup, mode=crawl_mode, max_pages=max_pages)
            )
        return out

    if raw == my_uid and bool(targets.get("crawl_my_bookmarks", True)):
        out = [PixivBookmarksSpider(raw, rest="show", cfg=cfg, dedup=dedup, mode=crawl_mode, max_pages=max_pages)]
        if include_private:
            out.append(
                PixivBookmarksSpider(raw, rest="hide", cfg=cfg, dedup=dedup, mode=crawl_mode, max_pages=max_pages)
            )
        return out
    return [PixivIllustsSpider(raw, cfg=cfg, dedup=dedup, mode=crawl_mode, max_pages=max_pages)]


async def _run_round(args: argparse.Namespace, effective_mode: str, round_num: int) -> dict[str, Any]:
    cfg = _load_cfg()
    creeper_settings.apply_dict(cfg.get("downloader") or {}, source_name="pixiv")

    cookies_str = str(cfg.get("auth", {}).get("cookies") or "").strip()
    ck_info = inspect_pixiv_cookies(cookies_str)
    my_uid = str(ck_info.get("uid") or cfg.get("auth", {}).get("uid") or "").strip()

    if not cookies_str or not ck_info.get("has_phpsessid"):
        msg = "未配置有效的 Pixiv Cookies (缺少 PHPSESSID)，请在核心配置中点击「更新 Cookies」或手动粘贴"
        logger.error("PixivPlugin", "auth", msg)
        emit_event("auth_error", {"kind": "cookies", "reason": "missing_cookies", "message": msg})
        empty = {
            "tweets": 0, "tags": 0, "downloaded": 0, "copied": 0, "skipped": 0,
            "failed": 0, "bytes": 0, "stubbed_images": 0, "elapsed": 0.0,
            "users": 0, "completed_users": 0, "active_target": "", "active_page": 0, "speed_mb_s": 0.0,
        }
        emit_event("status", {"state": "running", "mode": effective_mode, "round": round_num, **empty})
        return empty

    library_path = resolve_plugin_library_path(PLUGIN_DIR, cfg)
    os.makedirs(library_path, exist_ok=True)
    dedup = PixivDedupIndex(cache_path=DEFAULT_DEDUP_CACHE_PATH)
    top_dirs = await asyncio.to_thread(dedup.load_top_level, library_path)

    crawl_mode = "traverse" if effective_mode == "traverse" else "update"
    proxy_val = (cfg.get("downloader") or {}).get("proxy")
    api_conc = max(1, int((cfg.get("crawler") or {}).get("api_concurrency", 3)))
    api_delay = max(0.1, float((cfg.get("crawler") or {}).get("api_delay", 0.6)))
    downloader = Downloader(
        proxy=proxy_val if proxy_val else None,
        host_policies={
            "www.pixiv.net": {"concurrency": api_conc, "delay": api_delay},
            "i.pximg.net": {"concurrency": int((cfg.get("downloader") or {}).get("concurrency_per_host", 10)), "delay": 0.0},
        },
    )

    spiders: list[Any] = []
    engine_started = False
    dedup_cancel = threading.Event()
    dedup_bg_task: asyncio.Task[Any] | None = None
    try:
        if args.single_creator:
            raw_sc = str(args.single_creator).strip()
            if raw_sc.isdigit():
                await asyncio.to_thread(dedup.load_creator_by_uid, library_path, raw_sc)
            logger.info("PixivDedup", "single", f"single-creator 模式跳过全库跨目录去重扫描 ({raw_sc})")
        else:
            async def _run_bg_dedup() -> None:
                try:
                    await asyncio.to_thread(
                        dedup.load_background,
                        library_path,
                        top_dirs=top_dirs,
                        cache_path=DEFAULT_DEDUP_CACHE_PATH,
                        cancel_event=dedup_cancel,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("PixivDedup", "bg", f"后台构建 PID 去重索引异常: {exc}")

            dedup_bg_task = asyncio.create_task(_run_bg_dedup())

        if args.single_creator:
            spiders.extend(
                build_single_creator_spiders(
                    args.single_creator,
                    my_uid=my_uid,
                    cfg=cfg,
                    dedup=dedup,
                    crawl_mode=crawl_mode,
                    max_pages=args.max_pages,
                )
            )
        else:
            targets = cfg.get("targets") or {}
            if targets.get("crawl_my_bookmarks", True) and my_uid:
                spiders.append(PixivBookmarksSpider(my_uid, rest="show", cfg=cfg, dedup=dedup, mode=crawl_mode, max_pages=args.max_pages))
                if targets.get("crawl_private_bookmarks", False):
                    spiders.append(PixivBookmarksSpider(my_uid, rest="hide", cfg=cfg, dedup=dedup, mode=crawl_mode, max_pages=args.max_pages))

            artist_uids: list[str] = []
            seen_artist_uids: set[str] = set()
            for auid in targets.get("artist_uids") or []:
                auid_s = str(auid).strip()
                if auid_s and auid_s not in seen_artist_uids:
                    seen_artist_uids.add(auid_s)
                    artist_uids.append(auid_s)

            if targets.get("crawl_following", False):
                if my_uid:
                    emit_event(
                        "status",
                        {
                            "state": "running",
                            "mode": effective_mode,
                            "round": round_num,
                            "tweets": 0, "tags": 0, "downloaded": 0, "copied": 0, "skipped": 0,
                            "failed": 0, "bytes": 0, "stubbed_images": 0, "elapsed": 0.0,
                            "users": len(spiders) + len(artist_uids),
                            "completed_users": 0,
                            "active_target": f"Following:{my_uid}",
                            "active_page": 0,
                            "speed_mb_s": 0.0,
                        },
                    )
                    logger.info("PixivPlugin", "following", f"正在拉取 UID {my_uid} 的关注列表（含悄悄关注）...")
                    following_uids = await fetch_following_uids(
                        my_uid,
                        cookies_str=cookies_str,
                        downloader=downloader,
                        api_delay=api_delay,
                    )
                    added_following = 0
                    new_following_uids: list[str] = []
                    for fuid in following_uids:
                        if fuid and fuid != my_uid and fuid not in seen_artist_uids:
                            seen_artist_uids.add(fuid)
                            artist_uids.append(fuid)
                            new_following_uids.append(fuid)
                            added_following += 1
                    persisted_count = 0
                    if new_following_uids:
                        try:
                            persisted_count = await asyncio.to_thread(
                                _persist_following_uids_to_config,
                                new_following_uids,
                            )
                        except Exception as exc:
                            logger.warning("PixivPlugin", "following", f"关注画师增量回写配置失败: {exc}")
                    logger.info(
                        "PixivPlugin",
                        "following",
                        f"关注列表解析完成：共 {len(following_uids)} 位，去重后新增 {added_following} 位画师"
                        + (f"（已回写配置 {persisted_count} 位）" if persisted_count > 0 else ""),
                    )
                else:
                    logger.warning("PixivPlugin", "following", "已开启「抓取关注列表」，但未能从 Cookies 解析出账号 UID，已跳过")

            for auid_s in artist_uids:
                spiders.append(PixivIllustsSpider(auid_s, cfg=cfg, dedup=dedup, mode=crawl_mode, max_pages=args.max_pages))

        if not spiders:
            logger.warning("PixivPlugin", "start", "未找到可执行的收藏 UID、关注画师或指定画师 UID，请在配置中开启或添加目标")
            return {
                "tweets": 0, "tags": 0, "downloaded": 0, "copied": 0, "skipped": 0,
                "failed": 0, "bytes": 0, "stubbed_images": 0, "elapsed": 0.0,
                "users": 0, "completed_users": 0, "active_target": "", "active_page": 0, "speed_mb_s": 0.0,
            }

        for sp in spiders:
            sp._downloader = downloader

        start = time.monotonic()
        throughput = SlidingThroughputMeter(window_sec=15.0, started_at=start)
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
        engine = Engine(downloader=downloader)
        engine_started = True
        try:
            await engine.run(spiders, max_concurrent_spiders=1)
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
        if dedup_bg_task is not None:
            dedup_cancel.set()
            if not dedup_bg_task.done():
                dedup_bg_task.cancel()
            try:
                await dedup_bg_task
            except (asyncio.CancelledError, Exception):
                pass
        if not engine_started and not getattr(downloader, "is_closed", False):
            try:
                await downloader.aclose()
            except Exception:
                pass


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
                    logger.info("PixivPlugin", "stop", "收到平滑停止指令，正在退出...")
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
