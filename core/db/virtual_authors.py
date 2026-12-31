"""无本地文件夹原作者聚合检索、预览批量挂载与本地创作者解析 (core/db/virtual_authors.py)。"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .helpers import _SHORT_RUN_RE
from .rating_filter import rating_filter_exists_clause

_FAVORITES_HANDLE_PREFIX = "favorites_"
_VIRTUAL_CANDIDATE_CAP = 50000


def is_favorites_handle(handle: str | None) -> bool:
  low = str(handle or "").strip().lower()
  return low == "favorites" or low.startswith(_FAVORITES_HANDLE_PREFIX)


def _split_author_tokens(raw_search: str) -> list[str]:
  cleaned = str(raw_search or "").strip().lstrip("@").strip()
  if not cleaned:
    return []
  seen: set[str] = set()
  tokens: list[str] = []
  for part in cleaned.split():
    tok = part.lstrip("@").strip()
    if not tok:
      continue
    key = tok.lower()
    if key in seen:
      continue
    seen.add(key)
    tokens.append(tok)
  return tokens


def _match_author_candidate_rowids(conn: sqlite3.Connection, tokens: list[str]) -> set[int] | None:
  """利用 FTS5 author_text 列过滤与 works_fts_short 索引收窄候选 work rowid。

  返回 None 表示全部词元均不含索引友好字符，调用方应退回受限 LIKE。
  """
  long_tokens = [t for t in tokens if len(t) >= 3]
  if long_tokens:
    clauses = ['{author_text} : "' + t.replace('"', '""') + '"' for t in long_tokens]
    fts_q = " AND ".join(clauses)
    rows = conn.execute("SELECT rowid FROM works_fts WHERE works_fts MATCH ? LIMIT ?",
      (fts_q, _VIRTUAL_CANDIDATE_CAP)).fetchall()
    return {int(r[0]) for r in rows}

  word_short = [t for t in tokens if _SHORT_RUN_RE.fullmatch(t)]
  if word_short:
    id_set: set[int] | None = None
    for tok in word_short:
      sq = '"' + tok.lower().replace('"', '""') + '"'
      rows = conn.execute("SELECT rowid FROM works_fts_short WHERE works_fts_short MATCH ? LIMIT ?",
        (sq, _VIRTUAL_CANDIDATE_CAP)).fetchall()
      cur = {int(r[0]) for r in rows}
      id_set = cur if id_set is None else (id_set & cur)
      if not id_set:
        return set()
    return id_set

  return None


def find_virtual_authors(conn: sqlite3.Connection, *, search: str, source: str | None = None,
  library_root: str = "", exclude_handles: set[tuple[str, str]] | None = None,
  real_handle_to_id: dict[tuple[str, str], int] | None = None,
  allowed_ratings: frozenset[str] | None = None) -> tuple[list[dict[str, Any]], list[int]]:
  """检索 works.author_name / author_handle 命中的作者。

  返回 `(virtual_items, extra_real_creator_ids)`：
  - 若命中的 `(source, handle.lower())` 已在 `exclude_handles` 中则跳过；
  - 若在 `real_handle_to_id` 中存在本地创作者行，则仅返回其 `creator_id` 供外层补入真实文件夹卡片，绝不产生重复虚拟卡片；
  - 否则构造 `id=0, is_virtual=True, has_folder=False` 的虚拟作者条目。
  """
  tokens = _split_author_tokens(search)
  if not tokens:
    return [], []

  cand_ids = _match_author_candidate_rowids(conn, tokens)
  if cand_ids is not None and not cand_ids:
    return [], []

  where: list[str] = ["w.trashed_at = 0", "w.cover_rel_path != ''", "w.author_handle != ''"]
  params: list[Any] = []
  if cand_ids is not None:
    where.append("w.id IN (SELECT value FROM json_each(?))")
    params.append(json.dumps(sorted(cand_ids)))
  if source:
    where.append("LOWER(w.source) = ?")
    params.append(source.strip().lower())
  rf_sql = rating_filter_exists_clause(allowed_ratings, "w.id")
  if rf_sql:
    where.append(rf_sql)

  for tok in tokens:
    pat = f"%{tok}%"
    where.append("(w.author_name LIKE ? OR w.author_handle LIKE ?)")
    params.extend([pat, pat])

  rows = conn.execute(
    f"""
    SELECT
      LOWER(w.source) AS src_key,
      w.source AS source,
      w.author_handle AS handle,
      MAX(CASE WHEN w.author_name != '' THEN w.author_name ELSE w.author_handle END) AS display_name,
      COUNT(DISTINCT w.work_id) AS work_count,
      COALESCE(SUM(w.media_count), 0) AS media_count,
      SUM(CASE WHEN w.has_video = 0 THEN 1 ELSE 0 END) AS photo_count,
      SUM(CASE WHEN w.has_video = 1 THEN 1 ELSE 0 END) AS video_count,
      COALESCE(MAX(w.published_at), 0) AS latest_published_at,
      COALESCE(MAX(w.crawled_at), 0) AS latest_crawled_at
    FROM works w
    WHERE {' AND '.join(where)}
    GROUP BY LOWER(w.source), LOWER(w.author_handle)
    ORDER BY work_count DESC, display_name COLLATE NOCASE ASC
    """,
    params,
  ).fetchall()

  excluded = exclude_handles or set()
  real_map = real_handle_to_id or {}
  seen_extra_real: set[int] = set()
  extra_real_ids: list[int] = []
  virtual_items: list[dict[str, Any]] = []

  for r in rows:
    handle = str(r["handle"] or "").strip()
    if not handle or is_favorites_handle(handle):
      continue
    src_key = str(r["src_key"] or "").strip().lower()
    if not src_key:
      continue
    pair = (src_key, handle.lower())
    if pair in excluded:
      continue
    if pair in real_map:
      rid = real_map[pair]
      if rid > 0 and rid not in seen_extra_real:
        seen_extra_real.add(rid)
        extra_real_ids.append(rid)
      continue
    latest_crawled = int(r["latest_crawled_at"] or 0)
    virtual_items.append({
      "id": 0,
      "source": str(r["source"] or src_key),
      "handle": handle,
      "display_name": str(r["display_name"] or handle),
      "bio": "",
      "external_urls": [],
      "avatar_url": "",
      "avatar_rel_path": "",
      "banner_url": "",
      "followers_count": 0,
      "following_count": 0,
      "work_count": int(r["work_count"] or 0),
      "media_count": int(r["media_count"] or 0),
      "photo_count": int(r["photo_count"] or 0),
      "video_count": int(r["video_count"] or 0),
      "total_bytes": 0,
      "library_root": library_root,
      "folder_rel_path": "",
      "updated_at": latest_crawled,
      "latest_published_at": int(r["latest_published_at"] or 0),
      "latest_crawled_at": latest_crawled,
      "latest_updated_at": latest_crawled,
      "preview_works": [],
      "has_folder": False,
      "is_virtual": True,
    })

  return virtual_items, extra_real_ids


def attach_virtual_author_previews(conn: sqlite3.Connection, items: list[dict[str, Any]], *,
  per_creator: int = 4, allowed_ratings: frozenset[str] | None = None) -> None:
  """单次窗口查询为所有虚拟作者条目批量挂载最新预览图（零 N+1）。"""
  if not items:
    return
  safe_limit = max(1, min(12, int(per_creator or 4)))
  by_key: dict[tuple[str, str], dict[str, Any]] = {}
  handles_low: set[str] = set()
  sources_low: set[str] = set()
  for it in items:
    src = str(it.get("source") or "").strip().lower()
    hdl = str(it.get("handle") or "").strip().lower()
    if not src or not hdl:
      continue
    by_key[(src, hdl)] = it
    handles_low.add(hdl)
    sources_low.add(src)
  if not by_key:
    return

  rf_sql = rating_filter_exists_clause(allowed_ratings, "w.id")
  rf_clause = f" AND {rf_sql}" if rf_sql else ""
  rows = conn.execute(
    f"""
    WITH deduped AS (
      SELECT
        w.id, w.source, w.work_id, w.creator_id, w.title,
        w.author_handle, w.author_name,
        w.cover_rel_path, w.cover_type, w.cover_width, w.cover_height, w.cover_duration_ms,
        w.media_count, w.has_video, w.is_favorite, w.published_at,
        ROW_NUMBER() OVER (
          PARTITION BY LOWER(w.source), LOWER(w.author_handle), w.work_id
          ORDER BY w.media_count DESC, w.id ASC
        ) AS w_rn
      FROM works w
      WHERE w.trashed_at = 0
        AND w.cover_rel_path != ''
        AND LOWER(w.source) IN (SELECT value FROM json_each(?))
        AND LOWER(w.author_handle) IN (SELECT value FROM json_each(?)){rf_clause}
    ),
    ranked AS (
      SELECT *,
        ROW_NUMBER() OVER (
          PARTITION BY LOWER(source), LOWER(author_handle)
          ORDER BY published_at DESC, id DESC
        ) AS p_rn
      FROM deduped
      WHERE w_rn = 1
    )
    SELECT id, source, work_id, creator_id, title, author_handle, author_name,
           cover_rel_path, cover_type, cover_width, cover_height, cover_duration_ms,
           media_count, has_video, is_favorite, published_at
    FROM ranked
    WHERE p_rn <= ?
    ORDER BY published_at DESC, id DESC
    """,
    (json.dumps(sorted(sources_low)), json.dumps(sorted(handles_low)), safe_limit),
  ).fetchall()

  for r in rows:
    key = (str(r["source"] or "").strip().lower(), str(r["author_handle"] or "").strip().lower())
    target = by_key.get(key)
    if target is None:
      continue
    previews = target.setdefault("preview_works", [])
    if len(previews) >= safe_limit:
      continue
    previews.append({
      "id": int(r["id"]),
      "source": str(r["source"] or ""),
      "work_id": str(r["work_id"] or ""),
      "creator_id": int(r["creator_id"] or 0),
      "title": str(r["title"] or ""),
      "author_handle": str(r["author_handle"] or ""),
      "author_name": str(r["author_name"] or ""),
      "cover_rel_path": str(r["cover_rel_path"] or ""),
      "cover_type": str(r["cover_type"] or "image"),
      "cover_width": int(r["cover_width"] or 0),
      "cover_height": int(r["cover_height"] or 0),
      "cover_duration_ms": int(r["cover_duration_ms"] or 0),
      "media_count": int(r["media_count"] or 0),
      "has_video": bool(r["has_video"]),
      "is_favorite": bool(r["is_favorite"]),
      "published_at": int(r["published_at"] or 0),
    })


def sort_creator_items(items: list[dict[str, Any]], sort_by: str) -> list[dict[str, Any]]:
  if sort_by == "published_desc":
    return sorted(items, key=lambda c: (-int(c.get("latest_published_at") or 0), -int(c.get("work_count") or 0),
      str(c.get("display_name") or "").lower()))
  if sort_by == "crawled_desc":
    return sorted(items, key=lambda c: (-int(c.get("latest_crawled_at") or 0), -int(c.get("work_count") or 0),
      str(c.get("display_name") or "").lower()))
  if sort_by == "name_asc":
    return sorted(items, key=lambda c: (str(c.get("display_name") or "").lower(), -int(c.get("work_count") or 0)))
  return sorted(items, key=lambda c: (-int(c.get("work_count") or 0), str(c.get("display_name") or "").lower()))


def resolve_creator_id_for_author(conn: sqlite3.Connection, *, source: str, author_handle: str,
  author_external_id: str = "") -> int | None:
  """按 (source, author_handle / author_external_id) 在本地 creators 表解析原作者的文件夹 ID。"""
  src = str(source or "").strip().lower()
  hdl = str(author_handle or "").strip().lstrip("@")
  ext = str(author_external_id or "").strip()
  if not src or (not hdl and not ext) or (hdl and is_favorites_handle(hdl) and not ext):
    return None

  conds: list[str] = []
  params: list[Any] = [src]
  if hdl and not is_favorites_handle(hdl):
    conds.append("LOWER(handle) = ?")
    params.append(hdl.lower())
  if ext:
    conds.append("(external_id != '' AND external_id = ?)")
    params.append(ext)
  if not conds:
    return None

  row = conn.execute(
    f"""
    SELECT id FROM creators
    WHERE trashed_at = 0
      AND LOWER(source) = ?
      AND COALESCE(group_type, '') != 'favorites'
      AND (work_count > 0 OR folder_rel_path != '')
      AND ({' OR '.join(conds)})
    ORDER BY (folder_rel_path != '') DESC, work_count DESC, id ASC
    LIMIT 1
    """,
    params,
  ).fetchone()
  return int(row["id"]) if row is not None else None
