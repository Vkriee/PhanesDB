from __future__ import annotations

import json
import os
import time
from typing import Any

from .cover_prober import _CoverProberMixin
from .helpers import normalize_gallery_sort_by
from .rating_filter import rating_filter_exists_clause, rating_filter_join_and_where
from .virtual_authors import attach_virtual_author_previews, find_virtual_authors, sort_creator_items

class _GalleryQueryMixin(_CoverProberMixin):
  def toggle_work_favorite(self, work_row_id: int, desired: bool | None = None) -> dict[str, Any]:
    with self._write_lock:
      conn = self._get_conn()
      row = conn.execute("SELECT id, source, work_id, is_favorite FROM works WHERE id = ?", (work_row_id,)).fetchone()
      if row is None:
        raise KeyError(f"作品不存在: id={work_row_id}")

      new_fav = (1 if desired else 0) if desired is not None else (0 if int(row["is_favorite"]) else 1)
      fav_at = int(time.time()) if new_fav == 1 else 0
      conn.execute(
        "UPDATE works SET is_favorite = ?, favorited_at = ? WHERE source = ? AND work_id = ? AND trashed_at = 0",
        (new_fav, fav_at, row["source"], row["work_id"]))
      conn.commit()
      fav_total = self.get_favorite_works_count()
      return {"id": int(row["id"]), "source": row["source"], "work_id": row["work_id"], "is_favorite": bool(new_fav),
        "favorited_at": fav_at, "favorite_count": fav_total}

  def toggle_series_favorite(self, series_id: int, desired: bool | None = None) -> dict[str, Any] | None:
    from .series_ops import toggle_series_favorite as _toggle_series_favorite
    return _toggle_series_favorite(self, series_id, desired=desired)

  def get_favorite_works_count(self, *, source: str | None = None) -> int:
    conn = self._get_conn()
    rf_join, rf_where = rating_filter_join_and_where(getattr(self, "_allowed_ratings", None), "w.id")
    rf_join_sql = f" {rf_join}" if rf_join else ""
    rf_and = f" AND {rf_where}" if rf_where else ""
    if source:
      row = conn.execute(
        f"SELECT COUNT(DISTINCT w.work_id) AS cnt FROM works w{rf_join_sql} WHERE w.source = ? AND w.is_favorite = 1 AND w.trashed_at = 0{rf_and}",
        (source,)).fetchone()
    else:
      row = conn.execute(
        f"SELECT COUNT(DISTINCT w.source || ':' || w.work_id) AS cnt FROM works w{rf_join_sql} WHERE w.is_favorite = 1 AND w.trashed_at = 0{rf_and}"
      ).fetchone()
    return int(row["cnt"] or 0)

  # =========================================================================
  # 查询接口 (驱动全部 6 张概念设计图页面)
  # =========================================================================
  def get_summary_counts(self, *, source: str | None = None) -> dict[str, Any]:
    conn = self._get_conn()
    cur_sig = (conn.total_changes, int(conn.execute("PRAGMA data_version").fetchone()[0] or 0))
    prev_sig = getattr(self._local, "summary_conn_sig", None)
    if prev_sig is not None and prev_sig != cur_sig:
      self._invalidate_summary_cache()
    self._local.summary_conn_sig = cur_sig

    source_key = str(source).strip().lower() if source else None
    with self._summary_cache_lock:
      epoch = self._summary_cache_epoch
      cached = self._summary_cache.get(source_key)
    if cached is not None:
      return dict(cached)

    allowed = getattr(self, "_allowed_ratings", None)
    if allowed is not None:
      rf_join, rf_where = rating_filter_join_and_where(allowed, "w.id")
      rf_and = f" AND {rf_where}" if rf_where else ""
      src_cond = "w.source = ? AND " if source_key else ""
      src_params: tuple[Any, ...] = (source_key,) if source_key else ()
      net_row = conn.execute(
        f"""
                WITH ranked AS (
                    SELECT w.id, w.creator_id,
                           ROW_NUMBER() OVER (
                               PARTITION BY w.source, w.work_id
                               ORDER BY w.media_count DESC, w.id ASC
                           ) AS rn
                    FROM works w
                    {rf_join}
                    WHERE {src_cond}w.trashed_at = 0{rf_and}
                ),
                rep AS (
                    SELECT id FROM ranked WHERE rn = 1
                )
                SELECT
                    (SELECT COUNT(DISTINCT creator_id) FROM ranked) AS creator_count,
                    COUNT(DISTINCT rep.id) AS work_count,
                    COUNT(mf.id) AS media_count,
                    COALESCE(SUM(CASE WHEN mf.id IS NOT NULL AND mf.media_type != 'video' THEN 1 ELSE 0 END), 0) AS photo_count,
                    COALESCE(SUM(CASE WHEN mf.media_type = 'video' THEN 1 ELSE 0 END), 0) AS video_count,
                    COALESCE(SUM(mf.file_size), 0) AS total_bytes
                FROM rep
                LEFT JOIN media_files mf ON mf.work_id = rep.id
                """,
        src_params,
      ).fetchone()
      tag_cnt = conn.execute(
        f"""
                SELECT COUNT(DISTINCT wt.tag_id) AS cnt
                FROM works w
                {rf_join}
                JOIN work_tags wt ON wt.work_id = w.id
                WHERE {src_cond}w.trashed_at = 0{rf_and}
                """,
        src_params,
      ).fetchone()["cnt"]
      try:
        db_size = os.path.getsize(self.db_path)
      except OSError:
        db_size = 0
      result = {"creator_count": int(net_row["creator_count"] or 0), "work_count": int(net_row["work_count"] or 0),
        "media_count": int(net_row["media_count"] or 0), "photo_count": int(net_row["photo_count"] or 0),
        "video_count": int(net_row["video_count"] or 0), "total_bytes": int(net_row["total_bytes"] or 0),
        "favorite_count": self.get_favorite_works_count(source=source_key),
        "trash_count": self.count_trash_items(source=source_key) + self._count_trash_folders_safe(source_key),
        "tag_count": int(tag_cnt or 0), "db_path": self.db_path, "db_size_bytes": db_size,
        "db_size_mb": round(db_size / (1024 * 1024), 2)}
      with self._summary_cache_lock:
        if self._summary_cache_epoch == epoch:
          self._summary_cache[source_key] = dict(result)
      return result

    if source_key:
      c_row = conn.execute(
        """
                SELECT
                    COUNT(*) AS creator_count,
                    COALESCE(SUM(work_count), 0) AS work_count,
                    COALESCE(SUM(media_count), 0) AS media_count,
                    COALESCE(SUM(photo_count), 0) AS photo_count,
                    COALESCE(SUM(video_count), 0) AS video_count,
                    COALESCE(SUM(total_bytes), 0) AS total_bytes
                FROM creators
                WHERE source = ? AND trashed_at = 0 AND (work_count > 0 OR folder_rel_path != '')
                """,
        (source_key,),
      ).fetchone()
      has_dup = conn.execute(
        """
                SELECT 1
                FROM works
                WHERE source = ? AND trashed_at = 0
                GROUP BY source, work_id
                HAVING COUNT(*) > 1
                LIMIT 1
                """,
        (source_key,),
      ).fetchone()
    else:
      c_row = conn.execute(
        """
                SELECT
                    COUNT(*) AS creator_count,
                    COALESCE(SUM(work_count), 0) AS work_count,
                    COALESCE(SUM(media_count), 0) AS media_count,
                    COALESCE(SUM(photo_count), 0) AS photo_count,
                    COALESCE(SUM(video_count), 0) AS video_count,
                    COALESCE(SUM(total_bytes), 0) AS total_bytes
                FROM creators
                WHERE trashed_at = 0 AND (work_count > 0 OR folder_rel_path != '')
                """
      ).fetchone()
      has_dup = conn.execute(
        """
                SELECT 1
                FROM works
                WHERE trashed_at = 0
                GROUP BY source, work_id
                HAVING COUNT(*) > 1
                LIMIT 1
                """
      ).fetchone()

    if has_dup is not None:
      if source_key:
        net_row = conn.execute(
          """
                    WITH ranked AS (
                        SELECT id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY source, work_id
                                   ORDER BY media_count DESC, id ASC
                               ) AS rn
                        FROM works
                        WHERE source = ? AND trashed_at = 0
                    ),
                    rep AS (
                        SELECT id FROM ranked WHERE rn = 1
                    )
                    SELECT
                        COUNT(DISTINCT rep.id) AS work_count,
                        COUNT(mf.id) AS media_count,
                        COALESCE(SUM(CASE WHEN mf.id IS NOT NULL AND mf.media_type != 'video' THEN 1 ELSE 0 END), 0) AS photo_count,
                        COALESCE(SUM(CASE WHEN mf.media_type = 'video' THEN 1 ELSE 0 END), 0) AS video_count,
                        COALESCE(SUM(mf.file_size), 0) AS total_bytes
                    FROM rep
                    LEFT JOIN media_files mf ON mf.work_id = rep.id
                    """,
          (source_key,),
        ).fetchone()
      else:
        net_row = conn.execute(
          """
                    WITH ranked AS (
                        SELECT id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY source, work_id
                                   ORDER BY media_count DESC, id ASC
                               ) AS rn
                        FROM works
                        WHERE trashed_at = 0
                    ),
                    rep AS (
                        SELECT id FROM ranked WHERE rn = 1
                    )
                    SELECT
                        COUNT(DISTINCT rep.id) AS work_count,
                        COUNT(mf.id) AS media_count,
                        COALESCE(SUM(CASE WHEN mf.id IS NOT NULL AND mf.media_type != 'video' THEN 1 ELSE 0 END), 0) AS photo_count,
                        COALESCE(SUM(CASE WHEN mf.media_type = 'video' THEN 1 ELSE 0 END), 0) AS video_count,
                        COALESCE(SUM(mf.file_size), 0) AS total_bytes
                    FROM rep
                    LEFT JOIN media_files mf ON mf.work_id = rep.id
                    """
        ).fetchone()
      work_count = int(net_row["work_count"] or 0)
      media_count = int(net_row["media_count"] or 0)
      photo_count = int(net_row["photo_count"] or 0)
      video_count = int(net_row["video_count"] or 0)
      total_bytes = int(net_row["total_bytes"] or 0)
    else:
      work_count = int(c_row["work_count"] or 0)
      media_count = int(c_row["media_count"] or 0)
      photo_count = int(c_row["photo_count"] or 0)
      video_count = int(c_row["video_count"] or 0)
      total_bytes = int(c_row["total_bytes"] or 0)

    tag_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM tags").fetchone()["cnt"]
    try:
      db_size = os.path.getsize(self.db_path)
    except OSError:
      db_size = 0
    result = {"creator_count": int(c_row["creator_count"] or 0), "work_count": work_count, "media_count": media_count,
      "photo_count": photo_count, "video_count": video_count, "total_bytes": total_bytes,
      "favorite_count": self.get_favorite_works_count(source=source_key),
      "trash_count": self.count_trash_items(source=source_key) + self._count_trash_folders_safe(source_key),
      "tag_count": int(tag_cnt or 0), "db_path": self.db_path, "db_size_bytes": db_size,
      "db_size_mb": round(db_size / (1024 * 1024), 2)}
    with self._summary_cache_lock:
      if self._summary_cache_epoch == epoch:
        self._summary_cache[source_key] = dict(result)
    return result

  def _count_trash_folders_safe(self, source: str | None = None) -> int:
    from .trash_folder_ops import count_trash_folders
    return count_trash_folders(self, source=source)

  def list_creators_tree(self) -> dict[str, list[dict[str, Any]]]:
    """按来源站点分组返回所有画师/收藏夹目录，用于左侧『所有画师』两级下拉树。"""
    conn = self._get_conn()
    use_favcat_order = self._capabilities is None or self._capabilities.gallery_order_by_favcat
    allowed = getattr(self, "_allowed_ratings", None)
    if allowed is not None:
      order_clause = (
        "c.source ASC, CASE WHEN c.favcat >= 0 THEN c.favcat ELSE 999999 END ASC, c.display_name COLLATE NOCASE ASC"
        if use_favcat_order
        else "c.source ASC, c.display_name COLLATE NOCASE ASC"
      )
      rf_join, rf_where = rating_filter_join_and_where(allowed, "w.id")
      rf_and = f" AND {rf_where}" if rf_where else ""
      rows = conn.execute(
        f"""
                WITH rf_stats AS (
                    SELECT w.creator_id,
                           COUNT(DISTINCT w.id) AS work_count,
                           COUNT(mf.id) AS media_count,
                           COALESCE(SUM(CASE WHEN mf.id IS NOT NULL AND mf.media_type != 'video' THEN 1 ELSE 0 END), 0) AS photo_count,
                           COALESCE(SUM(CASE WHEN mf.media_type = 'video' THEN 1 ELSE 0 END), 0) AS video_count,
                           COALESCE(SUM(mf.file_size), 0) AS total_bytes
                    FROM works w
                    {rf_join}
                    LEFT JOIN media_files mf ON mf.work_id = w.id
                    WHERE w.trashed_at = 0{rf_and}
                    GROUP BY w.creator_id
                )
                SELECT c.id, c.source, c.external_id, c.handle, c.display_name, c.avatar_url, c.avatar_rel_path,
                       ts.work_count, ts.media_count, ts.photo_count, ts.video_count, ts.total_bytes,
                       c.folder_rel_path,
                       c.group_name, c.group_type, c.favcat, c.favcat_name, c.updated_at
                FROM creators c
                JOIN rf_stats ts ON ts.creator_id = c.id
                WHERE c.trashed_at = 0
                ORDER BY {order_clause}
                """
      ).fetchall()
    else:
      order_clause = (
        "source ASC, CASE WHEN favcat >= 0 THEN favcat ELSE 999999 END ASC, display_name COLLATE NOCASE ASC"
        if use_favcat_order
        else "source ASC, display_name COLLATE NOCASE ASC"
      )
      rows = conn.execute(
        f"""
                SELECT id, source, external_id, handle, display_name, avatar_url, avatar_rel_path,
                       work_count, media_count, photo_count, video_count, total_bytes,
                       folder_rel_path,
                       group_name, group_type, favcat, favcat_name, updated_at
                FROM creators
                WHERE trashed_at = 0 AND (work_count > 0 OR folder_rel_path != '')
                ORDER BY {order_clause}
                """
      ).fetchall()
    grouped: dict[str, list[dict[str, Any]]] = {}
    cur_root = self.get_library_root()
    for r in rows:
      item = dict(r)
      item["library_root"] = cur_root
      grouped.setdefault(item["source"], []).append(item)
    return grouped

  def get_creator_detail(self, creator_id: int) -> dict[str, Any] | None:
    conn = self._get_conn()
    r = conn.execute("SELECT * FROM creators WHERE id = ? AND trashed_at = 0", (creator_id,)).fetchone()
    if r is None:
      return None
    d = dict(r)
    allowed = getattr(self, "_allowed_ratings", None)
    if allowed is not None:
      rf_join, rf_where = rating_filter_join_and_where(allowed, "w.id")
      rf_and = f" AND {rf_where}" if rf_where else ""
      st = conn.execute(
        f"""
                SELECT COUNT(DISTINCT w.id) AS work_count,
                       COUNT(mf.id) AS media_count,
                       COALESCE(SUM(CASE WHEN mf.id IS NOT NULL AND mf.media_type != 'video' THEN 1 ELSE 0 END), 0) AS photo_count,
                       COALESCE(SUM(CASE WHEN mf.media_type = 'video' THEN 1 ELSE 0 END), 0) AS video_count,
                       COALESCE(SUM(mf.file_size), 0) AS total_bytes
                FROM works w
                {rf_join}
                LEFT JOIN media_files mf ON mf.work_id = w.id
                WHERE w.creator_id = ? AND w.trashed_at = 0{rf_and}
                """,
        (creator_id,),
      ).fetchone()
      if not st or int(st["work_count"] or 0) <= 0:
        return None
      d["work_count"] = int(st["work_count"] or 0)
      d["media_count"] = int(st["media_count"] or 0)
      d["photo_count"] = int(st["photo_count"] or 0)
      d["video_count"] = int(st["video_count"] or 0)
      d["total_bytes"] = int(st["total_bytes"] or 0)
    try:
      d["external_urls"] = json.loads(d.get("external_urls_json") or "[]")
    except Exception:
      d["external_urls"] = []
    resolved_root = self.get_library_root()
    d["library_root"] = resolved_root
    d["full_folder_path"] = (
      os.path.normpath(self._join_library_path(d["folder_rel_path"])) if d.get("folder_rel_path") else "")
    # 找一张首图供无官方头像时的兜底头像生成
    rf_img_clause = rating_filter_exists_clause(allowed, "w.id")
    rf_img_sql = f" AND {rf_img_clause}" if rf_img_clause else ""
    first_img = conn.execute(
      f"""
            SELECT w.cover_rel_path FROM works w
            WHERE w.creator_id = ? AND w.trashed_at = 0 AND w.cover_type != 'video' AND w.cover_rel_path != ''{rf_img_sql}
            ORDER BY w.published_at DESC LIMIT 1
            """,
      (creator_id,),
    ).fetchone()
    if first_img:
      d["fallback_avatar_media"] = self._join_library_path(first_img["cover_rel_path"])
    else:
      d["fallback_avatar_media"] = None
    return d

  def query_gallery_creators(self, *, offset: int = 0, limit: int = 30, search: str = "", sort_by: str = "works_desc",
    source: str | None = None, fetch_previews: bool = True, preview_limit: int = 4,
    creator_ids: list[int] | None = None, include_virtual_authors: bool = False) -> dict[str, Any]:
    """
        图库查询：返回分页创作者/文件夹列表，并按 preview_limit（1..12，默认 4）批量挂载最新预览作品。
        开启 include_virtual_authors 且提供 search 时，合并仅存在于 works.author_* 的无本地文件夹原作者。
        """
    safe_offset = max(0, int(offset))
    safe_limit = max(1, min(10000, int(limit)))
    safe_preview_limit = max(1, min(12, int(preview_limit or 4)))
    sort_by = normalize_gallery_sort_by(sort_by)
    conn = self._get_conn()
    allowed = getattr(self, "_allowed_ratings", None)
    filtered = allowed is not None
    where_clauses = ["c.trashed_at = 0"] if filtered else ["c.trashed_at = 0", "(c.work_count > 0 OR c.folder_rel_path != '')"]
    params: list[Any] = []
    if source:
      where_clauses.append("c.source = ?")
      params.append(source)
    if creator_ids is not None:
      ids = list(dict.fromkeys(int(x) for x in creator_ids if int(x) > 0))
      if not ids:
        return {"total": 0, "offset": safe_offset, "limit": safe_limit, "items": []}
      where_clauses.append(f"c.id IN ({','.join('?' * len(ids))})")
      params.extend(ids)
    q = (search or "").strip()
    if q:
      like_q = f"%{q.lstrip('@')}%"
      where_clauses.append("(c.display_name LIKE ? OR c.handle LIKE ? OR c.bio LIKE ? OR c.group_name LIKE ?)")
      params.extend([like_q, like_q, like_q, like_q])

    where_sql = " AND ".join(where_clauses) if where_clauses else "1 = 1"

    if filtered:
      rf_join, rf_where = rating_filter_join_and_where(allowed, "w.id")
      rf_and = f" AND {rf_where}" if rf_where else ""
      rf_src_sql = " AND w.source = ?" if source else ""
      rf_params = [source] if source else []
      rf_cte = f"""
            WITH rf_stats AS (
                SELECT w.creator_id,
                       COUNT(DISTINCT w.id) AS work_count,
                       COUNT(mf.id) AS media_count,
                       COALESCE(SUM(CASE WHEN mf.id IS NOT NULL AND mf.media_type != 'video' THEN 1 ELSE 0 END), 0) AS photo_count,
                       COALESCE(SUM(CASE WHEN mf.media_type = 'video' THEN 1 ELSE 0 END), 0) AS video_count,
                       COALESCE(SUM(mf.file_size), 0) AS total_bytes,
                       COALESCE(MAX(w.published_at), 0) AS latest_published_at,
                       COALESCE(MAX(w.crawled_at), 0) AS latest_crawled_at,
                       COALESCE(MAX(w.crawled_at), 0) AS latest_updated_at
                FROM works w
                {rf_join}
                LEFT JOIN media_files mf ON mf.work_id = w.id
                WHERE w.trashed_at = 0{rf_src_sql}{rf_and}
                GROUP BY w.creator_id
            )
            """
      order_sql = {
        "published_desc": "ts.latest_published_at DESC, ts.work_count DESC, c.display_name COLLATE NOCASE ASC",
        "crawled_desc": "ts.latest_crawled_at DESC, ts.work_count DESC, c.display_name COLLATE NOCASE ASC",
        "works_desc": "ts.work_count DESC, c.display_name COLLATE NOCASE ASC",
        "name_asc": "c.display_name COLLATE NOCASE ASC"}.get(sort_by, "ts.work_count DESC, c.display_name COLLATE NOCASE ASC")
      total = conn.execute(
        f"{rf_cte} SELECT COUNT(*) AS cnt FROM creators c JOIN rf_stats ts ON ts.creator_id = c.id WHERE {where_sql}",
        [*rf_params, *params]).fetchone()["cnt"]
      c_rows = conn.execute(
        f"""
                {rf_cte}
                SELECT c.*,
                       ts.work_count AS _rf_work_count,
                       ts.media_count AS _rf_media_count,
                       ts.photo_count AS _rf_photo_count,
                       ts.video_count AS _rf_video_count,
                       ts.total_bytes AS _rf_total_bytes,
                       ts.latest_published_at AS _rf_latest_published_at,
                       ts.latest_crawled_at AS _rf_latest_crawled_at,
                       ts.latest_updated_at AS latest_updated_at
                FROM creators c
                JOIN rf_stats ts ON ts.creator_id = c.id
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
        [*rf_params, *params, safe_limit, safe_offset],
      ).fetchall()
    else:
      order_sql = {"published_desc": "c.latest_published_at DESC, c.work_count DESC, c.display_name COLLATE NOCASE ASC",
        "crawled_desc": "c.latest_crawled_at DESC, c.work_count DESC, c.display_name COLLATE NOCASE ASC",
        "works_desc": "c.work_count DESC, c.display_name COLLATE NOCASE ASC",
        "name_asc": "c.display_name COLLATE NOCASE ASC"}.get(sort_by, "c.work_count DESC, c.display_name COLLATE NOCASE ASC")

      total = conn.execute(f"SELECT COUNT(*) AS cnt FROM creators c WHERE {where_sql}", params).fetchone()["cnt"]

      c_rows = conn.execute(
        f"SELECT c.*, c.latest_crawled_at AS latest_updated_at FROM creators c WHERE {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
        [*params, safe_limit, safe_offset]).fetchall()

    items = []
    cur_root = self.get_library_root()
    for r in c_rows:
      cd = dict(r)
      if filtered:
        cd["work_count"] = int(cd.pop("_rf_work_count", 0) or 0)
        cd["media_count"] = int(cd.pop("_rf_media_count", 0) or 0)
        cd["photo_count"] = int(cd.pop("_rf_photo_count", 0) or 0)
        cd["video_count"] = int(cd.pop("_rf_video_count", 0) or 0)
        cd["total_bytes"] = int(cd.pop("_rf_total_bytes", 0) or 0)
        cd["latest_published_at"] = int(cd.pop("_rf_latest_published_at", 0) or 0)
        cd["latest_crawled_at"] = int(cd.pop("_rf_latest_crawled_at", 0) or 0)
      cd["library_root"] = cur_root
      try:
        cd["external_urls"] = json.loads(cd.get("external_urls_json") or "[]")
      except Exception:
        cd["external_urls"] = []
      cd["preview_works"] = []
      items.append(cd)

    if include_virtual_authors and q and creator_ids is None:
      # 重新拉取全部命中真实创作者（通常几十条以内），再合并虚拟作者并统一排序/切片
      all_real_res = self.query_gallery_creators(offset=0, limit=10000, search=q, sort_by=sort_by, source=source,
        fetch_previews=False, preview_limit=safe_preview_limit, include_virtual_authors=False)
      real_items: list[dict[str, Any]] = list(all_real_res.get("items") or [])
      matched_real_handles: set[tuple[str, str]] = {
        (str(it.get("source") or "").strip().lower(), str(it.get("handle") or "").strip().lower())
        for it in real_items if it.get("handle")
      }
      real_src_sql = " AND LOWER(source) = ?" if source else ""
      real_src_params = [source.strip().lower()] if source else []
      real_handle_to_id: dict[tuple[str, str], int] = {
        (str(rr["source"] or "").strip().lower(), str(rr["handle"] or "").strip().lower()): int(rr["id"])
        for rr in conn.execute(
          f"SELECT id, source, handle FROM creators WHERE trashed_at = 0 AND (work_count > 0 OR folder_rel_path != '') AND handle != ''{real_src_sql}",
          real_src_params,
        ).fetchall()
      }
      virtual_items, extra_real_ids = find_virtual_authors(conn, search=q, source=source, library_root=cur_root,
        exclude_handles=matched_real_handles, real_handle_to_id=real_handle_to_id, allowed_ratings=allowed)
      if extra_real_ids:
        existing_real_ids = {int(it["id"]) for it in real_items}
        missing_ids = [rid for rid in extra_real_ids if rid not in existing_real_ids]
        if missing_ids:
          extra_res = self.query_gallery_creators(offset=0, limit=len(missing_ids), sort_by=sort_by, source=source,
            fetch_previews=False, preview_limit=safe_preview_limit, creator_ids=missing_ids)
          real_items.extend(extra_res.get("items") or [])
      for it in real_items:
        it.setdefault("has_folder", bool(str(it.get("folder_rel_path") or "").strip()))
        it.setdefault("is_virtual", False)
      merged = sort_creator_items([*real_items, *virtual_items], sort_by)
      merged_total = len(merged)
      sliced = merged[safe_offset : safe_offset + safe_limit]
      if fetch_previews and sliced:
        real_slice = [it for it in sliced if not it.get("is_virtual")]
        virtual_slice = [it for it in sliced if it.get("is_virtual")]
        if real_slice:
          self.attach_gallery_previews(real_slice, per_creator=safe_preview_limit)
        if virtual_slice:
          attach_virtual_author_previews(conn, virtual_slice, per_creator=safe_preview_limit, allowed_ratings=allowed)
      return {"total": merged_total, "offset": safe_offset, "limit": safe_limit, "items": sliced}

    if fetch_previews and items:
      self.attach_gallery_previews(items, per_creator=safe_preview_limit)

    return {"total": int(total), "offset": safe_offset, "limit": safe_limit, "items": items}

  def query_creators_by_handles(self, *, source: str, handles: list[str] | None = None,
    preview_limit: int = 6) -> dict[str, dict[str, Any]]:
    """
        按目标名单（handle / external_id 或 EHentai favcat 0..9）精准查询创作者摘要与预览作品，
        专供插件目标列表与 EHentai 收藏夹等高图库行使用（不受 /api/gallery 分页截断影响）。
        """
    src = str(source or "").strip().lower()
    if not src:
      return {}
    conn = self._get_conn()
    caps = self.get_capabilities(src)
    allowed = getattr(self, "_allowed_ratings", None)
    filtered = allowed is not None
    if filtered:
      rf_join, rf_where = rating_filter_join_and_where(allowed, "w.id")
      rf_and = f" AND {rf_where}" if rf_where else ""
      rf_cte = f"""
            WITH rf_stats AS (
                SELECT w.creator_id,
                       COUNT(DISTINCT w.id) AS work_count,
                       COUNT(mf.id) AS media_count,
                       COALESCE(SUM(CASE WHEN mf.id IS NOT NULL AND mf.media_type != 'video' THEN 1 ELSE 0 END), 0) AS photo_count,
                       COALESCE(SUM(CASE WHEN mf.media_type = 'video' THEN 1 ELSE 0 END), 0) AS video_count,
                       COALESCE(SUM(mf.file_size), 0) AS total_bytes,
                       COALESCE(MAX(w.published_at), 0) AS latest_published_at,
                       COALESCE(MAX(w.crawled_at), 0) AS latest_crawled_at,
                       COALESCE(MAX(w.crawled_at), 0) AS latest_updated_at
                FROM works w
                {rf_join}
                LEFT JOIN media_files mf ON mf.work_id = w.id
                WHERE w.trashed_at = 0 AND w.source = ?{rf_and}
                GROUP BY w.creator_id
            )
            """
      select_head = f"""
            {rf_cte}
            SELECT c.*,
                   ts.work_count AS _rf_work_count,
                   ts.media_count AS _rf_media_count,
                   ts.photo_count AS _rf_photo_count,
                   ts.video_count AS _rf_video_count,
                   ts.total_bytes AS _rf_total_bytes,
                   ts.latest_published_at AS _rf_latest_published_at,
                   ts.latest_crawled_at AS _rf_latest_crawled_at,
                   ts.latest_updated_at AS latest_updated_at
            FROM creators c
            JOIN rf_stats ts ON ts.creator_id = c.id
            """
      head_params: list[Any] = [src]
    else:
      select_head = "SELECT c.*, c.latest_crawled_at AS latest_updated_at FROM creators c"
      head_params = []

    if caps.gallery_order_by_favcat and not handles:
      c_rows = conn.execute(
        f"""
                {select_head}
                WHERE c.source = ? AND c.trashed_at = 0 AND c.favcat >= 0
                ORDER BY c.favcat ASC
                """,
        [*head_params, src],
      ).fetchall()
    elif caps.match_favorites_by_folder and not handles:
      c_rows = conn.execute(
        f"""
                {select_head}
                WHERE c.source = ? AND c.trashed_at = 0
                  AND (
                      c.group_type = 'favorites'
                      OR LOWER(c.handle) = 'favorites'
                      OR LOWER(c.handle) LIKE 'favorites_%'
                  )
                ORDER BY CASE WHEN LOWER(c.handle) = 'favorites' THEN 1 ELSE 0 END ASC,
                         c.display_name COLLATE NOCASE ASC
                """,
        [*head_params, src],
      ).fetchall()
    else:
      raw_list = [str(h).strip() for h in (handles or []) if str(h).strip()]
      if not raw_list:
        return {}
      lower_list = list(dict.fromkeys(h.lstrip("@").lower() for h in raw_list if h.lstrip("@")))
      ext_list = list(dict.fromkeys(h.lstrip("@") for h in raw_list if h.lstrip("@")))
      if not lower_list:
        return {}
      c_rows = conn.execute(
        f"""
                {select_head}
                WHERE c.source = ? AND c.trashed_at = 0
                  AND (
                      LOWER(c.handle) IN (SELECT value FROM json_each(?))
                      OR (c.external_id != '' AND c.external_id IN (SELECT value FROM json_each(?)))
                  )
                """,
        [*head_params, src, json.dumps(lower_list), json.dumps(ext_list)],
      ).fetchall()

    items: list[dict[str, Any]] = []
    cur_root = self.get_library_root()
    for r in c_rows:
      cd = dict(r)
      if filtered:
        cd["work_count"] = int(cd.pop("_rf_work_count", 0) or 0)
        cd["media_count"] = int(cd.pop("_rf_media_count", 0) or 0)
        cd["photo_count"] = int(cd.pop("_rf_photo_count", 0) or 0)
        cd["video_count"] = int(cd.pop("_rf_video_count", 0) or 0)
        cd["total_bytes"] = int(cd.pop("_rf_total_bytes", 0) or 0)
        cd["latest_published_at"] = int(cd.pop("_rf_latest_published_at", 0) or 0)
        cd["latest_crawled_at"] = int(cd.pop("_rf_latest_crawled_at", 0) or 0)
      cd["library_root"] = cur_root
      try:
        cd["external_urls"] = json.loads(cd.get("external_urls_json") or "[]")
      except Exception:
        cd["external_urls"] = []
      cd["preview_works"] = []
      items.append(cd)

    if items:
      self.attach_gallery_previews(items, per_creator=preview_limit)

    by_key: dict[str, dict[str, Any]] = {}
    for cd in items:
      h_key = str(cd.get("handle") or "").strip().lower()
      if h_key:
        by_key[h_key] = cd
      ext_key = str(cd.get("external_id") or "").strip().lower()
      if ext_key and ext_key not in by_key:
        by_key[ext_key] = cd
      if caps.gallery_order_by_favcat and cd.get("favcat") is not None and int(cd["favcat"]) >= 0:
        by_key[f"favcat_{int(cd['favcat'])}"] = cd
    return by_key
