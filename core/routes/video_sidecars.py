"""通用视频伴随资产（弹幕、字幕、评论分页）只读 HTTP 路由。"""

from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any

from ..db.sidecars import SUBTITLE_LAN_RE
from .context import RequestContext

_CACHE_CONTROL_SIDECAR = "public, max-age=3600"
_MAX_SIDECAR_FILE_BYTES = 16 * 1024 * 1024
_RE_DANMAKU = re.compile(r"^/api/works/(\d+)/danmaku\Z")
_RE_SUBTITLE = re.compile(r"^/api/works/(\d+)/subtitles/(.*)\Z", re.DOTALL)
_RE_COMMENTS = re.compile(r"^/api/works/(\d+)/comments\Z")


def _get_allowed_ratings(db: object) -> frozenset[str] | None:
  getter = getattr(db, "get_allowed_ratings", None)
  return getter() if callable(getter) else None


def _parse_nonneg_int_param(ctx: RequestContext, key: str, default: int = 0) -> int | None:
  vals = ctx.qs.get(key)
  if not vals or vals[0] == "":
    return default
  try:
    val = int(vals[0])
  except ValueError:
    return None
  return val if val >= 0 else None


async def _resolve_sidecar_guarded(srv: object, wid: int, kind: str, *, media_index: int = 0, lan: str = "",
  source: str | None = None) -> dict[str, Any] | None:
  db = getattr(srv, "db", None)
  resolver = getattr(db, "resolve_sidecar_file_by_work", None)
  if not callable(resolver):
    return None
  allowed_before = _get_allowed_ratings(db)
  try:
    info = await asyncio.to_thread(resolver, wid, kind, media_index=media_index, lan=lan, source=source)
    if info is not None and _get_allowed_ratings(db) != allowed_before:
      info = await asyncio.to_thread(resolver, wid, kind, media_index=media_index, lan=lan, source=source)
  except KeyError:
    return None
  return info if isinstance(info, dict) else None


def _read_bounded_sidecar_bytes(full_path: str) -> tuple[str, bytes | None]:
  try:
    if os.stat(full_path).st_size > _MAX_SIDECAR_FILE_BYTES:
      return "oversized", None
    with open(full_path, "rb") as f:
      raw = f.read(_MAX_SIDECAR_FILE_BYTES + 1)
  except OSError:
    return "missing", None
  if len(raw) > _MAX_SIDECAR_FILE_BYTES:
    return "oversized", None
  return "ok", raw


def _read_sidecar_json_bytes(full_path: str) -> tuple[str, bytes | None]:
  status_tag, raw = _read_bounded_sidecar_bytes(full_path)
  if status_tag != "ok" or raw is None:
    return status_tag, None
  try:
    json.loads(raw.decode("utf-8"))
  except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
    return "corrupt", None
  return "ok", raw


def _read_comments_page(full_path: str, offset: int, limit: int) -> tuple[str, dict[str, Any] | None]:
  status_tag, raw = _read_bounded_sidecar_bytes(full_path)
  if status_tag != "ok" or raw is None:
    return status_tag, None
  try:
    data = json.loads(raw.decode("utf-8"))
  except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
    return "corrupt", None
  if not isinstance(data, dict):
    return "corrupt", None

  raw_items = data.get("items")
  all_items = raw_items if isinstance(raw_items, list) else []
  archived_count = len(all_items)
  raw_total = data.get("total_count")
  if isinstance(raw_total, int) and not isinstance(raw_total, bool) and raw_total >= 0:
    total_count = raw_total
  else:
    total_count = archived_count
  pinned_raw = data.get("pinned")
  pinned = pinned_raw if isinstance(pinned_raw, dict) else None
  sliced = all_items[offset : offset + limit]
  return "ok", {
    "total_count": total_count,
    "archived_count": archived_count,
    "offset": offset,
    "limit": limit,
    "has_more": (offset + limit) < archived_count,
    "pinned": pinned,
    "items": sliced,
  }


async def _serve_json_sidecar_file(ctx: RequestContext, wid: int, kind: str, *, media_index: int, lan: str,
  src_param: str | None) -> None:
  info = await _resolve_sidecar_guarded(ctx.server, wid, kind, media_index=media_index, lan=lan, source=src_param)
  if ctx.is_disconnected():
    return
  if info is None:
    await ctx.send_json({"error": "伴随文件不存在"}, status=404)
    return
  status_tag, raw = await asyncio.to_thread(_read_sidecar_json_bytes, str(info.get("full_path") or ""))
  if ctx.is_disconnected():
    return
  if status_tag == "missing" or raw is None:
    await ctx.send_json({"error": "伴随文件不存在"}, status=404)
    return
  if status_tag == "oversized":
    await ctx.send_json({"error": "伴随文件体积超过上限"}, status=422)
    return
  if status_tag == "corrupt":
    await ctx.send_json({"error": "伴随文件 JSON 格式无效"}, status=422)
    return
  await ctx.send_response(
    200,
    raw,
    content_type="application/json; charset=utf-8",
    extra_headers={"Cache-Control": _CACHE_CONTROL_SIDECAR},
  )


async def dispatch_video_sidecars_route(ctx: RequestContext) -> bool:
  """分发 /api/works/{wid}/{danmaku,subtitles,comments} 只读伴随资产请求。"""
  if ctx.method != "GET":
    return False

  path = ctx.path
  src_param = ctx.q_str("source", "").strip().lower() or None

  if m_dm := _RE_DANMAKU.match(path):
    media_index = _parse_nonneg_int_param(ctx, "media_index", 0)
    if media_index is None:
      await ctx.send_json({"error": "media_index 参数无效"}, status=400)
      return True
    await _serve_json_sidecar_file(ctx, int(m_dm.group(1)), "danmaku", media_index=media_index, lan="",
      src_param=src_param)
    return True

  if m_sub := _RE_SUBTITLE.match(path):
    lan = m_sub.group(2)
    if not SUBTITLE_LAN_RE.match(lan):
      await ctx.send_json({"error": "无效的字幕语言标识"}, status=400)
      return True
    media_index = _parse_nonneg_int_param(ctx, "media_index", 0)
    if media_index is None:
      await ctx.send_json({"error": "media_index 参数无效"}, status=400)
      return True
    await _serve_json_sidecar_file(ctx, int(m_sub.group(1)), "subtitle", media_index=media_index, lan=lan,
      src_param=src_param)
    return True

  if m_cm := _RE_COMMENTS.match(path):
    offset = max(0, ctx.q_int("offset", 0))
    limit = max(1, min(50, ctx.q_int("limit", 20)))
    info = await _resolve_sidecar_guarded(ctx.server, int(m_cm.group(1)), "comments", source=src_param)
    if ctx.is_disconnected():
      return True
    if info is None:
      await ctx.send_json({"error": "评论伴随文件不存在"}, status=404)
      return True
    status_tag, page = await asyncio.to_thread(_read_comments_page, str(info.get("full_path") or ""), offset, limit)
    if ctx.is_disconnected():
      return True
    if status_tag == "missing" or page is None:
      await ctx.send_json({"error": "评论伴随文件不存在"}, status=404)
      return True
    if status_tag == "oversized":
      await ctx.send_json({"error": "评论伴随文件体积超过上限"}, status=422)
      return True
    if status_tag == "corrupt":
      await ctx.send_json({"error": "评论伴随文件格式无效"}, status=422)
      return True
    await ctx.send_json(page)
    return True

  return False
