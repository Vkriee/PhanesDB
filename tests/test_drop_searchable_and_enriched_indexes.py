"""
迁移 023 与 DB v8 瘦身回归测试：
1. 验证新建分库无 `works.searchable` 列、无 `idx_works_searchable` / `idx_works_enriched` / `idx_works_source_enriched` 索引，
   且 `get_summary_counts()` / `build_summary_counts_payload()` 不再返回 `enriched_work_count`。
2. 验证迁移脚本 `023_drop_searchable_and_enriched_indexes.py`：
   - 对旧 v7 分库自动创建迁移备份（供 7 天后清理）；
   - 先为历史 `searchable = 0` 存量作品补齐 `works_fts` 与 `works_fts_short`，使其立即可按 work_id 检索；
   - 按序删除三张冗余索引并移除 `works.searchable` 列，将 `PRAGMA user_version` 升至 `8`；
   - 二次执行严格幂等跳过且不产生多余备份。
3. 验证 `MediaDatabase._init_schema()` 直接打开旧 v7 库时同样能无损自愈升级至 v8。
"""

from __future__ import annotations

import importlib
import os
import sqlite3
import tempfile
import unittest

from core.db import CURRENT_SCHEMA_VERSION, MediaDatabase
from core.db.hub_merge import build_summary_counts_payload


def _build_legacy_v7_db(db_path: str) -> None:
    """构造一个含 works.searchable、三张废弃索引及一条 searchable=0 存量记录的 v7 分库。"""
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    db = MediaDatabase(db_path)
    try:
        db.upsert_creator_profile(
            {
                "source": "pixiv",
                "handle": "544479",
                "display_name": "LegacyArtist",
                "folder_rel_path": "LegacyArtist(544479)",
            }
        )
        db.upsert_crawled_works_batch(
            [
                {
                    "source": "pixiv",
                    "work_id": "88001122",
                    "creator_handle": "544479",
                    "title": "",
                    "media_files": [{"media_index": 0, "rel_path": "LegacyArtist(544479)/88001122_p0.jpg"}],
                }
            ]
        )
    finally:
        db.close_all()

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("ALTER TABLE works ADD COLUMN searchable INTEGER NOT NULL DEFAULT 1")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_works_searchable ON works(searchable)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_works_enriched ON works(id) WHERE content_text != '' OR like_count > 0"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_works_source_enriched ON works(source, id) WHERE content_text != '' OR like_count > 0"
        )
        # 模拟旧版 index_for_search=False 写入的未索引行
        conn.execute("UPDATE works SET searchable = 0 WHERE work_id = '88001122'")
        conn.execute("DELETE FROM works_fts")
        conn.execute("DELETE FROM works_fts_short")
        conn.execute("PRAGMA user_version = 7")
        conn.commit()
    finally:
        conn.close()


class DropSearchableAndEnrichedIndexesTests(unittest.TestCase):
    def test_01_fresh_v8_schema_and_summary_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = MediaDatabase(os.path.join(tmp, "fresh.db"))
            try:
                conn = db._get_conn()
                self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), CURRENT_SCHEMA_VERSION)
                w_cols = {r["name"] for r in conn.execute("PRAGMA table_info(works)").fetchall()}
                self.assertNotIn("searchable", w_cols)
                idxs = {
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
                }
                for obsolete in ("idx_works_searchable", "idx_works_enriched", "idx_works_source_enriched"):
                    self.assertNotIn(obsolete, idxs)

                summary = db.get_summary_counts(source="twitter")
                self.assertNotIn("enriched_work_count", summary)
                merged_empty = build_summary_counts_payload([])
                self.assertNotIn("enriched_work_count", merged_empty)
                merged_one = build_summary_counts_payload([("twitter", summary)])
                self.assertNotIn("enriched_work_count", merged_one)
            finally:
                db.close_all()

    def test_02_migration_023_reindexes_drops_and_is_idempotent(self):
        mig023 = importlib.import_module("tools.migrations.023_drop_searchable_and_enriched_indexes")
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "plugins", "pixiv", "data", "pixiv.db")
            _build_legacy_v7_db(db_path)

            logs: list[str] = []
            res1 = mig023.migrate(tmp, progress_cb=logs.append)
            self.assertFalse(res1["skipped"])
            self.assertEqual(res1["migrated_dbs"], ["plugins/pixiv/data/pixiv.db"])
            self.assertEqual(res1["reindexed_works"], 1)
            self.assertTrue(res1["backup_dir"] and os.path.isdir(res1["backup_dir"]))
            self.assertTrue(logs)

            # 校验表结构、索引与补建后的搜索命中
            db = MediaDatabase(db_path)
            try:
                conn = db._get_conn()
                self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), CURRENT_SCHEMA_VERSION)
                w_cols = {r["name"] for r in conn.execute("PRAGMA table_info(works)").fetchall()}
                self.assertNotIn("searchable", w_cols)
                idxs = {
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
                }
                for obsolete in ("idx_works_searchable", "idx_works_enriched", "idx_works_source_enriched"):
                    self.assertNotIn(obsolete, idxs)

                # 历史 searchable=0 的作品应已被补齐 FTS 索引，可按 PID 立即命中
                hit = db.query_works_stream(query="88001122")
                self.assertEqual(hit["total"], 1)
            finally:
                db.close_all()

            # 幂等二次运行
            res2 = mig023.migrate(tmp)
            self.assertTrue(res2["skipped"])
            self.assertEqual(res2["migrated_dbs"], [])
            self.assertIsNone(res2["backup_dir"])

    def test_03_init_schema_auto_upgrades_legacy_v7_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "legacy_direct.db")
            _build_legacy_v7_db(db_path)

            db = MediaDatabase(db_path)
            try:
                conn = db._get_conn()
                self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), CURRENT_SCHEMA_VERSION)
                w_cols = {r["name"] for r in conn.execute("PRAGMA table_info(works)").fetchall()}
                self.assertNotIn("searchable", w_cols)
                idxs = {
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
                }
                for obsolete in ("idx_works_searchable", "idx_works_enriched", "idx_works_source_enriched"):
                    self.assertNotIn(obsolete, idxs)
                self.assertEqual(db.query_works_stream(query="88001122")["total"], 1)
            finally:
                db.close_all()


if __name__ == "__main__":
    unittest.main()
