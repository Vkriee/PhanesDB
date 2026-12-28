"""
EHentai 单图集抓取与单页 H@H 节点下载执行器 (plugins/ehentai/gallery_downloader.py)。

职责：
1. 扫描本地图集目录已有页码文件 (`scan_existing_pages`)
2. 逐本图集翻页解析、收藏夹档案事件与多图作品入库发射 (`crawl_gallery`)
3. 单图查看页解析与 `?nl` 备用 H@H 节点切换重试 (`download_single_page`)
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from typing import Any, Callable
from urllib.parse import urlparse

from core.creeper import logger
from core.llm.title_translator import translate_and_extract_title
from core.plugin_sdk import get_spider_blacklisted_ids
from plugins.ehentai.archiver import (
    EHArchiveDownloadError,
    EHGpInsufficientError,
    download_gallery_archive,
    normalize_image_quality,
    parse_gid_token,
)
from plugins.ehentai.favcat_sync import (
    build_favcat_profile_payload,
    favcat_creator_handle,
    format_favcat_dir,
    format_gallery_dir,
)

_PAGE_FILE_RE = re.compile(r"^(\d+)\.([A-Za-z0-9]+)$")
_TITLE_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "title_translation_cache.json")


def _merge_jp_tag(tags: list[dict[str, str]], jp_tag: str) -> list[dict[str, str]]:
    clean = str(jp_tag or "").strip()
    if not clean:
        return list(tags)
    key = clean.lower()
    if any(str(t.get("name") or "").strip().lower() == key for t in tags if isinstance(t, dict)):
        return list(tags)
    return [*tags, {"name": clean, "namespace": "misc"}]


def load_local_gallery_states(db_path: str) -> tuple[dict[str, dict[str, Any]], dict[int, int]]:
    """
    从本地 ehentai.db 一次性加载全部图集的本地状态：
    - states: {gid: {"favcat": int | None, "favcat_name": str, "completed": bool}}
    - cat_counts: {favcat: 本地已入库图集总数}
    """
    if not db_path or not os.path.isfile(db_path):
        return {}, {}
    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        rows = conn.execute(
            """
            SELECT w.work_id, w.extra_metadata_json, c.favcat, c.favcat_name
            FROM works w
            LEFT JOIN creators c ON c.id = w.creator_id
            WHERE w.source = 'ehentai' AND w.trashed_at = 0
            """
        ).fetchall()
        states: dict[str, dict[str, Any]] = {}
        cat_counts: dict[int, int] = {}
        for work_id, raw_meta, c_favcat, c_favcat_name in rows:
            gid = str(work_id or "").strip()
            if not gid:
                continue
            meta: dict[str, Any] = {}
            if raw_meta:
                try:
                    parsed = json.loads(raw_meta)
                    if isinstance(parsed, dict):
                        meta = parsed
                except Exception:
                    pass
            cat_val: int | None = None
            raw_cat = c_favcat if c_favcat is not None else meta.get("favcat")
            if raw_cat is not None and str(raw_cat).strip() != "":
                try:
                    cat_val = int(raw_cat)
                except (TypeError, ValueError):
                    cat_val = None
            cname = str(c_favcat_name or meta.get("favcat_name") or "").strip()
            completed = bool(meta.get("download_completed"))
            states[gid] = {
                "favcat": cat_val,
                "favcat_name": cname,
                "completed": completed,
            }
            if cat_val is not None:
                cat_counts[cat_val] = cat_counts.get(cat_val, 0) + 1
        return states, cat_counts
    except sqlite3.Error:
        return {}, {}
    finally:
        conn.close()


def load_completed_gallery_ids(db_path: str) -> set[str]:
    """从本地 ehentai.db 加载全部已标记 download_completed=true 的图集 gid 集合。"""
    states, _ = load_local_gallery_states(db_path)
    return {gid for gid, st in states.items() if st.get("completed")}


def scan_existing_pages(abs_gal_dir: str) -> dict[int, str]:
    existing_pages: dict[int, str] = {}
    if not abs_gal_dir or not os.path.isdir(abs_gal_dir):
        return existing_pages
    for fn in os.listdir(abs_gal_dir):
        m = _PAGE_FILE_RE.match(fn)
        if m:
            fp = os.path.join(abs_gal_dir, fn)
            if os.path.isfile(fp) and os.path.getsize(fp) > 0:
                existing_pages[int(m.group(1))] = fp
    return existing_pages


async def download_single_page(
    spider: Any,
    gid: str,
    pnum: int,
    pad_width: int,
    viewer_url: str,
    abs_gal_dir: str,
    *,
    parse_image_viewer_page: Callable[[str], dict[str, Any]],
) -> tuple[str | None, int, str]:
    cur_viewer_url = viewer_url
    for attempt in range(spider.max_nl_retries + 1):
        html_txt = await spider._fetch_html(cur_viewer_url)
        parsed = parse_image_viewer_page(html_txt)
        img_url = parsed.get("image_url") or ""
        nl_tok = parsed.get("nl_token") or ""
        if not img_url:
            return None, 0, ""

        ext = os.path.splitext(urlparse(img_url).path)[1].lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
            ext = ".jpg"
        save_path = os.path.join(abs_gal_dir, f"{pnum:0{pad_width}d}{ext}")

        req = spider.downloader.build_request("GET", img_url, headers=spider._eh_headers())
        try:
            resp, written = await spider.downloader.download_to_file(req, save_path)
            if resp.status_code == 200 and written > 0:
                return save_path, written, img_url
        except Exception as ex:
            logger.warning("EHentai", "retry", f"页 {pnum} H@H 节点下载异常: {ex}")

        if nl_tok and attempt < spider.max_nl_retries:
            sep = "&" if "?" in viewer_url else "?"
            cur_viewer_url = f"{viewer_url}{sep}nl={nl_tok}"
            logger.info("EHentai", "pacing", f"页 {pnum} 切换 H@H 备用节点 (?nl={nl_tok})")
        else:
            break
    return None, 0, ""


def _make_media_entry(media_index: int, rel_path: str, original_url: str, file_size: int) -> dict[str, Any]:
    norm_rel = rel_path.replace("\\", "/")
    return {
        "media_index": media_index,
        "rel_path": norm_rel,
        "original_url": original_url,
        "media_type": "gif" if norm_rel.lower().endswith(".gif") else "image",
        "file_size": file_size,
    }


async def crawl_gallery(
    spider: Any,
    entry: dict[str, Any],
    *,
    parse_gallery_page: Callable[[str, str], dict[str, Any]],
    classify_gallery_group: Callable[[list[dict[str, str]], str], tuple[str, str]],
    emit_fn: Callable[[str, dict[str, Any]], None],
) -> None:
    gid = str(entry["gid"]).strip()
    db_path = getattr(spider, "db_path", "") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "data", "ehentai.db"
    )
    blacklisted_ids = get_spider_blacklisted_ids(spider, db_path=db_path, source="ehentai")
    if gid in blacklisted_ids:
        spider.stats["skipped"] += 1
        logger.info("EHentai", "skip", f"图集 {gid} 已在黑名单中，跳过抓取")
        return

    gal_url = entry["url"]
    favcat = int(entry.get("favcat", 0))
    favcat_name = str(entry.get("favcat_name") or f"Favorites {favcat}")
    spider.active_target = f"图集 {gid}"
    spider.current_page_num = 1

    all_pages: list[tuple[int, str]] = []
    seen_pnums: set[int] = set()
    first_html = await spider._fetch_html(gal_url)
    first_meta = parse_gallery_page(first_html, spider.base_url)
    if first_meta is None:
        return
    for pnum, purl in first_meta["pages"]:
        if pnum not in seen_pnums:
            seen_pnums.add(pnum)
            all_pages.append((pnum, purl))
    next_gal_url: str | None = first_meta.get("next_url")

    title = first_meta["title"] or entry.get("title") or gid
    title_jpn = first_meta["title_jpn"]
    tags = first_meta["tags"]
    group_type, group_name = classify_gallery_group(tags, favcat_name)

    fav_dir = format_favcat_dir(favcat, favcat_name)
    gal_dir_name = format_gallery_dir(title, gid)
    folder_rel = f"{fav_dir}/{gal_dir_name}"
    abs_gal_dir = os.path.join(spider.library_path, fav_dir, gal_dir_name)

    work_title = title
    work_tags = list(tags)
    title_translated = False
    spider_cfg = getattr(spider, "cfg", None)
    crawler_cfg = spider_cfg.get("crawler") if isinstance(spider_cfg, dict) and isinstance(spider_cfg.get("crawler"), dict) else {}
    translate_title_enabled = bool(crawler_cfg.get("translate_title_to_zh", False))

    async def _ensure_translated_title() -> None:
        nonlocal work_title, work_tags, title_translated
        if title_translated or not translate_title_enabled:
            return
        title_translated = True
        llm_cfg = spider_cfg.get("llm") if isinstance(spider_cfg, dict) else None
        tr = await translate_and_extract_title(
            title_jpn or title,
            llm_cfg,
            cache_path=_TITLE_CACHE_PATH,
            fallback_title=title,
        )
        work_title = tr.title or title
        work_tags = _merge_jp_tag(work_tags, tr.jp_tag)

    existing_pages = scan_existing_pages(abs_gal_dir)
    total_pages = max(int(first_meta.get("total_pages") or 0), len(all_pages))
    pad_width = 4 if total_pages >= 1000 else 3
    fav_handle = favcat_creator_handle(favcat)

    use_gp_archive = bool(getattr(spider, "use_gp_archive", False))
    image_quality = normalize_image_quality(getattr(spider, "image_quality", "orig"))
    allow_quality_downgrade = bool(getattr(spider, "allow_quality_downgrade", True))

    if use_gp_archive:
        # 本地已完整存在全部页面时直接复用，不重复消耗 GP
        if (
            total_pages > 0
            and len(existing_pages) >= total_pages
            and all(p in existing_pages for p in range(1, total_pages + 1))
        ):
            emit_fn(
                "creator_profile",
                build_favcat_profile_payload(
                    favcat=favcat,
                    favcat_name=favcat_name,
                    library_path=spider.library_path,
                    base_url=spider.base_url,
                ),
            )
            reused_media: list[dict[str, Any]] = []
            for idx, pnum in enumerate(sorted(existing_pages.keys())):
                fp = existing_pages[pnum]
                rel_p = f"{folder_rel}/{os.path.basename(fp)}"
                spider.stats["skipped"] += 1
                reused_media.append(_make_media_entry(idx, rel_p, gal_url, os.path.getsize(fp)))
            await _ensure_translated_title()
            gal_work = spider._build_gallery_work(
                gid=gid,
                title=work_title,
                title_jpn=title_jpn,
                gal_url=gal_url,
                meta=first_meta,
                tags=work_tags,
                group_name=group_name,
                group_type=group_type,
                favcat=favcat,
                favcat_name=favcat_name,
                fav_dir=fav_dir,
                gal_dir_name=gal_dir_name,
                media_files=reused_media,
                count_stats=True,
                download_completed=True,
            )
            emit_fn("works_batch", {"items": [gal_work]})
            completed_set = getattr(spider, "_completed_gids", None)
            if isinstance(completed_set, set):
                completed_set.add(gid)
            return

        token = str(entry.get("token") or "").strip()
        if not token:
            parsed_gt = parse_gid_token(gal_url)
            if parsed_gt:
                token = parsed_gt[1]

        if not token:
            if not allow_quality_downgrade:
                spider.stats["failed"] += 1
                logger.warning("EHentai", "skip", f"图集 {gid} 缺少 token 无法申请压缩包且不允许降级，跳过下载")
                return
            logger.warning("EHentai", "archive", f"图集 {gid} 缺少 token，已降级为网页逐页抓取")
        else:
            archive_fn = getattr(spider, "_download_gallery_archive", None)
            try:
                if callable(archive_fn):
                    archive_res = await archive_fn(
                        gid=gid,
                        token=token,
                        abs_gal_dir=abs_gal_dir,
                        pad_width=pad_width,
                        archiver_url=str(first_meta.get("archiver_url") or ""),
                        archiver_key=str(first_meta.get("archiver_key") or ""),
                        image_quality=image_quality,
                    )
                else:
                    archive_res = await download_gallery_archive(
                        spider,
                        gid=gid,
                        token=token,
                        abs_gal_dir=abs_gal_dir,
                        pad_width=pad_width,
                        archiver_url=str(first_meta.get("archiver_url") or ""),
                        archiver_key=str(first_meta.get("archiver_key") or ""),
                        image_quality=image_quality,
                    )
            except EHGpInsufficientError as gp_ex:
                if not allow_quality_downgrade:
                    spider.stats["skipped"] += 1
                    logger.info(
                        "EHentai",
                        "skip",
                        f"图集 {gid} 无足够 GP/下载流量，且未开启「允许画质降级」，跳过下载 ({gp_ex})",
                    )
                    return
                logger.warning(
                    "EHentai",
                    "archive",
                    f"图集 {gid} 无足够 GP/下载流量，已按「允许画质降级」降级为网页逐页抓取 ({gp_ex})",
                )
            except EHArchiveDownloadError as arch_ex:
                if not allow_quality_downgrade:
                    spider.stats["failed"] += 1
                    logger.warning(
                        "EHentai",
                        "skip",
                        f"图集 {gid} 压缩包下载/解压失败且未开启「允许画质降级」，跳过降级: {arch_ex}",
                    )
                    return
                logger.warning(
                    "EHentai",
                    "archive",
                    f"图集 {gid} 压缩包下载/解压失败 ({arch_ex})，已降级为网页逐页抓取",
                )
            else:
                emit_fn(
                    "creator_profile",
                    build_favcat_profile_payload(
                        favcat=favcat,
                        favcat_name=favcat_name,
                        library_path=spider.library_path,
                        base_url=spider.base_url,
                    ),
                )
                extracted_pages = archive_res.extracted_pages
                archive_media: list[dict[str, Any]] = []
                total_written = 0
                for idx, (_pnum, saved_fp, written) in enumerate(extracted_pages):
                    rel_p = f"{folder_rel}/{os.path.basename(saved_fp)}"
                    total_written += written
                    spider.stats["downloaded"] += 1
                    spider.stats["bytes"] += written
                    emit_fn(
                        "file_saved",
                        {
                            "source": "ehentai",
                            "library_root": spider.library_path,
                            "rel_path": rel_p,
                            "file_size": written,
                            "creator_handle": fav_handle,
                        },
                    )
                    archive_media.append(
                        _make_media_entry(idx, rel_p, archive_res.download_url or gal_url, written)
                    )

                eff_total_pages = max(total_pages, len(extracted_pages))
                is_completed = len(extracted_pages) > 0 and len(extracted_pages) >= eff_total_pages
                await _ensure_translated_title()
                gal_work = spider._build_gallery_work(
                    gid=gid,
                    title=work_title,
                    title_jpn=title_jpn,
                    gal_url=gal_url,
                    meta={**first_meta, "total_pages": eff_total_pages},
                    tags=work_tags,
                    group_name=group_name,
                    group_type=group_type,
                    favcat=favcat,
                    favcat_name=favcat_name,
                    fav_dir=fav_dir,
                    gal_dir_name=gal_dir_name,
                    media_files=archive_media,
                    count_stats=True,
                    download_completed=is_completed,
                )
                emit_fn("works_batch", {"items": [gal_work]})
                if is_completed:
                    completed_set = getattr(spider, "_completed_gids", None)
                    if isinstance(completed_set, set):
                        completed_set.add(gid)
                q_label = "压缩图" if archive_res.image_quality == "resample" else "原图"
                logger.info(
                    "EHentai",
                    "save",
                    f"图集 {gid} 已通过 GP {q_label}压缩包解压落盘 ({len(extracted_pages)} 页, {total_written / (1024 * 1024):.2f} MB)",
                )
                return

    # 网页逐页抓取路径（未启用 GP 压缩包，或已触发降级策略）：补全图集剩余分页
    cur_url: str | None = next_gal_url
    while cur_url and cur_url != gal_url:
        html_txt = await spider._fetch_html(cur_url)
        parsed = parse_gallery_page(html_txt, spider.base_url)
        for pnum, purl in parsed["pages"]:
            if pnum not in seen_pnums:
                seen_pnums.add(pnum)
                all_pages.append((pnum, purl))
        cur_url = parsed["next_url"]
        if cur_url and cur_url == gal_url:
            break

    all_pages.sort(key=lambda x: x[0])
    os.makedirs(abs_gal_dir, exist_ok=True)
    emit_fn(
        "creator_profile",
        build_favcat_profile_payload(
            favcat=favcat,
            favcat_name=favcat_name,
            library_path=spider.library_path,
            base_url=spider.base_url,
        ),
    )

    existing_pages = scan_existing_pages(abs_gal_dir)
    total_pages = max(int(first_meta.get("total_pages") or 0), len(all_pages))
    pad_width = 4 if total_pages >= 1000 else 3

    media_files_buf: list[dict[str, Any]] = []
    pending_flush_count = 0
    stats_counted = False
    succeeded_pages = 0
    failed_pages = 0
    total_found_pages = len(all_pages)

    for idx, (pnum, viewer_url) in enumerate(all_pages):
        spider.current_page_num = pnum
        if pnum in existing_pages:
            fp = existing_pages[pnum]
            rel_p = f"{folder_rel}/{os.path.basename(fp)}"
            spider.stats["skipped"] += 1
            media_files_buf.append(_make_media_entry(idx, rel_p, viewer_url, os.path.getsize(fp)))
            pending_flush_count += 1
            succeeded_pages += 1
        else:
            saved_fp, written, img_url = await spider._download_single_page(
                gid, pnum, pad_width, viewer_url, abs_gal_dir
            )
            if saved_fp:
                rel_p = f"{folder_rel}/{os.path.basename(saved_fp)}"
                spider.stats["downloaded"] += 1
                spider.stats["bytes"] += written
                emit_fn(
                    "file_saved",
                    {
                        "source": "ehentai",
                        "library_root": spider.library_path,
                        "rel_path": rel_p,
                        "file_size": written,
                        "creator_handle": fav_handle,
                    },
                )
                logger.info("EHentai", "save", f"已保存 {rel_p} ({written / 1024:.1f} KB)")
                media_files_buf.append(_make_media_entry(idx, rel_p, img_url or viewer_url, written))
                pending_flush_count += 1
                succeeded_pages += 1
            else:
                spider.stats["failed"] += 1
                failed_pages += 1

        is_last_page = idx == total_found_pages - 1
        if pending_flush_count >= 20 and not is_last_page:
            await _ensure_translated_title()
            gal_work = spider._build_gallery_work(
                gid=gid,
                title=work_title,
                title_jpn=title_jpn,
                gal_url=gal_url,
                meta=first_meta,
                tags=work_tags,
                group_name=group_name,
                group_type=group_type,
                favcat=favcat,
                favcat_name=favcat_name,
                fav_dir=fav_dir,
                gal_dir_name=gal_dir_name,
                media_files=media_files_buf,
                count_stats=not stats_counted,
                download_completed=False,
            )
            stats_counted = True
            emit_fn("works_batch", {"items": [gal_work]})
            media_files_buf = []
            pending_flush_count = 0

    is_completed = (
        total_pages > 0
        and total_found_pages >= total_pages
        and failed_pages == 0
        and succeeded_pages >= total_pages
    )

    if media_files_buf or (is_completed and stats_counted):
        await _ensure_translated_title()
        gal_work = spider._build_gallery_work(
            gid=gid,
            title=work_title,
            title_jpn=title_jpn,
            gal_url=gal_url,
            meta=first_meta,
            tags=work_tags,
            group_name=group_name,
            group_type=group_type,
            favcat=favcat,
            favcat_name=favcat_name,
            fav_dir=fav_dir,
            gal_dir_name=gal_dir_name,
            media_files=media_files_buf,
            count_stats=not stats_counted,
            download_completed=is_completed,
        )
        emit_fn("works_batch", {"items": [gal_work]})

    if is_completed:
        completed_set = getattr(spider, "_completed_gids", None)
        if isinstance(completed_set, set):
            completed_set.add(gid)
