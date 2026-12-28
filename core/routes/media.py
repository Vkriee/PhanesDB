"""缩略图、画师头像与原图/视频 206 Range 流式传输路由。"""

from __future__ import annotations

import asyncio
import os
import re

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
        try:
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
            await ctx.send_json({"error": "媒体不存在"}, status=404)
            return True
        except (asyncio.CancelledError, ConnectionResetError):
            return True
        except Exception:
            if ctx.is_disconnected():
                return True
            # 缩略图编码失败（如浏览器原生支持但 Pillow 缺解码器的格式，或文件异常）时，
            # 绝不抛出未捕获异常冲断 HTTP/1.1 Keep-Alive 连接；若原文件可读且为合理大小的非视频文件则尝试直出
            full_p = str(info.get("full_path") or "")
            if (
                info.get("media_type") != "video"
                and full_p
                and await asyncio.to_thread(os.path.isfile, full_p)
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
        await ctx.send_response(
            200,
            thumb_bytes,
            content_type="image/webp",
            extra_headers={"Cache-Control": "public, max-age=31536000, immutable"},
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
        info = await _resolve_media_guarded(srv, wid, midx, src_param)
        if info is None or not await asyncio.to_thread(os.path.isfile, info["full_path"]):
            await ctx.send_json({"error": "媒体原文件不存在"}, status=404)
            return True
        await ctx.stream_file(
            info["full_path"],
            head_only=(method == "HEAD"),
            cache_control="public, max-age=31536000",
        )
        return True

    m_audio = _RE_AUDIO.match(path)
    if m_audio and method in ("GET", "HEAD"):
        wid = int(m_audio.group(1))
        src_param = ctx.q_str("source", "") or None
        info = await _resolve_audio_guarded(srv, wid, src_param)
        if info is None or not await asyncio.to_thread(os.path.isfile, info["full_path"]):
            await ctx.send_json({"error": "伴随音频不存在"}, status=404)
            return True
        await ctx.stream_file(
            info["full_path"],
            head_only=(method == "HEAD"),
            cache_control="public, max-age=31536000",
        )
        return True

    return False
