"""Bilibili 弹幕 Protobuf/XML 解码、抽稀、字幕时间轴与评论归档归一化 (plugins/bilibili/danmaku_codec.py)。"""

from __future__ import annotations

import json
import time
from typing import Any
import xml.etree.ElementTree as ET

VALID_DANMAKU_MODES: frozenset[int] = frozenset({1, 4, 5})
DEFAULT_DANMAKU_FONT_SIZE = 25
DEFAULT_DANMAKU_COLOR = 16777215
MAX_DANMAKU_TEXT_LEN = 512
DEFAULT_MAX_DANMAKU_COUNT = 60000
DEFAULT_MAX_DANMAKU_BYTES = 8 * 1024 * 1024


def _read_varint(buf: bytes, pos: int, end: int) -> tuple[int, int]:
  value = 0
  shift = 0
  while pos < end:
    byte = buf[pos]
    pos += 1
    value |= (byte & 0x7F) << shift
    if not (byte & 0x80):
      return value, pos
    shift += 7
    if shift >= 70:
      raise ValueError("protobuf varint 超长非法")
  raise ValueError("protobuf varint 意外截断")


def _skip_field(buf: bytes, pos: int, end: int, wire_type: int) -> int:
  if wire_type == 0:
    _, pos = _read_varint(buf, pos, end)
    return pos
  if wire_type == 1:
    if pos + 8 > end:
      raise ValueError("protobuf fixed64 字段截断")
    return pos + 8
  if wire_type == 2:
    length, pos = _read_varint(buf, pos, end)
    if length < 0 or pos + length > end:
      raise ValueError("protobuf length-delimited 字段截断")
    return pos + length
  if wire_type == 5:
    if pos + 4 > end:
      raise ValueError("protobuf fixed32 字段截断")
    return pos + 4
  raise ValueError(f"不支持的 protobuf wire_type: {wire_type}")


def _decode_danmaku_elem(buf: bytes, start: int, end: int) -> list[Any] | None:
  pos = start
  progress = 0
  mode = 0
  font_size = DEFAULT_DANMAKU_FONT_SIZE
  color = DEFAULT_DANMAKU_COLOR
  content = ""
  weight = 0

  while pos < end:
    tag, pos = _read_varint(buf, pos, end)
    field_num = tag >> 3
    wire_type = tag & 0x07
    if field_num == 0:
      raise ValueError("protobuf field_num 为 0 非法")

    if field_num == 1 and wire_type == 0:
      _, pos = _read_varint(buf, pos, end)  # id
    elif field_num == 2 and wire_type == 0:
      progress, pos = _read_varint(buf, pos, end)
    elif field_num == 3 and wire_type == 0:
      mode, pos = _read_varint(buf, pos, end)
    elif field_num == 4 and wire_type == 0:
      font_size, pos = _read_varint(buf, pos, end)
    elif field_num == 5 and wire_type == 0:
      color, pos = _read_varint(buf, pos, end)
    elif field_num == 7 and wire_type == 2:
      length, pos = _read_varint(buf, pos, end)
      if length < 0 or pos + length > end:
        raise ValueError("DanmakuElem.content 截断")
      content = buf[pos : pos + length].decode("utf-8", errors="replace")
      pos += length
    elif field_num == 9 and wire_type == 0:
      weight, pos = _read_varint(buf, pos, end)
    elif field_num == 12 and wire_type == 2:
      length, pos = _read_varint(buf, pos, end)
      if length < 0 or pos + length > end:
        raise ValueError("DanmakuElem.idStr 截断")
      pos += length
    elif field_num == 24 and wire_type == 0:
      _, pos = _read_varint(buf, pos, end)  # colorful
    else:
      pos = _skip_field(buf, pos, end, wire_type)

  if mode not in VALID_DANMAKU_MODES:
    return None
  text = content[:MAX_DANMAKU_TEXT_LEN].strip()
  if not text:
    return None
  safe_time = max(0, int(progress))
  safe_font = int(font_size) if font_size > 0 else DEFAULT_DANMAKU_FONT_SIZE
  safe_color = max(0, min(DEFAULT_DANMAKU_COLOR, int(color)))
  safe_weight = max(0, min(10, int(weight)))
  return [safe_time, int(mode), safe_font, safe_color, text, safe_weight]


def decode_dm_seg_reply(raw: bytes) -> list[list[Any]]:
  """纯 Python 解码 `DmSegMobileReply` Protobuf 字节流为 `[time_ms, mode, font_size, color, text, weight]` 列表。"""
  if not raw:
    return []
  data = bytes(raw)
  pos = 0
  end = len(data)
  items: list[list[Any]] = []

  while pos < end:
    tag, pos = _read_varint(data, pos, end)
    field_num = tag >> 3
    wire_type = tag & 0x07
    if field_num == 0:
      raise ValueError("DmSegMobileReply 非法 field_num=0")
    if field_num == 1 and wire_type == 2:
      length, pos = _read_varint(data, pos, end)
      if length < 0 or pos + length > end:
        raise ValueError("DmSegMobileReply.elems 截断")
      row = _decode_danmaku_elem(data, pos, pos + length)
      pos += length
      if row is not None:
        items.append(row)
    else:
      pos = _skip_field(data, pos, end, wire_type)
  return items


def decode_dm_xml(xml_text: str) -> list[list[Any]]:
  """解析回退 XML 弹幕为统一 `[time_ms, mode, font_size, color, text, weight]` 列表。"""
  raw_text = str(xml_text or "").strip()
  if not raw_text:
    return []
  upper = raw_text.upper()
  if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
    raise ValueError("弹幕 XML 含不安全声明，已拒绝解析")
  try:
    root = ET.fromstring(raw_text)
  except ET.ParseError as exc:
    raise ValueError(f"弹幕 XML 解析失败: {exc}") from exc

  items: list[list[Any]] = []
  for node in root.findall(".//d"):
    p_attr = str(node.attrib.get("p") or "")
    parts = p_attr.split(",")
    if len(parts) < 4:
      continue
    try:
      time_ms = max(0, int(round(float(parts[0]) * 1000.0)))
      mode = int(parts[1])
      font_size = int(parts[2])
      color = int(parts[3])
      weight = int(parts[8]) if len(parts) >= 9 and parts[8].lstrip("-").isdigit() else 0
    except (TypeError, ValueError):
      continue
    if mode not in VALID_DANMAKU_MODES:
      continue
    text = str(node.text or "")[:MAX_DANMAKU_TEXT_LEN].strip()
    if not text:
      continue
    items.append(
      [
        time_ms,
        mode,
        font_size if font_size > 0 else DEFAULT_DANMAKU_FONT_SIZE,
        max(0, min(DEFAULT_DANMAKU_COLOR, color)),
        text,
        max(0, min(10, weight)),
      ]
    )
  return items


def _sample_evenly(items: list[list[Any]], target: int) -> list[list[Any]]:
  n = len(items)
  if target <= 0 or n == 0:
    return []
  if target >= n:
    return items
  if target == 1:
    return [items[0]]
  denom = target - 1
  span = n - 1
  return [items[(i * span) // denom] for i in range(target)]


def _json_byte_len(items: list[list[Any]]) -> int:
  return len(json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def thin_danmaku_items(
  items: list[list[Any]],
  *,
  max_count: int = DEFAULT_MAX_DANMAKU_COUNT,
  max_bytes: int = DEFAULT_MAX_DANMAKU_BYTES,
) -> list[list[Any]]:
  """按 `time_ms` 升序排序并在超限时按确定性步长均匀抽稀，兼顾条数与字节上限。"""
  if not items or max_count <= 0 or max_bytes <= 2:
    return []
  result = sorted(items, key=lambda row: int(row[0]) if row else 0)
  if len(result) > max_count:
    result = _sample_evenly(result, max_count)

  while result:
    size = _json_byte_len(result)
    if size <= max_bytes:
      return result
    if len(result) == 1:
      return []
    ratio = (max_bytes / float(size)) * 0.95
    next_count = min(len(result) - 1, max(1, int(len(result) * ratio)))
    result = _sample_evenly(result, next_count)
  return result


def parse_subtitle_body(body: list[dict[str, Any]]) -> list[list[Any]]:
  """将 Bilibili 字幕 `body[]` 转换为按时间升序排列的 `[start_ms, end_ms, text]` 列表。"""
  cues: list[list[Any]] = []
  for entry in body or []:
    if not isinstance(entry, dict):
      continue
    text = str(entry.get("content") or "").strip()
    if not text:
      continue
    try:
      start_ms = max(0, int(round(float(entry.get("from", 0.0)) * 1000.0)))
      end_ms = max(start_ms, int(round(float(entry.get("to", 0.0)) * 1000.0)))
    except (TypeError, ValueError):
      continue
    cues.append([start_ms, end_ms, text])
  cues.sort(key=lambda row: (row[0], row[1]))
  return cues


def _safe_int(val: Any, default: int = 0) -> int:
  if isinstance(val, bool) or val is None:
    return default
  try:
    return int(val)
  except (TypeError, ValueError):
    return default


def _normalize_reply(raw: dict[str, Any], *, include_subs: bool) -> dict[str, Any]:
  member = raw.get("member") if isinstance(raw.get("member"), dict) else {}
  level_info = member.get("level_info") if isinstance(member.get("level_info"), dict) else {}
  content = raw.get("content") if isinstance(raw.get("content"), dict) else {}
  up_action = raw.get("up_action") if isinstance(raw.get("up_action"), dict) else {}
  reply_control = raw.get("reply_control") if isinstance(raw.get("reply_control"), dict) else {}

  emotes: dict[str, str] = {}
  raw_emotes = content.get("emote")
  if isinstance(raw_emotes, dict):
    for key, info in raw_emotes.items():
      if isinstance(info, dict):
        url = str(info.get("url") or "").strip()
        if url:
          emotes[str(key)] = url

  sub_replies: list[dict[str, Any]] = []
  if include_subs:
    for sub in raw.get("replies") or []:
      if isinstance(sub, dict):
        sub_replies.append(_normalize_reply(sub, include_subs=False))

  return {
    "rpid": str(raw.get("rpid_str") or raw.get("rpid") or ""),
    "member": {
      "mid": str(member.get("mid") or ""),
      "uname": str(member.get("uname") or ""),
      "avatar": str(member.get("avatar") or ""),
      "level": _safe_int(level_info.get("current_level"), 0),
    },
    "message": str(content.get("message") or ""),
    "emotes": emotes,
    "like": max(0, _safe_int(raw.get("like"), 0)),
    "ctime": max(0, _safe_int(raw.get("ctime"), 0)),
    "rcount": max(0, _safe_int(raw.get("rcount"), 0)),
    "up_liked": bool(up_action.get("like")),
    "up_replied": bool(up_action.get("reply")),
    "is_up_top": bool(reply_control.get("is_up_top")),
    "sub_replies": sub_replies,
  }


def normalize_comments_archive(
  pinned_raw: dict[str, Any] | None,
  replies_raw: list[dict[str, Any]],
  total_count: int,
  *,
  fetched_at: int | None = None,
) -> dict[str, Any]:
  """归一化热门评论归档结构（保留置顶评、顶层热评与 1 层楼中楼及 UP 主互动标记）。"""
  pinned = _normalize_reply(pinned_raw, include_subs=True) if isinstance(pinned_raw, dict) else None
  pinned_id = pinned["rpid"] if pinned and pinned["rpid"] else ""

  replies: list[dict[str, Any]] = []
  seen_ids: set[str] = {pinned_id} if pinned_id else set()
  for entry in replies_raw or []:
    if not isinstance(entry, dict):
      continue
    norm = _normalize_reply(entry, include_subs=True)
    rid = norm["rpid"]
    if rid and rid in seen_ids:
      continue
    if rid:
      seen_ids.add(rid)
    replies.append(norm)

  return {
    "version": 1,
    "fetched_at": int(time.time()) if fetched_at is None else int(fetched_at),
    "total_count": max(0, _safe_int(total_count, 0)),
    "pinned": pinned,
    "replies": replies,
  }
