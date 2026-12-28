"""抖音媒体与伴随音频流式下载调度、多节点回退与原子落盘管线 (plugins/douyin/media_pipeline.py)。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable

from core.creeper import Request, Response, logger
from core.plugin_sdk import get_spider_blacklisted_ids

try:
    from . import config, media_routing as _mr, media_serializer as _ms, stream_selector as _ss
    from .library_index import Library
    from .models import DouyinMediaItem, DouyinWork
except ImportError:
    import config  # type: ignore[no-redef]
    import media_routing as _mr  # type: ignore[no-redef]
    import media_serializer as _ms  # type: ignore[no-redef]
    import stream_selector as _ss  # type: ignore[no-redef]
    from library_index import Library  # type: ignore[no-redef]
    from models import DouyinMediaItem, DouyinWork  # type: ignore[no-redef]

DOUYIN_REFERER = _ms.DOUYIN_REFERER
build_cdn_headers = _ms.build_cdn_headers
build_creator_profile_payload = _ms.build_creator_profile_payload
build_original_play_headers = _ms.build_original_play_headers
serialize_work_for_db = _ms.serialize_work_for_db

MAX_ORIGINAL_REDIRECT_HOPS = _mr.MAX_ORIGINAL_REDIRECT_HOPS
_enqueue_media_request = _mr.enqueue_media_request
_enqueue_fallback_if_available = _mr.enqueue_fallback_if_available
resolve_original_play_response = _mr.resolve_original_play_response

__all__ = [
    "DOUYIN_REFERER",
    "build_cdn_headers",
    "build_creator_profile_payload",
    "build_original_play_headers",
    "handle_download_error",
    "process_works_batch",
    "resolve_original_play_response",
    "save_media_response",
    "serialize_work_for_db",
]


def _finalize_audio_file_sync(
    staging_path: str,
    subpath: str,
    aweme_id: str,
    url: str,
    content_type: str,
) -> tuple[str, str, int]:
    with open(staging_path, "rb") as f:
        head = f.read(16)
    ext = _ss.detect_audio_ext(url=url, content_type=content_type, head_bytes=head, default="mp3")
    final_name = f"{aweme_id}-audio.{ext}"
    final_path = os.path.join(subpath, final_name)
    os.replace(staging_path, final_path)
    return final_name, final_path, os.path.getsize(final_path)


async def save_media_response(
    spider: Any,
    request: Request,
    response: Response,
    emit_fn: Callable[[str, dict[str, Any]], None],
) -> None:
    """下载响应原子落盘、更新索引并随媒体落盘一起上报 works_batch + file_saved。"""
    meta = response.meta
    status = int(response.response.status_code)
    is_audio = bool(meta.get("is_audio"))
    save_path = str(meta.get("save_path") or "")
    subpath = str(meta.get("subpath") or "")
    folder_rel_path = str(meta.get("folder_rel_path") or "").replace("\\", "/").strip("/")
    work_id = str(meta.get("work_id") or "")
    work_key = meta.get("work_key")
    valid_key = work_key if (isinstance(work_key, tuple) and len(work_key) == 2) else None

    if status != 200:
        if status == 403 and _mr.retry_original_cdn_without_referer(spider, request, meta):
            return
        if meta.get("is_original_cdn") and _mr.retry_original_play_alt_line(spider, meta, f"HTTP {status}"):
            return
        if _enqueue_fallback_if_available(spider, meta, f"HTTP {status}"):
            return
        _ms.settle_failed_media(spider, meta, Library)
        spider.stats["failed"] += 1
        logger.error(spider.name, "save", f"下载返回非 200 ({status})，跳过落盘: {meta.get('filename') or work_id}")
        return

    written_bytes = int(response.bytes_written or 0)
    if not response.saved_path or not os.path.isfile(save_path) or written_bytes <= 0:
        if meta.get("is_original_cdn") and _mr.retry_original_play_alt_line(spider, meta, "空响应体"):
            return
        if _enqueue_fallback_if_available(spider, meta, "空响应体"):
            return
        _ms.settle_failed_media(spider, meta, Library)
        spider.stats["failed"] += 1
        logger.error(spider.name, "save", f"响应内容为空，跳过写入: {meta.get('filename') or work_id}")
        return

    _mr.record_host_success(str(response.response.url or meta.get("url") or ""))

    state = _ms.get_pending_works_store(spider).get(valid_key) if valid_key is not None else None

    if is_audio:
        if state is not None and not state.has_persisted_visual and state.pending_visual_count <= 0:
            try:
                if os.path.exists(save_path):
                    os.remove(save_path)
            except OSError:
                pass
            state.pending_audio = False
            assert valid_key is not None
            _ms.finalize_work_state_if_done(spider, valid_key, state, Library)
            return

        try:
            ct = str(response.response.headers.get("content-type") or "")
            final_url = str(response.response.url)
            final_name, final_path, fsize = await asyncio.to_thread(
                _finalize_audio_file_sync,
                save_path,
                subpath,
                work_id,
                final_url,
                ct,
            )
        except Exception as ex:
            _ms.settle_failed_media(spider, meta, Library)
            spider.stats["failed"] += 1
            try:
                if os.path.exists(save_path):
                    os.remove(save_path)
            except OSError:
                pass
            logger.error(spider.name, "save", f"伴随音频落盘失败 {work_id}: <{ex.__class__.__name__}:{ex}>")
            return

        spider.stats["downloaded"] += 1
        spider.stats["bytes"] += fsize
        Library.register_file(subpath, final_name, final_path)
        logger.info(spider.name, "save", f"已保存伴随音频 {final_name} ({fsize / 1024:.1f} KB)")

        if state is not None:
            state.pending_audio = False
            state.audio_info = {
                "rel_path": f"{folder_rel_path}/{final_name}",
                "original_url": final_url,
                "file_size": fsize,
            }
            state.downloaded_audio_path = final_path
            state.downloaded_audio_subpath = subpath
            state.downloaded_audio_name = final_name
            if state.has_persisted_visual:
                emit_fn("works_batch", {"items": [_ms.build_work_payload_with_media(state, [])]})
            assert valid_key is not None
            _ms.finalize_work_state_if_done(spider, valid_key, state, Library)
        return

    filename = str(meta.get("filename") or os.path.basename(save_path))
    if meta.get("media_type") == "video" or save_path.lower().endswith(".mp4"):
        ct = str(response.response.headers.get("content-type") or "")
        if not _ss.is_valid_video_content_type(ct, allow_empty=True):
            try:
                if os.path.exists(save_path):
                    os.remove(save_path)
            except OSError:
                pass
            if _mr.retry_original_cdn_with_mime_type(
                spider,
                meta,
                fallback_url=str(response.response.url or ""),
                content_type=ct,
                filename=filename,
            ):
                return
            if meta.get("is_original_cdn") and _mr.retry_original_play_alt_line(
                spider, meta, f"非视频响应 Content-Type={ct}"
            ):
                return
            if _enqueue_fallback_if_available(spider, meta, f"非视频响应 Content-Type={ct}"):
                return
            _ms.settle_failed_media(spider, meta, Library)
            spider.stats["failed"] += 1
            logger.error(spider.name, "save", f"视频响应类型异常 ({ct})，跳过落盘: {filename}")
            return

    spider.stats["downloaded"] += 1
    spider.stats["bytes"] += written_bytes
    Library.register_file(subpath, filename, save_path)

    w_dim, h_dim = int(meta.get("width") or 0), int(meta.get("height") or 0)
    dim_str = f", {w_dim}×{h_dim}" if (w_dim and h_dim) else ""
    logger.info(spider.name, "save", f"已保存 {filename} ({written_bytes / 1024:.1f} KB{dim_str})")

    media_payload = meta.get("media_item_payload")
    if state is not None and isinstance(media_payload, dict):
        saved_media = dict(media_payload)
        saved_media["file_size"] = written_bytes
        state.has_persisted_visual = True
        state.pending_visual_count = max(0, state.pending_visual_count - 1)
        emit_fn("works_batch", {"items": [_ms.build_work_payload_with_media(state, [saved_media])]})
        assert valid_key is not None
        _ms.finalize_work_state_if_done(spider, valid_key, state, Library)

    emit_fn(
        "file_saved",
        {
            "source": "douyin",
            "creator_handle": str(meta.get("creator_handle") or ""),
            "work_id": work_id,
            "media_index": int(meta.get("media_index") or 0),
            "rel_path": f"{folder_rel_path}/{filename}",
            "library_root": os.path.abspath(meta.get("library_root") or config.library_path),
            "file_size": written_bytes,
        },
    )


async def handle_download_error(spider: Any, request: Request, exc: Exception) -> None:
    meta = request.meta
    req_url = str(request.request.url)
    _mr.record_host_connect_failure(req_url, exc=exc)
    reason = f"{exc.__class__.__name__}: {exc}"
    if (meta.get("is_original_cdn") or _ss.is_original_play_url(req_url)) and _mr.retry_original_play_alt_line(
        spider, meta, reason
    ):
        return
    if _enqueue_fallback_if_available(spider, meta, reason):
        return
    _ms.settle_failed_media(spider, meta, Library)
    spider.stats["failed"] += 1
    logger.error(
        spider.name,
        "download",
        f"下载失败 {meta.get('filename') or meta.get('work_id')}: <{exc.__class__.__name__}:{exc}>",
    )


def _is_favorites_target(creator_handle: str, creator_group_type: str) -> bool:
    return str(creator_group_type or "").strip().lower() == "favorites" or (
        creator_handle == "favorites" or creator_handle.startswith("favorites_")
    )


def _load_scoped_trashed_ids(
    db_path: str,
    *,
    creator_handle: str,
    creator_group_type: str,
) -> set[str]:
    """按目标作用域读取回收站中需跳过的 work_id（拉黑全局拦截，收藏夹软删不误伤创作者目录）。"""
    if not db_path or not os.path.isfile(db_path):
        return set()
    is_fav = _is_favorites_target(creator_handle, creator_group_type)
    conn: sqlite3.Connection | None = None
    try:
        uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        rows = conn.execute(
            """
            SELECT DISTINCT w.work_id,
                   COALESCE(t.action_type, 'delete'),
                   COALESCE(c.group_type, ''),
                   COALESCE(c.handle, '')
            FROM works w
            LEFT JOIN trash_items t ON t.work_row_id = w.id
            LEFT JOIN creators c ON c.id = w.creator_id
            WHERE w.source = 'douyin' AND w.trashed_at > 0
            """
        ).fetchall()
        skipped: set[str] = set()
        for r in rows:
            wid = str(r[0] or "").strip()
            if not wid:
                continue
            action = str(r[1] or "").strip().lower()
            src_handle = str(r[3] or "").strip()
            src_is_fav = _is_favorites_target(src_handle, str(r[2] or ""))
            if action == "blacklist":
                skipped.add(wid)
            elif is_fav:
                if src_is_fav or src_handle == creator_handle or action == "unfavorite":
                    skipped.add(wid)
            elif src_handle == creator_handle or action == "unfollow":
                skipped.add(wid)
        return skipped
    except (sqlite3.Error, OSError):
        return set()
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _get_scoped_excluded_ids(
    spider: Any,
    *,
    creator_handle: str,
    creator_group_type: str,
) -> set[str]:
    blacklisted = set(
        get_spider_blacklisted_ids(
            spider,
            db_path=config.DB_PATH,
            source="douyin",
            include_trashed=False,
        )
    )
    if getattr(spider, "blacklisted_ids", None) is not None:
        return blacklisted
    eff_db = str(getattr(spider, "blacklist_db_path", "") or config.DB_PATH)
    cache_map = getattr(spider, "_scoped_trashed_cache", None)
    cache_key = (creator_handle, str(creator_group_type or "").strip().lower())
    if isinstance(cache_map, dict) and cache_key in cache_map:
        return blacklisted | cache_map[cache_key]
    scoped_trashed = _load_scoped_trashed_ids(
        eff_db,
        creator_handle=creator_handle,
        creator_group_type=creator_group_type,
    )
    try:
        if not isinstance(cache_map, dict):
            cache_map = {}
            setattr(spider, "_scoped_trashed_cache", cache_map)
        cache_map[cache_key] = scoped_trashed
    except Exception:
        pass
    return blacklisted | scoped_trashed


async def process_works_batch(
    spider: Any,
    works: list[DouyinWork],
    *,
    creator_handle: str,
    creator_display_name: str,
    subpath: str,
    folder_rel_path: str,
    library_root: str,
    emit_fn: Callable[[str, dict[str, Any]], None],
    creator_group_name: str = "",
    creator_group_type: str = "",
    creator_favcat_name: str = "",
    skip_aweme_ids: set[str] | None = None,
) -> dict[str, int]:
    """批量规划视觉媒体与伴随音频下载/复用：仅将已落盘媒体立即入库，待下载项随落盘一并入库。"""
    os.makedirs(subpath, exist_ok=True)
    blacklisted = _get_scoped_excluded_ids(
        spider,
        creator_handle=creator_handle,
        creator_group_type=creator_group_type,
    )
    skipped_set = skip_aweme_ids or set()

    work_plans: list[dict[str, Any]] = []
    plan_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    pending_copies: list[tuple[str, str, str, str, tuple[str, str], DouyinMediaItem | None]] = []
    processed_count = non_top_total = non_top_with_new = new_queued = copied_count = 0

    for work in works:
        wid = work.aweme_id
        if wid in blacklisted or wid in skipped_set:
            spider.stats["skipped"] += len(work.media_items) + (1 if work.audio else 0)
            continue

        processed_count += 1
        if not work.is_top:
            non_top_total += 1
        work_had_new = False
        spider.stats["tweets"] += 1
        spider.stats["tags"] += len(work.tags)

        work_key = (creator_handle, wid)
        audio_info: dict[str, Any] | None = None
        audio_needs_download = False
        if work.audio is not None:
            existing_audio = Library.find_audio_in_dir(subpath, wid)
            if existing_audio:
                try:
                    a_sz = os.path.getsize(os.path.join(subpath, existing_audio))
                except OSError:
                    a_sz = 0
                if a_sz > 0:
                    audio_info = {"rel_path": f"{folder_rel_path}/{existing_audio}", "file_size": a_sz}
                spider.stats["skipped"] += 1
            else:
                found_elsewhere = Library.find_audio_anywhere(wid)
                if found_elsewhere is not None:
                    fname_a, src_a = found_elsewhere
                    if fname_a not in spider._queued:
                        spider._queued.add(fname_a)
                        pending_copies.append(("audio", fname_a, src_a, os.path.join(subpath, fname_a), work_key, None))
                        work_had_new = True
                elif f"audio:{wid}" not in spider._queued:
                    spider._queued.add(f"audio:{wid}")
                    audio_needs_download = True
                    work_had_new = True

        ready_media: list[tuple[DouyinMediaItem, int]] = []
        visual_requests: list[tuple[str, dict[str, Any]]] = []
        for item in work.media_items:
            fname = f"{wid}-{item.index}.{item.ext}"
            fullpath = os.path.join(subpath, fname)
            if Library.exists_in_dir(subpath, fname):
                try:
                    fsize = os.path.getsize(fullpath)
                except OSError:
                    fsize = 0
                if fsize > 0:
                    spider.stats["skipped"] += 1
                    ready_media.append((item, fsize))
                    continue
            if fname in spider._queued:
                spider.stats["skipped"] += 1
                continue
            existing_path = Library.exists(fname)
            if existing_path is not None and os.path.isfile(existing_path):
                spider._queued.add(fname)
                pending_copies.append(("visual", fname, existing_path, fullpath, work_key, item))
                work_had_new = True
                continue
            if not item.urls:
                continue
            spider._queued.add(fname)
            spider.stats["queued"] += 1
            new_queued += 1
            work_had_new = True
            item_meta = _ms.build_visual_request_meta(
                work, item, filename=fname, save_path=fullpath, subpath=subpath,
                folder_rel_path=folder_rel_path, library_root=library_root,
                creator_handle=creator_handle, work_key=work_key,
            )
            visual_requests.append((item.urls[0], item_meta))

        plan = {
            "work": work,
            "work_key": work_key,
            "base_payload": serialize_work_for_db(
                work, creator_handle=creator_handle, creator_display_name=creator_display_name,
                folder_rel_path=folder_rel_path, library_root=library_root,
                creator_group_name=creator_group_name, creator_group_type=creator_group_type,
                creator_favcat_name=creator_favcat_name, media_items=[],
            ),
            "ready_media": ready_media,
            "visual_requests": visual_requests,
            "audio_info": audio_info,
            "audio_needs_download": audio_needs_download,
        }
        work_plans.append(plan)
        plan_by_key[work_key] = plan
        if not work.is_top and work_had_new:
            non_top_with_new += 1

    if pending_copies:
        results = await asyncio.gather(
            *(Library.reuse_file_async(src, dst) for _, _, src, dst, _, _ in pending_copies),
            return_exceptions=False,
        )
        for (kind, fname, _, dst, work_key, m_item), ok in zip(pending_copies, results):
            if not ok or not os.path.isfile(dst):
                continue
            try:
                fsize = os.path.getsize(dst)
            except OSError:
                continue
            if fsize <= 0:
                continue
            copied_count += 1
            spider.stats["copied"] += 1
            Library.register_file(subpath, fname, dst)
            plan = plan_by_key.get(work_key)
            if plan is None:
                continue
            if kind == "audio":
                plan["audio_info"] = {"rel_path": f"{folder_rel_path}/{fname}", "file_size": fsize}
            elif m_item is not None:
                plan["ready_media"].append((m_item, fsize))

    db_batch: list[dict[str, Any]] = []
    for plan in work_plans:
        work = plan["work"]
        work_key = plan["work_key"]
        ready_media = plan["ready_media"]
        visual_requests = plan["visual_requests"]
        has_persisted_visual = bool(ready_media)
        should_download_audio = (
            bool(plan["audio_needs_download"])
            and work.audio is not None
            and bool(work.audio.urls)
            and (has_persisted_visual or bool(visual_requests))
        )
        state = _ms.PendingWorkState(
            base_payload=plan["base_payload"],
            has_persisted_visual=has_persisted_visual,
            pending_visual_count=len(visual_requests),
            pending_audio=should_download_audio,
            audio_info=plan["audio_info"],
        )
        if ready_media:
            ready_payloads = [
                _ms.serialize_media_item_for_db(work, m_item, folder_rel_path=folder_rel_path, file_size=fsize)
                for m_item, fsize in ready_media
            ]
            db_batch.append(_ms.build_work_payload_with_media(state, ready_payloads))

        _ms.register_pending_work_state(spider, work_key, state)
        for url, item_meta in visual_requests:
            _enqueue_media_request(spider, url, item_meta)
        if should_download_audio and work.audio is not None:
            spider.stats["queued"] += 1
            new_queued += 1
            audio_meta = _ms.build_audio_request_meta(
                work, subpath=subpath, folder_rel_path=folder_rel_path,
                library_root=library_root, creator_handle=creator_handle, work_key=work_key,
            )
            _enqueue_media_request(spider, work.audio.urls[0], audio_meta, resolve_original=False)

    if db_batch:
        emit_fn("works_batch", {"items": db_batch})

    return {
        "processed": processed_count,
        "new_queued": new_queued,
        "copied": copied_count,
        "non_top_total": non_top_total,
        "non_top_with_new": non_top_with_new,
    }
