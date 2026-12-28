"""缩略图、画师头像与原图/视频 206 Range 流式传输路由。"""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any

from ..db.queries_audio import resolve_trashed_folder_audio_path
from ..media_probe import classify_media_ext
from .context import RequestContext

_RE_THUMB = re.compile(r"^/api/thumb/(\d+)(?:/(\d+))?$")
_RE_AVATAR = re.compile(r"^/api/avatar/(\d+)$")
_RE_MEDIA = re.compile(r"^/api/media/(\d+)(?:/(\d+))?$")
_RE_AUDIO = re.compile(r"^/api/audio/(\d+)$")


def _is_client_disconnected(
    writer: asyncio.StreamWriter,
    reader: asyncio.StreamReader | None = None,
) -> bool:
    if writer.is_closing():
        return True
    transport = getattr(writer, "transport", None)
    if transport is not None and transport.is_closing():
        return True
    if reader is not None and (
        reader.at_eof() or getattr(reader, "_exception", None) is not None
    ):
        return True
    return False


def _get_allowed_ratings(db: object) -> frozenset[str] | None:
    getter = getattr(db, "get_allowed_ratings", None)
    return getter() if callable(getter) else None


async def _resolve_media_guarded(srv: object, wid: int, midx: int, src_param: str | None):
    db = srv.db  # type: ignore[attr-defined]
    allowed_before = _get_allowed_ratings(db)
    info = await asyncio.to_thread(db.resolve_media_path_by_work, wid, midx, source=src_param)
    if info is not None and _get_allowed_ratings(db) != allowed_before:
        info = await asyncio.to_thread(db.resolve_media_path_by_work, wid, midx, source=src_param)
    return info


async def _resolve_audio_guarded(srv: object, wid: int, src_param: str | None):
    db = srv.db  # type: ignore[attr-defined]
    allowed_before = _get_allowed_ratings(db)
    info = await asyncio.to_thread(db.resolve_audio_path_by_work, wid, source=src_param)
    if info is not None and _get_allowed_ratings(db) != allowed_before:
        info = await asyncio.to_thread(db.resolve_audio_path_by_work, wid, source=src_param)
    return info


def _is_video_thumb_target(info: dict[str, Any]) -> bool:
    return info.get("media_type") == "video" or classify_media_ext(str(info.get("full_path") or "")) == "video"


async def _send_video_fallback_poster(
    ctx: RequestContext, srv: object, info: dict[str, Any], *,
    wid: int, midx: int, src_param: str | None,
    allowed_at_start: frozenset[str] | None, method: str,
) -> bool:
    if ctx.is_disconnected():
        return True
    if _get_allowed_ratings(srv.db) != allowed_at_start:  # type: ignore[attr-defined]
        if await _resolve_media_guarded(srv, wid, midx, src_param) is None:
            await ctx.send_json({"error": "媒体不存在"}, status=404)
            return True
    poster_fn = getattr(srv.thumbs, "make_video_fallback_poster", None)  # type: ignore[attr-defined]
    fallback_bytes = (
        await asyncio.to_thread(poster_fn, int(info.get("width") or 1280), int(info.get("height") or 720))
        if callable(poster_fn) else b""
    )
    if not fallback_bytes:
        return False
    await ctx.send_response(
        200, fallback_bytes, content_type="image/webp",
        extra_headers={"Cache-Control": "no-store, max-age=0", "X-Phanes-Thumb-Fallback": "1"},
        head_only=(method == "HEAD"),
    )
    return True


async def handle_media_routes(ctx: RequestContext) -> bool:
    srv = ctx.server
    path = ctx.path
    method = ctx.method

    m_thumb = _RE_THUMB.match(path)
    if m_thumb and method in ("GET", "HEAD"):
        if ctx.is_disconnected():
            return True
        wid = int(m_thumb.group(1))
        midx = int(m_thumb.group(2) or 0)
        target_h = min(900, max(120, ctx.q_int("h", 420)))
        priority = min(2, max(0, ctx.q_int("p", 0)))
        src_param = ctx.q_str("source", "") or None
        allowed_at_start = _get_allowed_ratings(srv.db)
        info = await _resolve_media_guarded(srv, wid, midx, src_param)
        if ctx.is_disconnected():
            return True
        if info is None:
            await ctx.send_json({"error": "媒体不存在"}, status=404)
            return True
        is_fallback = False
        try:
            thumb_result_fn = getattr(srv.thumbs, "ensure_thumbnail_result", None)
            if callable(thumb_result_fn):
                thumb_bytes, is_fallback = await thumb_result_fn(
                    info["full_path"],
                    media_type=info["media_type"],
                    target_height=target_h,
                    width=info["width"],
                    height=info["height"],
                    file_size=info.get("file_size"),
                    file_mtime=info.get("file_mtime"),
                    priority=priority,
                    abort_check=ctx.is_disconnected,
                )
            else:
                thumb_bytes = await srv.thumbs.ensure_thumbnail_bytes(
                    info["full_path"],
                    media_type=info["media_type"],
                    target_height=target_h,
                    width=info["width"],
                    height=info["height"],
                    file_size=info.get("file_size"),
                    file_mtime=info.get("file_mtime"),
                    priority=priority,
                    abort_check=ctx.is_disconnected,
                )
        except FileNotFoundError:
            if ctx.is_disconnected():
                return True
            fallback_fn = getattr(srv.db, "resolve_trashed_folder_media_path", None)
            trashed_info = (
                await asyncio.to_thread(fallback_fn, wid, midx, source=src_param)
                if callable(fallback_fn)
                else None
            )
            if trashed_info and trashed_info.get("full_path") != info.get("full_path"):
                try:
                    info = trashed_info
                    if callable(thumb_result_fn):
                        thumb_bytes, is_fallback = await thumb_result_fn(
                            info["full_path"],
                            media_type=info["media_type"],
                            target_height=target_h,
                            width=info["width"],
                            height=info["height"],
                            file_size=info.get("file_size"),
                            file_mtime=info.get("file_mtime"),
                            priority=priority,
                            abort_check=ctx.is_disconnected,
                        )
                    else:
                        thumb_bytes = await srv.thumbs.ensure_thumbnail_bytes(
                            info["full_path"],
                            media_type=info["media_type"],
                            target_height=target_h,
                            width=info["width"],
                            height=info["height"],
                            file_size=info.get("file_size"),
                            file_mtime=info.get("file_mtime"),
                            priority=priority,
                            abort_check=ctx.is_disconnected,
                        )
                except FileNotFoundError:
                    await ctx.send_json({"error": "媒体不存在"}, status=404)
                    return True
                except (asyncio.CancelledError, ConnectionResetError):
                    return True
                except Exception:
                    full_p = str(info.get("full_path") or "")
                    if _is_video_thumb_target(info) and full_p and await asyncio.to_thread(os.path.isfile, full_p):
                        if await _send_video_fallback_poster(
                            ctx, srv, info, wid=wid, midx=midx, src_param=src_param,
                            allowed_at_start=allowed_at_start, method=method,
                        ):
                            return True
                    if ctx.is_disconnected():
                        return True
                    await ctx.send_json({"error": "缩略图生成失败"}, status=404)
                    return True
            else:
                await ctx.send_json({"error": "媒体不存在"}, status=404)
                return True
        except (asyncio.CancelledError, ConnectionResetError):
            return True
        except Exception:
            if ctx.is_disconnected():
                return True
            # 缩略图编码失败时绝不抛出未捕获异常冲断 HTTP/1.1 Keep-Alive 连接；
            # 非视频合理大小文件尝试直出；磁盘上真实存在的视频文件返回无缓存兜底占位图，绝不返回 404
            full_p = str(info.get("full_path") or "")
            file_exists = bool(full_p and await asyncio.to_thread(os.path.isfile, full_p))
            is_video_media = _is_video_thumb_target(info)
            if (
                not is_video_media
                and file_exists
                and int(info.get("file_size") or 0) <= 25 * 1024 * 1024
            ):
                if ctx.is_disconnected():
                    return True
                if _get_allowed_ratings(srv.db) != allowed_at_start:
                    if await _resolve_media_guarded(srv, wid, midx, src_param) is None:
                        await ctx.send_json({"error": "媒体不存在"}, status=404)
                        return True
                await ctx.stream_file(
                    full_p,
                    head_only=(method == "HEAD"),
                    cache_control="public, max-age=3600",
                )
                return True
            if is_video_media and file_exists:
                if await _send_video_fallback_poster(
                    ctx, srv, info, wid=wid, midx=midx, src_param=src_param,
                    allowed_at_start=allowed_at_start, method=method,
                ):
                    return True
            if ctx.is_disconnected():
                return True
            await ctx.send_json({"error": "缩略图生成失败"}, status=404)
            return True
        if ctx.is_disconnected():
            return True
        if _get_allowed_ratings(srv.db) != allowed_at_start:
            if await _resolve_media_guarded(srv, wid, midx, src_param) is None:
                await ctx.send_json({"error": "媒体不存在"}, status=404)
                return True
        if is_fallback:
            extra_headers = {
                "Cache-Control": "no-store, max-age=0",
                "X-Phanes-Thumb-Fallback": "1",
            }
        else:
            extra_headers = {"Cache-Control": "public, max-age=31536000, immutable"}
        await ctx.send_response(
            200,
            thumb_bytes,
            content_type="image/webp",
            extra_headers=extra_headers,
            head_only=(method == "HEAD"),
        )
        return True

    m_ava = _RE_AVATAR.match(path)
    if m_ava and method in ("GET", "HEAD"):
        cid = int(m_ava.group(1))
        src_param = ctx.q_str("source", "") or None
        cdetail = await asyncio.to_thread(srv.db.get_creator_detail, cid, source=src_param)
        if cdetail is None:
            await ctx.send_json({"error": "画师不存在"}, status=404)
            return True
        ava_bytes = await srv.thumbs.ensure_creator_avatar_bytes(
            cdetail["source"],
            cdetail["handle"],
            avatar_url=cdetail.get("avatar_url") or "",
            fallback_image_path=cdetail.get("fallback_avatar_media"),
        )
        if ava_bytes:
            await ctx.send_response(
                200,
                ava_bytes,
                content_type="image/webp",
                extra_headers={"Cache-Control": "public, max-age=86400"},
                head_only=(method == "HEAD"),
            )
        else:
            await ctx.send_json({"error": "暂无头像"}, status=404)
        return True

    m_media = _RE_MEDIA.match(path)
    if m_media and method in ("GET", "HEAD"):
        wid = int(m_media.group(1))
        midx = int(m_media.group(2) or 0)
        src_param = ctx.q_str("source", "") or None
        allowed_at_start = _get_allowed_ratings(srv.db)
        info = await _resolve_media_guarded(srv, wid, midx, src_param)
        if info is None:
            await ctx.send_json({"error": "媒体原文件不存在"}, status=404)
            return True
        full_p = str(info.get("full_path") or "")
        if not full_p or not await asyncio.to_thread(os.path.isfile, full_p):
            fallback_fn = getattr(srv.db, "resolve_trashed_folder_media_path", None)
            trashed_info = (
                await asyncio.to_thread(fallback_fn, wid, midx, source=src_param)
                if callable(fallback_fn)
                else None
            )
            if (
                trashed_info
                and trashed_info.get("full_path") != full_p
                and await asyncio.to_thread(os.path.isfile, str(trashed_info.get("full_path") or ""))
            ):
                info = trashed_info
                full_p = str(trashed_info["full_path"])
            else:
                await ctx.send_json({"error": "媒体原文件不存在"}, status=404)
                return True
        if _get_allowed_ratings(srv.db) != allowed_at_start:
            if await _resolve_media_guarded(srv, wid, midx, src_param) is None:
                await ctx.send_json({"error": "媒体原文件不存在"}, status=404)
                return True
        await ctx.stream_file(
            full_p,
            head_only=(method == "HEAD"),
            cache_control="public, max-age=31536000",
        )
        return True

    m_audio = _RE_AUDIO.match(path)
    if m_audio and method in ("GET", "HEAD"):
        wid = int(m_audio.group(1))
        src_param = ctx.q_str("source", "") or None
        allowed_at_start = _get_allowed_ratings(srv.db)
        info = await _resolve_audio_guarded(srv, wid, src_param)
        if info is None:
            await ctx.send_json({"error": "伴随音频不存在"}, status=404)
            return True
        full_p = str(info.get("full_path") or "")
        if not full_p or not await asyncio.to_thread(os.path.isfile, full_p):
            fallback_fn = getattr(srv.db, "resolve_trashed_folder_media_path", None)
            trashed_media = (
                await asyncio.to_thread(fallback_fn, wid, 0, source=src_param)
                if callable(fallback_fn)
                else None
            )
            if trashed_media:
                remapped = await asyncio.to_thread(
                    resolve_trashed_folder_audio_path,
                    info,
                    folder_rel_path=str(trashed_media.get("folder_rel_path") or ""),
                    trashed_rel_path=str(trashed_media.get("trashed_rel_path") or ""),
                    library_root=str(trashed_media.get("library_root") or ""),
                )
                if remapped:
                    info = remapped
                    full_p = str(remapped["full_path"])
        if not full_p or not await asyncio.to_thread(os.path.isfile, full_p):
            await ctx.send_json({"error": "伴随音频不存在"}, status=404)
            return True
        if _get_allowed_ratings(srv.db) != allowed_at_start:
            if await _resolve_audio_guarded(srv, wid, src_param) is None:
                await ctx.send_json({"error": "伴随音频不存在"}, status=404)
                return True
        await ctx.stream_file(
            full_p,
            head_only=(method == "HEAD"),
            cache_control="public, max-age=31536000",
        )
        return True

    return False
