"""
默认媒体库路径 (PhanesDBDB/<id>)、数据库纯相对路径动态拼接与迁移 021 离线测试。
"""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from PIL import Image

from core.db import CURRENT_SCHEMA_VERSION, MediaDatabase, MultiSourceDatabaseHub
from core.plugin_manager import ManagedPlugin
from core.plugin_sdk import resolve_plugin_library_path


PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestRelativeLibraryPathsAndMigration021(unittest.TestCase):
    def test_all_plugins_declare_phanesdbdb_default_and_gitignored(self):
        gitignore_lines = [
            line.strip()
            for line in (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        ]
        self.assertIn("PhanesDBDB/", gitignore_lines)
        self.assertTrue((PROJECT_ROOT / "PhanesDBDB").is_dir())

        for pid in ("twitter", "pixiv", "ehentai", "hunter"):
            pdir = PROJECT_ROOT / "plugins" / pid
            manifest = json.loads((pdir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest.get("default_library_dir"), f"PhanesDBDB/{pid}")

            resolved = resolve_plugin_library_path(str(pdir), {"paths": {"library_path": ""}})
            expected = os.path.abspath(str(PROJECT_ROOT / "PhanesDBDB" / pid))
            self.assertEqual(resolved, expected)

            custom = os.path.abspath(str(PROJECT_ROOT / "PhanesDBDB" / f"_custom_{pid}"))
            self.assertEqual(
                resolve_plugin_library_path(str(pdir), {"paths": {"library_path": custom}}),
                custom,
            )

    def test_db_stores_relative_paths_only_and_relocates_dynamically(self):
        with tempfile.TemporaryDirectory() as td:
            lib_a = Path(td) / "lib_a"
            lib_b = Path(td) / "lib_b"
            artist_dir_a = lib_a / "Alice(alice)"
            artist_dir_a.mkdir(parents=True)
            img_a = artist_dir_a / "1001-0.png"
            Image.new("RGB", (320, 240), color=(20, 40, 80)).save(img_a)

            db_path = Path(td) / "twitter.db"
            hub = MultiSourceDatabaseHub()
            db = hub.register_db("twitter", str(db_path), library_root=str(lib_a))
            try:
                conn = db._get_conn()
                c_cols = {r["name"] for r in conn.execute("PRAGMA table_info(creators)").fetchall()}
                w_cols = {r["name"] for r in conn.execute("PRAGMA table_info(works)").fetchall()}
                m_cols = {r["name"] for r in conn.execute("PRAGMA table_info(media_files)").fetchall()}
                self.assertNotIn("library_root", c_cols)
                self.assertNotIn("cover_library_root", w_cols)
                self.assertNotIn("library_root", m_cols)
                self.assertEqual(
                    int(conn.execute("PRAGMA user_version").fetchone()[0]),
                    CURRENT_SCHEMA_VERSION,
                )

                scan_res = hub.scan_library_folder("twitter", str(lib_a), probe_dimensions=True)
                self.assertTrue(scan_res["ok"])
                self.assertEqual(scan_res["new_works"], 1)

                wid = int(conn.execute("SELECT id FROM works LIMIT 1").fetchone()["id"])
                cid = int(conn.execute("SELECT id FROM creators LIMIT 1").fetchone()["id"])

                # 命中 LRU 缓存：初始指向 lib_a
                info_a = hub.resolve_media_path_by_work(wid, 0, source="twitter")
                self.assertIsNotNone(info_a)
                assert info_a is not None
                self.assertEqual(os.path.normcase(info_a["full_path"]), os.path.normcase(str(img_a)))
                self.assertEqual(
                    os.path.normcase(hub.get_creator_detail(cid, source="twitter")["library_root"]),
                    os.path.normcase(str(lib_a)),
                )

                # 模拟用户搬移本地媒体库目录并修改配置，无需重新扫库或迁移 DB
                shutil.move(str(lib_a), str(lib_b))
                changed = hub.set_library_root("twitter", str(lib_b))
                self.assertTrue(changed)

                img_b = lib_b / "Alice(alice)" / "1001-0.png"
                info_b = hub.resolve_media_path_by_work(wid, 0, source="twitter")
                self.assertIsNotNone(info_b)
                assert info_b is not None
                self.assertEqual(os.path.normcase(info_b["full_path"]), os.path.normcase(str(img_b)))
                self.assertTrue(os.path.isfile(info_b["full_path"]))

                detail_b = hub.get_work_detail(wid, source="twitter")
                self.assertIsNotNone(detail_b)
                assert detail_b is not None
                self.assertEqual(
                    os.path.normcase(detail_b["media_files"][0]["full_path"]),
                    os.path.normcase(str(img_b)),
                )
                creator_b = hub.get_creator_detail(cid, source="twitter")
                self.assertIsNotNone(creator_b)
                assert creator_b is not None
                self.assertEqual(os.path.normcase(creator_b["library_root"]), os.path.normcase(str(lib_b)))

                # 删除作品时正确删除新目录中的文件
                del_res = hub.delete_work(wid, delete_disk_files=True, source="twitter")
                self.assertEqual(del_res["removed_disk_files"], 1)
                self.assertFalse(img_b.exists())
            finally:
                hub.close_all()

    def test_migration_021_drops_legacy_columns_and_moves_hunter_library(self):
        mig021 = importlib.import_module("tools.migrations.021_relative_media_paths_and_default_dir")
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td)
            hunter_data = proj / "plugins" / "hunter" / "data"
            hunter_data.mkdir(parents=True)
            legacy_lib = hunter_data / "library" / "hunter_pixiv"
            legacy_lib.mkdir(parents=True)
            legacy_img = legacy_lib / "99999_p0.jpg"
            legacy_img.write_bytes(b"\xff\xd8\xff\xd9")

            # 构造 v6 旧表结构（含 library_root / cover_library_root 三列）
            db_path = hunter_data / "hunter.db"
            conn = sqlite3.connect(str(db_path))
            try:
                conn.executescript(
                    """
                    CREATE TABLE creators (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source TEXT NOT NULL,
                        handle TEXT NOT NULL,
                        display_name TEXT NOT NULL DEFAULT '',
                        library_root TEXT NOT NULL DEFAULT '',
                        folder_rel_path TEXT NOT NULL DEFAULT ''
                    );
                    CREATE TABLE works (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source TEXT NOT NULL,
                        work_id TEXT NOT NULL,
                        creator_id INTEGER NOT NULL,
                        cover_rel_path TEXT NOT NULL DEFAULT '',
                        cover_library_root TEXT NOT NULL DEFAULT ''
                    );
                    CREATE TABLE media_files (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        work_id INTEGER NOT NULL,
                        media_index INTEGER NOT NULL DEFAULT 0,
                        rel_path TEXT NOT NULL,
                        library_root TEXT NOT NULL DEFAULT ''
                    );
                    INSERT INTO creators(source, handle, display_name, library_root, folder_rel_path)
                    VALUES ('hunter', 'hunter_pixiv', 'PIXIV', 'plugins/hunter/data/library', 'hunter_pixiv');
                    INSERT INTO works(source, work_id, creator_id, cover_rel_path, cover_library_root)
                    VALUES ('hunter', 'pixiv_99999', 1, 'hunter_pixiv/99999_p0.jpg', 'plugins/hunter/data/library');
                    INSERT INTO media_files(work_id, media_index, rel_path, library_root)
                    VALUES (1, 0, 'hunter_pixiv/99999_p0.jpg', 'plugins/hunter/data/library');
                    PRAGMA user_version = 6;
                    """
                )
                conn.commit()
            finally:
                conn.close()

            res1 = mig021.migrate(str(proj))
            self.assertFalse(res1["skipped"])
            self.assertEqual(res1["migrated_dbs"], ["plugins/hunter/data/hunter.db"])
            self.assertEqual(res1["moved_hunter_items"], 1)
            self.assertTrue(res1["backup_dir"] and os.path.isdir(res1["backup_dir"]))

            # 旧文件已安全迁入 PhanesDBDB/hunter
            new_img = proj / "PhanesDBDB" / "hunter" / "hunter_pixiv" / "99999_p0.jpg"
            self.assertTrue(new_img.is_file())
            self.assertFalse(legacy_img.exists())

            # 三列已删除且 user_version = 7，相对路径完整保留
            conn2 = sqlite3.connect(str(db_path))
            try:
                self.assertNotIn("library_root", {r[1] for r in conn2.execute("PRAGMA table_info(creators)").fetchall()})
                self.assertNotIn("cover_library_root", {r[1] for r in conn2.execute("PRAGMA table_info(works)").fetchall()})
                self.assertNotIn("library_root", {r[1] for r in conn2.execute("PRAGMA table_info(media_files)").fetchall()})
                self.assertEqual(int(conn2.execute("PRAGMA user_version").fetchone()[0]), 7)
                self.assertEqual(
                    conn2.execute("SELECT rel_path FROM media_files WHERE id = 1").fetchone()[0],
                    "hunter_pixiv/99999_p0.jpg",
                )
            finally:
                conn2.close()

            # 幂等复跑：直接跳过且不再产生新备份
            res2 = mig021.migrate(str(proj))
            self.assertTrue(res2["skipped"])
            self.assertIsNone(res2["backup_dir"])
            self.assertEqual(res2["moved_hunter_items"], 0)

    def test_managed_plugin_resolves_project_root_default_and_custom(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "plugins" / "pixiv"
            pdir.mkdir(parents=True)
            manifest = {
                "id": "pixiv",
                "source": "pixiv",
                "name": "Pixiv",
                "library_path_key": "paths.library_path",
                "default_library_dir": "PhanesDBDB/pixiv",
            }
            (pdir / "default_config.json").write_text(
                json.dumps({"paths": {"library_path": ""}}), encoding="utf-8"
            )
            plugin = ManagedPlugin(str(pdir), manifest, project_root=td)
            self.assertEqual(
                plugin.get_library_path(),
                os.path.abspath(str(Path(td) / "PhanesDBDB" / "pixiv")),
            )


if __name__ == "__main__":
    unittest.main()
