"""创作者档案写入与 FTS5 索引优化/预热 (core/db/ingest_creator.py)。"""

from __future__ import annotations

import json
import threading
import time
from typing import Any


class _CreatorIngestMixin:
    def upsert_creator_profile(self, payload: dict[str, Any]) -> int:
        source = str(payload.get("source") or "").strip().lower()
        if not source:
            raise ValueError("upsert_creator_profile requires non-empty 'source'")
        handle = str(payload.get("handle") or "").strip()
        if not handle:
            raise ValueError("upsert_creator_profile requires 'handle'")
        caps = self.get_capabilities(source)

        now_ts = int(payload.get("updated_at") or time.time())
        external_id = str(payload.get("external_id") or "")
        display_name = str(payload.get("display_name") or "").strip()
        bio = str(payload.get("bio") or "")
        ext_urls = payload.get("external_urls")
        ext_urls_json = (
            json.dumps(ext_urls, ensure_ascii=False)
            if isinstance(ext_urls, list)
            else str(payload.get("external_urls_json") or "[]")
        )
        avatar_url = str(payload.get("avatar_url") or "")
        avatar_rel_path = str(payload.get("avatar_rel_path") or "")
        banner_url = str(payload.get("banner_url") or "")
        banner_rel_path = str(payload.get("banner_rel_path") or "")
        followers_count = int(payload.get("followers_count") or 0)
        following_count = int(payload.get("following_count") or 0)
        library_root = str(payload.get("library_root") or "").strip()
        if library_root and not self.get_library_root():
            self.set_library_root(library_root)
        folder_rel_path = str(payload.get("folder_rel_path") or "").replace("\\", "/").strip("/")
        group_name = str(payload.get("group_name") or "").strip()
        group_type = str(payload.get("group_type") or "").strip()
        raw_favcat = payload.get("favcat")
        favcat = int(raw_favcat) if raw_favcat is not None and str(raw_favcat).lstrip("-").isdigit() else -1
        favcat_name = str(payload.get("favcat_name") or "").strip()
        raw_profile = payload.get("raw_profile")
        raw_json = (
            json.dumps(raw_profile, ensure_ascii=False)
            if isinstance(raw_profile, dict)
            else str(payload.get("raw_profile_json") or "{}")
        )

        with self._write_lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT * FROM creators WHERE source = ? AND handle = ?",
                (source, handle),
            ).fetchone()
            matched_by_folder = False
            if row is None and caps.match_favorites_by_folder and group_type == "favorites" and folder_rel_path:
                row = conn.execute(
                    "SELECT * FROM creators WHERE source = ? AND folder_rel_path = ? ORDER BY id ASC LIMIT 1",
                    (source, folder_rel_path),
                ).fetchone()
                matched_by_folder = row is not None
            if row is None:
                cur = conn.execute(
                    """
                    INSERT INTO creators(
                        source, external_id, handle, display_name, bio, external_urls_json,
                        avatar_url, avatar_rel_path, banner_url, banner_rel_path,
                        followers_count, following_count, folder_rel_path,
                        group_name, group_type, favcat, favcat_name,
                        raw_profile_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        source,
                        external_id,
                        handle,
                        display_name or handle,
                        bio,
                        ext_urls_json,
                        avatar_url,
                        avatar_rel_path,
                        banner_url,
                        banner_rel_path,
                        followers_count,
                        following_count,
                        folder_rel_path,
                        group_name,
                        group_type,
                        favcat,
                        favcat_name,
                        raw_json,
                        now_ts,
                    ),
                )
                cid = int(cur.lastrowid)
            else:
                cid = int(row["id"])
                if int(row["trashed_at"] or 0) > 0:
                    return cid
                old_folder = (row["folder_rel_path"] or "").replace("\\", "/").strip("/")
                new_folder = folder_rel_path or old_folder
                # 若本地画师文件夹因改名或 EHentai 收藏夹迁移发生重命名，同步迁移数据库内所有相对路径！
                if old_folder and new_folder and old_folder != new_folder:
                    old_prefix = old_folder + "/"
                    new_prefix = new_folder + "/"
                    conn.execute(
                        """
                        UPDATE media_files
                        SET rel_path = ? || SUBSTR(rel_path, ?)
                        WHERE work_id IN (SELECT id FROM works WHERE creator_id = ?)
                          AND rel_path LIKE ?
                        """,
                        (new_prefix, len(old_prefix) + 1, cid, old_prefix + "%"),
                    )
                    conn.execute(
                        """
                        UPDATE works
                        SET cover_rel_path = ? || SUBSTR(cover_rel_path, ?)
                        WHERE creator_id = ? AND cover_rel_path LIKE ?
                        """,
                        (new_prefix, len(old_prefix) + 1, cid, old_prefix + "%"),
                    )

                conn.execute(
                    """
                    UPDATE creators
                    SET handle = CASE WHEN ? THEN ? ELSE handle END,
                        external_id = CASE WHEN ? != '' THEN ? ELSE external_id END,
                        display_name = CASE WHEN ? != '' THEN ? ELSE display_name END,
                        bio = CASE WHEN ? != '' THEN ? ELSE bio END,
                        external_urls_json = CASE WHEN ? != '[]' THEN ? ELSE external_urls_json END,
                        avatar_url = CASE WHEN ? != '' THEN ? ELSE avatar_url END,
                        avatar_rel_path = CASE WHEN ? != '' THEN ? ELSE avatar_rel_path END,
                        banner_url = CASE WHEN ? != '' THEN ? ELSE banner_url END,
                        banner_rel_path = CASE WHEN ? != '' THEN ? ELSE banner_rel_path END,
                        followers_count = CASE WHEN ? > 0 THEN ? ELSE followers_count END,
                        following_count = CASE WHEN ? > 0 THEN ? ELSE following_count END,
                        folder_rel_path = CASE WHEN ? != '' THEN ? ELSE folder_rel_path END,
                        group_name = CASE WHEN ? != '' THEN ? ELSE group_name END,
                        group_type = CASE WHEN ? != '' THEN ? ELSE group_type END,
                        favcat = CASE WHEN ? >= 0 THEN ? ELSE favcat END,
                        favcat_name = CASE WHEN ? != '' THEN ? ELSE favcat_name END,
                        raw_profile_json = CASE WHEN ? != '{}' THEN ? ELSE raw_profile_json END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        1 if matched_by_folder else 0, handle,
                        external_id, external_id,
                        display_name, display_name,
                        bio, bio,
                        ext_urls_json, ext_urls_json,
                        avatar_url, avatar_url,
                        avatar_rel_path, avatar_rel_path,
                        banner_url, banner_url,
                        banner_rel_path, banner_rel_path,
                        followers_count, followers_count,
                        following_count, following_count,
                        folder_rel_path, folder_rel_path,
                        group_name, group_name,
                        group_type, group_type,
                        favcat, favcat,
                        favcat_name, favcat_name,
                        raw_json, raw_json,
                        now_ts,
                        cid,
                    ),
                )
                # 同步刷新该画师全部作品的 FTS5 creator_text，保障新昵称即时可被不完整关键词搜索命中
                c_after = conn.execute(
                    "SELECT handle, display_name FROM creators WHERE id = ?",
                    (cid,),
                ).fetchone()
                if c_after is not None:
                    new_ctext = f"@{c_after['handle']} {c_after['display_name']}".strip()
                    conn.execute(
                        """
                        UPDATE works_fts
                        SET creator_text = ?
                        WHERE rowid IN (SELECT id FROM works WHERE creator_id = ?)
                        """,
                        (new_ctext, cid),
                    )
            conn.commit()
            return cid

    def optimize_fts_indexes(self) -> None:
        """合并 FTS5 倒排分段并更新统计信息，消除冷盘随机 I/O 碎片。"""
        with self._write_lock:
            conn = self._get_conn()
            conn.execute("INSERT INTO works_fts(works_fts) VALUES('optimize')")
            conn.execute("INSERT INTO works_fts_short(works_fts_short) VALUES('optimize')")
            conn.execute("PRAGMA optimize;")
            conn.commit()

    def warmup_search_indexes(self, *, stop_event: threading.Event | None = None) -> dict[str, Any]:
        """
        后台低负载顺序预读 FTS 倒排索引页与标签表，将其提前载入操作系统 Page Cache，
        使冷启动后的首次检索也能稳定命中内存缓存。
        """
        t0 = time.perf_counter()
        if stop_event is not None and stop_event.is_set():
            return {"fts_bytes": 0, "short_bytes": 0, "elapsed_ms": 0.0, "aborted": True}
        conn = self._get_conn()
        fts_bytes = 0
        short_bytes = 0
        aborted = False
        if stop_event is not None:
            conn.set_progress_handler(lambda: 1 if stop_event.is_set() else 0, 10000)
        try:
            for sql, key in (
                ("SELECT COALESCE(SUM(length(block)), 0) FROM works_fts_data", "fts"),
                ("SELECT COUNT(*) FROM works_fts_idx", "skip"),
                ("SELECT COALESCE(SUM(length(block)), 0) FROM works_fts_short_data", "short"),
                ("SELECT COUNT(*) FROM works_fts_short_idx", "skip"),
                ("SELECT COUNT(*) FROM tags", "skip"),
            ):
                if stop_event is not None and stop_event.is_set():
                    aborted = True
                    break
                try:
                    val = int(conn.execute(sql).fetchone()[0] or 0)
                    if key == "fts":
                        fts_bytes = val
                    elif key == "short":
                        short_bytes = val
                except Exception:
                    if stop_event is not None and stop_event.is_set():
                        aborted = True
                        break
        finally:
            if stop_event is not None:
                try:
                    conn.set_progress_handler(None, 0)
                except Exception:
                    pass
        return {
            "fts_bytes": fts_bytes,
            "short_bytes": short_bytes,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
            "aborted": aborted,
        }
