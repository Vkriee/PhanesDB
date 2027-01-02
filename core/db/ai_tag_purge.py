"""分库按模型与精度安全删标外挂引擎（微批事务 + 混页重聚合 + 锁定保护 + FTS 同步）。"""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING, Any

from ..tag_dict import default_tag_dict
from .ai_tag_ops import _now_ts, _pick_work_rating
from .capabilities import load_manifest_capabilities
from .fts_batch import resolve_fts_ai_thresholds, sync_works_fts_in_conn

if TYPE_CHECKING:
  from .database import MediaDatabase

_VALID_FAMILIES: frozenset[str] = frozenset({"wd"})
_VALID_PRECISIONS: frozenset[str | None] = frozenset({None, "fp32", "fp16"})
_MAX_WORK_TAGS_STORED = 60

def _resolve_is_gallery(db: Any) -> bool:
  getter = getattr(db, "get_capabilities", None)
  if callable(getter):
    try:
      caps = getter(getattr(db, "source", None) or None)
      if caps is not None and hasattr(caps, "work_as_folder"):
        return bool(caps.work_as_folder)
    except Exception:
      pass
  caps_attr = getattr(db, "capabilities", None)
  if caps_attr is not None and hasattr(caps_attr, "work_as_folder"):
    return bool(caps_attr.work_as_folder)
  src = str(getattr(db, "source", "") or "").strip().lower()
  if src:
    return bool(load_manifest_capabilities(src).work_as_folder)
  return False

def _reaggregate_remaining_wd_work(conn: sqlite3.Connection, wid: int, tdict: Any, ts: int, *,
  is_gallery: bool = False) -> None:
  """当作品仍有剩余 wd_done=1 页时，重聚合 ai_work_tags(wd14) 并刷新汇总（保护 rating_locked=1）。"""
  prev_meta: dict[str, tuple[str, str]] = {}
  for pr in conn.execute(
    "SELECT tag_name, namespace, translated_name FROM ai_work_tags " "WHERE work_id = ? AND tag_source = 'wd14'",
    (wid,)).fetchall():
    tk = str(pr["tag_name"] or "").strip().lower()
    if tk:
      prev_meta[tk] = (str(pr["namespace"] or "general").strip().lower() or "general",
        str(pr["translated_name"] or "").strip())

  conn.execute("DELETE FROM ai_work_tags WHERE work_id = ? AND tag_source = 'wd14'", (wid,))
  agg_sql = (
    "SELECT t.tag_name, MAX(t.score) AS max_score, COUNT(DISTINCT t.media_id) AS hit_pages "
    "FROM ai_media_tags t "
    "JOIN media_ai_state s ON s.media_id = t.media_id "
    "WHERE t.work_id = ? AND s.wd_done = 1 "
    "GROUP BY LOWER(t.tag_name) "
    "ORDER BY max_score DESC, LOWER(t.tag_name) ASC"
  )
  agg_params: tuple[Any, ...] = (wid,) if is_gallery else (wid, _MAX_WORK_TAGS_STORED)
  if not is_gallery:
    agg_sql += " LIMIT ?"
  agg_rows = conn.execute(agg_sql, agg_params).fetchall()
  wt_rows: list[tuple[Any, ...]] = []
  for ar in agg_rows:
    tname = str(ar["tag_name"] or "").strip()
    if not tname:
      continue
    ns, tr = prev_meta.get(tname.lower(), ("general", ""))
    wt_rows.append((wid, tname, tr or tdict.format_translated_name(tname), ns, "wd14",
      round(float(ar["max_score"] or 0.0), 6), max(1, int(ar["hit_pages"] or 1)), ts))
  if wt_rows:
    conn.executemany(
      "INSERT OR REPLACE INTO ai_work_tags " "(work_id, tag_name, translated_name, namespace, tag_source, score, hit_pages, updated_at) " "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
      wt_rows)

  rem_states = conn.execute("SELECT rating_level FROM media_ai_state WHERE work_id = ? AND wd_done = 1",
    (wid,)).fetchall()
  rem_wd_count = len(rem_states)
  new_rating = _pick_work_rating([str(r["rating_level"] or "") for r in rem_states])

  ex = conn.execute("SELECT rating_level, rating_locked FROM work_ai_summary WHERE work_id = ?",
    (wid,)).fetchone()
  if ex is None:
    conn.execute(
      "INSERT INTO work_ai_summary " "(work_id, rating_level, rating_locked, tagged_media_count, updated_at) " "VALUES (?, ?, 0, ?, ?)",
      (wid, new_rating, rem_wd_count, ts))
  elif int(ex["rating_locked"] or 0) == 1:
    conn.execute("UPDATE work_ai_summary SET tagged_media_count = ?, updated_at = ? WHERE work_id = ?",
      (rem_wd_count, ts, wid))
  else:
    conn.execute(
      "UPDATE work_ai_summary SET rating_level = ?, tagged_media_count = ?, updated_at = ? WHERE work_id = ?",
      (new_rating, rem_wd_count, ts, wid))

def _clear_empty_wd_works_batch(conn: sqlite3.Connection, empty_wids: list[int], ts: int) -> list[int]:
  """集合化清理无剩余 wd_done=1 页的作品，返回实际丢掉 wd14 标签需重算 FTS 的 work_id 列表。"""
  empty_json = json.dumps(empty_wids)
  cur = conn.execute(
    "DELETE FROM ai_work_tags " "WHERE work_id IN (SELECT value FROM json_each(?)) AND tag_source = 'wd14' " "RETURNING work_id",
    (empty_json,))
  dirty_wids = sorted({int(r[0]) for r in cur.fetchall()})
  conn.execute(
    "DELETE FROM work_ai_summary " "WHERE work_id IN (SELECT value FROM json_each(?)) " "AND COALESCE(rating_locked, 0) = 0",
    (empty_json,))
  conn.execute(
    "UPDATE work_ai_summary SET tagged_media_count = 0, updated_at = ? " "WHERE work_id IN (SELECT value FROM json_each(?)) " "AND COALESCE(rating_locked, 0) = 1",
    (ts, empty_json))
  return dirty_wids

def _purge_wd_by_model(db: MediaDatabase, model_id: str, precision: str | None, batch_works: int,
  ts: int) -> dict[str, int]:
  where_sql = "wd_done = 1 AND wd_model = ?"
  params: list[Any] = [model_id]
  if precision == "fp16":
    where_sql += " AND wd_precision = 'fp16'"
  elif precision == "fp32":
    where_sql += " AND wd_precision != 'fp16'"

  with db._write_lock:
    rows = db._get_conn().execute(
      f"SELECT work_id, media_id FROM media_ai_state WHERE {where_sql} ORDER BY work_id ASC, media_id ASC",
      params).fetchall()
  if not rows:
    return {"deleted_media": 0, "affected_works": 0}

  by_work: dict[int, list[int]] = {}
  for r in rows:
    by_work.setdefault(int(r["work_id"]), []).append(int(r["media_id"]))

  work_ids = sorted(by_work.keys())
  tdict = default_tag_dict()
  resolved_thresholds = resolve_fts_ai_thresholds(db)
  is_gallery = _resolve_is_gallery(db)
  deleted_media = 0

  for i in range(0, len(work_ids), batch_works):
    chunk_wids = work_ids[i : i + batch_works]
    chunk_mids = sorted({mid for wid in chunk_wids for mid in by_work[wid]})
    wids_json = json.dumps(chunk_wids)
    mids_json = json.dumps(chunk_mids)
    with db._write_lock:
      conn = db._get_conn()
      conn.execute("BEGIN IMMEDIATE;")
      try:
        conn.execute("DELETE FROM ai_media_tags WHERE media_id IN (SELECT value FROM json_each(?))", (mids_json,))
        conn.execute("DELETE FROM media_ai_state WHERE media_id IN (SELECT value FROM json_each(?))", (mids_json,))
        rem_rows = conn.execute(
          "SELECT DISTINCT work_id FROM media_ai_state " "WHERE work_id IN (SELECT value FROM json_each(?)) AND wd_done = 1",
          (wids_json,)).fetchall()
        remaining_wids = {int(r[0]) for r in rem_rows}
        empty_wids = [wid for wid in chunk_wids if wid not in remaining_wids]
        mixed_wids = [wid for wid in chunk_wids if wid in remaining_wids]

        fts_dirty_wids: list[int] = []
        if empty_wids:
          fts_dirty_wids.extend(_clear_empty_wd_works_batch(conn, empty_wids, ts))
        for wid in mixed_wids:
          _reaggregate_remaining_wd_work(conn, wid, tdict, ts, is_gallery=is_gallery)
          fts_dirty_wids.append(wid)
        if fts_dirty_wids:
          sync_works_fts_in_conn(conn, fts_dirty_wids, ai_thresholds=resolved_thresholds)
        conn.commit()
      except Exception:
        conn.rollback()
        raise
    deleted_media += len(chunk_mids)

  return {"deleted_media": deleted_media, "affected_works": len(work_ids)}

def purge_ai_tags_by_model(db: MediaDatabase, *, family: str, model_id: str, precision: str | None = None,
  batch_works: int = 800) -> dict[str, int]:
  """按模型家族/模型 ID/精度安全删除分库 AI 标注结果（微批事务 + 保护锁定分级）。"""
  fam = str(family or "").strip().lower()
  mid = str(model_id or "").strip() if isinstance(model_id, str) else ""
  prec = None if precision is None else str(precision).strip().lower()
  if fam not in _VALID_FAMILIES:
    raise ValueError(f"无效的 family: {family!r}，允许值: wd")
  if not mid:
    raise ValueError("model_id 不能为空")
  if prec not in _VALID_PRECISIONS:
    raise ValueError(f"无效的 precision: {precision!r}，允许值: None, fp32, fp16")

  step = max(1, int(batch_works or 800))
  ts = _now_ts()
  return _purge_wd_by_model(db, mid, prec, step, ts)
