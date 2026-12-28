"""Schema v16 画师最新作品发布/入库时间预存列、共享统计与迁移 042 单元测试。"""

from __future__ import annotations

import importlib.util
import os
import sqlite3
import tempfile
import unittest

from core.db import MediaDatabase
from core.db.helpers import CURRENT_SCHEMA_VERSION
from core.db.scanner_local import _refresh_local_creator_stats

_NEW_INDEXES = (
    "idx_creators_source_pub",
    "idx_creators_source_crawled",
    "idx_works_creator_pub_active",
    "idx_works_creator_crawled_active",
)


def _load_migration_042():
    path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "tools", "migrations", "042_creator_latest_timestamps.py")
    )
    spec = importlib.util.spec_from_file_location("migration_042_creator_latest_timestamps", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载迁移脚本: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed_creator_with_two_works(
    db_path: str,
    *,
    source: str = "twitter",
    handle: str = "alice",
    active_pub: int = 1000,
    active_crawled: int = 2000,
    trashed_pub: int = 9000,
    trashed_crawled: int = 9500,
) -> tuple[int, int, int]:
    """初始化 DB 并插入 1 个画师、1 个活跃作品与 1 个回收站作品，返回 (creator_id, active_wid, trashed_wid)。"""
    db = MediaDatabase(db_path)
    try:
        conn = db._get_conn()
        cur = conn.execute(
            "INSERT INTO creators(source, handle, display_name) VALUES (?, ?, ?)",
            (source, handle, handle),
        )
        cid = int(cur.lastrowid)
        w1 = conn.execute(
            "INSERT INTO works(source, work_id, creator_id, published_at, crawled_at, trashed_at) "
            "VALUES (?, ?, ?, ?, ?, 0)",
            (source, "w_active", cid, active_pub, active_crawled),
        )
        w1_id = int(w1.lastrowid)
        conn.execute(
            "INSERT INTO media_files(work_id, media_index, rel_path, media_type, file_size) "
            "VALUES (?, 0, 'alice/w_active-0.jpg', 'image', 120)",
            (w1_id,),
        )
        w2 = conn.execute(
            "INSERT INTO works(source, work_id, creator_id, published_at, crawled_at, trashed_at) "
            "VALUES (?, ?, ?, ?, ?, 123)",
            (source, "w_trashed", cid, trashed_pub, trashed_crawled),
        )
        w2_id = int(w2.lastrowid)
        conn.execute(
            "INSERT INTO media_files(work_id, media_index, rel_path, media_type, file_size) "
            "VALUES (?, 0, 'alice/w_trashed-0.mp4', 'video', 450)",
            (w2_id,),
        )
        conn.commit()
        return cid, w1_id, w2_id
    finally:
        db.close_all()


def _downgrade_db_to_v15(db_path: str) -> None:
    """移除 v16 新增索引与列并将 PRAGMA user_version 设为 15。"""
    conn = sqlite3.connect(db_path)
    try:
        for idx_name in _NEW_INDEXES:
            conn.execute(f"DROP INDEX IF EXISTS {idx_name}")
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(creators)").fetchall()}
        if "latest_published_at" in cols:
            conn.execute("ALTER TABLE creators DROP COLUMN latest_published_at")
        if "latest_crawled_at" in cols:
            conn.execute("ALTER TABLE creators DROP COLUMN latest_crawled_at")
        conn.execute("PRAGMA user_version = 15")
        conn.commit()
    finally:
        conn.close()


class TestCreatorLatestTimestamps(unittest.TestCase):
    def test_normalize_gallery_sort_by(self) -> None:
        from core.db.helpers import GALLERY_SORT_VALUES, normalize_gallery_sort_by

        self.assertEqual(CURRENT_SCHEMA_VERSION, 16)
        self.assertEqual(
            GALLERY_SORT_VALUES,
            ("published_desc", "crawled_desc", "works_desc", "name_asc"),
        )
        for val in GALLERY_SORT_VALUES:
            self.assertEqual(normalize_gallery_sort_by(val), val)
        self.assertEqual(normalize_gallery_sort_by("updated_desc"), "crawled_desc")
        self.assertEqual(normalize_gallery_sort_by(""), "works_desc")
        self.assertEqual(normalize_gallery_sort_by(None), "works_desc")
        self.assertEqual(normalize_gallery_sort_by("bogus"), "works_desc")

    def test_legacy_v15_db_opens_and_backfills_via_media_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "legacy.db")
            cid, _, _ = _seed_creator_with_two_works(
                db_path,
                active_pub=1000,
                active_crawled=2000,
                trashed_pub=9000,
                trashed_crawled=9500,
            )
            _downgrade_db_to_v15(db_path)

            reopened = MediaDatabase(db_path)
            try:
                conn = reopened._get_conn()
                ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
                self.assertEqual(ver, 16)
                row = conn.execute(
                    "SELECT latest_published_at, latest_crawled_at FROM creators WHERE id = ?",
                    (cid,),
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(int(row["latest_published_at"]), 1000)
                self.assertEqual(int(row["latest_crawled_at"]), 2000)
                existing_idx = {
                    str(r[0])
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
                }
                for idx_name in _NEW_INDEXES:
                    self.assertIn(idx_name, existing_idx)
            finally:
                reopened.close_all()

    def test_refresh_stats_tracks_trash_restore_and_local_scanner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "stats.db")
            cid, w1_id, w2_id = _seed_creator_with_two_works(
                db_path,
                source="twitter",
                active_pub=1000,
                active_crawled=2000,
                trashed_pub=9000,
                trashed_crawled=9500,
            )
            db = MediaDatabase(db_path)
            try:
                conn = db._get_conn()
                # 1. 仅 w1 活跃
                db._refresh_creator_stats(conn, cid)
                row = conn.execute(
                    "SELECT work_count, media_count, photo_count, video_count, total_bytes, "
                    "latest_published_at, latest_crawled_at FROM creators WHERE id = ?",
                    (cid,),
                ).fetchone()
                self.assertEqual(tuple(row), (1, 1, 1, 0, 120, 1000, 2000))

                # 2. 恢复 w2，local scanner 共享函数刷新
                conn.execute("UPDATE works SET trashed_at = 0 WHERE id = ?", (w2_id,))
                _refresh_local_creator_stats(conn, cid)
                row = conn.execute(
                    "SELECT work_count, media_count, photo_count, video_count, total_bytes, "
                    "latest_published_at, latest_crawled_at FROM creators WHERE id = ?",
                    (cid,),
                ).fetchone()
                self.assertEqual(tuple(row), (2, 2, 1, 1, 570, 9000, 9500))

                # 3. 全部移入回收站 -> 时间戳与计数归零
                conn.execute("UPDATE works SET trashed_at = 500 WHERE id IN (?, ?)", (w1_id, w2_id))
                db._refresh_creator_stats(conn, cid)
                row = conn.execute(
                    "SELECT work_count, media_count, photo_count, video_count, total_bytes, "
                    "latest_published_at, latest_crawled_at FROM creators WHERE id = ?",
                    (cid,),
                ).fetchone()
                self.assertEqual(tuple(row), (0, 0, 0, 0, 0, 0, 0))

                # 4. 恢复 w1，local scanner 再次校验归零与恢复
                conn.execute("UPDATE works SET trashed_at = 0 WHERE id = ?", (w1_id,))
                _refresh_local_creator_stats(conn, cid)
                row = conn.execute(
                    "SELECT work_count, media_count, photo_count, video_count, total_bytes, "
                    "latest_published_at, latest_crawled_at FROM creators WHERE id = ?",
                    (cid,),
                ).fetchone()
                self.assertEqual(tuple(row), (1, 1, 1, 0, 120, 1000, 2000))
            finally:
                db.close_all()

    def test_migration_042_backup_idempotent_and_corrupt_db_isolation(self) -> None:
        mod = _load_migration_042()
        with tempfile.TemporaryDirectory() as root:
            tw_db = os.path.join(root, "plugins", "twitter", "data", "twitter.db")
            os.makedirs(os.path.dirname(tw_db), exist_ok=True)
            cid, _, _ = _seed_creator_with_two_works(
                tw_db,
                source="twitter",
                active_pub=1111,
                active_crawled=2222,
                trashed_pub=9999,
                trashed_crawled=10000,
            )
            _downgrade_db_to_v15(tw_db)

            # 非媒体库 hunter_sessions.db 应跳过
            hunter_db = os.path.join(root, "plugins", "hunter", "data", "hunter_sessions.db")
            os.makedirs(os.path.dirname(hunter_db), exist_ok=True)
            hconn = sqlite3.connect(hunter_db)
            try:
                hconn.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY)")
                hconn.execute("PRAGMA user_version = 15")
                hconn.commit()
            finally:
                hconn.close()

            # 损坏的 data/local.db 应记录 errors 且不阻断 twitter.db 升级
            local_db = os.path.join(root, "data", "local.db")
            os.makedirs(os.path.dirname(local_db), exist_ok=True)
            with open(local_db, "wb") as f:
                f.write(b"not a valid sqlite database!!!")

            first = mod.migrate(root)
            self.assertFalse(first["skipped"])
            self.assertIsNotNone(first["backup_dir"])
            self.assertTrue(os.path.isdir(first["backup_dir"]))
            self.assertEqual(len(first["errors"]), 1)
            self.assertEqual(first["errors"][0]["db"], "local.db")

            tconn = sqlite3.connect(tw_db)
            try:
                self.assertEqual(int(tconn.execute("PRAGMA user_version").fetchone()[0]), 16)
                row = tconn.execute(
                    "SELECT latest_published_at, latest_crawled_at FROM creators WHERE id = ?",
                    (cid,),
                ).fetchone()
                self.assertEqual((int(row[0]), int(row[1])), (1111, 2222))
                existing_idx = {
                    str(r[0])
                    for r in tconn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
                }
                for idx_name in _NEW_INDEXES:
                    self.assertIn(idx_name, existing_idx)
            finally:
                tconn.close()

            # hunter_sessions.db 未被修改
            hconn = sqlite3.connect(hunter_db)
            try:
                self.assertEqual(int(hconn.execute("PRAGMA user_version").fetchone()[0]), 15)
            finally:
                hconn.close()

            # 二次执行幂等跳过
            second = mod.migrate(root)
            self.assertTrue(second["skipped"])
            self.assertIsNone(second["backup_dir"])
            self.assertEqual(len(second["errors"]), 1)


if __name__ == "__main__":
    unittest.main()
