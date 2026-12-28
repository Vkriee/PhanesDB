"""
离线单元测试：
1. core/db/queries_works.py 按需探测 width/height=0 媒体时正确导入 probe_media_file 并回写数据库；
2. MultiSourceDatabaseHub.query_search_suggestions 严格按各库所属 source 过滤并去重；
3. tools/migrations/012_clean_cross_source_db_pollution.py 无损清理跨源脏数据且严格幂等。
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest

from PIL import Image

from core.db import MediaDatabase, MultiSourceDatabaseHub


def _load_migration_012():
    mig_path = os.path.abspath(
        os.path.join(
            os.path.dirname(__file__),
            "..",
            "tools",
            "migrations",
            "012_clean_cross_source_db_pollution.py",
        )
    )
    spec = importlib.util.spec_from_file_location("mig_012", mig_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestProbeAndCrossSourceFixes(unittest.TestCase):
    def test_lazy_probe_media_dimensions_in_queries_works(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "pixiv.db")
            lib_root = os.path.join(td, "lib")
            artist_dir = os.path.join(lib_root, "Cha(7184954)")
            os.makedirs(artist_dir, exist_ok=True)
            img_path = os.path.join(artist_dir, "128116513_p0.png")
            Image.new("RGB", (640, 480), color=(12, 34, 56)).save(img_path)
            st = os.stat(img_path)

            db = MediaDatabase(db_path, library_root=lib_root)
            try:
                conn = db._get_conn()
                conn.execute(
                    """
                    INSERT INTO creators (source, external_id, handle, display_name, work_count, folder_rel_path)
                    VALUES ('pixiv', '7184954', '7184954', 'Cha', 1, 'Cha(7184954)')
                    """,
                )
                cid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
                conn.execute(
                    """
                    INSERT INTO works (source, work_id, creator_id, title, cover_rel_path, cover_width, cover_height)
                    VALUES ('pixiv', '128116513', ?, 'test', 'Cha(7184954)/128116513_p0.png', 0, 0)
                    """,
                    (cid,),
                )
                wid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
                conn.execute(
                    """
                    INSERT INTO media_files (work_id, media_index, rel_path, media_type, width, height, file_size, file_mtime)
                    VALUES (?, 0, 'Cha(7184954)/128116513_p0.png', 'image', 0, 0, ?, ?)
                    """,
                    (wid, st.st_size, int(st.st_mtime)),
                )
                conn.commit()

                # 1) resolve_media_path_by_work 触发按需探测且不再抛 NameError
                info = db.resolve_media_path_by_work(wid, 0)
                self.assertIsNotNone(info)
                assert info is not None
                self.assertEqual(info["width"], 640)
                self.assertEqual(info["height"], 480)

                # 2) 重置为 0 后验证 get_work_detail 同样可按需探测
                conn.execute("UPDATE media_files SET width = 0, height = 0 WHERE work_id = ?", (wid,))
                conn.commit()
                detail = db.get_work_detail(wid)
                self.assertIsNotNone(detail)
                assert detail is not None
                self.assertEqual(detail["media_files"][0]["width"], 640)
                self.assertEqual(detail["media_files"][0]["height"], 480)
            finally:
                db.close_all()

    def test_search_suggestions_filters_by_db_source(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tw_db = MediaDatabase(os.path.join(td, "twitter.db"))
            eh_db = MediaDatabase(os.path.join(td, "ehentai.db"))
            hub = MultiSourceDatabaseHub({"twitter": tw_db, "ehentai": eh_db})
            try:
                # twitter.db: id=1 tokkihouse, id=2 Coria_tu
                tconn = tw_db._get_conn()
                tconn.execute(
                    """
                    INSERT INTO creators (id, source, handle, display_name, work_count, photo_count, folder_rel_path)
                    VALUES (1, 'twitter', 'tokkihouse', 'tokkihouse', 168, 179, 'tokkihouse')
                    """
                )
                tconn.execute(
                    """
                    INSERT INTO creators (id, source, handle, display_name, work_count, photo_count, folder_rel_path)
                    VALUES (2, 'twitter', 'Coria_tu', 'Coria_Tutu', 403, 443, 'Coria_tu')
                    """
                )
                tconn.commit()

                # ehentai.db 被旧版 twitter 数据污染：id=1 竟是 source='twitter' 的 Coria_tu
                econn = eh_db._get_conn()
                econn.execute(
                    """
                    INSERT INTO creators (id, source, handle, display_name, work_count, photo_count, folder_rel_path)
                    VALUES (1, 'twitter', 'Coria_tu', 'Coria_Tutu', 372, 405, 'Coria_tu')
                    """
                )
                econn.execute(
                    """
                    INSERT INTO creators (id, source, handle, display_name, work_count, photo_count, folder_rel_path)
                    VALUES (2, 'ehentai', 'coria_eh', 'Coria EH', 12, 120, 'coria_eh')
                    """
                )
                econn.commit()

                res = hub.query_search_suggestions("coria", limit=10)
                creators = res["creators"]
                # 仅应返回 twitter.db 的 id=2 与 ehentai.db 真正的 ehentai 画师，绝不返回 ehentai.db 中污染的 id=1
                returned = [(c["source"], c["id"], c["handle"]) for c in creators]
                self.assertIn(("twitter", 2, "Coria_tu"), returned)
                self.assertIn(("ehentai", 2, "coria_eh"), returned)
                self.assertNotIn(("twitter", 1, "Coria_tu"), returned)
            finally:
                hub.close_all()

    def test_migration_012_cleans_cross_source_pollution_idempotently(self) -> None:
        mig = _load_migration_012()
        with tempfile.TemporaryDirectory() as td:
            eh_dir = os.path.join(td, "plugins", "ehentai", "data")
            os.makedirs(eh_dir, exist_ok=True)
            eh_db_path = os.path.join(eh_dir, "ehentai.db")
            eh_db = MediaDatabase(eh_db_path)
            try:
                conn = eh_db._get_conn()
                conn.execute(
                    "INSERT INTO creators (id, source, handle, display_name, work_count) VALUES (1, 'twitter', 'Coria_tu', 'Coria', 1)"
                )
                conn.execute(
                    "INSERT INTO creators (id, source, handle, display_name, work_count) VALUES (2, 'ehentai', 'eh_artist', 'EH Artist', 1)"
                )
                conn.execute(
                    "INSERT INTO works (id, source, work_id, creator_id, title, cover_rel_path) VALUES (10, 'twitter', 'tw_1', 1, 'bad tw', 'a.jpg')"
                )
                conn.execute(
                    "INSERT INTO works (id, source, work_id, creator_id, title, cover_rel_path) VALUES (20, 'ehentai', 'eh_1', 2, 'good eh', 'b.jpg')"
                )
                conn.execute(
                    "INSERT INTO media_files (work_id, media_index, rel_path) VALUES (10, 0, 'a.jpg'), (20, 0, 'b.jpg')"
                )
                conn.execute("INSERT INTO tags (id, name) VALUES (1, 'tw_only_tag'), (2, 'eh_tag')")
                conn.execute("INSERT INTO work_tags (work_id, tag_id) VALUES (10, 1), (20, 2)")
                conn.execute(
                    "INSERT INTO works_fts (rowid, work_id_str, title) VALUES (10, 'tw_1', 'bad tw'), (20, 'eh_1', 'good eh')"
                )
                conn.commit()
            finally:
                eh_db.close_all()

            res1 = mig.migrate(td)
            self.assertFalse(res1["skipped"])
            self.assertEqual(res1["removed_creators"], 1)
            self.assertEqual(res1["removed_works"], 1)
            self.assertTrue(os.path.isdir(res1["backup_dir"]))

            # 校验 ehentai 数据完好，twitter 脏数据与孤立 tag 已彻底清除
            verify_db = MediaDatabase(eh_db_path)
            try:
                vconn = verify_db._get_conn()
                self.assertEqual(
                    [tuple(r) for r in vconn.execute("SELECT source, handle FROM creators").fetchall()],
                    [("ehentai", "eh_artist")],
                )
                self.assertEqual(
                    [tuple(r) for r in vconn.execute("SELECT source, work_id FROM works").fetchall()],
                    [("ehentai", "eh_1")],
                )
                self.assertEqual(
                    [tuple(r) for r in vconn.execute("SELECT name FROM tags").fetchall()],
                    [("eh_tag",)],
                )
                self.assertEqual(
                    [tuple(r) for r in vconn.execute("SELECT rowid FROM works_fts").fetchall()],
                    [(20,)],
                )
            finally:
                verify_db.close_all()

            # 第二次执行应幂等跳过
            res2 = mig.migrate(td)
            self.assertTrue(res2["skipped"])
            self.assertEqual(res2["removed_creators"], 0)
            self.assertEqual(res2["removed_works"], 0)


if __name__ == "__main__":
    unittest.main()
