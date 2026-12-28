"""
@role: 测试迁移038、ai_work_tags词库覆盖索引及后台幂等补建方法
"""

from __future__ import annotations

import importlib.util
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from core.db.ai_tag_ops import build_ai_threshold_sql
from core.db.database import MediaDatabase
from core.db.helpers import CURRENT_SCHEMA_VERSION
from core.db.schema_sql import SCHEMA_SQL


def _load_migration_038():
    path = Path(__file__).resolve().parent.parent / "tools" / "migrations" / "038_ai_work_tags_vocab_index.py"
    spec = importlib.util.spec_from_file_location("mig_038_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _has_index(db_path: str, index_name: str) -> bool:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
            (index_name,),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def _create_legacy_v13_db(db_path: str, *, with_ai_table: bool = True) -> None:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.execute("DROP INDEX IF EXISTS idx_ai_work_tags_vocab_cover")
        if not with_ai_table:
            conn.execute("DROP TABLE IF EXISTS ai_work_tags")
        conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION}")
        conn.commit()
    finally:
        conn.close()


class TestMigration038AiVocabIndex(unittest.TestCase):
    def setUp(self) -> None:
        self.mig = _load_migration_038()
        self.index_name = "idx_ai_work_tags_vocab_cover"

    def test_new_db_has_covering_index_and_schema_v13(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "site.db")
            db = MediaDatabase(db_path)
            try:
                conn = db._get_conn()
                ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
                self.assertEqual(ver, CURRENT_SCHEMA_VERSION)
                self.assertGreaterEqual(CURRENT_SCHEMA_VERSION, 14)
                row = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                    (self.index_name,),
                ).fetchone()
                self.assertIsNotNone(row)
            finally:
                db.close_all()

    def test_migration_covers_plugin_db_and_local_db_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_db = os.path.join(tmp, "data", "local.db")
            plugin_db = os.path.join(tmp, "plugins", "twitter", "data", "twitter.db")
            hunter_db = os.path.join(tmp, "plugins", "hunter", "data", "hunter_sessions.db")

            _create_legacy_v13_db(local_db)
            _create_legacy_v13_db(plugin_db)
            _create_legacy_v13_db(hunter_db)

            res1 = self.mig.migrate(tmp)
            self.assertFalse(res1["skipped"])
            self.assertEqual(res1["errors"], [])
            self.assertIsNotNone(res1["backup_dir"])
            self.assertTrue(os.path.isdir(res1["backup_dir"]))
            self.assertTrue(_has_index(local_db, self.index_name))
            self.assertTrue(_has_index(plugin_db, self.index_name))
            self.assertFalse(_has_index(hunter_db, self.index_name))

            backups_root = os.path.join(tmp, "data", "migration_backups")
            backups_after_first = sorted(os.listdir(backups_root))
            self.assertEqual(len(backups_after_first), 1)

            # 二次执行幂等，不创建重复备份
            res2 = self.mig.migrate(tmp)
            self.assertTrue(res2["skipped"])
            self.assertIsNone(res2["backup_dir"])
            self.assertEqual(res2["databases"], [])
            self.assertEqual(sorted(os.listdir(backups_root)), backups_after_first)

            # user_version 保持不变
            for p in (local_db, plugin_db):
                conn = sqlite3.connect(p)
                try:
                    self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), CURRENT_SCHEMA_VERSION)
                finally:
                    conn.close()

    def test_migration_fault_injection_corrupt_and_missing_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            corrupt_db = os.path.join(tmp, "plugins", "alpha", "data", "broken.db")
            no_ai_db = os.path.join(tmp, "plugins", "beta", "data", "no_ai.db")
            valid_db = os.path.join(tmp, "plugins", "gamma", "data", "gamma.db")

            os.makedirs(os.path.dirname(corrupt_db), exist_ok=True)
            with open(corrupt_db, "wb") as f:
                f.write(b"not-a-valid-sqlite-database-header")
            _create_legacy_v13_db(no_ai_db, with_ai_table=False)
            _create_legacy_v13_db(valid_db, with_ai_table=True)

            res = self.mig.migrate(tmp)
            self.assertFalse(res["skipped"])
            self.assertTrue(_has_index(valid_db, self.index_name))
            self.assertFalse(_has_index(no_ai_db, self.index_name))
            self.assertEqual(len(res["errors"]), 1)
            self.assertEqual(res["errors"][0]["db"], "broken.db")

        # 若无任何可迁移目标（仅损坏库与缺表库），不应建空备份
        with tempfile.TemporaryDirectory() as tmp:
            corrupt_db = os.path.join(tmp, "plugins", "alpha", "data", "broken.db")
            no_ai_db = os.path.join(tmp, "plugins", "beta", "data", "no_ai.db")
            os.makedirs(os.path.dirname(corrupt_db), exist_ok=True)
            with open(corrupt_db, "wb") as f:
                f.write(b"corrupt")
            _create_legacy_v13_db(no_ai_db, with_ai_table=False)

            res = self.mig.migrate(tmp)
            self.assertTrue(res["skipped"])
            self.assertIsNone(res["backup_dir"])
            self.assertEqual(len(res["errors"]), 1)
            self.assertFalse(os.path.exists(os.path.join(tmp, "data", "migration_backups")))

    def test_ensure_ai_vocab_covering_index_idempotent_and_not_called_in_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "legacy.db")
            _create_legacy_v13_db(db_path, with_ai_table=True)

            db = MediaDatabase(db_path)
            try:
                # 冷启动 _init_schema 不得自动建索引
                self.assertFalse(_has_index(db_path, self.index_name))

                epoch_before_create = db._summary_cache_epoch
                self.assertTrue(db.ensure_ai_vocab_covering_index())
                self.assertTrue(_has_index(db_path, self.index_name))
                self.assertGreater(db._summary_cache_epoch, epoch_before_create)

                # 索引已存在时 0 写锁返回 False
                epoch_before_noop = db._summary_cache_epoch
                self.assertFalse(db.ensure_ai_vocab_covering_index())
                self.assertEqual(db._summary_cache_epoch, epoch_before_noop)
            finally:
                db.close_all()

        # 缺失 ai_work_tags 表时 0 写锁返回 False
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "no_ai.db")
            _create_legacy_v13_db(db_path, with_ai_table=False)
            db = MediaDatabase(db_path)
            try:
                epoch_before = db._summary_cache_epoch
                self.assertFalse(db.ensure_ai_vocab_covering_index())
                self.assertEqual(db._summary_cache_epoch, epoch_before)
            finally:
                db.close_all()

    def test_explain_query_plan_uses_covering_index_without_group_by_temp_btree(self) -> None:
        th_dict = {"general": 0.45, "character": 0.85}
        th_sql, th_params = build_ai_threshold_sql(
            th_dict, col_score="awt.score", col_namespace="awt.namespace"
        )
        min_th = min(th_dict.values())
        agg_sql = f"""
            SELECT MIN(awt.tag_name), COUNT(DISTINCT awt.work_id) AS cnt
            FROM ai_work_tags awt
            WHERE awt.score >= ? AND ({th_sql})
            GROUP BY awt.tag_name COLLATE NOCASE
        """

        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(SCHEMA_SQL)
            # 1) 空库（无 ANALYZE）
            plan_empty = [
                str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + agg_sql, [min_th, *th_params]).fetchall()
            ]
            joined_empty = " | ".join(plan_empty)
            self.assertIn(f"USING COVERING INDEX {self.index_name}", joined_empty)
            self.assertNotIn("TEMP B-TREE FOR GROUP BY", joined_empty)

            # 2) 灌入数据并 ANALYZE
            conn.execute("INSERT INTO creators(source, handle) VALUES ('twitter', 'u1')")
            for i in range(1, 51):
                conn.execute(
                    "INSERT INTO works(source, work_id, creator_id) VALUES ('twitter', ?, 1)",
                    (f"w{i}",),
                )
                for t in range(20):
                    ns = "character" if t % 5 == 0 else "general"
                    conn.execute(
                        "INSERT INTO ai_work_tags(work_id, tag_name, namespace, tag_source, score) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (i, f"Tag_{t:02d}", ns, "wd14", 0.3 + 0.035 * t),
                    )
            conn.execute("ANALYZE")
            plan_analyzed = [
                str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + agg_sql, [min_th, *th_params]).fetchall()
            ]
            joined_analyzed = " | ".join(plan_analyzed)
            self.assertIn(f"USING COVERING INDEX {self.index_name}", joined_analyzed)
            self.assertNotIn("TEMP B-TREE FOR GROUP BY", joined_analyzed)

            # 3) 与无索引全表扫描结果一致
            rows_with_idx = conn.execute(agg_sql, [min_th, *th_params]).fetchall()
            conn.execute(f"DROP INDEX {self.index_name}")
            rows_without_idx = conn.execute(agg_sql, [min_th, *th_params]).fetchall()
            self.assertEqual(rows_with_idx, rows_without_idx)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
