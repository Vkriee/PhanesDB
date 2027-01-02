"""Bilibili 本地收藏夹待办队列持久化与批量移出执行器 (plugins/bilibili/local_favorites.py)。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Awaitable, Callable

from .risk_control import BilibiliApiError, BilibiliAuthError, RiskCooldownError, VerificationRequiredError

LOCAL_FAVORITES_NAME = "本地收藏夹"
_logger = logging.getLogger(__name__)


def _atomic_write_json(path: Path, payload: Any) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
  try:
    with open(tmp, "w", encoding="utf-8") as fp:
      json.dump(payload, fp, ensure_ascii=False, separators=(",", ":"))
      fp.flush()
    os.replace(tmp, path)
  except BaseException:
    if tmp.exists():
      try:
        tmp.unlink()
      except OSError:
        pass
    raise


def _safe_int(val: Any, default: int = 0) -> int:
  if isinstance(val, bool) or val is None:
    return default
  try:
    return int(val)
  except (TypeError, ValueError):
    return default


def load_pending_unfavorites(path: Path) -> list[dict[str, Any]]:
  """读取 Bilibili 本地收藏夹待移出队列（按 `(media_id, bvid)` 去重，容错损坏文件）。"""
  if not path.is_file():
    return []
  try:
    raw = json.loads(path.read_text(encoding="utf-8"))
  except Exception:
    return []
  items = raw if isinstance(raw, list) else []
  out: list[dict[str, Any]] = []
  seen: set[tuple[str, str]] = set()
  for it in items:
    if not isinstance(it, dict):
      continue
    media_id = str(it.get("media_id") or "").strip()
    bvid = str(it.get("bvid") or "").strip()
    if not media_id or not bvid or (media_id, bvid) in seen:
      continue
    seen.add((media_id, bvid))
    out.append({
      "media_id": media_id,
      "bvid": bvid,
      "aid": _safe_int(it.get("aid")),
      "created_at": _safe_int(it.get("created_at")),
    })
  return out


def save_pending_unfavorites(path: Path, items: list[dict[str, Any]]) -> None:
  """原子写回 Bilibili 本地收藏夹待移出队列（按 `(media_id, bvid)` 去重）。"""
  deduped: list[dict[str, Any]] = []
  seen: set[tuple[str, str]] = set()
  now_ts = int(time.time())
  for it in items:
    media_id = str(it.get("media_id") or "").strip()
    bvid = str(it.get("bvid") or "").strip()
    if not media_id or not bvid or (media_id, bvid) in seen:
      continue
    seen.add((media_id, bvid))
    deduped.append({
      "media_id": media_id,
      "bvid": bvid,
      "aid": _safe_int(it.get("aid")),
      "created_at": _safe_int(it.get("created_at"), now_ts),
    })
  _atomic_write_json(path, deduped)


def merge_unfavorite_items(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """按 `(media_id, bvid)` 保序合并队列项，保留已知的非零 aid。"""
  merged: list[dict[str, Any]] = []
  idx_by_key: dict[tuple[str, str], int] = {}
  now_ts = int(time.time())
  for it in (*existing, *incoming):
    media_id = str(it.get("media_id") or "").strip()
    bvid = str(it.get("bvid") or "").strip()
    if not media_id or not bvid:
      continue
    key = (media_id, bvid)
    aid = _safe_int(it.get("aid"))
    if key in idx_by_key:
      cur = merged[idx_by_key[key]]
      if cur["aid"] <= 0 and aid > 0:
        cur["aid"] = aid
      continue
    idx_by_key[key] = len(merged)
    merged.append({
      "media_id": media_id,
      "bvid": bvid,
      "aid": aid,
      "created_at": _safe_int(it.get("created_at"), now_ts),
    })
  return merged


async def flush_folder_unfavorites(
  media_id: str,
  items: list[dict[str, Any]],
  *,
  pending_path: Path,
  resolve_aid: Callable[[str], Awaitable[int]],
  unfavorite_one: Callable[[int, str], Awaitable[Any]],
) -> tuple[int, int]:
  """在单个本地收藏夹分页及下载完成后批量移出作品；失败或风控时原子落盘待下次重试。"""
  all_pending = load_pending_unfavorites(pending_path)
  other_entries = [it for it in all_pending if it["media_id"] != media_id]
  folder_pending = [it for it in all_pending if it["media_id"] == media_id]
  queue = merge_unfavorite_items(folder_pending, items)
  if not queue:
    return 0, 0

  remaining = list(queue)
  succeeded = 0
  failed = 0
  persist_needed = bool(items)

  def _persist_remaining() -> None:
    if persist_needed or remaining != folder_pending:
      save_pending_unfavorites(pending_path, other_entries + remaining)

  try:
    for idx, entry in enumerate(queue):
      bvid = entry["bvid"]
      aid = _safe_int(entry.get("aid"))
      try:
        if aid <= 0:
          aid = _safe_int(await resolve_aid(bvid))
          if aid > 0:
            entry["aid"] = aid
          else:
            _logger.warning("无法解析视频 %s 的 aid，跳过自动移出本地收藏夹", bvid)
            remaining = [r for r in remaining if r["bvid"] != bvid]
            persist_needed = True
            failed += 1
            continue
        await unfavorite_one(aid, media_id)
      except (BilibiliAuthError, VerificationRequiredError, asyncio.CancelledError):
        persist_needed = True
        _persist_remaining()
        raise
      except RiskCooldownError as exc:
        _logger.warning("移出本地收藏夹命中风控冷却，剩余 %d 条已保存待下次重试: %s", len(remaining), exc)
        failed += len(queue) - idx
        persist_needed = True
        break
      except BilibiliApiError as exc:
        _logger.warning("移出本地收藏夹失败 %s (aid=%s): %s", bvid, aid, exc)
        failed += 1
        persist_needed = True
        continue

      succeeded += 1
      persist_needed = True
      remaining = [r for r in remaining if r["bvid"] != bvid]
      save_pending_unfavorites(pending_path, other_entries + remaining)
  finally:
    if persist_needed:
      _persist_remaining()

  if succeeded or failed:
    _logger.info("本地收藏夹自动移出完成 (media_id=%s): 成功 %d 条，暂留待重试 %d 条", media_id, succeeded, len(remaining))
  return succeeded, len(remaining)
