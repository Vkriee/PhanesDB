"""
哈基米单页抓取初筛与排序池出图暂存管线 (plugins/hunter/hunt_pipeline.py)。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import httpx

from core.plugin_sdk import SlidingThroughputMeter, emit_event
from plugins.hunter.quality_filter import evaluate_candidate_precheck
from plugins.hunter.rank_pool import format_candidate_score_label

if TYPE_CHECKING:
    from plugins.hunter.hunt_loop import HuntSessionRunner

# 仅对指定图站启用“每送入 1 张同步淘汰排序池最低分 1 张”机制（Danbooru 已通过检索式分级过滤，不再淘汰低分）
DROP_LOWEST_SITES: frozenset[str] = frozenset({"pixiv"})


async def download_limited(runner: HuntSessionRunner, client: httpx.AsyncClient, url: str) -> bytes | None:
    if not url or runner.stop_ev.is_set():
        return None
    async with runner.dl_sem:
        return await runner.wanderer.download_bytes(client, url)


async def download_candidate_preview(
    runner: HuntSessionRunner,
    client: httpx.AsyncClient,
    cand: Any,
) -> tuple[Any, bytes] | None:
    """直接下载各站高清晰度压缩图（不下载缩略图）；压缩图失效时回退原图。"""
    img_url = cand.review_url or cand.preview_url
    raw_b = await download_limited(runner, client, img_url)
    if not raw_b and cand.original_url and cand.original_url != img_url:
        raw_b = await download_limited(runner, client, cand.original_url)
    if not raw_b:
        return None
    return (cand, raw_b)


async def stage_compressed_and_record(
    runner: HuntSessionRunner,
    cand: Any,
    compressed_bytes: bytes,
    page_num: int,
) -> bool:
    """下载高清压缩图成功后落盘至 staging/ 并加入待审核区，返回是否成功入待审池。"""
    if runner.stop_ev.is_set():
        return False
    key = f"{cand.source_site}:{cand.source_work_id}"
    if key in runner.staged_keys:
        return False
    if runner.dedup_index.is_imported(cand.source_site, cand.source_work_id, cand.source_url):
        runner.reject_reasons["already_in_library"] += 1
        return False
    if runner.pending_count() >= runner.pool_limit:
        return False

    runner.staged_keys.add(key)
    site_score = float(int(getattr(cand, "score", 0) or 0))
    staging_path = await asyncio.to_thread(
        runner.wanderer.save_preview_to_staging,
        cand,
        compressed_bytes,
        runner.staging_dir,
        score=site_score,
    )
    if not staging_path or runner.stop_ev.is_set():
        return False

    saved = runner.store.add_candidate(
        runner.sid,
        {
            "source_site": cand.source_site,
            "source_work_id": cand.source_work_id,
            "source_url": cand.source_url,
            "title": cand.title,
            "staging_path": staging_path,
            "preview_url": cand.review_url or cand.preview_url,
            "original_url": cand.original_url,
            "width": cand.width,
            "height": cand.height,
            "taste_score": site_score,
            "vlm_score": 0.0,
            "vlm_reason": format_candidate_score_label(cand),
            "suggested_tags": list(cand.tags[:8]),
            "decision": "pending",
        },
    )
    runner.staged_this_run += 1
    emit_event("hunt_candidate_added", {"session_id": runner.sid, "candidate": saved})
    emit_event("hunt_mascot_state", {"session_id": runner.sid, "mascot_state": "caught"})
    runner.emit_hunter_status(state="running", page_num=page_num)
    return True


async def fetch_sites_and_filter(
    runner: HuntSessionRunner,
    client: httpx.AsyncClient,
    sites_to_fetch: list[str],
    *,
    pos_tags_list: list[str],
    neg_tags_list: list[str],
    session_lexicon: dict[str, Any] | None,
    page: int,
) -> list[Any]:
    """并行拉取指定图站单页候选，打印编译检索词变化并执行第一道去重/硬过滤后入排序池。"""

    async def _fetch_site_page(site_name: str) -> list[Any]:
        try:
            return await runner.wanderer.fetch_page(
                client,
                site_name,
                positive_tags=pos_tags_list,
                negative_tags=neg_tags_list,
                page=page,
                limit=40,
                session_lexicon=session_lexicon,
                random_page=True,
            )
        except Exception:
            return []

    site_results = await asyncio.gather(*(_fetch_site_page(s) for s in sites_to_fetch))
    runner.pages_fetched_since_reset += 1

    # 每次站点实际编译出的检索词变化时打印日志，方便排查与观察多站映射效果
    changed_q_parts: list[str] = []
    for s_name in sites_to_fetch:
        q_now = runner.wanderer.last_site_queries.get(s_name, "")
        if q_now and runner.last_logged_queries.get(s_name) != q_now:
            runner.last_logged_queries[s_name] = q_now
            changed_q_parts.append(f"{s_name}=[{q_now}]")
    if changed_q_parts:
        emit_event(
            "log",
            {
                "level": "INFO",
                "message": f"[会话 {runner.sid}] 各站实际检索词：{' · '.join(changed_q_parts)}",
            },
        )

    raw_cands: list[Any] = []
    for s_name, batch in zip(sites_to_fetch, site_results):
        if batch:
            runner.raw_site_counts[s_name] += len(batch)
            raw_cands.extend(batch)

    if not raw_cands:
        return []

    filtered = []
    for c in raw_cands:
        ckey = f"{c.source_site}:{c.source_work_id}"
        if ckey in runner.seen_run_keys:
            runner.reject_reasons["seen_in_run"] += 1
            continue
        runner.seen_run_keys.add(ckey)
        if runner.store.has_seen_source_work(c.source_site, c.source_work_id):
            runner.reject_reasons["seen_before"] += 1
            continue
        if runner.dedup_index.is_imported(c.source_site, c.source_work_id, c.source_url):
            runner.reject_reasons["already_in_library"] += 1
            continue
        ok, rej_reason = evaluate_candidate_precheck(
            c,
            positive_tags=pos_tags_list,
            negative_tags=neg_tags_list,
            global_exclude_tags=runner.global_excludes,
            min_score=runner.rc.get("min_score"),
            min_short_edge=runner.min_short_edge,
            min_pixels=runner.min_pixels,
            max_aspect_ratio=runner.max_aspect_ratio,
            use_default_site_score=runner.use_default_site_score,
            session_lexicon=session_lexicon,
            tag_resolver=runner.wanderer.tag_resolver,
        )
        if not ok:
            cat = rej_reason.split(":", 1)[0]
            runner.reject_reasons[cat] += 1
            continue
        runner.seen_this_run += 1
        filtered.append(c)

    if filtered:
        runner.rank_pool.add_candidates(filtered)
    return raw_cands


async def drain_rank_pool(
    runner: HuntSessionRunner,
    client: httpx.AsyncClient,
    page: int,
) -> bool:
    """
    从内存排序池按非空站点轮询弹出最高分图片，并发下载压缩图送入待审池；
    仅对 Pixiv 在每送入 1 张时同步淘汰该站最低分 1 张，Danbooru 不再淘汰低分作品。
    返回是否因标签策略热更新而中断。
    """
    restarted_for_new_tags = False
    while not runner.stop_ev.is_set() and runner.rank_pool.total_size() > 0:
        can_go, changed_wait = await runner.wait_if_pool_full(page)
        if not can_go:
            break
        if changed_wait or runner.reload_live_policy():
            restarted_for_new_tags = True
            break

        slots = max(0, runner.pool_limit - runner.pending_count())
        if slots <= 0:
            break

        batch_n = min(slots, 6)
        popped_batch: list[tuple[str, Any]] = []
        for _ in range(batch_n):
            item = runner.rank_pool.pop_highest_round_robin(runner.sites)
            if item is None:
                break
            popped_batch.append(item)
        if not popped_batch:
            break

        dl_rows = await asyncio.gather(*(download_candidate_preview(runner, client, c) for _, c in popped_batch))
        kept_in_batch = 0
        dropped_in_batch = 0
        for (site_name, _orig_cand), row in zip(popped_batch, dl_rows):
            if row is None or runner.stop_ev.is_set():
                continue
            if runner.reload_live_policy():
                restarted_for_new_tags = True
                break
            c, raw_b = row
            ok_staged = await stage_compressed_and_record(runner, c, raw_b, page)
            if ok_staged:
                kept_in_batch += 1
                if (
                    str(site_name or "").strip().lower() in DROP_LOWEST_SITES
                    and runner.rank_pool.drop_lowest(site_name) is not None
                ):
                    runner.ranked_dropped_this_run += 1
                    dropped_in_batch += 1

        if restarted_for_new_tags:
            break

        mb_used = runner.wanderer.total_bytes / (1024 * 1024)
        if kept_in_batch > 0:
            drop_part = f"，Pixiv 同步淘汰最低分 {dropped_in_batch} 张" if dropped_in_batch > 0 else ""
            emit_event(
                "log",
                {
                    "level": "INFO",
                    "message": (
                        f"[会话 {runner.sid}] 排序池出图：送入待审 {kept_in_batch} 张{drop_part} · "
                        f"审核池 {runner.pending_count()}/{runner.pool_limit} · "
                        f"排序池({runner.rank_pool.summary_text(runner.sites)}) · 累计流量 {mb_used:.2f} MB"
                    ),
                },
            )
        runner.emit_hunter_status(state="running", page_num=page, force=True)

        # 若任一未耗尽站点的排序池已低于补货阈值且待审池未满，先跳回外层补页，避免把某站抽干
        if any(
            not runner.wanderer.is_site_exhausted(s) and runner.rank_pool.site_count(s) < 20
            for s in runner.sites
        ):
            break

    return restarted_for_new_tags


def emit_hunter_status(
    runner: HuntSessionRunner,
    *,
    state: str = "running",
    page_num: int = 1,
    force: bool = False,
) -> None:
    import time

    now = time.monotonic()
    if not force and (now - runner.last_status_emit) < 1.0:
        return
    runner.last_status_emit = now
    elapsed = max(0.1, now - runner.started_at)
    acc_now = runner.accepted_this_run()
    pend_now = runner.pending_count()
    meter = getattr(runner, "throughput_meter", None)
    if meter is None:
        meter = SlidingThroughputMeter(window_sec=15.0, started_at=runner.started_at)
        runner.throughput_meter = meter
    speed_mb_s = meter.sample(runner.wanderer.total_bytes, now=now)
    emit_event(
        "status",
        {
            "state": state,
            "mode": "once",
            "users": runner.pool_limit,
            "completed_users": pend_now,
            "active_target": (
                f"会话 {runner.sid[-6:]} · 审核池 {pend_now}/{runner.pool_limit} · "
                f"排序池 {runner.rank_pool.total_size()} · 已入库 {acc_now}"
            ),
            "active_page": page_num,
            "downloaded": runner.wanderer.downloaded_files,
            "bytes": runner.wanderer.total_bytes,
            "speed_mb_s": speed_mb_s,
            "tweets": runner.seen_this_run,
            "tags": runner.rank_pool.total_size(),
            "skipped": max(0, runner.seen_this_run - runner.staged_this_run),
            "copied": pend_now,
            "failed": runner.wanderer.failed_requests,
            "elapsed": int(elapsed),
        },
    )


def finalize_hunt_session(runner: HuntSessionRunner) -> None:
    accepted_final = runner.accepted_this_run()
    mb_total = runner.wanderer.total_bytes / (1024 * 1024)
    emit_hunter_status(runner, state="stopped", page_num=1, force=True)

    cur_stats = dict((runner.store.get_session(runner.sid) or {}).get("stats") or {})
    cur_stats["runs_count"] = int(cur_stats.get("runs_count") or 0) + 1
    final_state = "aborted" if runner.stop_ev.is_set() else "finished"
    cur_stats["mascot_state"] = final_state
    cur_stats["page_state"] = runner.wanderer.export_page_state()
    runner.store.update_session(runner.sid, {"stats": cur_stats})
    emit_event("hunt_mascot_state", {"session_id": runner.sid, "mascot_state": final_state})

    site_summary = ", ".join(f"{k}:{v}" for k, v in runner.raw_site_counts.items()) or "无"
    top_rej = ", ".join(f"{k}={v}" for k, v in runner.reject_reasons.most_common(3)) or "无"
    emit_event(
        "log",
        {
            "level": "INFO",
            "message": (
                f"[会话 {runner.sid}] 漏斗统计：原始拉取({site_summary}) -> 初选通过 {runner.seen_this_run} 张 "
                f"(主因: {top_rej}) -> 送入待审 {runner.staged_this_run} 张 · Pixiv 淘汰最低分 {runner.ranked_dropped_this_run} 张"
            ),
        },
    )
    emit_event(
        "log",
        {
            "level": "INFO",
            "message": (
                f"[会话 {runner.sid}] 本轮捕猎结束（{final_state}）：新增待审 {runner.staged_this_run} 张，"
                f"已入库/收藏 {accepted_final} 张，累计流量 {mb_total:.2f} MB"
            ),
        },
    )
