"""跨图集多话系列 Schema v10、迁移 029、CRUD 与生命周期联动离线单测。"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from core.db.database import MediaDatabase
from core.db.helpers import CURRENT_SCHEMA_VERSION
from core.db.hub import MultiSourceDatabaseHub


def _load_migration_029():
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "tools",
        "migrations",
        "029_work_series.py",
    )
    spec = importlib.util.spec_from_file_location("migration_029_work_series", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed_creator(db: MediaDatabase, source: str, handle: str, folder_rel: str) -> int:
    with db._write_lock:
        conn = db._get_conn()
        cur = conn.execute(
            """
            INSERT INTO creators (source, handle, display_name, folder_rel_path, updated_at)
            VALUES (?, ?, ?, ?, 1000)
            """,
            (source, handle, handle, folder_rel),
        )
        conn.commit()
        return int(cur.lastrowid)


def _seed_work(
    db: MediaDatabase,
    *,
    source: str,
    creator_id: int,
    work_id: str,
    title: str,
    folder_rel: str,
    lib_root: str,
    media_rel_paths: list[str] | None = None,
    extra_metadata: dict | None = None,
    published_at: int = 1000,
) -> int:
    rels = media_rel_paths or [f"{folder_rel}/{work_id}/001.jpg"]
    for rp in rels:
        abs_p = os.path.join(lib_root, *rp.split("/"))
        os.makedirs(os.path.dirname(abs_p), exist_ok=True)
        with open(abs_p, "wb") as f:
            f.write(b"\xff\xd8\xff\xd9")

    with db._write_lock:
        conn = db._get_conn()
        cur = conn.execute(
            """
            INSERT INTO works (
                source, creator_id, work_id, title, content_text,
                published_at, crawled_at, media_count, cover_rel_path,
                extra_metadata_json
            ) VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, ?)
            """,
            (
                source,
                creator_id,
                work_id,
                title,
                published_at,
                published_at,
                len(rels),
                rels[0],
                json.dumps(extra_metadata or {}, ensure_ascii=False),
            ),
        )
        wrow_id = int(cur.lastrowid)
        for idx, rp in enumerate(rels):
            conn.execute(
                """
                INSERT INTO media_files (work_id, media_index, media_type, rel_path, file_size)
                VALUES (?, ?, 'image', ?, 4)
                """,
                (wrow_id, idx, rp),
            )
        conn.commit()
        return wrow_id


class TestWorkSeriesDB(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.lib_root = os.path.join(self.root, "lib")
        os.makedirs(self.lib_root, exist_ok=True)
        self.db_path = os.path.join(self.root, "ehentai.db")
        self.db = MediaDatabase(
            self.db_path,
            library_root=self.lib_root,
        )

    def tearDown(self) -> None:
        self.db.close_all()
        self._tmp.cleanup()

    def test_schema_v10_and_migration_029_idempotent(self) -> None:
        conn = self.db._get_conn()
        ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        self.assertEqual(ver, CURRENT_SCHEMA_VERSION)
        self.assertGreaterEqual(ver, 10)
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        self.assertTrue({"work_series", "work_series_items", "work_series_exclusions"}.issubset(tables))

        # 构造模拟 v9 插件库测试 029 迁移与幂等性
        fake_proj = os.path.join(self.root, "fake_proj")
        plug_data = os.path.join(fake_proj, "plugins", "ehentai", "data")
        os.makedirs(plug_data, exist_ok=True)
        v9_db = os.path.join(plug_data, "ehentai.db")
        c9 = sqlite3.connect(v9_db)
        c9.execute("CREATE TABLE creators (id INTEGER PRIMARY KEY AUTOINCREMENT, handle TEXT)")
        c9.execute("CREATE TABLE works (id INTEGER PRIMARY KEY AUTOINCREMENT, creator_id INTEGER, title TEXT)")
        c9.execute("PRAGMA user_version = 9")
        c9.commit()
        c9.close()

        m029 = _load_migration_029()
        res1 = m029.migrate(fake_proj)
        self.assertFalse(res1["skipped"])
        self.assertEqual(len(res1["databases"]), 1)

        c10 = sqlite3.connect(v9_db)
        try:
            self.assertEqual(int(c10.execute("PRAGMA user_version").fetchone()[0]), 10)
            t10 = {
                r[0]
                for r in c10.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            self.assertTrue({"work_series", "work_series_items", "work_series_exclusions"}.issubset(t10))
        finally:
            c10.close()

        # 第二次运行应严格幂等跳过
        res2 = m029.migrate(fake_proj)
        self.assertTrue(res2["skipped"])
        self.assertEqual(res2["databases"], [])

    def test_series_crud_lock_and_chapter_flattening(self) -> None:
        cid = _seed_creator(self.db, "ehentai", "fav_0", "favorites/fav_0")
        w1 = _seed_work(
            self.db,
            source="ehentai",
            creator_id=cid,
            work_id="g1",
            title="Test Comic Vol.1",
            folder_rel="favorites/fav_0",
            lib_root=self.lib_root,
            media_rel_paths=[
                "favorites/fav_0/g1/01_ch1/001.jpg",
                "favorites/fav_0/g1/02_ch2/001.jpg",
            ],
            extra_metadata={
                "chapters": [
                    {"index": 1, "dir_name": "01_ch1", "title": "Ch1"},
                    {"index": 2, "dir_name": "02_ch2", "title": "Ch2"},
                ]
            },
        )
        w2 = _seed_work(
            self.db,
            source="ehentai",
            creator_id=cid,
            work_id="g2",
            title="Test Comic Vol.2",
            folder_rel="favorites/fav_0",
            lib_root=self.lib_root,
            media_rel_paths=[
                "favorites/fav_0/g2/01_ch1/001.jpg",
                "favorites/fav_0/g2/02_ch2/001.jpg",
            ],
        )
        w3 = _seed_work(
            self.db,
            source="ehentai",
            creator_id=cid,
            work_id="g3",
            title="Test Comic Vol.3",
            folder_rel="favorites/fav_0",
            lib_root=self.lib_root,
            media_rel_paths=["favorites/fav_0/g3/001.jpg"],
        )

        # 不足 2 本报错
        with self.assertRaises(ValueError):
            self.db.create_series(source="ehentai", creator_id=cid, work_ids=[w1])

        created = self.db.create_series(
            source="ehentai",
            creator_id=cid,
            work_ids=[w1, w2],
            title="Test Comic",
            origin="llm",
        )
        sid = created["id"]
        self.assertEqual(created["is_locked"], 0)
        self.assertTrue(self.db.has_any_series())

        # 追加第 3 本并自动锁定
        added = self.db.add_works_to_series(sid, [w3])
        self.assertIsNotNone(added)
        assert added is not None
        self.assertEqual(added["work_ids"], [w1, w2, w3])
        self.assertEqual(added["is_locked"], 1)

        # 重命名与调序
        renamed = self.db.rename_series(sid, "Test Comic Complete")
        assert renamed is not None
        self.assertEqual(renamed["title"], "Test Comic Complete")
        reordered = self.db.reorder_series_items(sid, [w3, w1, w2])
        assert reordered is not None
        self.assertEqual(reordered["work_ids"], [w3, w1, w2])

        # 展平章节：w3(1章) + w1(2子章) + w2(2子章) = 5章，且同名子目录 key 互不碰撞
        detail = self.db.get_series_detail(sid)
        assert detail is not None
        self.assertEqual(detail["work_count"], 3)
        self.assertEqual(detail["chapter_count"], 5)
        keys = [ch["key"] for ch in detail["chapters"]]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(keys[0], f"w{w3}::single")
        self.assertEqual(keys[1], f"w{w1}::01_ch1")
        self.assertEqual(keys[3], f"w{w2}::01_ch1")

        # 单图集详情附带 series 摘要
        w1_detail = self.db.get_work_detail(w1)
        assert w1_detail is not None
        self.assertEqual(w1_detail["series"]["series_id"], sid)

    def test_exclusions_and_auto_dissolve(self) -> None:
        cid = _seed_creator(self.db, "ehentai", "fav_0", "favorites/fav_0")
        w1 = _seed_work(self.db, source="ehentai", creator_id=cid, work_id="a1", title="A1", folder_rel="favorites/fav_0", lib_root=self.lib_root)
        w2 = _seed_work(self.db, source="ehentai", creator_id=cid, work_id="a2", title="A2", folder_rel="favorites/fav_0", lib_root=self.lib_root)
        w3 = _seed_work(self.db, source="ehentai", creator_id=cid, work_id="a3", title="A3", folder_rel="favorites/fav_0", lib_root=self.lib_root)

        s = self.db.create_series(source="ehentai", creator_id=cid, work_ids=[w1, w2, w3], title="A")
        sid = s["id"]

        # 移出 w3：剩余 2 本保留，记录 (w1, w3) 和 (w2, w3) 负样本
        r1 = self.db.remove_work_from_series(sid, w3, record_exclusions=True)
        assert r1 is not None
        self.assertFalse(r1["dissolved"])
        ex = self.db.list_folder_exclusions(cid)
        self.assertIn((min(w1, w3), max(w1, w3)), ex)
        self.assertIn((min(w2, w3), max(w2, w3)), ex)

        # 再移出 w2：仅剩 1 本自动解散，补充 (w1, w2) 负样本
        r2 = self.db.remove_work_from_series(sid, w2, record_exclusions=True)
        assert r2 is not None
        self.assertTrue(r2["dissolved"])
        self.assertIsNone(self.db.get_series_detail(sid))
        ex2 = self.db.list_folder_exclusions(cid)
        self.assertIn((min(w1, w2), max(w1, w2)), ex2)

    def test_hub_cross_source_isolation(self) -> None:
        eh_lib = os.path.join(self.root, "eh_lib")
        jm_lib = os.path.join(self.root, "jm_lib")
        os.makedirs(eh_lib, exist_ok=True)
        os.makedirs(jm_lib, exist_ok=True)
        db_eh = MediaDatabase(
            os.path.join(self.root, "hub_eh.db"),
            library_root=eh_lib,
        )
        db_jm = MediaDatabase(
            os.path.join(self.root, "hub_jm.db"),
            library_root=jm_lib,
        )
        hub = MultiSourceDatabaseHub({"ehentai": db_eh, "jmcomic": db_jm})
        try:
            c_eh = _seed_creator(db_eh, "ehentai", "fav_eh", "favorites/fav_eh")
            c_jm = _seed_creator(db_jm, "jmcomic", "fav_jm", "favorites/fav_jm")
            eh_w1 = _seed_work(db_eh, source="ehentai", creator_id=c_eh, work_id="100", title="EH 1", folder_rel="favorites/fav_eh", lib_root=eh_lib)
            eh_w2 = _seed_work(db_eh, source="ehentai", creator_id=c_eh, work_id="101", title="EH 2", folder_rel="favorites/fav_eh", lib_root=eh_lib)
            jm_w1 = _seed_work(db_jm, source="jmcomic", creator_id=c_jm, work_id="100", title="JM 1", folder_rel="favorites/fav_jm", lib_root=jm_lib)
            jm_w2 = _seed_work(db_jm, source="jmcomic", creator_id=c_jm, work_id="101", title="JM 2", folder_rel="favorites/fav_jm", lib_root=jm_lib)

            # 两个独立库均从 id=1 开始
            self.assertEqual((eh_w1, eh_w2), (1, 2))
            self.assertEqual((jm_w1, jm_w2), (1, 2))

            s_eh = hub.create_series(source="ehentai", creator_id=c_eh, work_ids=[eh_w1, eh_w2], title="EH Series")
            s_jm = hub.create_series(source="jmcomic", creator_id=c_jm, work_ids=[jm_w1, jm_w2], title="JM Series")
            self.assertEqual(s_eh["id"], 1)
            self.assertEqual(s_jm["id"], 1)

            # 仅解散 ehentai 的 series 1，不影响 jmcomic 的 series 1
            hub.dissolve_series(1, source="ehentai")
            self.assertIsNone(hub.get_series_detail(1, source="ehentai"))
            jm_det = hub.get_series_detail(1, source="jmcomic")
            assert jm_det is not None
            self.assertEqual(jm_det["title"], "JM Series")
        finally:
            hub.close_all()

    def test_trash_delete_favorite_and_move_lifecycle(self) -> None:
        c1 = _seed_creator(self.db, "ehentai", "fav_1", "favorites/fav_1")
        c2 = _seed_creator(self.db, "ehentai", "fav_2", "favorites/fav_2")

        # 1) 单话软删除触发 <2 自动解散且不污染负样本
        w1 = _seed_work(self.db, source="ehentai", creator_id=c1, work_id="t1", title="T1", folder_rel="favorites/fav_1", lib_root=self.lib_root)
        w2 = _seed_work(self.db, source="ehentai", creator_id=c1, work_id="t2", title="T2", folder_rel="favorites/fav_1", lib_root=self.lib_root)
        s_trash = self.db.create_series(source="ehentai", creator_id=c1, work_ids=[w1, w2], title="T Series")
        tr_res = self.db.move_works_to_trash([w1], action_type="delete")
        self.assertIn(s_trash["id"], tr_res["series_changes"]["dissolved_series_ids"])
        self.assertIsNone(self.db.get_series_detail(s_trash["id"]))
        self.assertEqual(self.db.list_folder_exclusions(c1), set())

        # 1b) 单话永久删除触发 <2 自动解散且不污染负样本
        wd1 = _seed_work(self.db, source="ehentai", creator_id=c1, work_id="d1", title="D1", folder_rel="favorites/fav_1", lib_root=self.lib_root)
        wd2 = _seed_work(self.db, source="ehentai", creator_id=c1, work_id="d2", title="D2", folder_rel="favorites/fav_1", lib_root=self.lib_root)
        s_del = self.db.create_series(source="ehentai", creator_id=c1, work_ids=[wd1, wd2], title="D Series")
        del_res = self.db.delete_work(wd1, delete_disk_files=False)
        self.assertIn(s_del["id"], del_res["series_changes"]["dissolved_series_ids"])
        self.assertIsNone(self.db.get_series_detail(s_del["id"]))
        self.assertEqual(self.db.list_folder_exclusions(c1), set())

        # 2) 整组收藏切换 + 整组移入回收站
        w3 = _seed_work(self.db, source="ehentai", creator_id=c1, work_id="t3", title="T3", folder_rel="favorites/fav_1", lib_root=self.lib_root)
        w4 = _seed_work(self.db, source="ehentai", creator_id=c1, work_id="t4", title="T4", folder_rel="favorites/fav_1", lib_root=self.lib_root)
        s_fav = self.db.create_series(source="ehentai", creator_id=c1, work_ids=[w3, w4], title="Fav Series")
        fav_res = self.db.toggle_series_favorite(s_fav["id"])
        assert fav_res is not None
        self.assertEqual(fav_res["is_favorite"], 1)
        self.assertEqual(self.db.get_favorite_works_count(source="ehentai"), 2)

        tr_series = self.db.move_works_to_trash([], action_type="delete", series_ids=[s_fav["id"]])
        self.assertEqual(set(tr_series["trashed_work_ids"]), {w3, w4})
        self.assertIsNone(self.db.get_series_detail(s_fav["id"]))

        # 3) 整组移动收藏夹保留系列结构
        w5 = _seed_work(self.db, source="ehentai", creator_id=c1, work_id="m1", title="M1", folder_rel="favorites/fav_1", lib_root=self.lib_root)
        w6 = _seed_work(self.db, source="ehentai", creator_id=c1, work_id="m2", title="M2", folder_rel="favorites/fav_1", lib_root=self.lib_root)
        s_move = self.db.create_series(source="ehentai", creator_id=c1, work_ids=[w5, w6], title="Move Series")
        target_folder = {"handle": "fav_2", "display_name": "fav_2", "folder_rel_path": "favorites/fav_2"}
        mv_res = self.db.move_series_to_creator(s_move["id"], target_folder)
        self.assertTrue(mv_res["moved"])
        self.assertTrue(mv_res["preserved_series"])
        self.assertEqual(mv_res["target_series_id"], s_move["id"])
        det_moved = self.db.get_series_detail(s_move["id"])
        assert det_moved is not None
        self.assertEqual(det_moved["creator_id"], c2)
        self.assertEqual([m["work_row_id"] for m in det_moved["members"]], [w5, w6])

        # 4) 单话跨夹移动自动从原系列剥离并解散
        mv_single = self.db.move_work_to_creator(
            w5, {"handle": "fav_1", "display_name": "fav_1", "folder_rel_path": "favorites/fav_1"}
        )
        self.assertTrue(mv_single["moved"])
        self.assertIsNone(self.db.get_series_detail(s_move["id"]))

        # 5) 故障注入：整组移动 3 话中途第 3 话失败，前 2 话在目标夹保留系列，原夹残余 1 话自动解散
        w7 = _seed_work(self.db, source="ehentai", creator_id=c1, work_id="f1", title="F1", folder_rel="favorites/fav_1", lib_root=self.lib_root)
        w8 = _seed_work(self.db, source="ehentai", creator_id=c1, work_id="f2", title="F2", folder_rel="favorites/fav_1", lib_root=self.lib_root)
        w9 = _seed_work(self.db, source="ehentai", creator_id=c1, work_id="f3", title="F3", folder_rel="favorites/fav_1", lib_root=self.lib_root)
        s_fail = self.db.create_series(source="ehentai", creator_id=c1, work_ids=[w7, w8, w9], title="Partial Move")

        from core.db import move_ops
        real_move = move_ops.move_work_to_creator

        def flaky_move(db, work_row_id, tf, **kwargs):
            if int(work_row_id) == w9:
                raise PermissionError("file locked by external process")
            return real_move(db, work_row_id, tf, **kwargs)

        with patch.object(move_ops, "move_work_to_creator", side_effect=flaky_move):
            partial_res = self.db.move_series_to_creator(s_fail["id"], target_folder)

        self.assertTrue(partial_res["moved"])
        self.assertTrue(partial_res["preserved_series"])
        self.assertEqual(len(partial_res["failed_works"]), 1)
        self.assertEqual(partial_res["failed_works"][0]["work_row_id"], w9)
        # 原夹仅剩 w9（不足 2 本），原系列自动解散
        self.assertIsNone(self.db.get_series_detail(s_fail["id"]))
        # 目标夹为成功迁移的 w7, w8 保留新系列
        new_sid = partial_res["target_series_id"]
        self.assertIsNotNone(new_sid)
        assert new_sid is not None
        new_det = self.db.get_series_detail(new_sid)
        assert new_det is not None
        self.assertEqual(new_det["creator_id"], c2)
        self.assertEqual([m["work_row_id"] for m in new_det["members"]], [w7, w8])


if __name__ == "__main__":
    unittest.main()
