"""测试任务卡 3：移除哈基米「捕猎图集 · 」前缀、清除 content_text/alt_text 及 016 存量迁移。"""

from __future__ import annotations

import importlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from core.db import MediaDatabase
from plugins.hunter.promote_service import promote_candidate_to_library
from plugins.hunter.session_store import HunterSessionStore


_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


class TestHunterPrefixAndAltCleanup(unittest.TestCase):
    def test_promote_omits_prefix_content_text_and_alt_text(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            data_dir = pdir / "data"
            staging_dir = data_dir / "staging" / "s1"
            staging_dir.mkdir(parents=True, exist_ok=True)
            img_path = staging_dir / "sample.png"
            img_path.write_bytes(_TINY_PNG)

            store = HunterSessionStore(str(data_dir / "hunter_sessions.db"))
            hunter_db = MediaDatabase(str(data_dir / "hunter.db"))
            try:
                sess = store.create_session(title="cleanup-test")
                store.add_candidate(
                    sess["id"],
                    {
                        "source_site": "pixiv",
                        "source_work_id": "12345678",
                        "source_url": "https://www.pixiv.net/artworks/12345678",
                        "title": "Starry Night",
                        "preview_url": "",
                        "original_url": "",
                        "staging_path": str(img_path),
                        "width": 1200,
                        "height": 800,
                        "taste_score": 0.95,
                        "vlm_score": 0.0,
                        "vlm_reason": "Pixiv 热度 5678",
                        "suggested_tags": ["night_sky"],
                    },
                )
                cands = store.list_candidates(sess["id"], decision="pending")
                out = promote_candidate_to_library(
                    store=store,
                    session=sess,
                    candidate=cands[0],
                    plugin_dir=str(pdir),
                    plugin_cfg={
                        "paths": {"library_path": str(pdir / "lib")},
                        "runtime": {"write_session_tags": False},
                    },
                    hunter_db=hunter_db,
                )
                self.assertIsNotNone(out["work_row_id"])

                conn = hunter_db._get_conn()
                crow = conn.execute(
                    "SELECT display_name, handle FROM creators WHERE source = 'hunter' AND handle = 'hunter_pixiv'"
                ).fetchone()
                self.assertEqual(str(crow["display_name"]), "PIXIV")

                wrow = conn.execute(
                    "SELECT title, content_text FROM works WHERE id = ?",
                    (out["work_row_id"],),
                ).fetchone()
                self.assertEqual(str(wrow["title"]), "Starry Night")
                self.assertEqual(str(wrow["content_text"]), "")

                mrow = conn.execute(
                    "SELECT alt_text FROM media_files WHERE work_id = ?",
                    (out["work_row_id"],),
                ).fetchone()
                self.assertEqual(str(mrow["alt_text"]), "")

                # 详情接口返回的 alt_text 与 content_text 均为空
                detail = hunter_db.get_work_detail(int(out["work_row_id"]))
                self.assertIsNotNone(detail)
                self.assertEqual(detail["content_text"], "")
                self.assertEqual(detail["media_files"][0]["alt_text"], "")
            finally:
                hunter_db.close_all()
                store.close_all()

    def test_scanner_normalizes_hunter_folder_display_name(self):
        with tempfile.TemporaryDirectory() as td:
            lib_root = Path(td) / "library"
            (lib_root / "hunter_pixiv").mkdir(parents=True, exist_ok=True)
            (lib_root / "hunter_danbooru").mkdir(parents=True, exist_ok=True)
            (lib_root / "hunter_pixiv" / "pixiv_99001_p0.png").write_bytes(_TINY_PNG)
            (lib_root / "hunter_danbooru" / "danbooru_88002_p0.png").write_bytes(_TINY_PNG)

            db = MediaDatabase(str(Path(td) / "hunter.db"))
            try:
                res = db.scan_library_folder("hunter", str(lib_root), probe_dimensions=False)
                self.assertTrue(res["ok"])
                rows = db._get_conn().execute(
                    "SELECT handle, display_name FROM creators WHERE source = 'hunter' ORDER BY handle ASC"
                ).fetchall()
                by_handle = {str(r["handle"]): str(r["display_name"]) for r in rows}
                self.assertEqual(by_handle["hunter_danbooru"], "DANBOORU")
                self.assertEqual(by_handle["hunter_pixiv"], "PIXIV")
            finally:
                db.close_all()

    def test_migration_016_cleans_legacy_prefix_content_alt_fts_and_is_idempotent(self):
        mig = importlib.import_module("tools.migrations.016_hunter_strip_prefix_and_alt")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hunter_data = root / "plugins" / "hunter" / "data"
            hunter_data.mkdir(parents=True, exist_ok=True)
            db_path = hunter_data / "hunter.db"

            # 写入过期冷启动快照
            data_dir = root / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            snap_path = data_dir / "bootstrap_snapshot.json"
            snap_path.write_text(json.dumps({"version": 1}), encoding="utf-8")

            # 构造包含旧前缀、旧 content_text 与旧 alt_text 的 hunter.db
            db = MediaDatabase(str(db_path))
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "hunter",
                            "work_id": "pixiv_1001",
                            "creator_handle": "hunter_pixiv",
                            "creator_display_name": "捕猎图集 · PIXIV",
                            "author_handle": "hunter_pixiv",
                            "author_name": "捕猎图集 · PIXIV",
                            "folder_rel_path": "hunter_pixiv",
                            "title": "Moonlight Sakura",
                            "content_text": "Pixiv 热度 9999 旧正文",
                            "tags": [{"name": "sakura", "namespace": "hunter"}],
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "hunter_pixiv/pixiv_1001_p0.png",
                                    "media_type": "image",
                                    "width": 100,
                                    "height": 100,
                                    "file_size": 123,
                                    "file_mtime": 1700000000,
                                    "alt_text": "Pixiv 热度 9999 旧Alt",
                                }
                            ],
                        },
                        {
                            "source": "hunter",
                            "work_id": "danbooru_2002",
                            "creator_handle": "hunter_danbooru",
                            "creator_display_name": "捕猎图集·DANBOORU",
                            "folder_rel_path": "hunter_danbooru",
                            "title": "Ocean Breeze",
                            "content_text": "Danbooru 热度 512",
                            "tags": [{"name": "ocean", "namespace": "hunter"}],
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "hunter_danbooru/danbooru_2002_p0.png",
                                    "media_type": "image",
                                    "width": 100,
                                    "height": 100,
                                    "file_size": 123,
                                    "file_mtime": 1700000000,
                                    "alt_text": "Danbooru 热度 512",
                                }
                            ],
                        },
                    ]
                )
            finally:
                db.close_all()

            # 首次执行迁移
            res1 = mig.migrate(str(root))
            self.assertFalse(res1["skipped"])
            self.assertEqual(res1["updated_creators"], 2)
            self.assertEqual(res1["updated_work_authors"], 1)
            self.assertEqual(res1["cleared_content_works"], 2)
            self.assertEqual(res1["cleared_alt_medias"], 2)
            self.assertEqual(res1["resynced_fts_works"], 2)
            self.assertTrue(res1["removed_snapshot"])
            self.assertFalse(snap_path.exists())

            # 确认已创建 7 天迁移备份目录与 manifest.json
            backup_dir = res1["backup_dir"]
            self.assertIsNotNone(backup_dir)
            self.assertTrue(os.path.isfile(os.path.join(backup_dir, "manifest.json")))
            self.assertTrue(
                os.path.isfile(os.path.join(backup_dir, "files", "plugins", "hunter", "data", "hunter.db"))
            )

            # 校验数据库字段与 FTS 同步结果
            check_db = MediaDatabase(str(db_path))
            try:
                conn = check_db._get_conn()
                c_rows = conn.execute(
                    "SELECT handle, display_name FROM creators WHERE source = 'hunter' ORDER BY handle ASC"
                ).fetchall()
                self.assertEqual(
                    {str(r["handle"]): str(r["display_name"]) for r in c_rows},
                    {"hunter_danbooru": "DANBOORU", "hunter_pixiv": "PIXIV"},
                )

                w_rows = conn.execute(
                    "SELECT work_id, author_name, content_text FROM works WHERE source = 'hunter'"
                ).fetchall()
                for wr in w_rows:
                    self.assertEqual(str(wr["content_text"]), "")
                    self.assertFalse(str(wr["author_name"]).startswith("捕猎图集"))

                m_rows = conn.execute("SELECT alt_text FROM media_files").fetchall()
                for mr in m_rows:
                    self.assertEqual(str(mr["alt_text"]), "")

                # FTS 不再命中旧正文/旧 Alt，但仍能命中标题与标签
                self.assertEqual(check_db.query_works_stream(query="旧正文")["total"], 0)
                self.assertEqual(check_db.query_works_stream(query="旧Alt")["total"], 0)
                self.assertEqual(check_db.query_works_stream(query="Moonlight")["total"], 1)
                self.assertEqual(check_db.query_works_stream(query="sakura")["total"], 1)

                fts_creators = [
                    str(r["creator_text"])
                    for r in conn.execute("SELECT creator_text FROM works_fts").fetchall()
                ]
                for ct in fts_creators:
                    self.assertNotIn("捕猎图集", ct)
            finally:
                check_db.close_all()

            # 二次执行严格幂等，不再写库也不生成新备份
            backups_root = root / "data" / "migration_backups"
            before_backups = sorted(p.name for p in backups_root.iterdir())
            res2 = mig.migrate(str(root))
            self.assertTrue(res2["skipped"])
            self.assertIsNone(res2["backup_dir"])
            after_backups = sorted(p.name for p in backups_root.iterdir())
            self.assertEqual(before_backups, after_backups)


if __name__ == "__main__":
    unittest.main()
