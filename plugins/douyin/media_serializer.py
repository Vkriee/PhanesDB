"""抖音 CDN 请求头构造与数据库事件载荷序列化 (plugins/douyin/media_serializer.py)。"""

from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Any
import uuid

from core.creeper import settings as creeper_settings

try:
    from . import config
    from .models import DouyinMediaItem, DouyinWork
except ImportError:
    import config
    from models import DouyinMediaItem, DouyinWork

DOUYIN_REFERER = "https://www.douyin.com/"
DEFAULT_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/135.0.0.0 Safari/537.36"
)


def build_cdn_headers(*, include_referer: bool = True) -> dict[str, str]:
    """构造抖音 CDN 下载请求头：必带 UA，默认带 Referer（原画 302 遇 403 可降级无 Referer），绝不携带 Cookie。"""
    ua = str(creeper_settings.default_headers.get("User-Agent") or DEFAULT_CHROME_UA)
    if include_referer:
        return {"User-Agent": ua, "Referer": DOUYIN_REFERER}
    return {"User-Agent": ua}


def build_original_play_headers() -> dict[str, str]:
    """构造抖音原画 302 播放端点请求头：桌面 Chrome UA + Accept，不携带 Cookie 与 Referer。"""
    ua = str(creeper_settings.default_headers.get("User-Agent") or DEFAULT_CHROME_UA)
    return {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }


def build_creator_profile_payload(
    *,
    handle: str,
    display_name: str,
    folder_rel_path: str,
    library_root: str,
    external_id: str = "",
    bio: str = "",
    avatar_url: str = "",
    followers_count: int = 0,
    following_count: int = 0,
    group_name: str = "",
    group_type: str = "",
    favcat_name: str = "",
    raw_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "source": "douyin",
        "handle": handle,
        "display_name": display_name or handle,
        "external_id": external_id,
        "bio": bio,
        "avatar_url": avatar_url,
        "followers_count": int(followers_count or 0),
        "following_count": int(following_count or 0),
        "library_root": os.path.abspath(library_root),
        "folder_rel_path": folder_rel_path.replace("\\", "/").strip("/"),
    }
    if group_name:
        payload["group_name"] = group_name
    if group_type:
        payload["group_type"] = group_type
    if favcat_name:
        payload["favcat_name"] = favcat_name
    if raw_profile:
        payload["raw_profile"] = raw_profile
    return payload


@dataclass
class PendingWorkState:
    """跟踪单个在途作品的落盘状态：仅当视觉媒体实际落盘后才发射 works_batch。"""

    base_payload: dict[str, Any]
    has_persisted_visual: bool = False
    pending_visual_count: int = 0
    pending_audio: bool = False
    audio_info: dict[str, Any] | None = None
    downloaded_audio_path: str = ""
    downloaded_audio_subpath: str = ""
    downloaded_audio_name: str = ""


def get_pending_works_store(spider: Any) -> dict[tuple[str, str], PendingWorkState]:
    store = getattr(spider, "_pending_works", None)
    if not isinstance(store, dict):
        store = {}
        setattr(spider, "_pending_works", store)
    return store


def cleanup_orphan_downloaded_audio(state: PendingWorkState, library_cls: Any) -> None:
    """若作品全部视觉媒体均下载失败，清理本次新下载的孤儿伴随音频。"""
    if state.has_persisted_visual or not state.downloaded_audio_path:
        return
    orphan_path = state.downloaded_audio_path
    state.downloaded_audio_path = ""
    try:
        if os.path.isfile(orphan_path):
            os.remove(orphan_path)
    except OSError:
        pass
    if state.downloaded_audio_subpath and state.downloaded_audio_name:
        fset = library_cls.dir_files.get(state.downloaded_audio_subpath)
        if fset is not None:
            fset.discard(state.downloaded_audio_name)
        if library_cls.files.get(state.downloaded_audio_name) == orphan_path:
            library_cls.files.pop(state.downloaded_audio_name, None)


def finalize_work_state_if_done(
    spider: Any,
    work_key: tuple[str, str],
    state: PendingWorkState,
    library_cls: Any,
) -> None:
    if state.pending_visual_count <= 0 and not state.pending_audio:
        if not state.has_persisted_visual:
            cleanup_orphan_downloaded_audio(state, library_cls)
        get_pending_works_store(spider).pop(work_key, None)


def settle_failed_media(spider: Any, meta: dict[str, Any], library_cls: Any) -> None:
    work_key = meta.get("work_key")
    if not isinstance(work_key, tuple) or len(work_key) != 2:
        return
    state = get_pending_works_store(spider).get(work_key)
    if state is None:
        return
    if meta.get("is_audio"):
        state.pending_audio = False
    else:
        state.pending_visual_count = max(0, state.pending_visual_count - 1)
    finalize_work_state_if_done(spider, work_key, state, library_cls)


def register_pending_work_state(
    spider: Any,
    work_key: tuple[str, str],
    state: PendingWorkState,
) -> None:
    if state.pending_visual_count <= 0 and not state.pending_audio:
        return
    store = get_pending_works_store(spider)
    prev = store.get(work_key)
    if prev is not None:
        prev.has_persisted_visual = prev.has_persisted_visual or state.has_persisted_visual
        prev.pending_visual_count += state.pending_visual_count
        prev.pending_audio = prev.pending_audio or state.pending_audio
        if state.audio_info and not prev.audio_info:
            prev.audio_info = state.audio_info
    else:
        store[work_key] = state


def build_visual_request_meta(
    work: DouyinWork,
    item: DouyinMediaItem,
    *,
    filename: str,
    save_path: str,
    subpath: str,
    folder_rel_path: str,
    library_root: str,
    creator_handle: str,
    work_key: tuple[str, str],
) -> dict[str, Any]:
    return {
        "is_audio": False,
        "media_type": item.media_type,
        "filename": filename,
        "save_path": save_path,
        "subpath": subpath,
        "folder_rel_path": folder_rel_path,
        "library_root": library_root,
        "creator_handle": creator_handle,
        "work_id": work.aweme_id,
        "work_key": work_key,
        "media_index": item.index,
        "width": item.width,
        "height": item.height,
        "fallback_urls": list(item.urls[1:]),
        "media_item_payload": serialize_media_item_for_db(
            work,
            item,
            folder_rel_path=folder_rel_path,
        ),
    }


def build_audio_request_meta(
    work: DouyinWork,
    *,
    subpath: str,
    folder_rel_path: str,
    library_root: str,
    creator_handle: str,
    work_key: tuple[str, str],
) -> dict[str, Any]:
    staging_path = os.path.join(subpath, f"{work.aweme_id}-audio.{uuid.uuid4().hex[:6]}.tmp_dl")
    return {
        "is_audio": True,
        "filename": f"{work.aweme_id}-audio",
        "save_path": staging_path,
        "subpath": subpath,
        "folder_rel_path": folder_rel_path,
        "library_root": library_root,
        "creator_handle": creator_handle,
        "work_id": work.aweme_id,
        "work_key": work_key,
        "fallback_urls": list(work.audio.urls[1:]) if work.audio is not None else [],
    }


def serialize_media_item_for_db(
    work: DouyinWork,
    item: DouyinMediaItem,
    *,
    folder_rel_path: str,
    file_size: int = 0,
) -> dict[str, Any]:
    """将单条视觉媒体序列化为 works_batch.media_files 元素。"""
    rel_dir = folder_rel_path.replace("\\", "/").strip("/")
    return {
        "media_index": item.index,
        "rel_path": f"{rel_dir}/{work.aweme_id}-{item.index}.{item.ext}",
        "original_url": item.urls[0] if item.urls else "",
        "media_type": item.media_type,
        "width": int(item.width or 0),
        "height": int(item.height or 0),
        "duration_ms": int(item.duration_ms or 0),
        "bitrate": int(item.bitrate or 0),
        "file_size": int(file_size or 0),
        "alt_text": "",
    }


def build_work_payload_with_media(
    state: PendingWorkState,
    media_files: list[dict[str, Any]],
) -> dict[str, Any]:
    """基于 PendingWorkState 组装仅包含已落盘媒体与最新伴随音频元数据的 works_batch 载荷。"""
    payload = dict(state.base_payload)
    payload["media_files"] = [dict(m) for m in media_files]
    em = dict(payload.get("extra_metadata") or {})
    if state.audio_info:
        au = dict(em.get("audio") or {})
        au.update(state.audio_info)
        em["audio"] = au
    payload["extra_metadata"] = em
    return payload


def serialize_work_for_db(
    work: DouyinWork,
    *,
    creator_handle: str,
    creator_display_name: str,
    folder_rel_path: str,
    library_root: str,
    creator_group_name: str = "",
    creator_group_type: str = "",
    creator_favcat_name: str = "",
    audio_rel_path: str = "",
    audio_file_size: int = 0,
    audio_original_url: str = "",
    media_items: list[DouyinMediaItem] | None = None,
    file_sizes: dict[int, int] | None = None,
) -> dict[str, Any]:
    """将 DouyinWork 序列化为标准 works_batch 入库载荷（仅存相对路径，严格携带 source='douyin'）。"""
    rel_dir = folder_rel_path.replace("\\", "/").strip("/")
    abs_lib = os.path.abspath(library_root or config.library_path)

    selected_items = work.media_items if media_items is None else media_items
    size_map = file_sizes or {}
    media_files = [
        serialize_media_item_for_db(
            work,
            item,
            folder_rel_path=rel_dir,
            file_size=int(size_map.get(item.index, 0)),
        )
        for item in selected_items
    ]

    extra_meta: dict[str, Any] = {
        "post_type": work.post_type,
        "aweme_type": work.aweme_type,
    }
    if work.audio is not None:
        extra_meta["audio"] = {
            "rel_path": audio_rel_path.replace("\\", "/").strip("/") if audio_rel_path else "",
            "original_url": audio_original_url or (work.audio.urls[0] if work.audio.urls else ""),
            "title": work.audio.title,
            "author": work.audio.author,
            "duration_ms": int(work.audio.duration_ms or 0),
            "file_size": int(audio_file_size or 0),
        }

    payload: dict[str, Any] = {
        "source": "douyin",
        "work_id": work.aweme_id,
        "source_url": work.source_url,
        "creator_handle": creator_handle,
        "creator_display_name": creator_display_name or creator_handle,
        "library_root": abs_lib,
        "folder_rel_path": rel_dir,
        "author_external_id": work.author_uid,
        "author_handle": work.author_sec_uid or work.author_uid or creator_handle,
        "author_name": work.author_name or creator_display_name or creator_handle,
        "author_avatar_url": work.author_avatar_url,
        "title": work.title,
        "content_text": work.content_text,
        "expanded_urls": [],
        "tags": [{"name": t} for t in work.tags],
        "lang": "zh",
        "reply_count": work.comment_count,
        "retweet_count": work.share_count,
        "like_count": work.like_count,
        "bookmark_count": work.collect_count,
        "view_count": work.play_count,
        "is_retweet": False,
        "quoted_work_id": "",
        "is_sensitive": False,
        "published_at": work.create_time,
        "extra_metadata": extra_meta,
        "media_files": media_files,
    }
    if creator_group_name:
        payload["creator_group_name"] = creator_group_name
    if creator_group_type:
        payload["creator_group_type"] = creator_group_type
    if creator_favcat_name:
        payload["creator_favcat_name"] = creator_favcat_name
    return payload
