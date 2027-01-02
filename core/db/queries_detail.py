"""单作品详情查询、媒体路径 LRU 解析、删除与元数据补丁 (core/db/queries_detail.py)。"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from ..media_probe import classify_media_ext, probe_media_file
from ..tag_dict import default_tag_dict
from .ai_detail_enrich import attach_work_ai_detail
from .move_fs import _cleanup_empty_work_dirs
from .queries_audio import (has_companion_audio, is_path_within_root, remove_work_disk_files, resolve_audio_from_row,
  resolve_trashed_folder_audio_path)
from .sidecars import (extract_sidecar_cover_override, extract_sidecar_rel_path, merge_stats_extra,
  remove_work_video_sidecars, resolve_sidecar_abs_path, sanitize_stats_extra)
from .trash_folder_queries import (get_trashed_folder_record_for_work, remap_path_if_exists)
from .trash_ops import get_trash_info_for_work
from .rating_filter import is_rating_allowed

class _WorkDetailMixin:
  def get_work_detail(self, work_row_id: int, *,
    ai_thresholds: dict[str, float] | None = None) -> dict[str, Any] | None:
    """
        Screen 4『主内容区内嵌大图详情模式』完整无损元数据查询。
        """
    allowed_snap = getattr(self, "_allowed_ratings", None)
    if allowed_snap is not None and not allowed_snap:
      return None
    conn = self._get_conn()
    rf_join = "LEFT JOIN work_ai_summary was ON was.work_id = w.id" if allowed_snap is not None else ""
    rf_col = ",\n                   was.rating_level AS _rf_rating_level" if allowed_snap is not None else ""
    row = conn.execute(
      f"""
            SELECT w.*,
                   c.handle AS creator_handle,
                   c.display_name AS creator_display_name,
                   c.external_id AS creator_external_id,
                   c.avatar_url AS creator_avatar_url,
                   c.avatar_rel_path AS creator_avatar_rel_path,
                   c.folder_rel_path AS creator_folder_rel_path,
                   c.group_name AS creator_group_name,
                   c.group_type AS creator_group_type,
                   c.favcat AS creator_favcat,
                   c.favcat_name AS creator_favcat_name{rf_col}
            FROM works w
            JOIN creators c ON c.id = w.creator_id
            {rf_join}
            WHERE w.id = ?
            """,
      (work_row_id,),
    ).fetchone()
    if row is None:
      return None
    if allowed_snap is not None and not is_rating_allowed(row["_rf_rating_level"], allowed_snap):
      return None

    d = dict(row)
    d.pop("_rf_rating_level", None)
    d["creator_library_root"] = self.get_library_root()
    d["is_favorite"] = bool(d["is_favorite"])
    d["is_retweet"] = bool(d["is_retweet"])
    d["is_sensitive"] = bool(d["is_sensitive"])
    try:
      d["expanded_urls"] = json.loads(d.get("expanded_urls_json") or "[]")
    except Exception:
      d["expanded_urls"] = []
    try:
      d["extra_metadata"] = json.loads(d.get("extra_metadata_json") or "{}")
    except Exception:
      d["extra_metadata"] = {}
    d["has_audio"] = has_companion_audio(d["extra_metadata"])
    d["trashed_at"] = int(d.get("trashed_at") or 0)
    d["trash_info"] = get_trash_info_for_work(conn, work_row_id) if d["trashed_at"] > 0 else None
    trash_folder_rec = (
      get_trashed_folder_record_for_work(conn, work_row_id)
      if d["trashed_at"] > 0 and d["trash_info"] is None
      else None
    )
    d["trash_folder_info"] = (
      {"folder_id": trash_folder_rec["folder_id"], "display_name": trash_folder_rec["display_name"],
        "trashed_at": trash_folder_rec["trashed_at"], "expires_at": trash_folder_rec["expires_at"],
        "remaining_days": trash_folder_rec["remaining_days"]}
      if trash_folder_rec is not None
      else None
    )

    # 读取全部标签（优先关联表，回退 tags_json）
    t_rows = conn.execute(
      """
            SELECT tg.id, tg.name, tg.translated_name, tg.namespace
            FROM work_tags wt
            JOIN tags tg ON tg.id = wt.tag_id
            WHERE wt.work_id = ?
            ORDER BY tg.id ASC
            """,
      (work_row_id,),
    ).fetchall()
    if t_rows:
      d["tags"] = [dict(tr) for tr in t_rows]
    else:
      try:
        d["tags"] = json.loads(d.get("tags_json") or "[]")
      except Exception:
        d["tags"] = []

    tdict = default_tag_dict()
    for tg in d["tags"]:
      if isinstance(tg, dict) and not str(tg.get("translated_name") or "").strip():
        enriched_tr = tdict.format_translated_name(str(tg.get("name") or ""))
        if enriched_tr:
          tg["translated_name"] = enriched_tr

    # 读取该作品包含的全部媒体文件 (0, 1, 2...)
    m_rows = conn.execute(
      """
            SELECT id, media_index, rel_path, original_url,
                   media_type, width, height, duration_ms, bitrate, file_size, alt_text
            FROM media_files
            WHERE work_id = ?
            ORDER BY media_index ASC
            """,
      (work_row_id,),
    ).fetchall()
    medias: list[dict[str, Any]] = []
    media_updates: list[tuple[str, int, int, int, int, int]] = []
    upgraded_to_video = False
    for mr in m_rows:
      md = dict(mr)
      full_p = self._join_library_path(md["rel_path"])
      if (trash_folder_rec is not None and trash_folder_rec["trashed_rel_path"] and not os.path.isfile(full_p)):
        mapped_full = remap_path_if_exists(md["rel_path"], trash_folder_rec["folder_rel_path"],
          trash_folder_rec["trashed_rel_path"], library_root=d["creator_library_root"], check_fn=os.path.isfile)
        if mapped_full:
          full_p = mapped_full
      md["full_path"] = full_p
      # 若该媒体尚未探测真实宽高或视频时长，在打开大图详情页时即时探测并写回数据库，彻底杜绝 0 × 0 与 0:00
      if (
        int(md["width"] or 0) <= 0
        or int(md["height"] or 0) <= 0
        or (md["media_type"] == "video" and int(md["duration_ms"] or 0) <= 0)
        or (md["media_type"] != "video" and classify_media_ext(full_p) == "video")
      ) and os.path.isfile(full_p):
        old_type = str(md["media_type"] or "")
        old_w = int(md["width"] or 0)
        old_h = int(md["height"] or 0)
        old_dur = int(md["duration_ms"] or 0)
        old_br = int(md["bitrate"] or 0)
        pr = probe_media_file(full_p, old_type, int(md["file_size"] or 0) or None)
        eff_type = (
          "video" if (pr.media_type == "video" or old_type == "video") else (pr.media_type or old_type or "image"))
        eff_w = old_w if (old_w > 0 and old_w != 1000) else pr.width
        eff_h = old_h if (old_h > 0 and old_h != 1000) else pr.height
        eff_dur = old_dur if old_dur > 0 else pr.duration_ms
        eff_br = old_br if old_br > 0 else pr.bitrate
        if old_type != "video" and eff_type == "video":
          upgraded_to_video = True
        md["media_type"] = eff_type
        md["width"] = eff_w
        md["height"] = eff_h
        md["duration_ms"] = eff_dur
        md["bitrate"] = eff_br
        media_updates.append((eff_type, eff_w, eff_h, eff_dur, eff_br, int(md["id"])))
      medias.append(md)

    if media_updates:
      did_update = False
      with self._write_lock:
        wconn = self._get_conn()
        wconn.execute("BEGIN IMMEDIATE;")
        try:
          wconn.executemany(
            """
                        UPDATE media_files
                        SET media_type = CASE WHEN media_type = 'video' THEN 'video' ELSE ? END,
                            width = CASE WHEN width <= 0 OR width = 1000 THEN ? ELSE width END,
                            height = CASE WHEN height <= 0 OR height = 1000 THEN ? ELSE height END,
                            duration_ms = CASE WHEN duration_ms <= 0 THEN ? ELSE duration_ms END,
                            bitrate = CASE WHEN bitrate <= 0 THEN ? ELSE bitrate END
                        WHERE id = ?
                        """,
            media_updates,
          )
          self._refresh_work_cover_and_counts(wconn, work_row_id)
          if upgraded_to_video and d.get("creator_id") is not None:
            self._refresh_creator_stats(wconn, int(d["creator_id"]))
          refreshed = wconn.execute(
            "SELECT cover_type, has_video, cover_width, cover_height, cover_duration_ms FROM works WHERE id = ?",
            (work_row_id,)).fetchone()
          wconn.commit()
          did_update = True
          if refreshed is not None:
            for col in ("cover_type", "has_video", "cover_width", "cover_height", "cover_duration_ms"):
              d[col] = refreshed[col]
        except Exception:
          wconn.rollback()
      if did_update:
        self._invalidate_media_path_cache(work_row_id)

    d["media_files"] = medias
    attach_work_ai_detail(self, conn, work_row_id, d, ai_thresholds=ai_thresholds)
    if self.get_capabilities(d.get("source")).work_as_folder:
      from .move_fs import resolve_work_folder_rel

      work_folder_rel = resolve_work_folder_rel([str(m.get("rel_path") or "") for m in medias],
        str(d.get("cover_rel_path") or ""), str(d.get("creator_folder_rel_path") or ""))
      if work_folder_rel:
        full_fp = self._join_library_path(work_folder_rel)
        if (trash_folder_rec is not None and trash_folder_rec["trashed_rel_path"] and not os.path.isdir(full_fp)):
          mapped_dir = remap_path_if_exists(work_folder_rel, trash_folder_rec["folder_rel_path"],
            trash_folder_rec["trashed_rel_path"], library_root=d["creator_library_root"], check_fn=os.path.isdir)
          if mapped_dir:
            full_fp = mapped_dir
        d["full_folder_path"] = full_fp
    from .series_ops import get_work_series_info
    from .virtual_authors import resolve_creator_id_for_author
    d["series"] = get_work_series_info(self, work_row_id)
    d["author_creator_id"] = resolve_creator_id_for_author(
      conn,
      source=str(d.get("source") or ""),
      author_handle=str(d.get("author_handle") or ""),
      author_external_id=str(d.get("author_external_id") or ""),
    )
    return d

  def _invalidate_media_path_cache(self, work_row_id: int | None = None) -> None:
    cache = getattr(self, "_media_path_cache", None)
    lock = getattr(self, "_media_cache_lock", None)
    if cache is None or lock is None:
      return
    with lock:
      if work_row_id is None:
        cache.clear()
      else:
        stale = [k for k in cache if k[0] == work_row_id]
        for k in stale:
          cache.pop(k, None)

  def resolve_media_path_by_work(self, work_row_id: int, media_index: int = 0) -> dict[str, Any] | None:
    cache = getattr(self, "_media_path_cache", None)
    lock = getattr(self, "_media_cache_lock", None)
    cache_key = (int(work_row_id), int(media_index))
    allowed_snap = getattr(self, "_allowed_ratings", None)
    if allowed_snap is not None and not allowed_snap:
      return None
    if cache is not None and lock is not None:
      with lock:
        hit = cache.get(cache_key)
        if hit is not None:
          cache.move_to_end(cache_key)
          return dict(hit)

    conn = self._get_conn()
    rf_join = "LEFT JOIN work_ai_summary was ON was.work_id = mf.work_id" if allowed_snap is not None else ""
    rf_col = ", was.rating_level AS _rf_rating_level" if allowed_snap is not None else ""
    row = conn.execute(
      f"""
            SELECT mf.id, mf.work_id, mf.rel_path, mf.media_type,
                   mf.width, mf.height, mf.duration_ms, mf.bitrate, mf.file_size, mf.file_mtime{rf_col}
            FROM media_files mf
            {rf_join}
            WHERE mf.work_id = ? AND mf.media_index = ?
            """,
      (work_row_id, media_index),
    ).fetchone()
    if row is None and media_index != 0:
      row = conn.execute(
        f"""
                SELECT mf.id, mf.work_id, mf.rel_path, mf.media_type,
                       mf.width, mf.height, mf.duration_ms, mf.bitrate, mf.file_size, mf.file_mtime{rf_col}
                FROM media_files mf
                {rf_join}
                WHERE mf.work_id = ?
                ORDER BY mf.media_index ASC LIMIT 1
                """,
        (work_row_id,),
      ).fetchone()
    if row is None:
      return None
    if allowed_snap is not None and not is_rating_allowed(row["_rf_rating_level"], allowed_snap):
      return None
    full_path = self._join_library_path(row["rel_path"])
    old_w = int(row["width"] or 0)
    old_h = int(row["height"] or 0)
    old_type = str(row["media_type"] or "")
    old_dur = int(row["duration_ms"] or 0)
    old_br = int(row["bitrate"] or 0)
    w_val = old_w
    h_val = old_h
    m_type = old_type
    f_size = int(row["file_size"] or 0)
    f_mtime = int(row["file_mtime"] or 0)
    db_ok = True
    if (
      w_val <= 0
      or h_val <= 0
      or (m_type == "video" and old_dur <= 0)
      or (m_type != "video" and classify_media_ext(full_path) == "video")
    ) and os.path.isfile(full_path):
      pr = probe_media_file(full_path, old_type, f_size or None)
      eff_type = (
        "video" if (pr.media_type == "video" or old_type == "video") else (pr.media_type or old_type or "image"))
      eff_w = old_w if (old_w > 0 and old_w != 1000) else pr.width
      eff_h = old_h if (old_h > 0 and old_h != 1000) else pr.height
      eff_dur = old_dur if old_dur > 0 else pr.duration_ms
      eff_br = old_br if old_br > 0 else pr.bitrate
      upgraded_to_video = old_type != "video" and eff_type == "video"
      w_val, h_val, m_type = eff_w, eff_h, eff_type
      with self._write_lock:
        wconn = self._get_conn()
        try:
          wconn.execute(
            """
                        UPDATE media_files
                        SET media_type = CASE WHEN media_type = 'video' THEN 'video' ELSE ? END,
                            width = CASE WHEN width <= 0 OR width = 1000 THEN ? ELSE width END,
                            height = CASE WHEN height <= 0 OR height = 1000 THEN ? ELSE height END,
                            duration_ms = CASE WHEN duration_ms <= 0 THEN ? ELSE duration_ms END,
                            bitrate = CASE WHEN bitrate <= 0 THEN ? ELSE bitrate END
                        WHERE id = ?
                        """,
            (eff_type, eff_w, eff_h, eff_dur, eff_br, int(row["id"])),
          )
          self._refresh_work_cover_and_counts(wconn, int(row["work_id"]))
          if upgraded_to_video:
            w_row = wconn.execute("SELECT creator_id FROM works WHERE id = ?", (int(row["work_id"]),)).fetchone()
            if w_row is not None and w_row["creator_id"] is not None:
              self._refresh_creator_stats(wconn, int(w_row["creator_id"]))
          wconn.commit()
        except Exception:
          wconn.rollback()
          db_ok = False
    result = {"id": int(row["id"]), "full_path": full_path, "media_type": m_type, "width": w_val, "height": h_val,
      "file_size": f_size, "file_mtime": f_mtime}
    if db_ok and cache is not None and lock is not None:
      with lock:
        if getattr(self, "_allowed_ratings", None) == allowed_snap:
          cache[cache_key] = result
          cache.move_to_end(cache_key)
          while len(cache) > 8192:
            cache.popitem(last=False)
    return dict(result)

  def resolve_audio_path_by_work(self, work_row_id: int) -> dict[str, Any] | None:
    """解析作品伴随音频的绝对路径（仅允许位于当前媒体库根目录内，优先本作品所属目录）。"""
    allowed_snap = getattr(self, "_allowed_ratings", None)
    if allowed_snap is not None and not allowed_snap:
      return None
    conn = self._get_conn()
    rf_join = "LEFT JOIN work_ai_summary was ON was.work_id = w.id" if allowed_snap is not None else ""
    rf_col = ", was.rating_level AS _rf_rating_level" if allowed_snap is not None else ""
    row = conn.execute(
      f"""
            SELECT w.id, w.source, w.work_id, w.extra_metadata_json,
                   c.folder_rel_path AS creator_folder_rel_path{rf_col}
            FROM works w
            JOIN creators c ON c.id = w.creator_id
            {rf_join}
            WHERE w.id = ?
            """,
      (work_row_id,),
    ).fetchone()
    if row is None:
      return None
    if allowed_snap is not None and not is_rating_allowed(row["_rf_rating_level"], allowed_snap):
      return None
    lib_root = self.get_library_root()
    audio_info = resolve_audio_from_row(row, library_root=lib_root, join_fn=self._join_library_path)
    if audio_info is not None and not os.path.isfile(audio_info["full_path"]):
      tf_row = conn.execute(
        """
                SELECT tf.folder_rel_path, tf.trashed_rel_path
                FROM works w
                JOIN creators c ON c.id = w.creator_id
                JOIN trash_folders tf ON tf.creator_id = c.id
                WHERE w.id = ? AND c.trashed_at > 0 AND tf.trashed_rel_path != ''
                LIMIT 1
                """,
        (work_row_id,),
      ).fetchone()
      if tf_row is not None:
        remapped = resolve_trashed_folder_audio_path(audio_info, folder_rel_path=str(tf_row["folder_rel_path"] or ""),
          trashed_rel_path=str(tf_row["trashed_rel_path"] or ""), library_root=lib_root)
        if remapped is not None:
          return remapped
    return audio_info

  def resolve_thumb_source_by_work(self, work_row_id: int, media_index: int = 0) -> dict[str, Any] | None:
    """解析缩略图源：第 0 项优先使用合法磁盘伴随封面，缺失且启用伴随资产时标记 sidecar_cover_missing。"""
    midx = int(media_index)
    info = self.resolve_media_path_by_work(work_row_id, midx)
    if midx != 0:
      return info
    allowed_snap = getattr(self, "_allowed_ratings", None)
    if allowed_snap is not None and not allowed_snap:
      return None
    conn = self._get_conn()
    rf_join = "LEFT JOIN work_ai_summary was ON was.work_id = w.id" if allowed_snap is not None else ""
    rf_col = ", was.rating_level AS _rf_rating_level" if allowed_snap is not None else ""
    row = conn.execute(
      f"""
      SELECT w.source, w.extra_metadata_json,
             tf.folder_rel_path AS tf_orig, tf.trashed_rel_path AS tf_trash{rf_col}
      FROM works w
      JOIN creators c ON c.id = w.creator_id
      LEFT JOIN trash_folders tf ON tf.creator_id = c.id AND c.trashed_at > 0 AND tf.trashed_rel_path != ''
      {rf_join}
      WHERE w.id = ?
      LIMIT 1
      """,
      (work_row_id,),
    ).fetchone()
    if row is None or (allowed_snap is not None and not is_rating_allowed(row["_rf_rating_level"], allowed_snap)):
      return None
    try:
      extra = json.loads(row["extra_metadata_json"] or "{}")
    except Exception:
      extra = {}
    cover = extract_sidecar_cover_override(extra, self.get_library_root(),
      folder_rel_path=str(row["tf_orig"] or ""), trash_folder_rel=str(row["tf_trash"] or ""))
    if cover is not None:
      return {**cover, "id": info["id"] if info is not None else int(work_row_id), "work_id": int(work_row_id)}
    if self.get_capabilities(row["source"]).supports_video_sidecars:
      if info is None:
        first_mf = conn.execute(
          "SELECT media_index FROM media_files WHERE work_id = ? ORDER BY media_index ASC LIMIT 1",
          (work_row_id,),
        ).fetchone()
        if first_mf is not None:
          info = self.resolve_media_path_by_work(work_row_id, int(first_mf["media_index"]))
      return {**info, "sidecar_cover_missing": True} if info is not None else None
    return info

  def resolve_sidecar_file_by_work(self, work_row_id: int, kind: str, *, media_index: int = 0,
    lan: str = "") -> dict[str, Any] | None:
    """解析弹幕/字幕/评论伴随文件绝对路径（含分级过滤、路径穿越校验与回收站重映射）。"""
    allowed_snap = getattr(self, "_allowed_ratings", None)
    if allowed_snap is not None and not allowed_snap:
      return None
    conn = self._get_conn()
    rf_join = "LEFT JOIN work_ai_summary was ON was.work_id = w.id" if allowed_snap is not None else ""
    rf_col = ", was.rating_level AS _rf_rating_level" if allowed_snap is not None else ""
    row = conn.execute(
      f"""
      SELECT w.source, w.work_id, w.extra_metadata_json,
             tf.folder_rel_path AS tf_orig, tf.trashed_rel_path AS tf_trash{rf_col}
      FROM works w
      JOIN creators c ON c.id = w.creator_id
      LEFT JOIN trash_folders tf ON tf.creator_id = c.id AND c.trashed_at > 0 AND tf.trashed_rel_path != ''
      {rf_join}
      WHERE w.id = ?
      LIMIT 1
      """,
      (work_row_id,),
    ).fetchone()
    if row is None or (allowed_snap is not None and not is_rating_allowed(row["_rf_rating_level"], allowed_snap)):
      return None
    try:
      extra = json.loads(row["extra_metadata_json"] or "{}")
    except Exception:
      extra = {}
    rel_raw = extract_sidecar_rel_path(extra, kind, media_index=media_index, lan=lan)
    lib_root = self.get_library_root()
    full_path = resolve_sidecar_abs_path(lib_root, rel_raw,
      folder_rel_path=str(row["tf_orig"] or ""), trash_folder_rel=str(row["tf_trash"] or ""))
    if full_path is None:
      return None
    eff_rel = os.path.relpath(full_path, os.path.abspath(lib_root)).replace("\\", "/")
    return {"full_path": full_path, "rel_path": eff_rel, "work_id": str(row["work_id"]), "source": str(row["source"])}

  def _remove_work_disk_files(self, detail: dict[str, Any]) -> tuple[int, set[str]]:
    lib_root = self.get_library_root()
    removed, removed_dirs = remove_work_disk_files(detail, library_root=lib_root, join_fn=self._join_library_path)
    allowed_dirs_norm: set[str] = set()
    folder_rel = str(detail.get("creator_folder_rel_path") or "").strip()
    if folder_rel:
      f_abs = self._join_library_path(folder_rel)
      if f_abs:
        allowed_dirs_norm.add(os.path.normcase(os.path.abspath(f_abs)))
    for mf in detail.get("media_files", []):
      fp = mf.get("full_path")
      if fp:
        allowed_dirs_norm.add(os.path.normcase(os.path.abspath(os.path.dirname(fp))))
    removed += remove_work_video_sidecars(detail, library_root=lib_root, allowed_dirs_norm=allowed_dirs_norm)
    return removed, removed_dirs

  def _collect_work_cleanup_dirs(self, detail: dict[str, Any],
    removed_dirs: set[str]) -> tuple[list[tuple[str, int]], set[str]]:
    protected: set[str] = set()
    folder_rel = str(detail.get("creator_folder_rel_path") or "").replace("\\", "/").strip("/")
    creator_parts = [p for p in folder_rel.split("/") if p and p != "."]
    min_depth = max(2, len(creator_parts) + 1) if creator_parts else 2
    if folder_rel:
      cpath = self._join_library_path(folder_rel)
      if cpath:
        protected.add(os.path.normcase(os.path.abspath(cpath)))
    return [(dpath, min_depth) for dpath in removed_dirs], protected

  def delete_work(self, work_row_id: int, *, delete_disk_files: bool = False) -> dict[str, Any]:
    """删除单条作品（可选连同本地磁盘文件及伴随音频删除）。"""
    detail = self.get_work_detail(work_row_id)
    if detail is None:
      raise KeyError(f"作品不存在: id={work_row_id}")

    removed_files = 0
    if delete_disk_files:
      removed_files, removed_dirs = self._remove_work_disk_files(detail)
      if self.get_capabilities(detail.get("source")).work_as_folder:
        dir_entries, protected = self._collect_work_cleanup_dirs(detail, removed_dirs)
        _cleanup_empty_work_dirs(dir_entries, library_root=self.get_library_root(), protected_dirs=protected)

    creator_id = int(detail["creator_id"])
    with self._write_lock:
      conn = self._get_conn()
      from .series_ops import prune_works_from_series
      series_changes = prune_works_from_series(conn, [work_row_id])
      conn.execute("DELETE FROM works_fts WHERE rowid = ?", (work_row_id,))
      conn.execute("DELETE FROM works_fts_short WHERE rowid = ?", (work_row_id,))
      conn.execute("DELETE FROM works WHERE id = ?", (work_row_id,))
      self._refresh_creator_stats(conn, creator_id)
      conn.commit()
    self._invalidate_media_path_cache(work_row_id)
    return {"deleted_work_id": work_row_id, "removed_disk_files": removed_files, "series_changes": series_changes}

  def patch_work_extra_metadata(self, work_row_id: int, patch: dict[str, Any]) -> dict[str, Any]:
    """合并更新单条作品的 extra_metadata_json 字段。"""
    with self._write_lock:
      conn = self._get_conn()
      row = conn.execute("SELECT extra_metadata_json FROM works WHERE id = ?", (work_row_id,)).fetchone()
      if row is None:
        raise KeyError(f"作品不存在: id={work_row_id}")
      try:
        cur = json.loads(row["extra_metadata_json"] or "{}")
        if not isinstance(cur, dict):
          cur = {}
      except Exception:
        cur = {}
      cur.update(patch)
      conn.execute("UPDATE works SET extra_metadata_json = ? WHERE id = ?",
        (json.dumps(cur, ensure_ascii=False), work_row_id))
      conn.commit()
      return cur

  def patch_work_metrics(self, work_row_id: int, metrics: dict[str, int], *,
    synced_at: int | None = None, stats_extra: dict[str, int] | None = None) -> dict[str, Any]:
    """原子更新单条作品互动计数并记录 metrics_synced_at 避免重复请求。"""
    allowed_cols = ("like_count", "bookmark_count", "view_count", "reply_count", "retweet_count")
    updates: list[str] = []
    params: list[Any] = []
    applied: dict[str, int] = {}
    for col in allowed_cols:
      if col not in metrics or metrics[col] is None:
        continue
      val = max(0, int(metrics[col]))
      updates.append(f"{col} = ?")
      params.append(val)
      applied[col] = val

    with self._write_lock:
      conn = self._get_conn()
      row = conn.execute("SELECT extra_metadata_json FROM works WHERE id = ?", (work_row_id,)).fetchone()
      if row is None:
        raise KeyError(f"作品不存在: id={work_row_id}")
      try:
        extra = json.loads(row["extra_metadata_json"] or "{}")
        if not isinstance(extra, dict):
          extra = {}
      except Exception:
        extra = {}
      applied_extra = sanitize_stats_extra(stats_extra) if stats_extra else {}
      merged_se = merge_stats_extra(extra.get("stats_extra"), stats_extra)
      if synced_at is not None or applied_extra:
        if synced_at is not None:
          extra["metrics_synced_at"] = int(synced_at)
        if applied_extra:
          extra["stats_extra"] = merged_se
        updates.append("extra_metadata_json = ?")
        params.append(json.dumps(extra, ensure_ascii=False))
      if updates:
        params.append(work_row_id)
        conn.execute(f"UPDATE works SET {', '.join(updates)} WHERE id = ?", params)
        conn.commit()
      return {"metrics": applied, "stats_extra": merged_se, "extra_metadata": extra}

  def blacklist_works(self, work_row_ids: list[int], *, delete_disk_files: bool = True,
    reason: str = "") -> dict[str, Any]:
    """将单条或批量作品写入分库黑名单，并同步删除本地文件与作品库记录。"""
    unique_ids: list[int] = []
    seen_ids: set[int] = set()
    for raw_id in work_row_ids:
      wid = int(raw_id)
      if wid not in seen_ids:
        seen_ids.add(wid)
        unique_ids.append(wid)

    details: list[dict[str, Any]] = []
    not_found_ids: list[int] = []
    for wid in unique_ids:
      det = self.get_work_detail(wid)
      if det is None:
        not_found_ids.append(wid)
      else:
        details.append(det)

    if not details:
      return {"blacklisted": [], "deleted_work_ids": [], "removed_disk_files": 0, "not_found_ids": not_found_ids}

    removed_files = 0
    if delete_disk_files:
      dir_entries: list[tuple[str, int]] = []
      protected_dirs: set[str] = set()
      for det in details:
        is_folder_work = self.get_capabilities(det.get("source")).work_as_folder
        cnt, rdirs = self._remove_work_disk_files(det)
        removed_files += cnt
        if is_folder_work:
          entries, prot = self._collect_work_cleanup_dirs(det, rdirs)
          dir_entries.extend(entries)
          protected_dirs.update(prot)
      _cleanup_empty_work_dirs(dir_entries, library_root=self.get_library_root(), protected_dirs=protected_dirs)

    now_ts = int(time.time())
    clean_reason = str(reason or "").strip()
    blacklisted_items: list[dict[str, Any]] = []
    deleted_work_ids: list[int] = []
    affected_creators: set[int] = set()

    with self._write_lock:
      conn = self._get_conn()
      from .series_ops import prune_works_from_series
      prune_works_from_series(conn, [int(det["id"]) for det in details], now_ts=now_ts)
      for det in details:
        wid = int(det["id"])
        src = str(det.get("source") or "").strip().lower()
        wid_str = str(det.get("work_id") or "").strip()
        creator_handle = str(det.get("creator_handle") or "").strip()
        if src and wid_str:
          conn.execute(
            """
                        INSERT OR IGNORE INTO work_blacklist(
                            source, work_id, creator_handle, reason, created_at
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
            (src, wid_str, creator_handle, clean_reason, now_ts),
          )
        conn.execute("DELETE FROM works_fts WHERE rowid = ?", (wid,))
        conn.execute("DELETE FROM works_fts_short WHERE rowid = ?", (wid,))
        conn.execute("DELETE FROM works WHERE id = ?", (wid,))
        affected_creators.add(int(det["creator_id"]))
        deleted_work_ids.append(wid)
        blacklisted_items.append({"id": wid, "source": src, "work_id": wid_str, "creator_handle": creator_handle})
      for cid in affected_creators:
        self._refresh_creator_stats(conn, cid)
      conn.commit()

    for wid in deleted_work_ids:
      self._invalidate_media_path_cache(wid)

    return {"blacklisted": blacklisted_items, "deleted_work_ids": deleted_work_ids, "removed_disk_files": removed_files,
      "not_found_ids": not_found_ids}

  def is_work_blacklisted(self, source: str, work_id: str) -> bool:
    """检查指定 (source, work_id) 是否已在黑名单中。"""
    src = str(source or "").strip().lower()
    wid = str(work_id or "").strip()
    if not src or not wid:
      return False
    conn = self._get_conn()
    row = conn.execute("SELECT 1 FROM work_blacklist WHERE source = ? AND work_id = ? LIMIT 1", (src, wid)).fetchone()
    return row is not None

  def list_blacklisted_work_ids(self, source: str | None = None) -> set[str]:
    """返回当前库中已拉黑的 work_id 集合（可选按 source 过滤）。"""
    conn = self._get_conn()
    if source:
      src = str(source).strip().lower()
      rows = conn.execute("SELECT work_id FROM work_blacklist WHERE source = ?", (src,)).fetchall()
    else:
      rows = conn.execute("SELECT work_id FROM work_blacklist").fetchall()
    return {str(r[0]) for r in rows if r[0]}
