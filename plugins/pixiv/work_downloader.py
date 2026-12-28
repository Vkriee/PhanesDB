"""
Pixiv 单作品媒体下载与本地复用执行器 (plugins/pixiv/work_downloader.py)。

职责：
1. 本地去重目录硬链接/复制复用 (`reuse_work_files`)
2. 静态单图/多图下载 + `.jpg/.png/.gif` 与 `/ajax/illust/{pid}/pages` 404 回退 (`download_static_work`)
3. Ugoira 动图元数据拉取、ZIP 下载与异步 FFmpeg 转码 (`download_ugoira_work`)
"""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any, Callable

from core.creeper import logger
from core.plugin_sdk import atomic_link_or_copy, get_spider_blacklisted_ids
from core.thumbs import FFMPEG_BIN
from plugins.pixiv.parser import build_fallback_targets, thumb_to_original_url
from plugins.pixiv.ugoira import convert_ugoira_zip_to_mp4_async


async def reuse_work_files(
    spider: Any,
    pid: str,
    work: dict[str, Any],
    reusable_files: list[str],
) -> list[dict[str, Any]]:
    """将其他去重目录中已存在的完整作品文件原子硬链接或复制到当前目标目录。"""
    reused_media: list[dict[str, Any]] = []
    for idx, src_fp in enumerate(reusable_files):
        dst_fp = os.path.join(spider.target_dir, os.path.basename(src_fp))
        try:
            await asyncio.to_thread(atomic_link_or_copy, src_fp, dst_fp)
            spider.stats["copied"] += 1
            spider.dedup.record_saved_file(pid, dst_fp, spider.folder_rel)
            rel_p = f"{spider.folder_rel}/{os.path.basename(dst_fp)}"
            spider._emit_saved_file(rel_p, os.path.getsize(dst_fp))
            reused_media.append(
                {
                    "media_index": idx,
                    "rel_path": rel_p,
                    "media_type": "video" if dst_fp.lower().endswith(".mp4") else ("gif" if dst_fp.lower().endswith(".gif") else "image"),
                    "width": int(work.get("width") or 0),
                    "height": int(work.get("height") or 0),
                    "file_size": os.path.getsize(dst_fp),
                }
            )
        except Exception as ex:
            logger.warning("PixivSpider", "reuse", f"复用本地文件失败 {src_fp}: {ex}")
    return reused_media


async def fetch_illust_pages_urls(spider: Any, pid: str, downloader: Any) -> list[str]:
    try:
        url = f"https://www.pixiv.net/ajax/illust/{pid}/pages?lang=zh"
        req = downloader.build_request("GET", url, headers=spider._api_headers())
        resp = await downloader.send(req)
        if resp.status_code == 200:
            body = resp.json().get("body") or []
            return [str((p.get("urls") or {}).get("original") or "") for p in body if isinstance(p, dict)]
    except Exception:
        pass
    return []


async def download_static_work(
    spider: Any,
    work: dict[str, Any],
    downloader: Any,
    pending_db_works: list[dict[str, Any]],
    tag_translations: dict[str, Any] | None,
    emit_fn: Callable[[str, dict[str, Any]], None],
) -> None:
    pid = str(work.get("id") or "")
    page_count = max(1, int(work.get("pageCount") or 1))
    orig_p0 = thumb_to_original_url(str(work.get("url") or ""))
    if not orig_p0:
        return

    pages_fallback: list[str] | None = None
    media_items: list[dict[str, Any]] = []

    for idx in range(page_count):
        existing_p = ""
        for ext in (".jpg", ".png", ".gif", ".webp"):
            cand = os.path.join(spider.target_dir, f"{pid}_p{idx}{ext}")
            if os.path.isfile(cand) and os.path.getsize(cand) > 0:
                existing_p = cand
                break
        if existing_p:
            spider.stats["skipped"] += 1
            rel_p = f"{spider.folder_rel}/{os.path.basename(existing_p)}"
            media_items.append(
                {
                    "media_index": idx,
                    "rel_path": rel_p,
                    "media_type": "gif" if existing_p.lower().endswith(".gif") else "image",
                    "width": int(work.get("width") or 0) if idx == 0 else 0,
                    "height": int(work.get("height") or 0) if idx == 0 else 0,
                    "file_size": os.path.getsize(existing_p),
                }
            )
            continue

        page_url_guess = re.sub(r"_p\d+", f"_p{idx}", orig_p0)
        p_url, p_save, fallbacks = build_fallback_targets(page_url_guess, spider.target_dir, pid, idx)
        req = downloader.build_request("GET", p_url, headers=spider._img_headers())
        resp, written, actual_saved = await downloader.download_to_file_with_fallbacks(
            req, p_save, fallbacks
        )

        # 如果 .jpg/.png/.gif 均返回 404，回退请求 /ajax/illust/{pid}/pages 获取准确原图直链
        if actual_saved is None and resp.status_code == 404:
            if pages_fallback is None:
                pages_fallback = await fetch_illust_pages_urls(spider, pid, downloader)
            if idx < len(pages_fallback) and pages_fallback[idx]:
                exact_url = pages_fallback[idx]
                exact_ext = os.path.splitext(exact_url.split("?", 1)[0])[1].lower() or ".jpg"
                exact_save = os.path.join(spider.target_dir, f"{pid}_p{idx}{exact_ext}")
                req2 = downloader.build_request("GET", exact_url, headers=spider._img_headers())
                resp, written = await downloader.download_to_file(req2, exact_save)
                if resp.status_code == 200 and written > 0:
                    actual_saved = exact_save
                    p_url = exact_url

        if actual_saved and os.path.isfile(actual_saved):
            spider.stats["downloaded"] += 1
            spider.stats["bytes"] += written
            spider.dedup.record_saved_file(pid, actual_saved, spider.folder_rel)
            rel_p = f"{spider.folder_rel}/{os.path.basename(actual_saved)}"
            spider._emit_saved_file(rel_p, written)
            logger.info("Pixiv", "save", f"已保存 {rel_p} ({written / 1024:.1f} KB)")
            media_items.append(
                {
                    "media_index": idx,
                    "rel_path": rel_p,
                    "original_url": p_url,
                    "media_type": "gif" if actual_saved.lower().endswith(".gif") else "image",
                    "width": int(work.get("width") or 0) if idx == 0 else 0,
                    "height": int(work.get("height") or 0) if idx == 0 else 0,
                    "file_size": written,
                }
            )
        else:
            spider.stats["failed"] += 1
            logger.warning("Pixiv", "download", f"下载失败 (HTTP {resp.status_code}): {p_url}")

    if media_items:
        pending_db_works.append(spider._build_work_record(work, media_items, tag_translations))
        if len(pending_db_works) >= 10:
            emit_fn("works_batch", {"items": list(pending_db_works)})
            pending_db_works.clear()


async def download_ugoira_work(
    spider: Any,
    work: dict[str, Any],
    downloader: Any,
    pending_db_works: list[dict[str, Any]],
    tag_translations: dict[str, Any] | None,
    emit_fn: Callable[[str, dict[str, Any]], None],
) -> None:
    pid = str(work.get("id") or "")
    meta_url = f"https://www.pixiv.net/ajax/illust/{pid}/ugoira_meta?lang=zh"
    try:
        req = downloader.build_request("GET", meta_url, headers=spider._api_headers())
        resp = await downloader.send(req)
        if resp.status_code != 200:
            spider.stats["failed"] += 1
            return
        body = resp.json().get("body") or {}
        zip_url = str(body.get("originalSrc") or body.get("src") or "")
        frames = body.get("frames") or []
        if not zip_url or not frames:
            spider.stats["failed"] += 1
            return

        z_req = downloader.build_request("GET", zip_url, headers=spider._img_headers())
        z_resp = await downloader.send(z_req)
        if z_resp.status_code != 200 or not z_resp.content:
            spider.stats["failed"] += 1
            return

        use_ffmpeg = FFMPEG_BIN if spider.ugoira_format != "gif" else None
        target_out = os.path.join(spider.target_dir, f"{pid}.mp4" if use_ffmpeg else f"{pid}.gif")
        async with spider._ugoira_sem:
            saved_file = await convert_ugoira_zip_to_mp4_async(
                z_resp.content, frames, target_out, use_ffmpeg
            )
        fsize = os.path.getsize(saved_file)
        spider.stats["downloaded"] += 1
        spider.stats["bytes"] += fsize
        spider.dedup.record_saved_file(pid, saved_file, spider.folder_rel)
        rel_p = f"{spider.folder_rel}/{os.path.basename(saved_file)}"
        spider._emit_saved_file(rel_p, fsize)
        logger.info("Pixiv", "save", f"已合成 Ugoira {rel_p} ({fsize / 1024:.1f} KB)")

        duration_ms = sum(int(f.get("delay") or 40) for f in frames)
        media_items = [
            {
                "media_index": 0,
                "rel_path": rel_p,
                "original_url": zip_url,
                "media_type": "video" if saved_file.lower().endswith(".mp4") else "gif",
                "width": int(work.get("width") or 0),
                "height": int(work.get("height") or 0),
                "duration_ms": duration_ms,
                "file_size": fsize,
            }
        ]
        pending_db_works.append(spider._build_work_record(work, media_items, tag_translations))
        if len(pending_db_works) >= 10:
            emit_fn("works_batch", {"items": list(pending_db_works)})
            pending_db_works.clear()
    except asyncio.CancelledError:
        raise
    except Exception as ex:
        spider.stats["failed"] += 1
        logger.error("Pixiv", "ugoira", f"Ugoira 作品 {pid} 处理失败: {ex}")


async def process_works_batch(
    spider: Any,
    works: list[dict[str, Any]],
    downloader: Any,
    tag_translations: dict[str, Any] | None,
    emit_fn: Callable[[str, dict[str, Any]], None],
) -> int:
    """处理一批 Pixiv 作品，返回本批中新增下载/复用的作品数量。"""
    new_count = 0
    pending_db_works: list[dict[str, Any]] = []
    download_tasks: list[asyncio.Task] = []

    if isinstance(tag_translations, dict) and tag_translations:
        emit_fn("tag_translations", {"entries": tag_translations})

    db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "pixiv.db")
    blacklisted_ids = get_spider_blacklisted_ids(spider, db_path=db_path, source="pixiv")

    for work in works:
        pid = str(work.get("id") or "").strip()
        if not pid:
            continue
        illust_type = int(work.get("illustType") or 0)
        page_count = max(1, int(work.get("pageCount") or 1))
        if pid in blacklisted_ids:
            spider.stats["skipped"] += page_count
            continue
        is_ugoira = illust_type == 2

        dedup_res = spider.dedup.check_work_in_dir(pid, spider.target_dir, page_count, is_ugoira)
        if dedup_res["complete_in_target"]:
            spider.stats["skipped"] += len(dedup_res["existing_target_files"])
            m_items = [
                {
                    "media_index": idx,
                    "rel_path": f"{spider.folder_rel}/{os.path.basename(fp)}",
                    "media_type": "video" if fp.lower().endswith(".mp4") else ("gif" if fp.lower().endswith(".gif") else "image"),
                    "width": int(work.get("width") or 0),
                    "height": int(work.get("height") or 0),
                    "file_size": os.path.getsize(fp),
                }
                for idx, fp in enumerate(dedup_res["existing_target_files"])
            ]
            pending_db_works.append(spider._build_work_record(work, m_items, tag_translations))
            if len(pending_db_works) >= 20:
                emit_fn("works_batch", {"items": list(pending_db_works)})
                pending_db_works.clear()
            continue

        if dedup_res["reusable_files"]:
            reused_media = await reuse_work_files(spider, pid, work, dedup_res["reusable_files"])
            if reused_media:
                new_count += 1
                pending_db_works.append(spider._build_work_record(work, reused_media, tag_translations))
                continue

        new_count += 1
        if is_ugoira:
            download_tasks.append(
                asyncio.create_task(spider._download_ugoira_work(work, downloader, pending_db_works, tag_translations))
            )
        else:
            download_tasks.append(
                asyncio.create_task(spider._download_static_work(work, downloader, pending_db_works, tag_translations))
            )

    try:
        if download_tasks:
            try:
                await asyncio.gather(*download_tasks, return_exceptions=True)
            except asyncio.CancelledError:
                for t in download_tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*download_tasks, return_exceptions=True)
                raise
    finally:
        if pending_db_works:
            for i in range(0, len(pending_db_works), 20):
                emit_fn("works_batch", {"items": pending_db_works[i : i + 20]})
            pending_db_works.clear()

    return new_count

