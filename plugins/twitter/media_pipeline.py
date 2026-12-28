"""
Twitter / X 推文数据库记录序列化、媒体下载调度与原子落盘管线 (plugins/twitter/media_pipeline.py)。
"""

from __future__ import annotations

import asyncio
import os
from typing import Any, Callable

from core.creeper import Request, Response, logger
from core.plugin_sdk import get_spider_blacklisted_ids

import config

try:
    from .chrome import Media
    from .library_index import Library
except ImportError:
    from chrome import Media
    from library_index import Library


def build_creator_profile_payload(
    profile_data: dict[str, Any] | None,
    *,
    xid: str,
    username: str,
    abs_lib: str,
    subpath: str,
) -> dict[str, Any]:
    """组装上报至核心 SQLite 数据库的完整创作者档案负载。"""
    prof_payload = dict(profile_data or {})
    prof_payload.setdefault("source", "twitter")
    prof_payload["handle"] = xid
    prof_payload.setdefault("display_name", username)
    prof_payload["library_root"] = abs_lib
    prof_payload["folder_rel_path"] = os.path.basename(subpath)
    return prof_payload


def _normalize_media_filter(media_filter: str | None) -> str:
    val = str(media_filter or "all").strip().lower()
    return val if val in ("all", "image", "video") else "all"


def _filter_like_media(
    like: Media,
    media_filter: str | None,
) -> tuple[list[str], list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    """按目标媒体筛选模式裁剪推文的图片/视频列表（GIF 归属于 videos）。"""
    mf = _normalize_media_filter(media_filter)
    images = list(like.images or [])
    image_metas = list(like.image_metas or [])
    videos = list(like.videos or [])
    video_metas = list(like.video_metas or [])
    if mf == "image":
        return images, image_metas, [], []
    if mf == "video":
        return [], [], videos, video_metas
    return images, image_metas, videos, video_metas


def serialize_like_for_db(
    like: Media,
    *,
    xid: str,
    username: str,
    subpath: str,
    library_path: str | None = None,
    media_filter: str = "all",
) -> dict[str, Any]:
    """将 GraphQL 解析出的 Media 对象无损序列化为 works_batch 入库记录。"""
    folder_name = os.path.basename(subpath)
    abs_lib = os.path.abspath(library_path or config.library_path)
    media_files: list[dict[str, Any]] = []
    images, image_metas, videos, video_metas = _filter_like_media(like, media_filter)

    # 严格保持与磁盘落盘完全一致的命名与索引
    for i, url in enumerate(images):
        meta = image_metas[i] if i < len(image_metas) else {}
        fname = f"{like.entryId}-{i}.jpg"
        media_files.append(
            {
                "media_index": len(media_files),
                "rel_path": f"{folder_name}/{fname}",
                "original_url": url,
                "media_type": meta.get("media_type", "image"),
                "width": int(meta.get("width") or 0),
                "height": int(meta.get("height") or 0),
                "duration_ms": 0,
                "bitrate": 0,
                "alt_text": str(meta.get("alt_text") or ""),
            }
        )

    for i, url in enumerate(videos):
        meta = video_metas[i] if i < len(video_metas) else {}
        fname = f"{like.entryId}-{i}.mp4"
        media_files.append(
            {
                "media_index": len(media_files),
                "rel_path": f"{folder_name}/{fname}",
                "original_url": url,
                "media_type": meta.get("media_type", "video"),
                "width": int(meta.get("width") or 0),
                "height": int(meta.get("height") or 0),
                "duration_ms": int(meta.get("duration_ms") or 0),
                "bitrate": int(meta.get("bitrate") or 0),
                "alt_text": str(meta.get("alt_text") or ""),
            }
        )

    author_handle = like.author_handle or xid
    return {
        "source": "twitter",
        "work_id": str(like.entryId),
        "source_url": f"https://x.com/{author_handle}/status/{like.entryId}",
        "creator_handle": xid,
        "creator_display_name": username,
        "library_root": abs_lib,
        "folder_rel_path": folder_name,
        "author_external_id": like.author_external_id,
        "author_handle": author_handle,
        "author_name": like.author_name or author_handle,
        "author_avatar_url": like.author_avatar_url,
        "content_text": like.content_text,
        "expanded_urls": like.expanded_urls,
        "tags": like.hashtags,
        "lang": like.lang,
        "reply_count": like.reply_count,
        "retweet_count": like.retweet_count,
        "like_count": like.like_count,
        "bookmark_count": like.bookmark_count,
        "view_count": like.view_count,
        "is_retweet": like.is_retweet,
        "quoted_work_id": like.quoted_work_id,
        "is_sensitive": like.is_sensitive,
        "published_at": like.published_at,
        "extra_metadata": like.extra_metadata,
        "media_files": media_files,
    }


async def save_media_response(
    spider: Any,
    request: Request,
    response: Response,
    emit_fn: Callable[[str, dict[str, Any]], None],
) -> None:
    """下载响应原子落盘（.part -> os.replace）、更新内存索引并上报 file_saved 事件。"""
    filename = response.meta["filename"]
    fullpath = response.meta["fullpath"]
    status = response.response.status_code

    if status != 200:
        spider.stats["failed"] += 1
        logger.error(
            spider.name,
            "save",
            f"下载返回非 200 状态码 ({status})，已跳过落盘: {filename} ({response.response.url})",
        )
        return

    written_bytes = 0
    if response.saved_path:
        written_bytes = response.bytes_written or 0
        spider.stats["downloaded"] += 1
        spider.stats["bytes"] += written_bytes
        Library.register_file(spider.subpath, filename, fullpath)
    else:
        content = response.response.content
        if not content:
            spider.stats["failed"] += 1
            logger.error(spider.name, "save", f"响应内容为空，跳过写入: {filename}")
            return
        tmp_path = f"{fullpath}.{id(request)}.part"
        try:
            def _write():
                with open(tmp_path, "wb") as f:
                    f.write(content)
                os.replace(tmp_path, fullpath)

            await asyncio.to_thread(_write)
            written_bytes = len(content)
            spider.stats["downloaded"] += 1
            spider.stats["bytes"] += written_bytes
            Library.register_file(spider.subpath, filename, fullpath)
        except Exception as ex:
            spider.stats["failed"] += 1
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            logger.error(spider.name, "save", f"写入失败 {filename}: <{ex.__class__.__name__}:{ex}>")
            return

    stub_cnt = (
        getattr(spider._xtab, "stubbed_image_count", 0)
        if spider._xtab
        else spider.stats.get("stubbed_images", 0)
    )
    size_kb = written_bytes / 1024
    w_dim = response.meta.get("width", 0)
    h_dim = response.meta.get("height", 0)
    dim_str = f", {w_dim}×{h_dim}" if (w_dim and h_dim) else ""
    stub_str = f" | 省流累计 {stub_cnt} 图" if stub_cnt > 0 else ""
    logger.info(spider.name, "save", f"已保存 {filename} ({size_kb:.1f} KB{dim_str}){stub_str}")

    emit_fn(
        "file_saved",
        {
            "source": "twitter",
            "creator_handle": spider.xid,
            "work_id": response.meta.get("work_id", ""),
            "media_index": response.meta.get("media_index", 0),
            "rel_path": f"{os.path.basename(spider.subpath)}/{filename}",
            "library_root": os.path.abspath(config.library_path),
            "file_size": written_bytes,
        },
    )


def plan_media_item(
    spider: Any,
    url: str,
    filename: str,
    *,
    work_id: str = "",
    media_index: int = 0,
    width: int = 0,
    height: int = 0,
) -> tuple[str, str | None]:
    """判断单个媒体是跳过、跨目录本地复用还是入队下载。"""
    if filename in spider._queued or Library.exists_in_dir(spider.subpath, filename):
        spider.stats["skipped"] += 1
        return "skip", None

    existing = Library.exists(filename)
    if existing is not None:
        spider._queued.add(filename)
        return "copy", existing

    spider._queued.add(filename)
    spider.stats["queued"] += 1
    fullpath = os.path.join(spider.subpath, filename)
    spider.enqueue_request(
        Request(
            "GET",
            url,
            callback=spider.save,
            exception_callback=spider.on_download_error,
            save_path=fullpath,
            meta={
                "filename": filename,
                "fullpath": fullpath,
                "work_id": work_id,
                "media_index": media_index,
                "width": width,
                "height": height,
            },
        )
    )
    return "queued", None


async def process_likes_batch(
    spider: Any,
    likes: list[Media],
    emit_fn: Callable[[str, dict[str, Any]], None],
    *,
    media_filter: str | None = None,
) -> tuple[int, int, int]:
    """
    处理单页解析出的推文列表：序列化入库、规划下载或本地复用复制，并上报 works_batch。
    返回 (media_in_batch, new_queued, copied_count)。
    """
    effective_filter = _normalize_media_filter(
        getattr(spider, "media_filter", "all") if media_filter is None else media_filter
    )
    new_queued = 0
    media_in_batch = 0
    pending_copies: list[tuple[str, str, str]] = []
    db_batch: list[dict[str, Any]] = []
    db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "twitter.db")
    blacklisted_ids = get_spider_blacklisted_ids(spider, db_path=db_path, source="twitter")

    for like in likes:
        images, image_metas, videos, video_metas = _filter_like_media(like, effective_filter)
        if not images and not videos:
            continue
        wid_str = str(like.entryId).strip()
        if wid_str and wid_str in blacklisted_ids:
            spider.stats["skipped"] += len(images) + len(videos)
            continue
        spider.stats["tags"] += len(like.hashtags)
        serialized = (
            spider._serialize_like_for_db(like, media_filter=effective_filter)
            if media_filter is not None
            else spider._serialize_like_for_db(like)
        )
        db_batch.append(serialized)

        m_offset = 0
        for i, url in enumerate(images):
            media_in_batch += 1
            filename = f"{like.entryId}-{i}.jpg"
            im_meta = image_metas[i] if i < len(image_metas) else {}
            action, src = spider._plan_media(
                url,
                filename,
                work_id=str(like.entryId),
                media_index=m_offset,
                width=int(im_meta.get("width") or 0),
                height=int(im_meta.get("height") or 0),
            )
            m_offset += 1
            if action == "queued":
                new_queued += 1
            elif action == "copy" and src is not None:
                pending_copies.append((filename, src, os.path.join(spider.subpath, filename)))

        for i, url in enumerate(videos):
            media_in_batch += 1
            filename = f"{like.entryId}-{i}.mp4"
            vd_meta = video_metas[i] if i < len(video_metas) else {}
            action, src = spider._plan_media(
                url,
                filename,
                work_id=str(like.entryId),
                media_index=m_offset,
                width=int(vd_meta.get("width") or 0),
                height=int(vd_meta.get("height") or 0),
            )
            m_offset += 1
            if action == "queued":
                new_queued += 1
            elif action == "copy" and src is not None:
                pending_copies.append((filename, src, os.path.join(spider.subpath, filename)))

    if pending_copies:
        results = await asyncio.gather(
            *(Library.copy_async(src, dst) for _, src, dst in pending_copies),
            return_exceptions=False,
        )
        for (filename, _, dst), ok in zip(pending_copies, results):
            if ok:
                spider.stats["copied"] += 1
                Library.register_file(spider.subpath, filename, dst)

    # 即使在增量模式遇到已入库旧图片，也先将本批完整推文正文/外链/标签/互动指标无损回填至 SQLite！
    if db_batch:
        emit_fn("works_batch", {"items": db_batch})

    return media_in_batch, new_queued, len(pending_copies)

