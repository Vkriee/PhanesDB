"""离线测试：通用 2/3 级可变深度图集扫盘（nested_gallery）与多层空目录安全清理。"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import unittest

from core.db import MediaDatabase, MultiSourceDatabaseHub
from core.db.capabilities import SourceCapabilities
from core.db.queries_detail import _cleanup_empty_work_dirs


def _write_bytes(path: str, data: bytes = b"fake-media-bytes") -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def _nested_caps(*, move_across: bool = True) -> SourceCapabilities:
    return SourceCapabilities.from_manifest(
        {
            "scan_mode": "nested_gallery",
            "work_as_folder": True,
            "work_moves_across_creators": move_across,
            "match_favorites_by_folder": True,
        }
    )


class TestNestedGalleryScanner(unittest.TestCase):
    def test_capabilities_and_hub_routing(self):
        caps = _nested_caps()
        self.assertEqual(caps.scan_mode, "nested_gallery")
        self.assertTrue(caps.work_as_folder)
        self.assertTrue(caps.work_moves_across_creators)

        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "comic_lib")
            db_path = os.path.join(tmp, "mockcomic.db")
            _write_bytes(os.path.join(lib, "本地收藏", "单话测试(10001)", "001.webp"))

            hub = MultiSourceDatabaseHub()
            try:
                hub.register_db("mockcomic", db_path, library_root=lib, capabilities=caps)
                # 通过通用 scan_library_folder 自动按 scan_mode 路由到 nested_gallery
                res = hub.scan_library_folder("mockcomic", lib, probe_dimensions=False)
                self.assertTrue(res["ok"])
                self.assertEqual(res["scanned_folders"], 1)
                self.assertEqual(res["scanned_files"], 1)

                # 直接通过 DatabaseHub.scan_nested_gallery_folder 幂等复扫
                res2 = hub.scan_nested_gallery_folder("mockcomic", lib, probe_dimensions=False)
                self.assertTrue(res2["ok"])
                self.assertEqual(res2["new_works"], 0)
            finally:
                hub.close_all()

    def test_single_chapter_with_mp4_and_no_id_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            db_path = os.path.join(tmp, "comic.db")
            album_dir = os.path.join(lib, "本地收藏", "[作者A] 单话含动图(422866)")
            _write_bytes(os.path.join(album_dir, "010.png"), b"p10")
            _write_bytes(os.path.join(album_dir, "001.webp"), b"p01")
            _write_bytes(os.path.join(album_dir, "002.jpg"), b"p02")
            _write_bytes(os.path.join(album_dir, "003.mp4"), b"p03-mp4")
            _write_bytes(os.path.join(album_dir, "004.gif"), b"p04-gif")

            # 无括号数字后缀，且带纯文字括号 (汉化)，应整体兜底不误提取“汉化”为 work_id
            no_id_dir = os.path.join(lib, "本地收藏", "无编号本子 (汉化)")
            _write_bytes(os.path.join(no_id_dir, "001.webp"), b"x01")

            db = MediaDatabase(db_path, library_root=lib, capabilities=_nested_caps())
            try:
                res = db.scan_nested_gallery_folder("mockcomic", lib, probe_dimensions=False)
                self.assertTrue(res["ok"])
                self.assertEqual(res["scanned_folders"], 2)
                self.assertEqual(res["scanned_files"], 6)

                conn = db._get_conn()
                crow = conn.execute("SELECT * FROM creators WHERE source = 'mockcomic'").fetchone()
                self.assertIsNotNone(crow)
                self.assertEqual(crow["handle"], "本地收藏")
                self.assertEqual(crow["group_type"], "favorites")
                self.assertEqual(crow["folder_rel_path"], "本地收藏")

                w1 = conn.execute(
                    "SELECT * FROM works WHERE source = 'mockcomic' AND work_id = '422866'"
                ).fetchone()
                self.assertIsNotNone(w1)
                self.assertEqual(w1["title"], "[作者A] 单话含动图")
                self.assertEqual(w1["media_count"], 5)
                self.assertEqual(w1["has_video"], 1)
                self.assertEqual(w1["cover_rel_path"], "本地收藏/[作者A] 单话含动图(422866)/001.webp")

                mfs = conn.execute(
                    "SELECT media_index, rel_path, media_type FROM media_files WHERE work_id = ? ORDER BY media_index",
                    (w1["id"],),
                ).fetchall()
                self.assertEqual(
                    [os.path.basename(r["rel_path"]) for r in mfs],
                    ["001.webp", "002.jpg", "003.mp4", "004.gif", "010.png"],
                )
                self.assertEqual([r["media_type"] for r in mfs], ["image", "image", "video", "gif", "image"])

                w2 = conn.execute(
                    "SELECT * FROM works WHERE source = 'mockcomic' AND work_id = '无编号本子 (汉化)'"
                ).fetchone()
                self.assertIsNotNone(w2)
                self.assertEqual(w2["title"], "无编号本子 (汉化)")
            finally:
                db.close_all()

    def test_multi_chapter_natural_order_and_rescan_rebuilds_chapters(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            db_path = os.path.join(tmp, "comic.db")
            album_dir = os.path.join(lib, "我的收藏", "长篇连载(888001)")
            _write_bytes(os.path.join(album_dir, "010_第10话 完结", "001.webp"), b"c10p1")
            _write_bytes(os.path.join(album_dir, "001_第1话", "002.webp"), b"c1p2")
            _write_bytes(os.path.join(album_dir, "001_第1话", "001.webp"), b"c1p1")
            _write_bytes(os.path.join(album_dir, "002_第2话 番外", "001.webp"), b"c2p1")
            _write_bytes(os.path.join(album_dir, "002_第2话 番外", "002.mp4"), b"c2p2-vid")

            # 模拟删库后全新建库重扫，验证无隐藏文件也能无损重建 chapters[]
            db = MediaDatabase(db_path, library_root=lib, capabilities=_nested_caps())
            try:
                res = db.scan_nested_gallery_folder("mockcomic", lib, probe_dimensions=False)
                self.assertTrue(res["ok"])
                self.assertEqual(res["scanned_folders"], 1)
                self.assertEqual(res["scanned_files"], 5)

                conn = db._get_conn()
                w = conn.execute(
                    "SELECT * FROM works WHERE source = 'mockcomic' AND work_id = '888001'"
                ).fetchone()
                self.assertIsNotNone(w)
                self.assertEqual(w["media_count"], 5)
                self.assertEqual(w["has_video"], 1)
                self.assertEqual(w["cover_rel_path"], "我的收藏/长篇连载(888001)/001_第1话/001.webp")

                meta = json.loads(w["extra_metadata_json"])
                self.assertEqual(meta["episode_count"], 3)
                self.assertEqual(
                    [(c["index"], c["title"], c["dir_name"], c["page_count"], c["completed"]) for c in meta["chapters"]],
                    [
                        (1, "第1话", "001_第1话", 2, True),
                        (2, "第2话 番外", "002_第2话 番外", 2, True),
                        (3, "第10话 完结", "010_第10话 完结", 1, True),
                    ],
                )

                mfs = conn.execute(
                    "SELECT media_index, rel_path FROM media_files WHERE work_id = ? ORDER BY media_index",
                    (w["id"],),
                ).fetchall()
                self.assertEqual(
                    [r["rel_path"] for r in mfs],
                    [
                        "我的收藏/长篇连载(888001)/001_第1话/001.webp",
                        "我的收藏/长篇连载(888001)/001_第1话/002.webp",
                        "我的收藏/长篇连载(888001)/002_第2话 番外/001.webp",
                        "我的收藏/长篇连载(888001)/002_第2话 番外/002.mp4",
                        "我的收藏/长篇连载(888001)/010_第10话 完结/001.webp",
                    ],
                )
            finally:
                db.close_all()

    def test_reuses_existing_creator_handle_and_external_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            db_path = os.path.join(tmp, "comic.db")
            _write_bytes(os.path.join(lib, "精选本子", "作品A(101)", "001.webp"))
            _write_bytes(os.path.join(lib, "本地收藏", "作品B(102)", "001.webp"))

            db = MediaDatabase(db_path, library_root=lib, capabilities=_nested_caps())
            try:
                db.upsert_creator_profile(
                    {
                        "source": "mockcomic",
                        "handle": "fav_9988",
                        "external_id": "9988",
                        "display_name": "精选本子",
                        "folder_rel_path": "精选本子",
                        "group_type": "favorites",
                    }
                )
                db.upsert_creator_profile(
                    {
                        "source": "mockcomic",
                        "handle": "local_favorites",
                        "external_id": "local_favorites",
                        "display_name": "本地收藏",
                        "folder_rel_path": "本地收藏",
                        "group_type": "favorites",
                    }
                )

                res = db.scan_nested_gallery_folder("mockcomic", lib, probe_dimensions=False)
                self.assertTrue(res["ok"])

                conn = db._get_conn()
                rows = conn.execute(
                    "SELECT handle, external_id, folder_rel_path, work_count FROM creators ORDER BY folder_rel_path"
                ).fetchall()
                by_folder = {r["folder_rel_path"]: dict(r) for r in rows}
                self.assertEqual(len(by_folder), 2)
                self.assertEqual(by_folder["精选本子"]["handle"], "fav_9988")
                self.assertEqual(by_folder["精选本子"]["external_id"], "9988")
                self.assertEqual(by_folder["精选本子"]["work_count"], 1)
                self.assertEqual(by_folder["本地收藏"]["handle"], "local_favorites")
                self.assertEqual(by_folder["本地收藏"]["external_id"], "local_favorites")
                self.assertEqual(by_folder["本地收藏"]["work_count"], 1)
            finally:
                db.close_all()

    def test_cross_favorite_move_reuses_work_id_and_preserves_chapter_dims(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            db_path = os.path.join(tmp, "comic.db")
            src_album = os.path.join(lib, "本地收藏", "迁移测试(422866)")
            _write_bytes(os.path.join(src_album, "001_第1话", "001.webp"), b"ch1-page1")
            _write_bytes(os.path.join(src_album, "002_第2话", "001.webp"), b"ch2-page1-longer")

            db = MediaDatabase(db_path, library_root=lib, capabilities=_nested_caps(move_across=True))
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "mockcomic",
                            "work_id": "422866",
                            "creator_handle": "local_favorites",
                            "creator_display_name": "本地收藏",
                            "creator_group_type": "favorites",
                            "library_root": lib,
                            "folder_rel_path": "本地收藏",
                            "title": "迁移测试",
                            "extra_metadata": {
                                "album_id": "422866",
                                "episode_count": 2,
                                "total_pages": 2,
                                "update_date": "2026-01-15",
                                "download_completed": True,
                                "chapters": [
                                    {
                                        "index": 1,
                                        "photo_id": "422866",
                                        "title": "第1话",
                                        "dir_name": "001_第1话",
                                        "page_count": 1,
                                        "completed": True,
                                    },
                                    {
                                        "index": 2,
                                        "photo_id": "422867",
                                        "title": "第2话",
                                        "dir_name": "002_第2话",
                                        "page_count": 1,
                                        "completed": True,
                                    },
                                ],
                            },
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "本地收藏/迁移测试(422866)/001_第1话/001.webp",
                                    "width": 800,
                                    "height": 1200,
                                    "file_size": len(b"ch1-page1"),
                                },
                                {
                                    "media_index": 1,
                                    "rel_path": "本地收藏/迁移测试(422866)/002_第2话/001.webp",
                                    "width": 900,
                                    "height": 1400,
                                    "file_size": len(b"ch2-page1-longer"),
                                },
                            ],
                        }
                    ]
                )
                conn = db._get_conn()
                orig_work = conn.execute("SELECT id, creator_id FROM works WHERE work_id = '422866'").fetchone()
                orig_wid = int(orig_work["id"])
                old_cid = int(orig_work["creator_id"])

                # 将本子目录从 本地收藏 移动到 账号收藏夹
                dst_album = os.path.join(lib, "账号收藏夹", "迁移测试(422866)")
                os.makedirs(os.path.dirname(dst_album), exist_ok=True)
                shutil.move(src_album, dst_album)

                res = db.scan_nested_gallery_folder("mockcomic", lib, probe_dimensions=False)
                self.assertTrue(res["ok"])

                works_rows = conn.execute("SELECT * FROM works WHERE work_id = '422866'").fetchall()
                self.assertEqual(len(works_rows), 1)
                moved_work = works_rows[0]
                self.assertEqual(int(moved_work["id"]), orig_wid)
                self.assertNotEqual(int(moved_work["creator_id"]), old_cid)
                self.assertEqual(moved_work["cover_rel_path"], "账号收藏夹/迁移测试(422866)/001_第1话/001.webp")

                # 旧收藏夹统计应刷新为 0
                old_creator = conn.execute("SELECT work_count FROM creators WHERE id = ?", (old_cid,)).fetchone()
                self.assertEqual(int(old_creator["work_count"]), 0)

                # 同名页 001.webp 在两话之间不串尺寸
                mfs = conn.execute(
                    "SELECT rel_path, width, height FROM media_files WHERE work_id = ? ORDER BY media_index",
                    (orig_wid,),
                ).fetchall()
                self.assertEqual(
                    [(r["rel_path"], int(r["width"]), int(r["height"])) for r in mfs],
                    [
                        ("账号收藏夹/迁移测试(422866)/001_第1话/001.webp", 800, 1200),
                        ("账号收藏夹/迁移测试(422866)/002_第2话/001.webp", 900, 1400),
                    ],
                )

                # 爬虫附加元数据与 photo_id 均完整保留
                meta = json.loads(moved_work["extra_metadata_json"])
                self.assertEqual(meta["album_id"], "422866")
                self.assertEqual(meta["update_date"], "2026-01-15")
                self.assertTrue(meta["download_completed"])
                self.assertEqual([c["photo_id"] for c in meta["chapters"]], ["422866", "422867"])
            finally:
                db.close_all()

    def test_fault_missing_pages_orphan_dir_and_part_files_reset_completed(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            db_path = os.path.join(tmp, "comic.db")
            album_dir = os.path.join(lib, "收藏", "缺页校验(777001)")
            _write_bytes(os.path.join(album_dir, "001_第1话", "001.webp"), b"a1")
            _write_bytes(os.path.join(album_dir, "001_第1话", "002.webp"), b"a2")
            _write_bytes(os.path.join(album_dir, "002_第2话", "001.webp"), b"b1")
            _write_bytes(os.path.join(album_dir, "002_第2话", "002.webp"), b"b2")

            db = MediaDatabase(db_path, library_root=lib, capabilities=_nested_caps())
            try:
                db.scan_nested_gallery_folder("mockcomic", lib, probe_dimensions=False)
                conn = db._get_conn()
                wid = int(conn.execute("SELECT id FROM works WHERE work_id = '777001'").fetchone()["id"])
                db.patch_work_extra_metadata(wid, {"download_completed": True})

                # 故障注入 1：删除第 2 话的第 2 页，并放入 0 字节坏图与 .part.mp4 残片
                os.remove(os.path.join(album_dir, "002_第2话", "002.webp"))
                _write_bytes(os.path.join(album_dir, "002_第2话", "003.webp"), b"")
                _write_bytes(os.path.join(album_dir, "002_第2话", "004.part.mp4"), b"partial-mp4")

                db.scan_nested_gallery_folder("mockcomic", lib, probe_dimensions=False)
                w = conn.execute("SELECT media_count, extra_metadata_json FROM works WHERE id = ?", (wid,)).fetchone()
                meta = json.loads(w["extra_metadata_json"])
                self.assertEqual(int(w["media_count"]), 3)  # 0 字节坏图与 .part.mp4 均不可入库
                self.assertFalse(meta["download_completed"])
                self.assertTrue(meta["chapters"][0]["completed"])
                self.assertFalse(meta["chapters"][1]["completed"])

                # 故障注入 2：补齐页面并重新标完成，但留下孤立空章节目录 003_第3话
                os.remove(os.path.join(album_dir, "002_第2话", "003.webp"))
                os.remove(os.path.join(album_dir, "002_第2话", "004.part.mp4"))
                _write_bytes(os.path.join(album_dir, "002_第2话", "002.webp"), b"b2-restored")
                db.scan_nested_gallery_folder("mockcomic", lib, probe_dimensions=False)
                db.patch_work_extra_metadata(wid, {"download_completed": True})
                os.makedirs(os.path.join(album_dir, "003_第3话"), exist_ok=True)

                db.scan_nested_gallery_folder("mockcomic", lib, probe_dimensions=False)
                w2 = conn.execute("SELECT extra_metadata_json FROM works WHERE id = ?", (wid,)).fetchone()
                self.assertFalse(json.loads(w2["extra_metadata_json"])["download_completed"])
            finally:
                db.close_all()

    def test_delete_and_blacklist_clean_two_levels_without_deleting_favorite_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            db_path = os.path.join(tmp, "comic.db")
            fav_dir = os.path.join(lib, "我的收藏")

            # 多话本子 A：删整本应同时删空 001/002 章节目录与本子父目录
            album_a = os.path.join(fav_dir, "多话A(50001)")
            _write_bytes(os.path.join(album_a, "001_第1话", "001.webp"))
            _write_bytes(os.path.join(album_a, "002_第2话", "001.webp"))

            # 多话本子 B：本子根目录下存在用户额外文件 note.txt，删章节后本子目录非空不得误删
            album_b = os.path.join(fav_dir, "多话B(50002)")
            _write_bytes(os.path.join(album_b, "001_第1话", "001.webp"))
            _write_bytes(os.path.join(album_b, "002_第2话", "001.webp"))
            _write_bytes(os.path.join(album_b, "note.txt"), b"keep me")

            # 单话本子 C：删整本后仅删单话目录，收藏夹目录即使彻底变空也必须保留
            album_c = os.path.join(fav_dir, "单话C(50003)")
            _write_bytes(os.path.join(album_c, "001.webp"))

            db = MediaDatabase(db_path, library_root=lib, capabilities=_nested_caps())
            try:
                db.scan_nested_gallery_folder("mockcomic", lib, probe_dimensions=False)
                conn = db._get_conn()
                id_a = int(conn.execute("SELECT id FROM works WHERE work_id = '50001'").fetchone()["id"])
                id_b = int(conn.execute("SELECT id FROM works WHERE work_id = '50002'").fetchone()["id"])
                id_c = int(conn.execute("SELECT id FROM works WHERE work_id = '50003'").fetchone()["id"])

                # 1. delete_work 删除多话本子 A
                del_res = db.delete_work(id_a, delete_disk_files=True)
                self.assertEqual(del_res["removed_disk_files"], 2)
                self.assertFalse(os.path.exists(os.path.join(album_a, "001_第1话")))
                self.assertFalse(os.path.exists(os.path.join(album_a, "002_第2话")))
                self.assertFalse(os.path.exists(album_a))
                self.assertTrue(os.path.isdir(fav_dir))
                self.assertTrue(os.path.isdir(lib))

                # 2. blacklist_works 批量删除多话本子 B 与单话本子 C
                bl_res = db.blacklist_works([id_b, id_c], delete_disk_files=True, reason="cleanup-test")
                self.assertEqual(bl_res["removed_disk_files"], 3)
                self.assertFalse(os.path.exists(os.path.join(album_b, "001_第1话")))
                self.assertFalse(os.path.exists(os.path.join(album_b, "002_第2话")))
                self.assertTrue(os.path.isdir(album_b))
                self.assertTrue(os.path.isfile(os.path.join(album_b, "note.txt")))
                self.assertFalse(os.path.exists(album_c))

                # 3. 即使将收藏夹下最后一本也清空，绝不删除收藏夹目录与媒体库根目录
                os.remove(os.path.join(album_b, "note.txt"))
                os.rmdir(album_b)
                self.assertEqual(os.listdir(fav_dir), [])
                _cleanup_empty_work_dirs(
                    [(fav_dir, 2), (lib, 2), (os.path.dirname(lib), 2)],
                    library_root=lib,
                    protected_dirs={os.path.normcase(os.path.abspath(fav_dir))},
                )
                self.assertTrue(os.path.isdir(fav_dir))
                self.assertTrue(os.path.isdir(lib))
            finally:
                db.close_all()

    def test_fault_missing_root_and_stop_event_abort(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            db_path = os.path.join(tmp, "comic.db")
            db = MediaDatabase(db_path, capabilities=_nested_caps())
            try:
                missing_res = db.scan_nested_gallery_folder(
                    "mockcomic", os.path.join(tmp, "does_not_exist"), probe_dimensions=False
                )
                self.assertFalse(missing_res["ok"])

                _write_bytes(os.path.join(lib, "收藏", "作品(1)", "001.webp"))
                stop_ev = threading.Event()
                stop_ev.set()
                abort_res = db.scan_nested_gallery_folder(
                    "mockcomic", lib, probe_dimensions=False, stop_event=stop_ev
                )
                self.assertFalse(abort_res["ok"])
                self.assertTrue(abort_res.get("aborted"))
                self.assertEqual(db.get_summary_counts()["work_count"], 0)
            finally:
                db.close_all()


if __name__ == "__main__":
    unittest.main()
