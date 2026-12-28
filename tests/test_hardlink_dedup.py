"""离线测试：全站硬链接复用、副本收藏状态继承与全局总览净值去重 (tests/test_hardlink_dedup.py)。"""

from __future__ import annotations

import asyncio
import errno
import importlib.util
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from core.db import MediaDatabase
from core.db.capabilities import SourceCapabilities
from core.plugin_sdk import atomic_link_or_copy
from tools import dedup_hardlinks


def _write_bytes(path: str, data: bytes = b"phanesdb-hardlink-sample") -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def _load_twitter_library_index():
    """隔离加载 plugins/twitter/library_index.py，不污染全局 sys.path。"""
    plugin_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "plugins", "twitter"))
    mod_path = os.path.join(plugin_dir, "library_index.py")
    spec = importlib.util.spec_from_file_location("_test_twitter_library_index", mod_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    old_path = list(sys.path)
    try:
        sys.path.insert(0, plugin_dir)
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = old_path
    return module


class TestAtomicLinkOrCopy(unittest.TestCase):
    def test_same_volume_hardlink_and_samefile_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "dir_a", "1001-0.jpg")
            dst = os.path.join(tmp, "dir_b", "1001-0.jpg")
            _write_bytes(src, b"hello-hardlink")

            atomic_link_or_copy(src, dst)
            self.assertTrue(os.path.isfile(dst))
            self.assertTrue(os.path.samefile(src, dst))

            # 再次对已硬链接目标执行，保持幂等且不报异常
            atomic_link_or_copy(src, dst)
            self.assertTrue(os.path.samefile(src, dst))

            # 源与目标路径相同时幂等返回
            atomic_link_or_copy(src, src)
            self.assertEqual(os.path.getsize(src), len(b"hello-hardlink"))

    def test_zero_byte_destination_repaired_by_hardlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "dir_a", "2002-0.jpg")
            dst = os.path.join(tmp, "dir_b", "2002-0.jpg")
            _write_bytes(src, b"non-empty-payload")
            _write_bytes(dst, b"")
            self.assertEqual(os.path.getsize(dst), 0)

            atomic_link_or_copy(src, dst)
            self.assertTrue(os.path.samefile(src, dst))
            self.assertEqual(os.path.getsize(dst), len(b"non-empty-payload"))
            # 确认无残留临时硬链接文件
            leftovers = [f for f in os.listdir(os.path.dirname(dst)) if f.endswith(".tmp") or f.endswith(".part")]
            self.assertEqual(leftovers, [])

    def test_cross_device_exdev_fallback_to_atomic_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "dir_a", "3003-0.jpg")
            dst = os.path.join(tmp, "dir_b", "3003-0.jpg")
            payload = b"cross-device-fallback-bytes"
            _write_bytes(src, payload)

            with patch("core.plugin_sdk.os.link", side_effect=OSError(errno.EXDEV, "Invalid cross-device link")):
                atomic_link_or_copy(src, dst)

            self.assertTrue(os.path.isfile(dst))
            self.assertFalse(os.path.samefile(src, dst))
            with open(dst, "rb") as f:
                self.assertEqual(f.read(), payload)
            leftovers = [f for f in os.listdir(os.path.dirname(dst)) if f.endswith(".tmp") or f.endswith(".part")]
            self.assertEqual(leftovers, [])

    def test_missing_or_empty_source_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "missing.jpg")
            empty = os.path.join(tmp, "empty.jpg")
            dst = os.path.join(tmp, "dst.jpg")
            _write_bytes(empty, b"")

            with self.assertRaises(FileNotFoundError):
                atomic_link_or_copy(missing, dst)
            with self.assertRaises(FileNotFoundError):
                atomic_link_or_copy(empty, dst)


class TestTwitterLibraryHardlink(unittest.TestCase):
    def test_twitter_library_copy_uses_hardlink_and_removes_legacy_helper(self):
        mod = _load_twitter_library_index()
        self.assertFalse(hasattr(mod, "_atomic_copy_sync"))

        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "Artist(artist1)", "9001-0.jpg")
            dst_sync = os.path.join(tmp, "Likes(me)", "9001-0.jpg")
            dst_async = os.path.join(tmp, "Likes2(me2)", "9001-0.jpg")
            _write_bytes(src, b"twitter-media-bytes")

            mod.Library.copy(src, dst_sync)
            self.assertTrue(os.path.samefile(src, dst_sync))

            ok = asyncio.run(mod.Library.copy_async(src, dst_async))
            self.assertTrue(ok)
            self.assertTrue(os.path.samefile(src, dst_async))


class TestFavoriteInheritance(unittest.TestCase):
    def test_ingest_inherits_active_favorite_and_ignores_trashed_sibling(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            db_path = os.path.join(tmp, "twitter.db")
            os.makedirs(lib, exist_ok=True)
            db = MediaDatabase(db_path, library_root=lib)
            try:
                # 1. 先在创作者 A 入库两条作品：w_active（活跃红心）与 w_trashed（已进回收站的红心）
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "twitter",
                            "work_id": "w_active",
                            "creator_handle": "artist_a",
                            "creator_display_name": "Artist A",
                            "folder_rel_path": "Artist A(artist_a)",
                        },
                        {
                            "source": "twitter",
                            "work_id": "w_trashed",
                            "creator_handle": "artist_a",
                            "creator_display_name": "Artist A",
                            "folder_rel_path": "Artist A(artist_a)",
                        },
                    ]
                )
                conn = db._get_conn()
                conn.execute(
                    "UPDATE works SET is_favorite = 1, favorited_at = 1700000123 WHERE source = 'twitter' AND work_id = 'w_active'"
                )
                conn.execute(
                    "UPDATE works SET is_favorite = 1, favorited_at = 1700000456, trashed_at = 1700000500 WHERE source = 'twitter' AND work_id = 'w_trashed'"
                )
                conn.commit()

                # 2. 在收藏夹目录入库同一 work_id 的硬链接副本
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "twitter",
                            "work_id": "w_active",
                            "creator_handle": "likes_me",
                            "creator_display_name": "Likes",
                            "folder_rel_path": "Likes(likes_me)",
                        },
                        {
                            "source": "twitter",
                            "work_id": "w_trashed",
                            "creator_handle": "likes_me",
                            "creator_display_name": "Likes",
                            "folder_rel_path": "Likes(likes_me)",
                        },
                    ]
                )
                row_active = conn.execute(
                    "SELECT w.is_favorite, w.favorited_at FROM works w JOIN creators c ON c.id = w.creator_id "
                    "WHERE w.source = 'twitter' AND w.work_id = 'w_active' AND c.handle = 'likes_me'"
                ).fetchone()
                self.assertEqual(int(row_active["is_favorite"]), 1)
                self.assertEqual(int(row_active["favorited_at"]), 1700000123)

                row_trashed = conn.execute(
                    "SELECT w.is_favorite, w.favorited_at FROM works w JOIN creators c ON c.id = w.creator_id "
                    "WHERE w.source = 'twitter' AND w.work_id = 'w_trashed' AND c.handle = 'likes_me'"
                ).fetchone()
                self.assertEqual(int(row_trashed["is_favorite"]), 0)
                self.assertEqual(int(row_trashed["favorited_at"]), 0)
            finally:
                db.close_all()

    def test_scanner_standard_inherits_favorite_for_new_hardlink_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            db_path = os.path.join(tmp, "twitter.db")
            src_a = os.path.join(lib, "ArtistA(artist_a)", "1800000000000000001-0.jpg")
            src_t = os.path.join(lib, "ArtistA(artist_a)", "1800000000000000002-0.jpg")
            _write_bytes(src_a, b"img-active")
            _write_bytes(src_t, b"img-trashed")

            db = MediaDatabase(db_path, library_root=lib)
            try:
                res1 = db.scan_library_folder("twitter", lib, probe_dimensions=False)
                self.assertTrue(res1["ok"])

                conn = db._get_conn()
                conn.execute(
                    "UPDATE works SET is_favorite = 1, favorited_at = 1711111111 WHERE source = 'twitter' AND work_id = '1800000000000000001'"
                )
                conn.execute(
                    "UPDATE works SET is_favorite = 1, favorited_at = 1711111222, trashed_at = 1711111333 WHERE source = 'twitter' AND work_id = '1800000000000000002'"
                )
                conn.commit()

                # 在第二个目录中创建硬链接副本并重新扫盘
                dst_a = os.path.join(lib, "Likes(me)", "1800000000000000001-0.jpg")
                dst_t = os.path.join(lib, "Likes(me)", "1800000000000000002-0.jpg")
                atomic_link_or_copy(src_a, dst_a)
                atomic_link_or_copy(src_t, dst_t)

                res2 = db.scan_library_folder("twitter", lib, probe_dimensions=False)
                self.assertTrue(res2["ok"])

                row_a = conn.execute(
                    "SELECT w.is_favorite, w.favorited_at FROM works w JOIN creators c ON c.id = w.creator_id "
                    "WHERE w.source = 'twitter' AND w.work_id = '1800000000000000001' AND c.handle = 'me'"
                ).fetchone()
                self.assertIsNotNone(row_a)
                self.assertEqual(int(row_a["is_favorite"]), 1)
                self.assertEqual(int(row_a["favorited_at"]), 1711111111)

                row_t = conn.execute(
                    "SELECT w.is_favorite, w.favorited_at FROM works w JOIN creators c ON c.id = w.creator_id "
                    "WHERE w.source = 'twitter' AND w.work_id = '1800000000000000002' AND c.handle = 'me'"
                ).fetchone()
                self.assertIsNotNone(row_t)
                self.assertEqual(int(row_t["is_favorite"]), 0)
                self.assertEqual(int(row_t["favorited_at"]), 0)
            finally:
                db.close_all()

    def test_scanner_nested_gallery_inherits_favorite_for_sibling_copy(self):
        caps = SourceCapabilities.from_manifest(
            {
                "scan_mode": "nested_gallery",
                "work_as_folder": True,
                "work_moves_across_creators": False,
                "match_favorites_by_folder": True,
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "comic_lib")
            db_path = os.path.join(tmp, "mockcomic.db")
            p1 = os.path.join(lib, "画师甲", "测试本子(50001)", "001.webp")
            _write_bytes(p1, b"comic-page-1")

            db = MediaDatabase(db_path, library_root=lib, capabilities=caps)
            try:
                res1 = db.scan_nested_gallery_folder("mockcomic", lib, probe_dimensions=False)
                self.assertTrue(res1["ok"])

                conn = db._get_conn()
                conn.execute(
                    "UPDATE works SET is_favorite = 1, favorited_at = 1722222222 WHERE source = 'mockcomic' AND work_id = '50001'"
                )
                conn.commit()

                # 在第二个目录新增同 work_id 的硬链接副本并复扫
                p2 = os.path.join(lib, "收藏夹A", "测试本子(50001)", "001.webp")
                atomic_link_or_copy(p1, p2)

                res2 = db.scan_nested_gallery_folder("mockcomic", lib, probe_dimensions=False)
                self.assertTrue(res2["ok"])

                rows = conn.execute(
                    "SELECT is_favorite, favorited_at FROM works WHERE source = 'mockcomic' AND work_id = '50001' ORDER BY id ASC"
                ).fetchall()
                self.assertEqual(len(rows), 2)
                for r in rows:
                    self.assertEqual(int(r["is_favorite"]), 1)
                    self.assertEqual(int(r["favorited_at"]), 1722222222)
            finally:
                db.close_all()


class TestSummaryCountsDedup(unittest.TestCase):
    def test_summary_deduplicates_hardlinked_works_while_preserving_per_folder_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "tw_lib")
            db_path = os.path.join(tmp, "twitter.db")
            os.makedirs(lib, exist_ok=True)
            db = MediaDatabase(db_path, library_root=lib)
            try:
                # 创作者 A 有 w1 (2图+1视频 = 3500B) 与 w2 (1图 = 400B)
                # 收藏夹 Likes 有 w1 的硬链接副本 (2图+1视频 = 3500B)
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "twitter",
                            "work_id": "w1",
                            "creator_handle": "artist_a",
                            "creator_display_name": "Artist A",
                            "folder_rel_path": "Artist A(artist_a)",
                            "media_files": [
                                {"media_index": 0, "rel_path": "Artist A(artist_a)/w1-0.jpg", "media_type": "image", "file_size": 1000},
                                {"media_index": 1, "rel_path": "Artist A(artist_a)/w1-1.jpg", "media_type": "image", "file_size": 500},
                                {"media_index": 2, "rel_path": "Artist A(artist_a)/w1-2.mp4", "media_type": "video", "file_size": 2000},
                            ],
                        },
                        {
                            "source": "twitter",
                            "work_id": "w2",
                            "creator_handle": "artist_a",
                            "creator_display_name": "Artist A",
                            "folder_rel_path": "Artist A(artist_a)",
                            "media_files": [
                                {"media_index": 0, "rel_path": "Artist A(artist_a)/w2-0.jpg", "media_type": "image", "file_size": 400},
                            ],
                        },
                        {
                            "source": "twitter",
                            "work_id": "w1",
                            "creator_handle": "likes_me",
                            "creator_display_name": "Likes",
                            "folder_rel_path": "Likes(likes_me)",
                            "media_files": [
                                {"media_index": 0, "rel_path": "Likes(likes_me)/w1-0.jpg", "media_type": "image", "file_size": 1000},
                                {"media_index": 1, "rel_path": "Likes(likes_me)/w1-1.jpg", "media_type": "image", "file_size": 500},
                                {"media_index": 2, "rel_path": "Likes(likes_me)/w1-2.mp4", "media_type": "video", "file_size": 2000},
                            ],
                        },
                    ]
                )

                # 1. 单文件夹统计保持各自完整计数
                tree = {c["handle"]: c for c in db.list_creators_tree().get("twitter", [])}
                self.assertEqual(tree["artist_a"]["work_count"], 2)
                self.assertEqual(tree["artist_a"]["media_count"], 4)
                self.assertEqual(tree["artist_a"]["total_bytes"], 3900)
                self.assertEqual(tree["likes_me"]["work_count"], 1)
                self.assertEqual(tree["likes_me"]["media_count"], 3)
                self.assertEqual(tree["likes_me"]["total_bytes"], 3500)

                # 2. 全局总览净值按 (source, work_id) 去重
                summary = db.get_summary_counts(source="twitter")
                self.assertEqual(summary["creator_count"], 2)
                self.assertEqual(summary["work_count"], 2)
                self.assertEqual(summary["media_count"], 4)
                self.assertEqual(summary["photo_count"], 3)
                self.assertEqual(summary["video_count"], 1)
                self.assertEqual(summary["total_bytes"], 3900)
                self.assertEqual(summary["favorite_count"], 0)
                self.assertEqual(summary["trash_count"], 0)

                # 3. 红心跨副本去重计数
                conn = db._get_conn()
                w1_rows = conn.execute(
                    "SELECT id, creator_id FROM works WHERE source = 'twitter' AND work_id = 'w1' ORDER BY id ASC"
                ).fetchall()
                self.assertEqual(len(w1_rows), 2)
                fav_res = db.toggle_work_favorite(int(w1_rows[0]["id"]), desired=True)
                self.assertEqual(fav_res["favorite_count"], 1)
                self.assertEqual(db.get_summary_counts(source="twitter")["favorite_count"], 1)

                # 4. 仅移入收藏夹副本进回收站：活跃副本仍在，净作品数仍为 2，trash_count 为 1
                db.move_works_to_trash([int(w1_rows[1]["id"])], action_type="delete")
                s_after_one_trash = db.get_summary_counts(source="twitter")
                self.assertEqual(s_after_one_trash["work_count"], 2)
                self.assertEqual(s_after_one_trash["media_count"], 4)
                self.assertEqual(s_after_one_trash["total_bytes"], 3900)
                self.assertEqual(s_after_one_trash["trash_count"], 1)

                # 5. 再移入创作者目录副本：w1 全部进桶，净作品数降为 1（仅剩 w2）
                db.move_works_to_trash([int(w1_rows[0]["id"])], action_type="delete")
                s_after_both_trash = db.get_summary_counts(source="twitter")
                self.assertEqual(s_after_both_trash["work_count"], 1)
                self.assertEqual(s_after_both_trash["media_count"], 1)
                self.assertEqual(s_after_both_trash["photo_count"], 1)
                self.assertEqual(s_after_both_trash["video_count"], 0)
                self.assertEqual(s_after_both_trash["total_bytes"], 400)
                self.assertEqual(s_after_both_trash["favorite_count"], 0)
                self.assertEqual(s_after_both_trash["trash_count"], 2)

                # 6. 还原后净值与回收站计数恢复
                db.restore_trash_items([int(w1_rows[0]["id"]), int(w1_rows[1]["id"])])
                s_restored = db.get_summary_counts(source="twitter")
                self.assertEqual(s_restored["work_count"], 2)
                self.assertEqual(s_restored["media_count"], 4)
                self.assertEqual(s_restored["total_bytes"], 3900)
                self.assertEqual(s_restored["favorite_count"], 1)
                self.assertEqual(s_restored["trash_count"], 0)
            finally:
                db.close_all()

    def test_representative_prefers_higher_media_count_and_isolates_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "multi.db")
            db = MediaDatabase(db_path)
            try:
                db.upsert_crawled_works_batch(
                    [
                        # twitter 同一 work_id：先入库残缺 1 图副本，再入库完整 2 图副本
                        {
                            "source": "twitter",
                            "work_id": "shared_99",
                            "creator_handle": "likes_partial",
                            "creator_display_name": "Likes",
                            "folder_rel_path": "Likes(likes_partial)",
                            "media_files": [
                                {"media_index": 0, "rel_path": "Likes(likes_partial)/99-0.jpg", "media_type": "image", "file_size": 300},
                            ],
                        },
                        {
                            "source": "twitter",
                            "work_id": "shared_99",
                            "creator_handle": "artist_full",
                            "creator_display_name": "Artist Full",
                            "folder_rel_path": "Artist Full(artist_full)",
                            "media_files": [
                                {"media_index": 0, "rel_path": "Artist Full(artist_full)/99-0.jpg", "media_type": "image", "file_size": 300},
                                {"media_index": 1, "rel_path": "Artist Full(artist_full)/99-1.mp4", "media_type": "video", "file_size": 1200},
                            ],
                        },
                        # pixiv 同 work_id 不应与 twitter 互相去重
                        {
                            "source": "pixiv",
                            "work_id": "shared_99",
                            "creator_handle": "pix_artist",
                            "creator_display_name": "Pix Artist",
                            "folder_rel_path": "Pix Artist(pix_artist)",
                            "media_files": [
                                {"media_index": 0, "rel_path": "Pix Artist(pix_artist)/99_p0.png", "media_type": "image", "file_size": 700},
                            ],
                        },
                    ]
                )

                s_tw = db.get_summary_counts(source="twitter")
                self.assertEqual(s_tw["work_count"], 1)
                self.assertEqual(s_tw["media_count"], 2)
                self.assertEqual(s_tw["photo_count"], 1)
                self.assertEqual(s_tw["video_count"], 1)
                self.assertEqual(s_tw["total_bytes"], 1500)

                s_all = db.get_summary_counts()
                self.assertEqual(s_all["work_count"], 2)
                self.assertEqual(s_all["media_count"], 3)
                self.assertEqual(s_all["photo_count"], 2)
                self.assertEqual(s_all["video_count"], 1)
                self.assertEqual(s_all["total_bytes"], 2200)
            finally:
                db.close_all()

    def test_summary_cache_hit_and_invalidation_on_write_and_external_conn(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "cache.db")
            db = MediaDatabase(db_path)
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "twitter",
                            "work_id": "c1",
                            "creator_handle": "a1",
                            "creator_display_name": "A1",
                            "folder_rel_path": "A1(a1)",
                            "media_files": [{"media_index": 0, "rel_path": "A1(a1)/c1-0.jpg", "media_type": "image", "file_size": 100}],
                        }
                    ]
                )
                first = db.get_summary_counts(source="twitter")
                self.assertEqual(first["work_count"], 1)
                # 修改返回字典不得污染内部缓存
                first["work_count"] = 999
                second = db.get_summary_counts(source="twitter")
                self.assertEqual(second["work_count"], 1)

                # 1. 通过正常写路径追加硬链接副本后，写锁自动失效缓存
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "twitter",
                            "work_id": "c1",
                            "creator_handle": "likes",
                            "creator_display_name": "Likes",
                            "folder_rel_path": "Likes(likes)",
                            "media_files": [{"media_index": 0, "rel_path": "Likes(likes)/c1-0.jpg", "media_type": "image", "file_size": 100}],
                        }
                    ]
                )
                third = db.get_summary_counts(source="twitter")
                self.assertEqual(third["creator_count"], 2)
                self.assertEqual(third["work_count"], 1)

                # 2. 故障/外部写入注入：绕过 MediaDatabase，经由独立连接直接写入 DB
                ext = sqlite3.connect(db_path)
                try:
                    cid = ext.execute("SELECT id FROM creators WHERE handle = 'a1'").fetchone()[0]
                    ext.execute(
                        "INSERT INTO works(source, work_id, creator_id, media_count, trashed_at) VALUES ('twitter', 'c2', ?, 1, 0)",
                        (cid,),
                    )
                    wid = ext.execute("SELECT last_insert_rowid()").fetchone()[0]
                    ext.execute(
                        "INSERT INTO media_files(work_id, media_index, rel_path, media_type, file_size) VALUES (?, 0, 'A1(a1)/c2-0.jpg', 'image', 250)",
                        (wid,),
                    )
                    ext.commit()
                finally:
                    ext.close()

                # PRAGMA data_version 变化应自动触发缓存失效并读到最新净值
                fourth = db.get_summary_counts(source="twitter")
                self.assertEqual(fourth["work_count"], 2)
                self.assertEqual(fourth["media_count"], 2)
                self.assertEqual(fourth["total_bytes"], 350)
            finally:
                db.close_all()


class TestDedupHardlinksTool(unittest.TestCase):
    def _seed_plugin_fixture(
        self,
        root: str,
        *,
        plugin_id: str = "twitter",
        extra_media: dict[str, bytes] | None = None,
    ) -> tuple[str, str, str]:
        """构建隔离插件目录、SQLite 分库与真实物理重复文件。"""
        plugin_dir = os.path.join(root, "plugins", plugin_id)
        db_path = os.path.join(plugin_dir, "data", f"{plugin_id}.db")
        lib_root = os.path.join(root, "PhanesDBDB", plugin_id)
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        os.makedirs(lib_root, exist_ok=True)

        manifest = {
            "id": plugin_id,
            "source": plugin_id,
            "db_path": f"data/{plugin_id}.db",
            "default_library_dir": f"PhanesDBDB/{plugin_id}",
            "supports_sidecar_audio": True,
        }
        with open(os.path.join(plugin_dir, "manifest.json"), "w", encoding="utf-8") as f:
            import json

            json.dump(manifest, f)

        db = MediaDatabase(db_path, library_root=lib_root)
        try:
            payload_same = b"A" * 4096
            payload_audio = b"AUDIO-BYTES-" * 256
            _write_bytes(os.path.join(lib_root, "ArtistA(a1)", "w1-0.jpg"), payload_same)
            _write_bytes(os.path.join(lib_root, "Likes(likes)", "w1-0.jpg"), payload_same)
            _write_bytes(os.path.join(lib_root, "ArtistA(a1)", "w1-audio.mp3"), payload_audio)
            _write_bytes(os.path.join(lib_root, "Likes(likes)", "w1-audio.mp3"), payload_audio)

            for rel, content in (extra_media or {}).items():
                _write_bytes(os.path.join(lib_root, rel.replace("/", os.sep)), content)

            db.upsert_crawled_works_batch(
                [
                    {
                        "source": plugin_id,
                        "work_id": "w1",
                        "creator_handle": "likes",
                        "creator_display_name": "Likes",
                        "folder_rel_path": "Likes(likes)",
                        "extra_metadata_json": '{"audio": {"rel_path": "Likes(likes)/w1-audio.mp3"}}',
                        "media_files": [
                            {
                                "media_index": 0,
                                "rel_path": "Likes(likes)/w1-0.jpg",
                                "media_type": "image",
                                "file_size": len(payload_same),
                            }
                        ],
                    },
                    {
                        "source": plugin_id,
                        "work_id": "w1",
                        "creator_handle": "a1",
                        "creator_display_name": "ArtistA",
                        "folder_rel_path": "ArtistA(a1)",
                        "extra_metadata_json": '{"audio": {"rel_path": "ArtistA(a1)/w1-audio.mp3"}}',
                        "media_files": [
                            {
                                "media_index": 0,
                                "rel_path": "ArtistA(a1)/w1-0.jpg",
                                "media_type": "image",
                                "file_size": len(payload_same),
                            }
                        ],
                    },
                ]
            )
        finally:
            db.close_all()
        return plugin_dir, db_path, lib_root

    def test_dry_run_apply_and_repeat_idempotency_with_sidecar_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, db_path, lib_root = self._seed_plugin_fixture(tmp)
            a_img = os.path.join(lib_root, "ArtistA(a1)", "w1-0.jpg")
            l_img = os.path.join(lib_root, "Likes(likes)", "w1-0.jpg")
            a_aud = os.path.join(lib_root, "ArtistA(a1)", "w1-audio.mp3")
            l_aud = os.path.join(lib_root, "Likes(likes)", "w1-audio.mp3")

            self.assertFalse(os.path.samefile(a_img, l_img))
            self.assertFalse(os.path.samefile(a_aud, l_aud))

            # 1. dry-run 不修改任何物理文件，且优先选取非收藏夹目录作为主副本
            dry = dedup_hardlinks.dedup_plugins(
                project_root=tmp,
                plugin_root=os.path.join(tmp, "plugins"),
                sources={"twitter"},
                apply=False,
            )
            self.assertEqual(dry.mode, "dry-run")
            self.assertEqual(dry.groups_scanned, 2)
            self.assertEqual(dry.merged_files, 2)
            self.assertEqual(dry.reclaimed_bytes, 4096 + len(b"AUDIO-BYTES-" * 256))
            self.assertFalse(os.path.samefile(a_img, l_img))
            self.assertTrue(all(s["canonical"].startswith("ArtistA(a1)/") for s in dry.samples))

            # 2. apply 执行真实硬链接原子替换，且无 .deduplink.tmp 残留
            applied = dedup_hardlinks.dedup_plugins(
                project_root=tmp,
                plugin_root=os.path.join(tmp, "plugins"),
                sources={"twitter"},
                apply=True,
            )
            self.assertEqual(applied.mode, "apply")
            self.assertEqual(applied.merged_files, 2)
            self.assertEqual(applied.reclaimed_bytes, 4096 + len(b"AUDIO-BYTES-" * 256))
            self.assertTrue(os.path.samefile(a_img, l_img))
            self.assertTrue(os.path.samefile(a_aud, l_aud))
            leftovers = [
                name
                for root_dir, _, files in os.walk(lib_root)
                for name in files
                if ".deduplink.tmp" in name
            ]
            self.assertEqual(leftovers, [])

            # 3. 重复执行保持幂等：全部命中 already_hardlinked，不再重复合并
            repeat = dedup_hardlinks.dedup_single_database(
                source="twitter",
                db_path=db_path,
                library_root=lib_root,
                apply=True,
            )
            self.assertEqual(repeat.already_hardlinked, 2)
            self.assertEqual(repeat.merged_files, 0)
            self.assertEqual(repeat.reclaimed_bytes, 0)

    def test_fault_injection_hash_mismatch_and_size_mismatch_do_not_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, db_path, lib_root = self._seed_plugin_fixture(
                tmp,
                extra_media={
                    "ArtistA(a1)/w_diff-0.jpg": b"SAME-LEN-1111",
                    "Likes(likes)/w_diff-0.jpg": b"SAME-LEN-2222",
                    "ArtistA(a1)/w_size-0.jpg": b"SHORT",
                    "Likes(likes)/w_size-0.jpg": b"MUCH-LONGER-BYTES",
                },
            )
            db = MediaDatabase(db_path, library_root=lib_root)
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "twitter",
                            "work_id": "w_diff",
                            "creator_handle": "a1",
                            "creator_display_name": "ArtistA",
                            "folder_rel_path": "ArtistA(a1)",
                            "media_files": [{"media_index": 0, "rel_path": "ArtistA(a1)/w_diff-0.jpg", "media_type": "image", "file_size": 13}],
                        },
                        {
                            "source": "twitter",
                            "work_id": "w_diff",
                            "creator_handle": "likes",
                            "creator_display_name": "Likes",
                            "folder_rel_path": "Likes(likes)",
                            "media_files": [{"media_index": 0, "rel_path": "Likes(likes)/w_diff-0.jpg", "media_type": "image", "file_size": 13}],
                        },
                        {
                            "source": "twitter",
                            "work_id": "w_size",
                            "creator_handle": "a1",
                            "creator_display_name": "ArtistA",
                            "folder_rel_path": "ArtistA(a1)",
                            "media_files": [{"media_index": 0, "rel_path": "ArtistA(a1)/w_size-0.jpg", "media_type": "image", "file_size": 5}],
                        },
                        {
                            "source": "twitter",
                            "work_id": "w_size",
                            "creator_handle": "likes",
                            "creator_display_name": "Likes",
                            "folder_rel_path": "Likes(likes)",
                            "media_files": [{"media_index": 0, "rel_path": "Likes(likes)/w_size-0.jpg", "media_type": "image", "file_size": 17}],
                        },
                    ]
                )
            finally:
                db.close_all()

            rep = dedup_hardlinks.dedup_single_database(
                source="twitter",
                db_path=db_path,
                library_root=lib_root,
                apply=True,
            )
            self.assertEqual(rep.skipped_hash_mismatch, 1)
            self.assertEqual(rep.skipped_size_mismatch, 1)
            self.assertEqual(rep.merged_files, 2)  # w1 的图片与音频仍正常合并

            # 验证哈希不匹配的两份文件各自内容完好且未硬链接
            p1 = os.path.join(lib_root, "ArtistA(a1)", "w_diff-0.jpg")
            p2 = os.path.join(lib_root, "Likes(likes)", "w_diff-0.jpg")
            self.assertFalse(os.path.samefile(p1, p2))
            with open(p1, "rb") as f1, open(p2, "rb") as f2:
                self.assertEqual(f1.read(), b"SAME-LEN-1111")
                self.assertEqual(f2.read(), b"SAME-LEN-2222")

    def test_fault_injection_locked_target_and_exdev_preserve_original_and_clean_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, db_path, lib_root = self._seed_plugin_fixture(tmp)
            l_img = os.path.join(lib_root, "Likes(likes)", "w1-0.jpg")
            l_aud = os.path.join(lib_root, "Likes(likes)", "w1-audio.mp3")
            a_aud = os.path.join(lib_root, "ArtistA(a1)", "w1-audio.mp3")

            # 1. 故障注入：模拟 w1-0.jpg 被播放器锁定导致 os.replace 抛 PermissionError
            real_replace = os.replace

            def _flaky_replace(src: str, dst: str) -> None:
                if os.path.normcase(dst) == os.path.normcase(l_img):
                    raise PermissionError(errno.EACCES, "File locked by media player", dst)
                real_replace(src, dst)

            with patch("tools.dedup_hardlinks.os.replace", side_effect=_flaky_replace):
                rep = dedup_hardlinks.dedup_single_database(
                    source="twitter",
                    db_path=db_path,
                    library_root=lib_root,
                    apply=True,
                )

            self.assertEqual(rep.skipped_locked_or_error, 1)
            self.assertEqual(rep.merged_files, 1)  # 另一组 Sidecar 音频不受影响，正常完成合并
            self.assertTrue(os.path.isfile(l_img))
            with open(l_img, "rb") as f:
                self.assertEqual(f.read(), b"A" * 4096)
            self.assertTrue(os.path.samefile(a_aud, l_aud))
            leftovers = [
                name
                for root_dir, _, files in os.walk(lib_root)
                for name in files
                if ".deduplink.tmp" in name
            ]
            self.assertEqual(leftovers, [])

            # 2. 故障注入：模拟跨盘 EXDEV，安全跳过且不残留临时文件
            with patch("tools.dedup_hardlinks.os.link", side_effect=OSError(errno.EXDEV, "Cross-device link")):
                rep_exdev = dedup_hardlinks.dedup_single_database(
                    source="twitter",
                    db_path=db_path,
                    library_root=lib_root,
                    apply=True,
                )
            self.assertEqual(rep_exdev.skipped_cross_device, 1)
            self.assertEqual(rep_exdev.already_hardlinked, 1)
            self.assertEqual(rep_exdev.merged_files, 0)
            self.assertTrue(os.path.isfile(l_img))

    def test_sampled_verify_default_and_strict_hash_on_large_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 构造 >320 KiB 的大文件（512 KiB），验证默认 5×64 KiB 多点抽样不调用全量 SHA-256
            size = 512 * 1024
            base = bytearray(b"X" * size)
            diff_mid = bytearray(base)
            # 在中段抽样点 (span // 2) 处篡改 1 字节，默认抽样必须能拦住
            span = size - (64 * 1024)
            diff_mid[span // 2 + 10] = ord("Y")

            # 在两个抽样窗口之间的盲区篡改 1 字节，验证 --strict-hash 能拦住
            diff_gap = bytearray(base)
            diff_gap[64 * 1024 + 100] = ord("Z")

            _, db_path, lib_root = self._seed_plugin_fixture(
                tmp,
                extra_media={
                    "ArtistA(a1)/big_mid-0.mp4": bytes(base),
                    "Likes(likes)/big_mid-0.mp4": bytes(diff_mid),
                    "ArtistA(a1)/big_gap-0.mp4": bytes(base),
                    "Likes(likes)/big_gap-0.mp4": bytes(diff_gap),
                },
            )
            db = MediaDatabase(db_path, library_root=lib_root)
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "twitter",
                            "work_id": "big_mid",
                            "creator_handle": "a1",
                            "creator_display_name": "ArtistA",
                            "folder_rel_path": "ArtistA(a1)",
                            "media_files": [{"media_index": 0, "rel_path": "ArtistA(a1)/big_mid-0.mp4", "media_type": "video", "file_size": size}],
                        },
                        {
                            "source": "twitter",
                            "work_id": "big_mid",
                            "creator_handle": "likes",
                            "creator_display_name": "Likes",
                            "folder_rel_path": "Likes(likes)",
                            "media_files": [{"media_index": 0, "rel_path": "Likes(likes)/big_mid-0.mp4", "media_type": "video", "file_size": size}],
                        },
                        {
                            "source": "twitter",
                            "work_id": "big_gap",
                            "creator_handle": "a1",
                            "creator_display_name": "ArtistA",
                            "folder_rel_path": "ArtistA(a1)",
                            "media_files": [{"media_index": 0, "rel_path": "ArtistA(a1)/big_gap-0.mp4", "media_type": "video", "file_size": size}],
                        },
                        {
                            "source": "twitter",
                            "work_id": "big_gap",
                            "creator_handle": "likes",
                            "creator_display_name": "Likes",
                            "folder_rel_path": "Likes(likes)",
                            "media_files": [{"media_index": 0, "rel_path": "Likes(likes)/big_gap-0.mp4", "media_type": "video", "file_size": size}],
                        },
                    ]
                )
            finally:
                db.close_all()

            # 1. 默认模式不触发全量 _sha256_file，且能识别中段抽样点差异
            with patch("tools.dedup_hardlinks._sha256_file", side_effect=AssertionError("default mode should not call sha256")):
                sampled = dedup_hardlinks.dedup_single_database(
                    source="twitter",
                    db_path=db_path,
                    library_root=lib_root,
                    apply=False,
                )
            self.assertEqual(sampled.skipped_hash_mismatch, 1)  # big_mid 被拦下

            # 2. --strict-hash 模式下，连抽样窗口盲区的 1 字节差异也能拦下
            strict = dedup_hardlinks.dedup_single_database(
                source="twitter",
                db_path=db_path,
                library_root=lib_root,
                apply=False,
                strict_hash=True,
            )
            self.assertEqual(strict.skipped_hash_mismatch, 2)  # big_mid 与 big_gap 均被拦下
            self.assertEqual(strict.merged_files, 2)  # 仅 w1 图片与音频可合并


if __name__ == "__main__":
    unittest.main()
