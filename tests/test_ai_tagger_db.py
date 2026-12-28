"""Phase 1 验收测试：Schema v11、迁移 030、AI 标签微批读写、存宽用严过滤、级联清理与跨源隔离。"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import tempfile
import time
import unittest

from core.db import CURRENT_SCHEMA_VERSION, MediaDatabase, MultiSourceDatabaseHub, parse_search_query


def _load_migration_035():
    mig_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "tools", "migrations", "035_ai_wd_precision.py")
    )
    spec = importlib.util.spec_from_file_location("phanes_mig_035_test", mig_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_migration_031():
    mig_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "tools", "migrations", "031_remove_siglip_and_vector_indexes.py")
    )
    spec = importlib.util.spec_from_file_location("phanes_mig_031_test", mig_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_migration_030():
    mig_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "tools", "migrations", "030_local_ai_tagging.py")
    )
    spec = importlib.util.spec_from_file_location("phanes_mig_030_test", mig_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed_work(
    db: MediaDatabase,
    *,
    source: str = "alpha",
    creator_handle: str = "artist1",
    work_id: str = "w1",
    title: str = "Sample Work",
    tags: list[dict[str, str]] | None = None,
    media_count: int = 1,
) -> tuple[int, int, list[int]]:
    ts = int(time.time())
    tag_list = list(tags or [])
    with db._write_lock:
        conn = db._get_conn()
        c_row = conn.execute(
            "SELECT id FROM creators WHERE source = ? AND handle = ?",
            (source, creator_handle),
        ).fetchone()
        if c_row is not None:
            creator_id = int(c_row["id"])
        else:
            cur = conn.execute(
                """
                INSERT INTO creators (source, handle, display_name, folder_rel_path, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (source, creator_handle, creator_handle, creator_handle, ts),
            )
            creator_id = int(cur.lastrowid)

        cover_rel = f"{creator_handle}/{work_id}_0.jpg"
        cur = conn.execute(
            """
            INSERT INTO works (
                source, creator_id, work_id, title, content_text,
                published_at, crawled_at, media_count, cover_rel_path, tags_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source,
                creator_id,
                work_id,
                title,
                f"desc {work_id}",
                ts,
                ts,
                media_count,
                cover_rel,
                json.dumps(tag_list, ensure_ascii=False),
            ),
        )
        work_row_id = int(cur.lastrowid)

        mids: list[int] = []
        for idx in range(media_count):
            mcur = conn.execute(
                """
                INSERT INTO media_files (
                    work_id, media_index, rel_path, media_type, width, height, file_size
                ) VALUES (?, ?, ?, 'image', 1000, 1200, 10240)
                """,
                (work_row_id, idx, f"{creator_handle}/{work_id}_{idx}.jpg"),
            )
            mids.append(int(mcur.lastrowid))

        for tg in tag_list:
            tname = str(tg.get("name") or "").strip()
            if not tname:
                continue
            tr = str(tg.get("translated_name") or "").strip()
            ns = str(tg.get("namespace") or "general").strip() or "general"
            conn.execute(
                "INSERT OR IGNORE INTO tags (name, translated_name, namespace) VALUES (?, ?, ?)",
                (tname, tr, ns),
            )
            tid = int(conn.execute("SELECT id FROM tags WHERE name = ?", (tname,)).fetchone()["id"])
            conn.execute(
                "INSERT OR IGNORE INTO work_tags (work_id, tag_id) VALUES (?, ?)",
                (work_row_id, tid),
            )

        db._sync_work_fts(conn, work_row_id)
        conn.commit()
    return creator_id, work_row_id, mids


class TestAiTaggerDbPhase1(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_v10_db(self, db_path: str) -> None:
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        db = MediaDatabase(db_path)
        _seed_work(db, source="alpha", work_id="legacy_1")
        conn = db._get_conn()
        for tbl in ("media_faces", "work_ai_summary", "ai_media_tags", "ai_work_tags", "media_ai_state"):
            conn.execute(f"DROP TABLE IF EXISTS {tbl}")
        conn.execute("PRAGMA user_version = 10")
        conn.commit()
        db.close_all()

    def test_migration_030_idempotent_backup_and_no_ai_index_scan(self) -> None:
        mig = _load_migration_030()
        plugin_data = os.path.join(self.root, "plugins", "alpha", "data")
        db_path = os.path.join(plugin_data, "alpha.db")
        self._make_v10_db(db_path)

        # 构造 hunter_sessions.db 与 ai_index 子目录内的 .db，验证绝不误扫
        hunter_db = os.path.join(plugin_data, "hunter_sessions.db")
        sqlite3.connect(hunter_db).close()
        ai_sub_db = os.path.join(plugin_data, "ai_index", "visual", "siglip2", "vectors.db")
        os.makedirs(os.path.dirname(ai_sub_db), exist_ok=True)
        sqlite3.connect(ai_sub_db).close()

        discovered = mig._discover_media_dbs(self.root)
        self.assertEqual(discovered, [os.path.abspath(db_path)])

        res1 = mig.migrate(self.root)
        self.assertFalse(res1["skipped"])
        self.assertEqual(len(res1["databases"]), 1)

        backups_root = os.path.join(self.root, "data", "migration_backups")
        backup_dirs = [d for d in os.listdir(backups_root) if d.endswith("_030_local_ai_tagging")]
        self.assertEqual(len(backup_dirs), 1)
        manifest_path = os.path.join(backups_root, backup_dirs[0], "manifest.json")
        self.assertTrue(os.path.isfile(manifest_path))
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertIn("plugins/alpha/data/alpha.db", manifest["targets"])

        conn = sqlite3.connect(db_path)
        try:
            ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            self.assertEqual(ver, 11)
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            for tbl in ("media_ai_state", "ai_work_tags", "ai_media_tags", "work_ai_summary", "media_faces"):
                self.assertIn(tbl, tables)
        finally:
            conn.close()

        # 二次执行严格幂等，不重复建备份
        res2 = mig.migrate(self.root)
        self.assertTrue(res2["skipped"])
        backup_dirs_after = [d for d in os.listdir(backups_root) if d.endswith("_030_local_ai_tagging")]
        self.assertEqual(len(backup_dirs_after), 1)

    def _make_v12_db(self, db_path: str) -> tuple[int, list[int]]:
        """构造无 wd_precision 列、user_version=12 的旧库，含 2 张媒体文件。"""
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        db = MediaDatabase(db_path)
        _, wid, mids = _seed_work(db, source="alpha", work_id="v12_work", media_count=2)
        conn = db._get_conn()
        conn.execute("DROP INDEX IF EXISTS idx_media_ai_state_wd_model_precision")
        conn.execute("ALTER TABLE media_ai_state DROP COLUMN wd_precision")
        conn.execute(
            "INSERT INTO media_ai_state (media_id, work_id, wd_done, wd_model, face_done, face_model) "
            "VALUES (?, ?, 1, 'wd-eva02-large-v3', 0, '')",
            (mids[0], wid),
        )
        conn.execute(
            "INSERT INTO media_ai_state (media_id, work_id, wd_done, wd_model, face_done, face_model) "
            "VALUES (?, ?, 0, '', 1, 'buffalo_l')",
            (mids[1], wid),
        )
        conn.execute("PRAGMA user_version = 12")
        conn.commit()
        db.close_all()
        return wid, mids

    def test_schema_v10_auto_upgrade_on_open(self) -> None:
        db_path = os.path.join(self.root, "auto_upgrade.db")
        self._make_v10_db(db_path)

        db = MediaDatabase(db_path)
        try:
            conn = db._get_conn()
            ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            self.assertEqual(ver, CURRENT_SCHEMA_VERSION)
            self.assertGreaterEqual(ver, 14)
            mas_cols = {r["name"] for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
            self.assertIn("wd_precision", mas_cols)
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_media_ai_state_wd_model_precision'"
                ).fetchone()
            )
            self.assertFalse(db.has_any_ai_data())
        finally:
            db.close_all()

    def test_migration_031_drops_siglip_cols_cleans_indexes_and_is_idempotent(self) -> None:
        mig030 = _load_migration_030()
        mig031 = _load_migration_031()
        plugin_data = os.path.join(self.root, "plugins", "alpha", "data")
        db_path = os.path.join(plugin_data, "alpha.db")
        self._make_v10_db(db_path)
        mig030.migrate(self.root)

        # 写入一条 v11 的 SigLIP 残留数据与 custom 标签、废弃 ai_index 目录、data/ai_tagger 与旧配置键
        conn = sqlite3.connect(db_path)
        try:
            wid = int(conn.execute("SELECT id FROM works LIMIT 1").fetchone()[0])
            mid = int(conn.execute("SELECT id FROM media_files LIMIT 1").fetchone()[0])
            conn.execute(
                "INSERT INTO media_ai_state (media_id, work_id, wd_done, wd_model, embed_done, embed_model, domain_type) "
                "VALUES (?, ?, 1, 'wd-eva02-large-v3', 1, 'siglip2-so400m-patch14-384', 'anime')",
                (mid, wid),
            )
            conn.execute(
                "INSERT INTO work_ai_summary (work_id, rating_level, domain_type) VALUES (?, 'all_ages', 'anime')",
                (wid,),
            )
            conn.execute(
                "INSERT INTO ai_work_tags (work_id, tag_name, tag_source, score) VALUES (?, 'my_custom', 'custom', 0.9)",
                (wid,),
            )
            conn.execute(
                "INSERT INTO ai_work_tags (work_id, tag_name, tag_source, score) VALUES (?, 'keep_wd14', 'wd14', 0.9)",
                (wid,),
            )
            conn.commit()
        finally:
            conn.close()

        vis_idx = os.path.join(plugin_data, "ai_index", "visual", "siglip2-so400m-patch14-384", "vectors.sqlite")
        face_idx = os.path.join(plugin_data, "ai_index", "faces", "buffalo_l", "vectors.sqlite")
        for p in (vis_idx, face_idx):
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(b"dummy")
        tagger_dir = os.path.join(self.root, "data", "ai_tagger")
        os.makedirs(tagger_dir, exist_ok=True)
        with open(os.path.join(tagger_dir, "custom_tags.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        with open(os.path.join(tagger_dir, "tag_lexicon_siglip2.npz"), "wb") as f:
            f.write(b"npz")
        settings_path = os.path.join(self.root, "data", "app_settings.json")
        with open(settings_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "ai_tagging": {
                        "active_wd_model": "wd-eva02-large-v3",
                        "write_embed_model": "siglip2-so400m-patch14-384",
                        "search_embed_model": "siglip2-so400m-patch14-384",
                        "min_search_sim_override": 0.2,
                        "enable_async_llm_refine": True,
                    }
                },
                f,
            )

        res1 = mig031.migrate(self.root)
        self.assertFalse(res1["skipped"])
        self.assertEqual(len(res1["databases"]), 1)
        self.assertTrue(res1["settings_cleaned"])
        self.assertFalse(os.path.exists(os.path.join(plugin_data, "ai_index")))
        self.assertFalse(os.path.exists(os.path.join(tagger_dir, "custom_tags.json")))

        # 验证迁移前已创建备份
        backups_root = os.path.join(self.root, "data", "migration_backups")
        bdirs = [d for d in os.listdir(backups_root) if d.endswith("_031_remove_siglip_and_vector_indexes")]
        self.assertEqual(len(bdirs), 1)

        # 验证列已物理删除、custom 标签已删且 wd14 保留、user_version>=12
        # （031 存在 custom 标签时会打开当前 MediaDatabase 刷新 FTS，自动推进至 CURRENT_SCHEMA_VERSION）
        conn = sqlite3.connect(db_path)
        try:
            self.assertGreaterEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), 12)
            mas_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
            was_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(work_ai_summary)").fetchall()}
            for dropped in ("embed_done", "embed_model", "domain_type"):
                self.assertNotIn(dropped, mas_cols)
            self.assertNotIn("domain_type", was_cols)
            rem_tags = conn.execute("SELECT tag_name, tag_source FROM ai_work_tags").fetchall()
            self.assertEqual(rem_tags, [("keep_wd14", "wd14")])
        finally:
            conn.close()

        with open(settings_path, "r", encoding="utf-8") as f:
            cleaned_cfg = json.load(f)
        self.assertEqual(cleaned_cfg["ai_tagging"], {"active_wd_model": "wd-eva02-large-v3"})

        # 二次执行严格幂等
        res2 = mig031.migrate(self.root)
        self.assertTrue(res2["skipped"])

    def test_v11_db_auto_upgrades_to_v12_on_open(self) -> None:
        mig030 = _load_migration_030()
        plugin_data = os.path.join(self.root, "plugins", "beta", "data")
        db_path = os.path.join(plugin_data, "beta.db")
        self._make_v10_db(db_path)
        mig030.migrate(self.root)

        db = MediaDatabase(db_path)
        try:
            conn = db._get_conn()
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), CURRENT_SCHEMA_VERSION)
            mas_cols = {r["name"] for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
            self.assertNotIn("embed_model", mas_cols)
            self.assertNotIn("domain_type", mas_cols)
            self.assertIn("wd_precision", mas_cols)
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_media_ai_state_wd_model_precision'"
                ).fetchone()
            )
        finally:
            db.close_all()

    def test_schema_v13_fresh_init_has_wd_precision_and_index(self) -> None:
        db = MediaDatabase(os.path.join(self.root, "fresh_v13.db"))
        try:
            conn = db._get_conn()
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), CURRENT_SCHEMA_VERSION)
            cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
            self.assertIn("wd_precision", cols)
            self.assertEqual(cols["wd_precision"]["notnull"], 1)
            self.assertEqual(cols["wd_precision"]["dflt_value"], "''")
            idx_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_media_ai_state_wd_model_precision'"
            ).fetchone()
            self.assertIsNotNone(idx_row)
            self.assertIn("wd_model, wd_precision", idx_row[0])
        finally:
            db.close_all()

    def test_v12_db_auto_upgrade_backfills_wd_precision_idempotently(self) -> None:
        db_path = os.path.join(self.root, "upgrade_v12.db")
        _, mids = self._make_v12_db(db_path)

        db = MediaDatabase(db_path)
        try:
            conn = db._get_conn()
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), CURRENT_SCHEMA_VERSION)
            rows = {
                int(r["media_id"]): str(r["wd_precision"])
                for r in conn.execute("SELECT media_id, wd_precision FROM media_ai_state").fetchall()
            }
            self.assertEqual(rows[mids[0]], "fp32")
            self.assertEqual(rows[mids[1]], "")
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_media_ai_state_wd_model_precision'"
                ).fetchone()
            )
            # 模拟后续写入 fp16，再次初始化/打开不得被回填覆盖
            conn.execute("UPDATE media_ai_state SET wd_precision = 'fp16' WHERE media_id = ?", (mids[0],))
            conn.commit()
            db._init_schema()
            val_after = conn.execute(
                "SELECT wd_precision FROM media_ai_state WHERE media_id = ?", (mids[0],)
            ).fetchone()[0]
            self.assertEqual(val_after, "fp16")
        finally:
            db.close_all()

    def test_migration_035_multi_db_backup_and_idempotency(self) -> None:
        mig035 = _load_migration_035()
        alpha_db = os.path.join(self.root, "plugins", "alpha", "data", "alpha.db")
        beta_db = os.path.join(self.root, "plugins", "beta", "data", "beta.db")
        _, alpha_mids = self._make_v12_db(alpha_db)
        _, beta_mids = self._make_v12_db(beta_db)
        # 构造 hunter_sessions.db，确认排除在发现与备份范围外
        hunter_db = os.path.join(self.root, "plugins", "alpha", "data", "hunter_sessions.db")
        sqlite3.connect(hunter_db).close()

        self.assertEqual(
            mig035._discover_media_dbs(self.root),
            [os.path.abspath(alpha_db), os.path.abspath(beta_db)],
        )

        res1 = mig035.migrate(self.root)
        self.assertFalse(res1["skipped"])
        self.assertEqual(len(res1["databases"]), 2)
        self.assertIsNotNone(res1["backup_dir"])

        backups_root = os.path.join(self.root, "data", "migration_backups")
        bdirs = [d for d in os.listdir(backups_root) if d.endswith("_035_ai_wd_precision")]
        self.assertEqual(len(bdirs), 1)
        with open(os.path.join(backups_root, bdirs[0], "manifest.json"), "r", encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertIn("plugins/alpha/data/alpha.db", manifest["targets"])
        self.assertIn("plugins/beta/data/beta.db", manifest["targets"])
        self.assertNotIn("plugins/alpha/data/hunter_sessions.db", manifest["targets"])

        for p, mids in ((alpha_db, alpha_mids), (beta_db, beta_mids)):
            conn = sqlite3.connect(p)
            try:
                self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), 13)
                rows = {
                    int(r[0]): str(r[1])
                    for r in conn.execute("SELECT media_id, wd_precision FROM media_ai_state").fetchall()
                }
                self.assertEqual(rows[mids[0]], "fp32")
                self.assertEqual(rows[mids[1]], "")
                self.assertIsNotNone(
                    conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='index' "
                        "AND name='idx_media_ai_state_wd_model_precision'"
                    ).fetchone()
                )
            finally:
                conn.close()

        # 更新一条记录为 fp16 后再次运行 migrate 与 migrate_db，验证严格幂等
        conn = sqlite3.connect(alpha_db)
        try:
            conn.execute("UPDATE media_ai_state SET wd_precision = 'fp16' WHERE media_id = ?", (alpha_mids[0],))
            conn.commit()
        finally:
            conn.close()

        res2 = mig035.migrate(self.root)
        self.assertTrue(res2["skipped"])
        self.assertEqual(
            len([d for d in os.listdir(backups_root) if d.endswith("_035_ai_wd_precision")]),
            1,
        )
        res_single = mig035.migrate_db(alpha_db)
        self.assertTrue(res_single["skipped"])

        conn = sqlite3.connect(alpha_db)
        try:
            val = conn.execute(
                "SELECT wd_precision FROM media_ai_state WHERE media_id = ?", (alpha_mids[0],)
            ).fetchone()[0]
            self.assertEqual(val, "fp16")
        finally:
            conn.close()

    def test_model_switch_replaces_same_tag_source_zero_residue_and_no_work_tags_pollution(self) -> None:
        db = MediaDatabase(os.path.join(self.root, "switch.db"))
        try:
            _, wid, mids = _seed_work(
                db,
                source="alpha",
                work_id="w_switch",
                tags=[{"name": "OrigTag", "translated_name": "原站标签", "namespace": "general"}],
                media_count=2,
            )

            # 旧模型打标：wd14
            db.upsert_media_ai_batch(
                [
                    {
                        "media_id": mids[0],
                        "work_id": wid,
                        "wd_done": 1,
                        "wd_model": "wd-swinv2-tagger-v3",
                        "face_done": 1,
                        "face_model": "buffalo_l",
                        "rating_level": "all_ages",
                        "media_tags": [
                            {"tag_name": "old_false_pos", "score": 0.72},
                            {"tag_name": "long_hair", "score": 0.85},
                        ],
                    },
                    {
                        "media_id": mids[1],
                        "work_id": wid,
                        "wd_done": 1,
                        "wd_model": "wd-swinv2-tagger-v3",
                        "rating_level": "r15",
                        "media_tags": [{"tag_name": "long_hair", "score": 0.91}],
                    },
                ],
                work_tags=[
                    {"work_id": wid, "tag_name": "old_false_pos", "tag_source": "wd14", "score": 0.72, "hit_pages": 1},
                    {"work_id": wid, "tag_name": "long_hair", "tag_source": "wd14", "score": 0.91, "hit_pages": 2},
                ],
            )

            # 换新模型重跑 wd14：应清空旧 wd14 误判标签，且原站 work_tags 零污染
            db.upsert_media_ai_batch(
                [
                    {
                        "media_id": mids[0],
                        "work_id": wid,
                        "wd_done": 1,
                        "wd_model": "wd-eva02-large-v3",
                        "media_tags": [{"tag_name": "long_hair", "score": 0.95}],
                    },
                    {
                        "media_id": mids[1],
                        "work_id": wid,
                        "wd_done": 1,
                        "wd_model": "wd-eva02-large-v3",
                        "media_tags": [{"tag_name": "new_accurate_tag", "score": 0.89}],
                    },
                ],
                work_tags=[
                    {"work_id": wid, "tag_name": "long_hair", "tag_source": "wd14", "score": 0.95, "hit_pages": 1},
                    {"work_id": wid, "tag_name": "new_accurate_tag", "tag_source": "wd14", "score": 0.89, "hit_pages": 1},
                ],
            )

            conn = db._get_conn()
            ai_rows = conn.execute(
                "SELECT tag_name, tag_source FROM ai_work_tags WHERE work_id = ? ORDER BY tag_name",
                (wid,),
            ).fetchall()
            ai_pairs = {(r["tag_name"], r["tag_source"]) for r in ai_rows}
            self.assertNotIn(("old_false_pos", "wd14"), ai_pairs)
            self.assertIn(("long_hair", "wd14"), ai_pairs)
            self.assertIn(("new_accurate_tag", "wd14"), ai_pairs)

            # 原站 work_tags 零污染
            orig_rows = conn.execute(
                """
                SELECT tg.name FROM work_tags wt
                JOIN tags tg ON tg.id = wt.tag_id
                WHERE wt.work_id = ?
                """,
                (wid,),
            ).fetchall()
            self.assertEqual([r["name"] for r in orig_rows], ["OrigTag"])

            # 覆盖率统计保留已跑过的 face_model 并更新 wd_model
            stats = db.get_model_coverage_stats()
            self.assertEqual(stats["tagged_works"], 1)
            self.assertEqual(stats["wd_models"], {"wd-eva02-large-v3": {"works": 1, "media": 2}})
            self.assertEqual(stats["face_models"], {"buffalo_l": {"works": 1, "media": 1}})
        finally:
            db.close_all()

    def test_rating_locked_protection_and_validation(self) -> None:
        db = MediaDatabase(os.path.join(self.root, "rating_lock.db"))
        try:
            _, wid, mids = _seed_work(db, source="alpha", work_id="w_lock")
            db.upsert_media_ai_batch(
                [{"media_id": mids[0], "work_id": wid, "wd_done": 1, "wd_model": "wd-v3", "rating_level": "r15"}]
            )
            detail1 = db.get_work_detail(wid)
            assert detail1 is not None
            self.assertEqual(detail1["rating_level"], "r15")
            self.assertFalse(detail1["rating_locked"])

            locked = db.set_work_rating_locked(wid, "r18")
            assert locked is not None
            self.assertEqual(locked["rating_level"], "r18")
            self.assertTrue(locked["rating_locked"])

            # 自动重跑（含 media_items 与 work_summaries）不得覆盖人工锁定的 rating_level
            db.upsert_media_ai_batch(
                [{"media_id": mids[0], "work_id": wid, "wd_done": 1, "wd_model": "wd-v4", "rating_level": "all_ages"}],
                work_summaries=[{"work_id": wid, "rating_level": "all_ages"}],
            )
            detail2 = db.get_work_detail(wid)
            assert detail2 is not None
            self.assertEqual(detail2["rating_level"], "r18")
            self.assertTrue(detail2["rating_locked"])

            # 故障注入：非法 rating_level 与不存在的 work_id
            with self.assertRaises(ValueError):
                db.set_work_rating_locked(wid, "nsfw_invalid")
            self.assertIsNone(db.set_work_rating_locked(999999, "r15"))
        finally:
            db.close_all()

    def test_store_wide_use_strict_threshold_and_zero_badge_merge(self) -> None:
        db = MediaDatabase(os.path.join(self.root, "threshold.db"))
        try:
            cid, wid, mids = _seed_work(
                db,
                source="alpha",
                work_id="w_th",
                tags=[{"name": "Blue_Eyes", "translated_name": "蓝眼", "namespace": "general"}],
            )
            db.upsert_media_ai_batch(
                [{"media_id": mids[0], "work_id": wid, "wd_done": 1, "wd_model": "wd-v3"}],
                work_tags=[
                    {"work_id": wid, "tag_name": "blue_eyes", "namespace": "general", "score": 0.92},
                    {"work_id": wid, "tag_name": "borderline_gen", "namespace": "general", "score": 0.40},
                    {"work_id": wid, "tag_name": "strong_gen", "namespace": "general", "score": 0.80},
                    {"work_id": wid, "tag_name": "borderline_char", "namespace": "character", "score": 0.78},
                    {"work_id": wid, "tag_name": "strong_char", "namespace": "character", "score": 0.91},
                ],
            )
            db.sync_works_fts_batch([wid])

            # 默认活跃阈值 (general=0.45, character=0.85)：原站 tags 与 AI ai_tags 严格分离
            detail = db.get_work_detail(wid)
            assert detail is not None
            tag_names = [t["name"] for t in detail["tags"]]
            self.assertEqual(tag_names, ["Blue_Eyes"])  # 原站标签保持纯净，不含 AI 标签
            ai_tag_names = [t["name"] for t in detail["ai_tags"]]
            self.assertIn("strong_gen", ai_tag_names)
            self.assertIn("strong_char", ai_tag_names)
            self.assertNotIn("borderline_gen", ai_tag_names)
            self.assertNotIn("borderline_char", ai_tag_names)
            # 原站 tags 与 AI ai_tags 为独立通道：各自保留去重后的 blue_eyes
            self.assertEqual(len([n for n in ai_tag_names if n.lower() == "blue_eyes"]), 1)
            for tg in detail["tags"]:
                self.assertNotIn("is_ai", tg)
                self.assertNotIn("tag_source", tg)

            # #tag 联合查询与联想遵循阈值
            self.assertEqual(db.query_works_stream(query="#strong_gen")["total"], 1)
            self.assertEqual(db.query_works_stream(query="#strong_char")["total"], 1)
            self.assertEqual(db.query_works_stream(query="#borderline_gen")["total"], 0)
            self.assertEqual(db.query_works_stream(query="#borderline_char")["total"], 0)

            sug_strong = db.query_search_suggestions("strong")
            self.assertEqual({t["name"] for t in sug_strong["tags"]}, {"strong_gen", "strong_char"})
            sug_border = db.query_search_suggestions("borderline")
            self.assertEqual(sug_border["tags"], [])
            sug_blue = db.query_search_suggestions("blue_eyes")
            self.assertEqual(len(sug_blue["tags"]), 1)
            self.assertEqual(sug_blue["tags"][0]["name"], "Blue_Eyes")
            self.assertEqual(sug_blue["tags"][0]["work_count"], 1)

            # 动态下调阈值（0 重跑）：低门槛留存标签立即生效
            db.set_ai_tag_thresholds({"general": 0.36, "character": 0.75})
            self.assertEqual(db.query_works_stream(query="#borderline_gen")["total"], 1)
            self.assertEqual(db.query_works_stream(query="#borderline_char")["total"], 1)
            self.assertEqual(len(db.query_search_suggestions("borderline")["tags"]), 2)
            detail_low = db.get_work_detail(wid)
            assert detail_low is not None
            self.assertEqual([t["name"] for t in detail_low["tags"]], ["Blue_Eyes"])
            self.assertIn("borderline_gen", [t["name"] for t in detail_low["ai_tags"]])

            # 清空文件夹 AI 数据并重刷 FTS（无痕还原，原站标签完好）
            cleared = db.clear_folder_ai_data(cid)
            self.assertEqual(cleared["cleared_work_ids"], [wid])
            self.assertEqual(db.query_works_stream(query="#strong_gen")["total"], 0)
            self.assertEqual(db.query_works_stream(query="strong_gen")["total"], 0)
            self.assertEqual(db.query_works_stream(query="#Blue_Eyes")["total"], 1)
        finally:
            db.close_all()

    def test_search_syntax_rating_and_has_face_filters_and_fast_path(self) -> None:
        parsed = parse_search_query("rating:R18 has:face #cat starry")
        self.assertEqual(parsed["rating_level"], "r18")
        self.assertTrue(parsed["has_faces"])
        self.assertEqual(parsed["tags"], ["cat"])
        self.assertEqual(parsed["or_groups"], [["starry"]])

        parsed_bad = parse_search_query("rating:invalid_lv")
        self.assertIsNone(parsed_bad["rating_level"])
        self.assertTrue(parsed_bad["errors"])
        self.assertEqual(parsed_bad["or_groups"], [])

        db = MediaDatabase(os.path.join(self.root, "filters.db"))
        try:
            _, w1, m1 = _seed_work(db, source="alpha", work_id="wf_1")
            _, w2, m2 = _seed_work(db, source="alpha", work_id="wf_2")
            _, w3, _ = _seed_work(db, source="alpha", work_id="wf_3")

            # 无 AI 数据零开销快路径
            self.assertEqual(db.query_works_stream(query="rating:unrated")["total"], 3)
            self.assertEqual(db.query_works_stream(query="rating:r18")["total"], 0)
            self.assertEqual(db.query_works_stream(query="has:face")["total"], 0)

            db.upsert_media_ai_batch(
                [
                    {
                        "media_id": m1[0],
                        "work_id": w1,
                        "wd_done": 1,
                        "wd_model": "wd-v3",
                        "rating_level": "r18",
                        "face_done": 1,
                        "face_model": "scrfd",
                        "faces": [{"face_index": 0, "bbox": [10, 20, 80, 90], "score": 0.96}],
                    },
                    {
                        "media_id": m2[0],
                        "work_id": w2,
                        "wd_done": 1,
                        "wd_model": "wd-v3",
                        "rating_level": "all_ages",
                        "face_done": 1,
                        "face_model": "scrfd",
                        "faces": [],
                    },
                ]
            )

            r18_res = db.query_works_stream(query="rating:r18")
            self.assertEqual([it["id"] for it in r18_res["items"]], [w1])

            all_ages_res = db.query_works_stream(query="rating:all_ages")
            self.assertEqual([it["id"] for it in all_ages_res["items"]], [w2])

            unrated_res = db.query_works_stream(query="rating:unrated")
            self.assertEqual([it["id"] for it in unrated_res["items"]], [w3])

            face_res = db.query_works_stream(query="has:face")
            self.assertEqual([it["id"] for it in face_res["items"]], [w1])
        finally:
            db.close_all()

    def test_on_delete_cascade_and_tx_rollback_fault_injection(self) -> None:
        db = MediaDatabase(os.path.join(self.root, "cascade.db"))
        try:
            _, wid, mids = _seed_work(db, source="alpha", work_id="w_cas", media_count=2)
            db.upsert_media_ai_batch(
                [
                    {
                        "media_id": mids[0],
                        "work_id": wid,
                        "wd_done": 1,
                        "wd_model": "wd-v3",
                        "rating_level": "r15",
                        "media_tags": [{"tag_name": "sky", "score": 0.9}],
                        "faces": [{"face_index": 0, "bbox": [1, 2, 3, 4], "score": 0.9}],
                    },
                    {
                        "media_id": mids[1],
                        "work_id": wid,
                        "wd_done": 1,
                        "wd_model": "wd-v3",
                        "rating_level": "r15",
                        "media_tags": [{"tag_name": "cloud", "score": 0.8}],
                    },
                ]
            )

            # 故障注入：批内混入不存在的 media_id 触发外键约束，整批回滚不留半成品
            with self.assertRaises(sqlite3.IntegrityError):
                db.upsert_media_ai_batch(
                    [
                        {"media_id": mids[0], "work_id": wid, "wd_model": "corrupted_model", "wd_done": 1},
                        {"media_id": 999999, "work_id": wid, "wd_model": "corrupted_model", "wd_done": 1},
                    ]
                )
            conn = db._get_conn()
            model_after_fail = conn.execute(
                "SELECT wd_model FROM media_ai_state WHERE media_id = ?", (mids[0],)
            ).fetchone()[0]
            self.assertEqual(model_after_fail, "wd-v3")

            # 删除单个 media_file 触发级联清理
            conn.execute("DELETE FROM media_files WHERE id = ?", (mids[0],))
            conn.commit()
            self.assertIsNone(
                conn.execute("SELECT 1 FROM media_ai_state WHERE media_id = ?", (mids[0],)).fetchone()
            )
            self.assertIsNone(
                conn.execute("SELECT 1 FROM ai_media_tags WHERE media_id = ?", (mids[0],)).fetchone()
            )
            self.assertIsNone(
                conn.execute("SELECT 1 FROM media_faces WHERE media_id = ?", (mids[0],)).fetchone()
            )

            # 删除整个 work 触发 5 表全部零残留级联清理
            db.delete_work(wid, delete_disk_files=False)
            for tbl in ("media_ai_state", "ai_work_tags", "ai_media_tags", "work_ai_summary", "media_faces"):
                cnt = int(conn.execute(f"SELECT COUNT(*) FROM {tbl} WHERE work_id = ?", (wid,)).fetchone()[0])
                self.assertEqual(cnt, 0, f"{tbl} should have 0 rows after work deletion")
        finally:
            db.close_all()

    def test_cross_source_isolation_in_hub(self) -> None:
        hub = MultiSourceDatabaseHub(
            {
                "src_a": MediaDatabase(os.path.join(self.root, "src_a.db")),
                "src_b": MediaDatabase(os.path.join(self.root, "src_b.db")),
            }
        )
        try:
            c_a, w_a, m_a = _seed_work(hub.get_db("src_a"), source="src_a", work_id="shared_1")
            c_b, w_b, m_b = _seed_work(hub.get_db("src_b"), source="src_b", work_id="shared_1")
            # 两分库自增 ID 均为 1，严格验证 (source, work_id) 隔离
            self.assertEqual(w_a, 1)
            self.assertEqual(w_b, 1)

            hub.upsert_media_ai_batch(
                [
                    {
                        "media_id": m_a[0],
                        "work_id": w_a,
                        "wd_done": 1,
                        "wd_model": "wd-a",
                        "rating_level": "r18",
                        "face_done": 1,
                        "face_model": "scrfd",
                        "faces": [{"face_index": 0, "bbox": [0, 0, 50, 50], "score": 0.95}],
                    }
                ],
                source="src_a",
                work_tags=[{"work_id": w_a, "tag_name": "alpha_only_tag", "score": 0.90}],
            )
            hub.upsert_media_ai_batch(
                [
                    {
                        "media_id": m_b[0],
                        "work_id": w_b,
                        "wd_done": 1,
                        "wd_model": "wd-b",
                        "rating_level": "all_ages",
                    }
                ],
                source="src_b",
                work_tags=[{"work_id": w_b, "tag_name": "beta_only_tag", "score": 0.88}],
            )

            det_a = hub.get_work_detail(w_a, source="src_a")
            det_b = hub.get_work_detail(w_b, source="src_b")
            assert det_a is not None and det_b is not None
            self.assertEqual([t["name"] for t in det_a["tags"]], [])
            self.assertEqual([t["name"] for t in det_a["ai_tags"]], ["alpha_only_tag"])
            self.assertEqual(det_a["rating_level"], "r18")
            self.assertEqual([t["name"] for t in det_b["tags"]], [])
            self.assertEqual([t["name"] for t in det_b["ai_tags"]], ["beta_only_tag"])
            self.assertEqual(det_b["rating_level"], "all_ages")

            r18_stream = hub.query_works_stream(query="rating:r18")
            self.assertEqual([(it["source"], it["id"]) for it in r18_stream["items"]], [("src_a", w_a)])

            face_stream = hub.query_works_stream(query="has:face")
            self.assertEqual([(it["source"], it["id"]) for it in face_stream["items"]], [("src_a", w_a)])

            beta_stream = hub.query_works_stream(query="#beta_only_tag")
            self.assertEqual([(it["source"], it["id"]) for it in beta_stream["items"]], [("src_b", w_b)])

            cov = hub.get_model_coverage_stats()
            self.assertEqual(cov["tagged_works"], 2)
            self.assertIn("wd-a", cov["wd_models"])
            self.assertIn("wd-b", cov["wd_models"])

            # 按源清空不影响另一源
            hub.clear_folder_ai_data(c_a, source="src_a")
            self.assertEqual(hub.query_works_stream(query="#alpha_only_tag")["total"], 0)
            self.assertEqual(hub.query_works_stream(query="#beta_only_tag")["total"], 1)
        finally:
            hub.close_all()

    def test_p0_ai_tag_and_rating_queries_use_indexes(self) -> None:
        """P0 回归：验证 ai_work_tags 精确/前缀查询命中覆盖索引，rating/has:face 使用 EXISTS 不拉全表。"""
        db = MediaDatabase(os.path.join(self.root, "idx_plan.db"))
        try:
            _, w1, m1 = _seed_work(db, source="alpha", work_id="wi_1")
            db.upsert_media_ai_batch(
                [
                    {
                        "media_id": m1[0],
                        "work_id": w1,
                        "wd_done": 1,
                        "wd_model": "wd-v3",
                        "rating_level": "r18",
                        "face_done": 1,
                        "face_model": "scrfd",
                        "faces": [{"face_index": 0, "bbox": [1, 2, 30, 40], "score": 0.95}],
                    }
                ],
                work_tags=[{"work_id": w1, "tag_name": "silver_hair", "score": 0.92}],
            )
            conn = db._get_conn()
            plan_exact = " | ".join(
                str(r[3])
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT work_id FROM ai_work_tags WHERE tag_name IN (SELECT value FROM json_each(?))",
                    ('["silver_hair"]',),
                ).fetchall()
            )
            self.assertIn("idx_ai_work_tags_tag_score", plan_exact)

            plan_prefix = " | ".join(
                str(r[3])
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT work_id FROM ai_work_tags WHERE tag_name >= ? AND tag_name < ?",
                    ("silver", "silver\uffff"),
                ).fetchall()
            )
            self.assertIn("idx_ai_work_tags_tag_score", plan_prefix)

            plan_rating = " | ".join(
                str(r[3])
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT w.id FROM works w WHERE w.trashed_at = 0"
                    " AND EXISTS (SELECT 1 FROM work_ai_summary was WHERE was.work_id = w.id AND was.rating_level = ?)",
                    ("r18",),
                ).fetchall()
            )
            self.assertNotIn("json_each", plan_rating)
            self.assertIn("SEARCH was USING INTEGER PRIMARY KEY", plan_rating)

            # 验证实际流查询与联想走新路径结果准确（#标签严格精确匹配，不前缀降级）
            self.assertEqual(db.query_works_stream(query="#silver_hair")["total"], 1)
            self.assertEqual(db.query_works_stream(query="#silver")["total"], 0)
            self.assertEqual(db.query_works_stream(query="silver")["total"], 1)
            self.assertEqual(db.query_works_stream(query="rating:r18 has:face")["total"], 1)
            sug = db.query_search_suggestions("silver")
            self.assertIn("silver_hair", [t["name"] for t in sug["tags"]])
        finally:
            db.close_all()

    def test_p1_cross_batch_namespace_preservation_and_chunked_clear(self) -> None:
        """验证跨批保留 character 命名空间与 clear_folder_ai_data 分批清理。"""
        from core.db.ai_tag_ops import clear_folder_ai_data, upsert_media_ai_batch

        with tempfile.TemporaryDirectory() as td:
            lib_dir = os.path.join(td, "library")
            os.makedirs(os.path.join(lib_dir, "creatorA"), exist_ok=True)
            db_path = os.path.join(td, "site.db")
            db = MediaDatabase(db_path)
            db.set_library_root(lib_dir)
            try:
                c1, w1, m1 = _seed_work(db, source="site", creator_handle="creatorA", work_id="w_multi", media_count=2)
                m_p1, m_p2 = m1[0], m1[1]

                # 第 1 批写入 page 1：包含 character 命名空间标签
                upsert_media_ai_batch(
                    db,
                    [
                        {
                            "media_id": m_p1,
                            "work_id": w1,
                            "wd_done": 1,
                            "wd_model": "wd-v3",
                            "tag_source": "wd14",
                            "media_tags": [
                                {"tag_name": "hatsune_miku", "namespace": "character", "translated_name": "初音未来", "score": 0.80},
                            ],
                        }
                    ],
                )
                # 第 2 批只更新 page 2（不含 hatsune_miku），触发 auto_sources 从 ai_media_tags 聚合
                upsert_media_ai_batch(
                    db,
                    [
                        {
                            "media_id": m_p2,
                            "work_id": w1,
                            "wd_done": 1,
                            "wd_model": "wd-v3",
                            "tag_source": "wd14",
                            "media_tags": [
                                {"tag_name": "blue_sky", "namespace": "general", "score": 0.90},
                            ],
                        }
                    ],
                )
                conn = db._get_conn()
                row = conn.execute(
                    "SELECT namespace, translated_name FROM ai_work_tags WHERE work_id = ? AND tag_name = 'hatsune_miku'",
                    (w1,),
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row["namespace"], "character")
                self.assertEqual(row["translated_name"], "初音未来")

                # 准备多本作品验证 clear_folder_ai_data 分批清理（chunk_size=1）
                _, w2, m2 = _seed_work(db, source="site", creator_handle="creatorA", work_id="w_extra", media_count=1)
                upsert_media_ai_batch(
                    db,
                    [{"media_id": m2[0], "work_id": w2, "wd_done": 1, "wd_model": "wd-v3"}],
                    work_tags=[{"work_id": w2, "tag_name": "sunset", "score": 0.9}],
                )
                clear_ret = clear_folder_ai_data(db, c1, chunk_size=1)
                self.assertEqual(clear_ret["cleared_work_count"], 2)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM ai_work_tags").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM media_ai_state").fetchone()[0], 0)
            finally:
                db.close_all()

    def test_coverage_stats_empty_short_circuit_no_group_by(self) -> None:
        """验证空库与空族短路：get_model_coverage_stats 返回全零且不执行 media_ai_state GROUP BY。"""
        from core.db.ai_tag_ops import get_model_coverage_stats

        db = MediaDatabase(os.path.join(self.root, "cov_empty.db"))
        try:
            conn = db._get_conn()
            traced_sql: list[str] = []
            conn.set_trace_callback(traced_sql.append)
            try:
                stats = get_model_coverage_stats(db)
            finally:
                conn.set_trace_callback(None)

            self.assertEqual(
                stats,
                {
                    "total_works": 0,
                    "total_media": 0,
                    "tagged_works": 0,
                    "faced_works": 0,
                    "wd_models": {},
                    "face_models": {},
                    "wd_model_precisions": [],
                },
            )
            group_by_mas = [
                sql for sql in traced_sql
                if "media_ai_state" in sql.lower() and "group by" in sql.lower()
            ]
            self.assertEqual(group_by_mas, [], f"unexpected GROUP BY queries: {group_by_mas}")

            # 仅有 wd_done 时，仅跳过 face_model 的 GROUP BY
            _, wid, mids = _seed_work(db, source="alpha", work_id="wd_only", media_count=1)
            db.upsert_media_ai_batch(
                [{"media_id": mids[0], "work_id": wid, "wd_done": 1, "wd_model": "wd-v3", "wd_precision": "fp16"}]
            )
            traced_sql.clear()
            conn.set_trace_callback(traced_sql.append)
            try:
                stats_wd = get_model_coverage_stats(db)
            finally:
                conn.set_trace_callback(None)
            self.assertEqual(stats_wd["tagged_works"], 1)
            self.assertEqual(stats_wd["faced_works"], 0)
            self.assertEqual(stats_wd["face_models"], {})
            self.assertFalse(any("face_model" in sql.lower() and "group by" in sql.lower() for sql in traced_sql))
        finally:
            db.close_all()

    def test_coverage_stats_mixed_fp32_fp16_same_work(self) -> None:
        """验证同作品跨 fp32+fp16 混页：wd_models[model].works 去重计为 1，精度维度分别统计。"""
        from core.db.ai_tag_ops import get_model_coverage_stats

        db = MediaDatabase(os.path.join(self.root, "cov_mixed.db"))
        try:
            _, wid, mids = _seed_work(db, source="alpha", work_id="w_mix", media_count=2)
            db.upsert_media_ai_batch(
                [
                    {"media_id": mids[0], "work_id": wid, "wd_done": 1, "wd_model": "wd-eva02", "wd_precision": "fp32"},
                    {"media_id": mids[1], "work_id": wid, "wd_done": 1, "wd_model": "wd-eva02", "wd_precision": "fp16"},
                ]
            )
            stats = get_model_coverage_stats(db)
            self.assertEqual(stats["total_works"], 1)
            self.assertEqual(stats["total_media"], 2)
            self.assertEqual(stats["tagged_works"], 1)
            self.assertEqual(stats["faced_works"], 0)
            self.assertEqual(stats["wd_models"], {"wd-eva02": {"works": 1, "media": 2}})
            self.assertEqual(
                stats["wd_model_precisions"],
                [
                    {"model_id": "wd-eva02", "precision": "fp16", "works": 1, "media": 1},
                    {"model_id": "wd-eva02", "precision": "fp32", "works": 1, "media": 1},
                ],
            )
        finally:
            db.close_all()

    def test_sync_works_fts_batch_proxy_regression(self) -> None:
        """验证 sync_works_fts_batch 代理至 sync_works_fts_bulk 后返回结构与双 FTS 表检索均正确。"""
        from core.db.ai_tag_ops import sync_works_fts_batch

        db = MediaDatabase(os.path.join(self.root, "fts_proxy.db"))
        try:
            empty_ret = sync_works_fts_batch(db, [])
            self.assertEqual(empty_ret, {"synced_count": 0, "work_ids": [], "elapsed_ms": 0.0})

            _, wid, mids = _seed_work(db, source="alpha", work_id="w_fts", title="Starlight")
            db.upsert_media_ai_batch(
                [{"media_id": mids[0], "work_id": wid, "wd_done": 1, "wd_model": "wd-v3"}],
                work_tags=[{"work_id": wid, "tag_name": "azure_moon", "translated_name": "蓝月", "namespace": "general", "score": 0.80}],
            )
            res = sync_works_fts_batch(db, [wid, wid, 0, -1], thresholds={"general": 0.75}, chunk_size=1)
            self.assertEqual(res["synced_count"], 1)
            self.assertEqual(res["work_ids"], [wid])
            self.assertIsInstance(res["elapsed_ms"], float)

            conn = db._get_conn()
            fts_row = conn.execute(
                "SELECT rowid FROM works_fts WHERE works_fts MATCH ?",
                ('"azure_moon"',),
            ).fetchone()
            self.assertIsNotNone(fts_row)
            self.assertEqual(int(fts_row[0]), wid)

            short_row = conn.execute(
                "SELECT rowid FROM works_fts_short WHERE works_fts_short MATCH ?",
                ('"蓝月"',),
            ).fetchone()
            self.assertIsNotNone(short_row)
            self.assertEqual(int(short_row[0]), wid)

            # 提高阈值后重刷，ai 标签应从 works_fts 与 works_fts_short 同步移除
            res_high = sync_works_fts_batch(db, [wid], thresholds={"general": 0.90})
            self.assertEqual(res_high["synced_count"], 1)
            self.assertIsNone(
                conn.execute("SELECT rowid FROM works_fts WHERE works_fts MATCH ?", ('"azure_moon"',)).fetchone()
            )
            self.assertIsNone(
                conn.execute("SELECT rowid FROM works_fts_short WHERE works_fts_short MATCH ?", ('"蓝月"',)).fetchone()
            )
        finally:
            db.close_all()


if __name__ == "__main__":
    unittest.main()
