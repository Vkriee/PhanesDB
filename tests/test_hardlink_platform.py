"""全插件硬链接平台化、Core DB 防劫持、JMComic 双目录共存与 lint_arch 门禁离线单测。"""

from __future__ import annotations

import asyncio
import errno
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

from core.db import MediaDatabase
from core.db.capabilities import SourceCapabilities
from core.db.ingest_helpers import resolve_inherited_favorite
from core.db.move_fs import atomic_copy_file
from core.plugin_sdk import (
    atomic_link_or_copy,
    atomic_link_or_copy_tree,
    atomic_promote_file,
    get_spider_blacklisted_ids,
)
from plugins.jmcomic.album_downloader import load_local_album_states
from plugins.jmcomic.config import LOCAL_FAV_DIR_NAME
from plugins.jmcomic.fav_sync import fav_creator_handle, reconcile_album_folder_moves
from plugins.jmcomic.spider import JMComicSpider
from tools import lint_arch


def _write_bytes(path: str, data: bytes = b"phanesdb-sample-bytes") -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def _make_webp_bytes(color: tuple[int, int, int] = (90, 150, 210)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (48, 48), color).save(buf, format="WEBP")
    return buf.getvalue()


class _FakePhotoDetail:
    def __init__(self, photo_id: str, title: str, urls: list[str]) -> None:
        self.photo_id = photo_id
        self.id = photo_id
        self.name = title
        self.scramble_id = "220980"
        self.images = [
            {
                "download_url": u,
                "filename_without_suffix": f"{idx:05d}",
                "aid": photo_id,
                "scramble_id": self.scramble_id,
            }
            for idx, u in enumerate(urls, start=1)
        ]


class _FakeAlbumDetail:
    def __init__(
        self,
        aid: str,
        name: str,
        *,
        authors: list[str] | None = None,
        episodes: list[tuple[str, int, str]] | None = None,
        update_date: str = "2026-12-20",
    ) -> None:
        self.album_id = aid
        self.id = aid
        self.name = name
        self.title = name
        self.description = ""
        self.authors = list(authors or ["AuthorA"])
        self.works = []
        self.actors = []
        self.tags = ["tag1"]
        self.likes = 12
        self.views = 120
        self.comment_count = 2
        self.pub_date = "2026-12-01"
        self.update_date = update_date
        self.episode_list = list(episodes or [(aid, 1, "第1话")])


class _FakeFavPage:
    def __init__(self, content: list[tuple[str, dict]], folder_list: list[dict] | None = None) -> None:
        self.content = content
        self.folder_list = list(folder_list or [])
        self.total = len(content)
        self.page_count = 1


class _FakeSearchPage:
    def __init__(self, content: list[tuple[str, dict]]) -> None:
        self.content = content
        self.page_count = 1
        self.is_single_album = False
        self.single_album = None


def _jm_cfg(lib_path: str, **overrides) -> dict:
    cfg = {
        "run_mode": "update",
        "paths": {"library_path": lib_path},
        "targets": {"authors": [], "albums": []},
        "auth": {"username": "tester", "password": "secret", "cookies": ""},
        "crawler": {
            "crawl_favorites": True,
            "traverse_skip_favorites": False,
            "crawl_author_targets": True,
            "crawl_local_targets": True,
            "author_dedup_enabled": False,
            "author_dedup_llm_enabled": False,
            "author_exact_match": True,
            "disabled_collects_ids": [],
            "image_format": "webp",
            "webp_quality": 90,
            "gif_to_mp4": False,
            "api_delay_min": 0.0,
            "api_delay_max": 0.0,
            "image_concurrency": 2,
        },
        "network": {"proxy": None, "connect_timeout": 5.0, "read_timeout": 5.0, "retry_times": 1},
    }
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k] = {**cfg[k], **v}
        else:
            cfg[k] = v
    return cfg


class TestHardlinkPrimitives(unittest.TestCase):
    def test_atomic_link_or_copy_overwrite_replaces_truncated_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src", "page.jpg")
            dst = os.path.join(tmp, "dst", "page.jpg")
            _write_bytes(src, b"full-valid-image-payload-123456")
            _write_bytes(dst, b"trunc")

            # 默认 overwrite=False 跳过非空目标
            atomic_link_or_copy(src, dst, overwrite=False)
            self.assertFalse(os.path.samefile(src, dst))
            with open(dst, "rb") as f:
                self.assertEqual(f.read(), b"trunc")

            # overwrite=True 经临时硬链接 + os.replace 覆盖截断残文件
            atomic_link_or_copy(src, dst, overwrite=True)
            self.assertTrue(os.path.samefile(src, dst))
            with open(dst, "rb") as f:
                self.assertEqual(f.read(), b"full-valid-image-payload-123456")

            # move_fs.atomic_copy_file 委托 overwrite=True
            dst2 = os.path.join(tmp, "dst2", "page.jpg")
            _write_bytes(dst2, b"old")
            atomic_copy_file(src, dst2)
            self.assertTrue(os.path.samefile(src, dst2))

    def test_atomic_link_or_copy_tree_nested_filters_idempotent_and_safe_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_dir = os.path.join(tmp, "src_album")
            dst_dir = os.path.join(tmp, "dst_album")

            # 2 级与 3 级有效文件 + 临时/隐藏/系统/0 字节文件 + 仅含临时文件的空子目录
            _write_bytes(os.path.join(src_dir, "001.webp"), b"p1")
            _write_bytes(os.path.join(src_dir, "001_ch1", "001.webp"), b"c1p1")
            _write_bytes(os.path.join(src_dir, "002_ch2", "002.webp"), b"c2p2")
            _write_bytes(os.path.join(src_dir, "001.webp.part"), b"partial")
            _write_bytes(os.path.join(src_dir, "002.tmp"), b"tmp")
            _write_bytes(os.path.join(src_dir, "003.downloading"), b"dl")
            _write_bytes(os.path.join(src_dir, ".hidden.webp"), b"hid")
            _write_bytes(os.path.join(src_dir, "Thumbs.db"), b"sys")
            _write_bytes(os.path.join(src_dir, "desktop.ini"), b"sys")
            _write_bytes(os.path.join(src_dir, "empty.webp"), b"")
            _write_bytes(os.path.join(src_dir, "only_temp_sub", "x.part"), b"tmp")
            os.makedirs(os.path.join(src_dir, ".git_hidden"), exist_ok=True)
            _write_bytes(os.path.join(src_dir, ".git_hidden", "001.webp"), b"hid")

            res1 = atomic_link_or_copy_tree(src_dir, dst_dir)
            self.assertEqual(res1["linked_or_copied"], 3)
            self.assertEqual(res1["skipped"], 0)
            self.assertEqual(res1["dirs_created"], 3)

            # 同盘 inode 一致
            self.assertTrue(os.path.samefile(os.path.join(src_dir, "001.webp"), os.path.join(dst_dir, "001.webp")))
            self.assertTrue(
                os.path.samefile(
                    os.path.join(src_dir, "001_ch1", "001.webp"),
                    os.path.join(dst_dir, "001_ch1", "001.webp"),
                )
            )
            self.assertTrue(
                os.path.samefile(
                    os.path.join(src_dir, "002_ch2", "002.webp"),
                    os.path.join(dst_dir, "002_ch2", "002.webp"),
                )
            )

            # 临时/隐藏/空目录均未复制
            self.assertFalse(os.path.exists(os.path.join(dst_dir, "001.webp.part")))
            self.assertFalse(os.path.exists(os.path.join(dst_dir, "Thumbs.db")))
            self.assertFalse(os.path.exists(os.path.join(dst_dir, "empty.webp")))
            self.assertFalse(os.path.exists(os.path.join(dst_dir, "only_temp_sub")))
            self.assertFalse(os.path.exists(os.path.join(dst_dir, ".git_hidden")))

            # 幂等重入
            res2 = atomic_link_or_copy_tree(src_dir, dst_dir)
            self.assertEqual(res2["linked_or_copied"], 0)
            self.assertEqual(res2["skipped"], 3)
            self.assertEqual(res2["dirs_created"], 0)

            # 删单侧另一侧完好
            os.remove(os.path.join(src_dir, "001_ch1", "001.webp"))
            self.assertTrue(os.path.isfile(os.path.join(dst_dir, "001_ch1", "001.webp")))
            with open(os.path.join(dst_dir, "001_ch1", "001.webp"), "rb") as f:
                self.assertEqual(f.read(), b"c1p1")

    def test_atomic_link_or_copy_tree_empty_self_nest_and_cross_drive(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty_src = os.path.join(tmp, "empty_src")
            empty_dst = os.path.join(tmp, "empty_dst")
            os.makedirs(empty_src, exist_ok=True)
            res = atomic_link_or_copy_tree(empty_src, empty_dst)
            self.assertEqual(res, {"linked_or_copied": 0, "skipped": 0, "dirs_created": 0})
            self.assertFalse(os.path.exists(empty_dst))

            # 同盘自嵌套抛 ValueError
            with self.assertRaises(ValueError):
                atomic_link_or_copy_tree(empty_src, os.path.join(empty_src, "nested"))

            # 跨盘不误触发 commonpath
            real_splitdrive = os.path.splitdrive

            def _fake_splitdrive(p: str):
                if "cross_dst" in p:
                    return ("Z:", p)
                return ("C:", real_splitdrive(p)[1])

            src_real = os.path.join(tmp, "cross_src")
            dst_real = os.path.join(tmp, "cross_dst")
            _write_bytes(os.path.join(src_real, "001.webp"), b"cross")
            with patch("core.plugin_sdk.os.path.splitdrive", side_effect=_fake_splitdrive):
                with patch("core.plugin_sdk.os.path.commonpath", side_effect=AssertionError("should not call commonpath")):
                    res_cross = atomic_link_or_copy_tree(src_real, dst_real)
            self.assertEqual(res_cross["linked_or_copied"], 1)

    def test_atomic_promote_file_same_volume_and_exdev_fault_injection(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 同盘 O(1) 原子晋升
            src1 = os.path.join(tmp, "stage", "a.jpg")
            dst1 = os.path.join(tmp, "lib", "a.jpg")
            _write_bytes(src1, b"promote-same-vol")
            src1_ino = os.stat(src1).st_ino
            atomic_promote_file(src1, dst1)
            self.assertFalse(os.path.exists(src1))
            self.assertTrue(os.path.isfile(dst1))
            self.assertEqual(os.stat(dst1).st_ino, src1_ino)

            # 模拟 EXDEV 跨盘正常回退
            src2 = os.path.join(tmp, "stage", "b.jpg")
            dst2 = os.path.join(tmp, "lib", "b.jpg")
            _write_bytes(src2, b"promote-cross-vol")
            real_replace = os.replace

            def _exdev_first_replace(s: str, d: str):
                if os.path.normcase(os.path.abspath(s)) == os.path.normcase(os.path.abspath(src2)):
                    raise OSError(errno.EXDEV, "Invalid cross-device link")
                return real_replace(s, d)

            with patch("core.plugin_sdk.os.replace", side_effect=_exdev_first_replace):
                atomic_promote_file(src2, dst2)
            self.assertFalse(os.path.exists(src2))
            self.assertTrue(os.path.isfile(dst2))
            with open(dst2, "rb") as f:
                self.assertEqual(f.read(), b"promote-cross-vol")

            # 模拟 EXDEV 跨盘中途写 .part 失败 -> 清理 .part 且保源完好
            src3 = os.path.join(tmp, "stage", "c.jpg")
            dst3 = os.path.join(tmp, "lib", "c.jpg")
            _write_bytes(src3, b"keep-source-intact")

            def _fail_copy2(s: str, d: str):
                _write_bytes(d, b"partial-junk")
                raise OSError(errno.ENOSPC, "No space left on device")

            with patch("core.plugin_sdk.os.replace", side_effect=OSError(errno.EXDEV, "EXDEV")):
                with patch("core.plugin_sdk.shutil.copy2", side_effect=_fail_copy2):
                    with self.assertRaises(OSError):
                        atomic_promote_file(src3, dst3)

            self.assertTrue(os.path.isfile(src3))
            with open(src3, "rb") as f:
                self.assertEqual(f.read(), b"keep-source-intact")
            self.assertFalse(os.path.exists(dst3))
            leftovers = [f for f in os.listdir(os.path.dirname(dst3)) if ".part" in f]
            self.assertEqual(leftovers, [])

    def test_get_spider_blacklisted_ids_cache_isolation_and_legacy_compat(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "jmcomic.db")
            db = MediaDatabase(db_path, library_root=tmp)
            try:
                conn = db._get_conn()
                conn.execute(
                    "INSERT INTO creators(source, handle, external_id, display_name, folder_rel_path, group_type, updated_at) "
                    "VALUES ('jmcomic', 'fav_0', '0', '默认收藏夹', '默认收藏夹', 'favorites', 100)"
                )
                cid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
                conn.execute(
                    "INSERT INTO work_blacklist(source, work_id, created_at) VALUES ('jmcomic', '1001', 100)"
                )
                conn.execute(
                    "INSERT INTO works(source, work_id, creator_id, title, trashed_at, crawled_at) "
                    "VALUES ('jmcomic', '2002', ?, 'Trashed', 999, 100)",
                    (cid,),
                )
                conn.commit()
            finally:
                db.close_all()

            spider = SimpleNamespace(blacklist_db_path=db_path)
            only_bl = get_spider_blacklisted_ids(spider, db_path=db_path, source="jmcomic", include_trashed=False)
            with_trash = get_spider_blacklisted_ids(spider, db_path=db_path, source="jmcomic", include_trashed=True)
            self.assertEqual(only_bl, {"1001"})
            self.assertEqual(with_trash, {"1001", "2002"})
            # 不覆写 legacy 属性
            self.assertFalse(hasattr(spider, "blacklisted_ids"))

            # 兼容调用方预置 spider.blacklisted_ids
            legacy_spider = SimpleNamespace(blacklisted_ids={"9999"})
            self.assertEqual(
                get_spider_blacklisted_ids(legacy_spider, db_path=db_path, source="jmcomic", include_trashed=False),
                {"9999"},
            )


class TestCoreDbHardlinkInvariants(unittest.TestCase):
    def test_ingest_dual_dir_coexistence_fav_move_and_sibling_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "jmcomic.db")
            db = MediaDatabase(db_path, library_root=tmp)
            try:
                # 1. 先写入 Author 行（使其 creator_id 和 work.id 更小）
                db.upsert_creator_profile(
                    {
                        "source": "jmcomic",
                        "handle": "author_a",
                        "external_id": "author_a",
                        "display_name": "AuthorA",
                        "folder_rel_path": "AuthorA",
                        "group_type": "author",
                    }
                )
                db.upsert_creator_profile(
                    {
                        "source": "jmcomic",
                        "handle": "fav_1",
                        "external_id": "1",
                        "display_name": "FavA",
                        "folder_rel_path": "FavA",
                        "group_type": "favorites",
                    }
                )
                db.upsert_creator_profile(
                    {
                        "source": "jmcomic",
                        "handle": "fav_2",
                        "external_id": "2",
                        "display_name": "FavB",
                        "folder_rel_path": "FavB",
                        "group_type": "favorites",
                    }
                )

                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "jmcomic",
                            "work_id": "5001",
                            "creator_handle": "author_a",
                            "creator_display_name": "AuthorA",
                            "creator_group_type": "author",
                            "folder_rel_path": "AuthorA/Book(5001)",
                            "title": "Book",
                            "extra_metadata": {
                                "album_id": "5001",
                                "fav_fid": "",
                                "fav_name": "",
                                "download_completed": True,
                                "chapters": [{"seq": 1, "dir_name": "001_a"}],
                            },
                            "media_files": [
                                {"media_index": 0, "rel_path": "AuthorA/Book(5001)/001.webp", "media_type": "image"}
                            ],
                        }
                    ]
                )

                # 2. 再写入 FavA 副本 -> 应共存而不劫持 Author 行
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "jmcomic",
                            "work_id": "5001",
                            "creator_handle": "fav_1",
                            "creator_display_name": "FavA",
                            "creator_group_type": "favorites",
                            "folder_rel_path": "FavA/Book(5001)",
                            "title": "Book",
                            "extra_metadata": {
                                "album_id": "5001",
                                "fav_fid": "1",
                                "fav_name": "FavA",
                                "download_completed": False,
                                "chapters": [{"seq": 1, "dir_name": "001_fav"}],
                                "shared_note": "from-fav",
                            },
                            "media_files": [
                                {"media_index": 0, "rel_path": "FavA/Book(5001)/001.webp", "media_type": "image"}
                            ],
                        }
                    ]
                )

                conn = db._get_conn()
                rows = conn.execute(
                    "SELECT w.id, c.handle, w.extra_metadata_json FROM works w JOIN creators c ON c.id = w.creator_id "
                    "WHERE w.work_id = '5001' ORDER BY w.id ASC"
                ).fetchall()
                self.assertEqual([r["handle"] for r in rows], ["author_a", "fav_1"])

                # sibling 元数据隔离：Author 行的私有键不被 FavA 串写，但非私有键可合并
                author_meta = json.loads(rows[0]["extra_metadata_json"])
                self.assertEqual(author_meta["fav_fid"], "")
                self.assertEqual(author_meta["fav_name"], "")
                self.assertTrue(author_meta["download_completed"])
                self.assertEqual(author_meta["chapters"], [{"seq": 1, "dir_name": "001_a"}])
                self.assertEqual(author_meta["shared_note"], "from-fav")

                # 3. FavA -> FavB 迁移：即使 Author 行 id 更小，也只迁移 fav_1 行，不劫持 Author 行
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "jmcomic",
                            "work_id": "5001",
                            "creator_handle": "fav_2",
                            "creator_display_name": "FavB",
                            "creator_group_type": "favorites",
                            "folder_rel_path": "FavB/Book(5001)",
                            "title": "Book",
                            "extra_metadata": {"album_id": "5001", "fav_fid": "2", "fav_name": "FavB"},
                            "media_files": [
                                {"media_index": 0, "rel_path": "FavB/Book(5001)/001.webp", "media_type": "image"}
                            ],
                        }
                    ]
                )
                rows_after = conn.execute(
                    "SELECT c.handle FROM works w JOIN creators c ON c.id = w.creator_id "
                    "WHERE w.work_id = '5001' ORDER BY w.id ASC"
                ).fetchall()
                self.assertEqual([r["handle"] for r in rows_after], ["author_a", "fav_2"])
            finally:
                db.close_all()

    def test_ingest_ehentai_empty_group_type_and_single_side_trash_without_orphan_creator(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "test.db")
            db = MediaDatabase(db_path, library_root=tmp)
            try:
                # 1. EHentai 空 group_type 跨收藏夹迁移正常
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "ehentai",
                            "work_id": "777",
                            "creator_handle": "eh_fav_0",
                            "creator_display_name": "Favorites 0",
                            "folder_rel_path": "0_Fav0/Gal(777)",
                            "title": "Gal",
                            "media_files": [
                                {"media_index": 0, "rel_path": "0_Fav0/Gal(777)/001.jpg", "media_type": "image"}
                            ],
                        }
                    ]
                )
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "ehentai",
                            "work_id": "777",
                            "creator_handle": "eh_fav_1",
                            "creator_display_name": "Favorites 1",
                            "folder_rel_path": "1_Fav1/Gal(777)",
                            "title": "Gal",
                            "media_files": [
                                {"media_index": 0, "rel_path": "1_Fav1/Gal(777)/001.jpg", "media_type": "image"}
                            ],
                        }
                    ]
                )
                conn = db._get_conn()
                eh_rows = conn.execute(
                    "SELECT c.handle FROM works w JOIN creators c ON c.id = w.creator_id WHERE w.source='ehentai' AND w.work_id='777'"
                ).fetchall()
                self.assertEqual([r["handle"] for r in eh_rows], ["eh_fav_1"])

                # 2. 单侧回收站隔离 + 拦截时不写入孤立 creators 行
                db.upsert_creator_profile(
                    {
                        "source": "jmcomic",
                        "handle": "fav_0",
                        "external_id": "0",
                        "display_name": "默认收藏夹",
                        "folder_rel_path": "默认收藏夹",
                        "group_type": "favorites",
                    }
                )
                fav0_id = int(
                    conn.execute("SELECT id FROM creators WHERE source='jmcomic' AND handle='fav_0'").fetchone()[0]
                )
                conn.execute(
                    "INSERT INTO works(source, work_id, creator_id, title, trashed_at, crawled_at) "
                    "VALUES ('jmcomic', '8801', ?, 'UnfavBook', 1000, 100)",
                    (fav0_id,),
                )
                wrow_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
                conn.execute(
                    "INSERT INTO trash_items(source, work_row_id, work_id, action_type, trashed_at, expires_at) "
                    "VALUES ('jmcomic', ?, '8801', 'unfavorite', 1000, 9999999999)",
                    (wrow_id,),
                )
                conn.commit()

                # 收藏夹侧新分组入库应被拦截，且不会创建孤立 creator fav_new_orphan
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "jmcomic",
                            "work_id": "8801",
                            "creator_handle": "fav_new_orphan",
                            "creator_display_name": "NewFav",
                            "creator_group_type": "favorites",
                            "folder_rel_path": "NewFav/UnfavBook(8801)",
                            "title": "UnfavBook",
                            "media_files": [
                                {"media_index": 0, "rel_path": "NewFav/UnfavBook(8801)/001.webp", "media_type": "image"}
                            ],
                        }
                    ]
                )
                self.assertIsNone(
                    conn.execute(
                        "SELECT id FROM creators WHERE source='jmcomic' AND handle='fav_new_orphan'"
                    ).fetchone()
                )

                # 作者侧入库不受收藏夹侧 unfavorite 连坐，正常创建
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "jmcomic",
                            "work_id": "8801",
                            "creator_handle": "author_ok",
                            "creator_display_name": "AuthorOK",
                            "creator_group_type": "author",
                            "folder_rel_path": "AuthorOK/UnfavBook(8801)",
                            "title": "UnfavBook",
                            "media_files": [
                                {"media_index": 0, "rel_path": "AuthorOK/UnfavBook(8801)/001.webp", "media_type": "image"}
                            ],
                        }
                    ]
                )
                active_author = conn.execute(
                    "SELECT COUNT(*) FROM works w JOIN creators c ON c.id = w.creator_id "
                    "WHERE w.source='jmcomic' AND w.work_id='8801' AND w.trashed_at=0 AND c.handle='author_ok'"
                ).fetchone()[0]
                self.assertEqual(active_author, 1)
            finally:
                db.close_all()

    def test_scanner_nested_gallery_preserves_author_and_trashed_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "jmcomic.db")
            lib_dir = os.path.join(tmp, "lib")
            _write_bytes(os.path.join(lib_dir, "AuthorA", "Book(6001)", "001.webp"), _make_webp_bytes())
            _write_bytes(os.path.join(lib_dir, "FavA", "Book(6001)", "001.webp"), _make_webp_bytes())
            _write_bytes(os.path.join(lib_dir, "FavA", "TrashedBook(6002)", "001.webp"), _make_webp_bytes())

            db = MediaDatabase(db_path, library_root=lib_dir)
            try:
                db.upsert_creator_profile(
                    {
                        "source": "jmcomic",
                        "handle": "author_a",
                        "external_id": "author_a",
                        "display_name": "AuthorA",
                        "folder_rel_path": "AuthorA",
                        "group_type": "author",
                    }
                )
                db.upsert_creator_profile(
                    {
                        "source": "jmcomic",
                        "handle": "fav_1",
                        "external_id": "1",
                        "display_name": "FavA",
                        "folder_rel_path": "FavA",
                        "group_type": "favorites",
                    }
                )
                conn = db._get_conn()
                fav_cid = int(conn.execute("SELECT id FROM creators WHERE handle='fav_1'").fetchone()[0])
                conn.execute(
                    "INSERT INTO works(source, work_id, creator_id, title, trashed_at, crawled_at) "
                    "VALUES ('jmcomic', '6002', ?, 'TrashedBook', 2000, 100)",
                    (fav_cid,),
                )
                conn.commit()

                db.scan_library_folder("jmcomic", lib_dir, probe_dimensions=False)

                rows_6001 = conn.execute(
                    "SELECT c.handle, c.group_type FROM works w JOIN creators c ON c.id = w.creator_id "
                    "WHERE w.work_id='6001' AND w.trashed_at=0 ORDER BY c.handle ASC"
                ).fetchall()
                self.assertEqual([(r["handle"], r["group_type"]) for r in rows_6001], [("author_a", "author"), ("fav_1", "favorites")])

                # 本侧已进回收站的 6002 不应重复 INSERT 诈尸
                rows_6002 = conn.execute(
                    "SELECT trashed_at FROM works WHERE source='jmcomic' AND work_id='6002'"
                ).fetchall()
                self.assertEqual(len(rows_6002), 1)
                self.assertGreater(int(rows_6002[0]["trashed_at"]), 0)
            finally:
                db.close_all()

    def test_scanner_ehentai_inherits_favorite(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "ehentai.db")
            lib_dir = os.path.join(tmp, "eh_lib")
            _write_bytes(os.path.join(lib_dir, "0_Fav0", "GalleryA(9001)", "001.jpg"), _make_webp_bytes())

            db = MediaDatabase(db_path, library_root=lib_dir)
            try:
                # 1. 验证 scanner_ehentai 新建 works 行时通过 resolve_inherited_favorite 写入红心与时间戳
                with patch(
                    "core.db.scanner_ehentai.resolve_inherited_favorite",
                    return_value=(1, 123456),
                ) as mock_inh:
                    db.scan_library_folder("ehentai", lib_dir, probe_dimensions=False)
                mock_inh.assert_called_once()

                conn = db._get_conn()
                row = conn.execute(
                    "SELECT is_favorite, favorited_at FROM works WHERE source='ehentai' AND work_id='9001'"
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(int(row["is_favorite"]), 1)
                self.assertEqual(int(row["favorited_at"]), 123456)

                # 2. 验证真实 resolve_inherited_favorite SQL 查询命中该活跃红心行
                self.assertEqual(resolve_inherited_favorite(conn, "ehentai", "9001"), (1, 123456))
                self.assertEqual(resolve_inherited_favorite(conn, "ehentai", "999999"), (0, 0))
            finally:
                db.close_all()


class TestJmcomicDualDirHardlink(unittest.TestCase):
    def test_phase1_to_phase2_zero_traffic_projection_and_multi_author_coexistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "jm_lib")
            db_path = os.path.join(tmp, "jmcomic.db")
            os.makedirs(lib_dir, exist_ok=True)
            cfg = _jm_cfg(
                lib_dir,
                targets={"authors": ["AuthorA", "AuthorB"], "albums": []},
                crawler={"crawl_favorites": True, "crawl_author_targets": True, "crawl_local_targets": False},
            )
            img_bytes = _make_webp_bytes()
            events: list[tuple[str, dict]] = []
            detail_calls: list[str] = []

            album = _FakeAlbumDetail("30001", "DualBook", authors=["AuthorA", "AuthorB"])
            photo = _FakePhotoDetail("30001", "DualBook", ["https://cdn.example/1.webp"])

            class _Adapter:
                account_name = "tester"

                def has_credentials(self):
                    return True

                async def ensure_logged_in(self):
                    return None

                async def list_favorite_folders(self, **kwargs):
                    return [{"id": "0", "name": "默认收藏夹", "total": 1}]

                async def pace_api(self):
                    return None

                async def get_favorite_page(self, page=1, folder_id="0", **kwargs):
                    return _FakeFavPage(
                        [("30001", {"name": "DualBook", "author": "AuthorA"})],
                        folder_list=[{"FID": "0", "name": "默认收藏夹"}],
                    )

                async def search_author(self, author_query: str, page: int = 1, **kwargs):
                    return _FakeSearchPage([("30001", {"name": "DualBook", "author": author_query})])

                async def get_album_detail(self, aid: str, **kwargs):
                    detail_calls.append(aid)
                    return album

                async def get_photo_detail(self, pid: str, **kwargs):
                    return photo

                async def download_image_bytes(self, url: str, **kwargs):
                    return img_bytes

            spider = JMComicSpider(
                cfg=cfg,
                db_path=db_path,
                emit_fn=lambda et, pl: events.append((et, pl)),
                adapter=_Adapter(),
            )
            try:
                asyncio.run(spider.run())
            finally:
                spider.close()

            # 阶段一下载 1 次，阶段二 AuthorA 与 AuthorB 均零流量硬链接投影（不再调 get_album_detail）
            self.assertEqual(detail_calls, ["30001"])

            fav_img = os.path.join(lib_dir, "默认收藏夹", "DualBook(30001)", "001.webp")
            a_img = os.path.join(lib_dir, "AuthorA", "DualBook(30001)", "001.webp")
            b_img = os.path.join(lib_dir, "AuthorB", "DualBook(30001)", "001.webp")
            self.assertTrue(os.path.isfile(fav_img))
            self.assertTrue(os.path.isfile(a_img))
            self.assertTrue(os.path.isfile(b_img))
            self.assertTrue(os.path.samefile(fav_img, a_img))
            self.assertTrue(os.path.samefile(fav_img, b_img))

            # 发射顺序校验：AuthorA / AuthorB 的 creator_profile 均早于其 works_batch
            first_profile_idx: dict[str, int] = {}
            first_batch_idx: dict[str, int] = {}
            for idx, (et, pl) in enumerate(events):
                if et == "creator_profile":
                    h = str(pl.get("handle") or "")
                    first_profile_idx.setdefault(h, idx)
                elif et == "works_batch":
                    for it in pl.get("items") or []:
                        h = str(it.get("creator_handle") or "")
                        first_batch_idx.setdefault(h, idx)
            for h in ("AuthorA", "AuthorB"):
                self.assertIn(h, first_profile_idx)
                self.assertIn(h, first_batch_idx)
                self.assertLess(first_profile_idx[h], first_batch_idx[h])

    def test_multi_chapter_not_fast_skipped_and_reuses_source_first_chapter_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "jm_lib")
            db_path = os.path.join(tmp, "jmcomic.db")
            os.makedirs(lib_dir, exist_ok=True)
            img_bytes = _make_webp_bytes()

            # 源侧（默认收藏夹）已有 3 级多话目录（旧版 2 话），目标侧（AuthorA）还是旧 2 级单话目录
            src_ch1 = os.path.join(lib_dir, "默认收藏夹", "Serial(40001)", "001_旧第1话", "001.webp")
            src_ch2 = os.path.join(lib_dir, "默认收藏夹", "Serial(40001)", "002_第2话", "001.webp")
            dst_old_flat = os.path.join(lib_dir, "AuthorA", "Serial(40001)", "001.webp")
            _write_bytes(src_ch1, img_bytes)
            _write_bytes(src_ch2, img_bytes)
            _write_bytes(dst_old_flat, img_bytes)

            db = MediaDatabase(db_path, library_root=lib_dir)
            try:
                db.upsert_creator_profile(
                    {
                        "source": "jmcomic",
                        "handle": "fav_0",
                        "external_id": "0",
                        "display_name": "默认收藏夹",
                        "folder_rel_path": "默认收藏夹",
                        "group_type": "favorites",
                    }
                )
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "jmcomic",
                            "work_id": "40001",
                            "creator_handle": "fav_0",
                            "creator_display_name": "默认收藏夹",
                            "creator_group_type": "favorites",
                            "folder_rel_path": "默认收藏夹/Serial(40001)",
                            "title": "Serial",
                            "extra_metadata": {
                                "album_id": "40001",
                                "episode_count": 2,
                                "download_completed": True,
                                "chapters": [
                                    {"seq": 1, "photo_id": "40001", "dir_name": "001_旧第1话"},
                                    {"seq": 2, "photo_id": "40002", "dir_name": "002_第2话"},
                                ],
                            },
                            "media_files": [
                                {"media_index": 0, "rel_path": "默认收藏夹/Serial(40001)/001_旧第1话/001.webp", "media_type": "image"},
                                {"media_index": 1, "rel_path": "默认收藏夹/Serial(40001)/002_第2话/001.webp", "media_type": "image"},
                            ],
                        }
                    ]
                )
            finally:
                db.close_all()

            detail_calls: list[str] = []
            album = _FakeAlbumDetail(
                "40001",
                "Serial",
                authors=["AuthorA"],
                episodes=[("40001", 1, "第1话"), ("40002", 2, "第2话"), ("40003", 3, "第3话")],
            )

            class _Adapter:
                account_name = ""

                def has_credentials(self):
                    return False

                async def pace_api(self):
                    return None

                async def search_author(self, author_query: str, page: int = 1, **kwargs):
                    return _FakeSearchPage([("40001", {"name": "Serial", "author": "AuthorA"})])

                async def get_album_detail(self, aid: str, **kwargs):
                    detail_calls.append(aid)
                    return album

                async def get_photo_detail(self, pid: str, **kwargs):
                    return _FakePhotoDetail(pid, f"ch_{pid}", [f"https://cdn.example/{pid}.webp"])

                async def download_image_bytes(self, url: str, **kwargs):
                    return img_bytes

            cfg = _jm_cfg(
                lib_dir,
                targets={"authors": ["AuthorA"], "albums": []},
                crawler={"crawl_favorites": False, "crawl_author_targets": True, "crawl_local_targets": False},
            )
            spider = JMComicSpider(
                cfg=cfg,
                db_path=db_path,
                emit_fn=lambda et, pl: None,
                adapter=_Adapter(),
            )
            try:
                asyncio.run(spider.run())
            finally:
                spider.close()

            # 多话连载绝不误跳过远端追更
            self.assertEqual(detail_calls, ["40001"])
            # 复用源侧首话子目录名 001_旧第1话（旧平铺页已被迁入），且第 2 话硬链接复用，第 3 话新下
            self.assertFalse(os.path.exists(dst_old_flat))
            self.assertTrue(os.path.isfile(os.path.join(lib_dir, "AuthorA", "Serial(40001)", "001_旧第1话", "001.webp")))
            self.assertTrue(
                os.path.samefile(
                    src_ch2,
                    os.path.join(lib_dir, "AuthorA", "Serial(40001)", "002_第2话", "001.webp"),
                )
            )
            self.assertTrue(os.path.isfile(os.path.join(lib_dir, "AuthorA", "Serial(40001)", "003_第3话", "001.webp")))

    def test_reconcile_protects_author_dirs_after_rescan_on_db_and_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "jm_lib")
            db_path = os.path.join(tmp, "jmcomic.db")
            # 场景：删库重扫后 AuthorA 被暂标为 favorites，同时本地收藏有一本应迁走
            author_book = os.path.join(lib_dir, "AuthorA", "Book1(51001)", "001.webp")
            author_unindexed = os.path.join(lib_dir, "AuthorB", "Book2(51002)", "001.webp")
            local_fav_book = os.path.join(lib_dir, LOCAL_FAV_DIR_NAME, "Book3(51003)", "001.webp")
            _write_bytes(author_book, b"a1")
            _write_bytes(author_unindexed, b"a2")
            _write_bytes(local_fav_book, b"f3")

            db = MediaDatabase(db_path, library_root=lib_dir)
            try:
                db.upsert_creator_profile(
                    {
                        "source": "jmcomic",
                        "handle": "AuthorA",
                        "external_id": "AuthorA",
                        "display_name": "AuthorA",
                        "folder_rel_path": "AuthorA",
                        "group_type": "favorites",  # 模拟删库重扫后暂标为 favorites
                    }
                )
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "jmcomic",
                            "work_id": "51001",
                            "creator_handle": "AuthorA",
                            "creator_display_name": "AuthorA",
                            "creator_group_type": "favorites",
                            "folder_rel_path": "AuthorA/Book1(51001)",
                            "title": "Book1",
                            "media_files": [
                                {"media_index": 0, "rel_path": "AuthorA/Book1(51001)/001.webp", "media_type": "image"}
                            ],
                        }
                    ]
                )
            finally:
                db.close_all()

            fav_target_map = {
                "51001": ("10", "精选", "精选"),
                "51002": ("10", "精选", "精选"),
                "51003": ("10", "精选", "精选"),
            }
            moved = reconcile_album_folder_moves(
                db_path,
                lib_dir,
                fav_target_map,
                known_fav_dirs={"精选", LOCAL_FAV_DIR_NAME},
                author_dirs={"AuthorA", "AuthorB"},
            )
            self.assertEqual(moved, 1)
            # AuthorA (DB侧) 与 AuthorB (磁盘兜底侧) 均受保护不被搬走
            self.assertTrue(os.path.isfile(author_book))
            self.assertTrue(os.path.isfile(author_unindexed))
            # 本地收藏目录正常迁入 精选
            self.assertFalse(os.path.exists(local_fav_book))
            self.assertTrue(os.path.isfile(os.path.join(lib_dir, "精选", "Book3(51003)", "001.webp")))

    def test_core_hooks_state_compat_and_phase3_dual_replica_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "jm_lib")
            db_path = os.path.join(tmp, "jmcomic.db")
            img_bytes = _make_webp_bytes()

            # 预先存在 精选 + AuthorA 双副本（未完成态，触发阶段三就地更新并同步硬链接至作者侧）
            _write_bytes(os.path.join(lib_dir, "精选", "TargetBook(61001)", "001.webp"), img_bytes)
            _write_bytes(os.path.join(lib_dir, "AuthorA", "TargetBook(61001)", "001.webp"), img_bytes)

            db = MediaDatabase(db_path, library_root=lib_dir)
            try:
                db.upsert_creator_profile(
                    {
                        "source": "jmcomic",
                        "handle": fav_creator_handle("10", is_local=False),
                        "external_id": "10",
                        "display_name": "精选",
                        "folder_rel_path": "精选",
                        "group_type": "favorites",
                    }
                )
                db.upsert_creator_profile(
                    {
                        "source": "jmcomic",
                        "handle": "author_AuthorA",
                        "external_id": "author_AuthorA",
                        "display_name": "AuthorA",
                        "folder_rel_path": "AuthorA",
                        "group_type": "author",
                    }
                )
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "jmcomic",
                            "work_id": "61001",
                            "creator_handle": "fav_10",
                            "creator_display_name": "精选",
                            "creator_group_type": "favorites",
                            "folder_rel_path": "精选/TargetBook(61001)",
                            "title": "TargetBook",
                            "extra_metadata": {"album_id": "61001", "download_completed": False},
                            "media_files": [
                                {"media_index": 0, "rel_path": "精选/TargetBook(61001)/001.webp", "media_type": "image"}
                            ],
                        },
                        {
                            "source": "jmcomic",
                            "work_id": "61001",
                            "creator_handle": "author_AuthorA",
                            "creator_display_name": "AuthorA",
                            "creator_group_type": "author",
                            "folder_rel_path": "AuthorA/TargetBook(61001)",
                            "title": "TargetBook",
                            "extra_metadata": {"album_id": "61001", "download_completed": False},
                            "media_files": [
                                {"media_index": 0, "rel_path": "AuthorA/TargetBook(61001)/001.webp", "media_type": "image"}
                            ],
                        },
                    ]
                )
            finally:
                db.close_all()

            # load_local_album_states 向后兼容（core_hooks.py 预览钩子依赖）
            states = load_local_album_states(db_path)
            self.assertIn("61001", states)
            self.assertEqual(states["61001"]["fav_dir"], "精选")

            # 阶段三指定 61001 -> 优先就地更新收藏夹副本（补第 2 页）并同步硬链接至 AuthorA
            album = _FakeAlbumDetail("61001", "TargetBook", authors=["AuthorA"])
            photo = _FakePhotoDetail("61001", "TargetBook", ["https://cdn.example/1.webp", "https://cdn.example/2.webp"])

            class _Adapter:
                account_name = ""

                def has_credentials(self):
                    return False

                async def pace_api(self):
                    return None

                async def get_album_detail(self, aid: str, **kwargs):
                    return album

                async def get_photo_detail(self, pid: str, **kwargs):
                    return photo

                async def download_image_bytes(self, url: str, **kwargs):
                    return img_bytes

            cfg = _jm_cfg(
                lib_dir,
                targets={"authors": [], "albums": ["61001"]},
                crawler={"crawl_favorites": False, "crawl_author_targets": False, "crawl_local_targets": True},
            )
            spider = JMComicSpider(
                cfg=cfg,
                db_path=db_path,
                emit_fn=lambda et, pl: None,
                adapter=_Adapter(),
            )
            try:
                asyncio.run(spider.run())
            finally:
                spider.close()

            fav_p2 = os.path.join(lib_dir, "精选", "TargetBook(61001)", "002.webp")
            author_p2 = os.path.join(lib_dir, "AuthorA", "TargetBook(61001)", "002.webp")
            self.assertTrue(os.path.isfile(fav_p2))
            self.assertTrue(os.path.isfile(author_p2))
            self.assertTrue(os.path.samefile(fav_p2, author_p2))


class TestLintArchNoRawFileCopy(unittest.TestCase):
    def test_blocks_raw_shutil_copy_and_allows_noqa_and_exempt_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. core/ 裸调 shutil.copy2 -> 拦截
            (root / "core").mkdir(parents=True, exist_ok=True)
            (root / "core" / "bad_core.py").write_text(
                "import shutil\ndef f(a, b):\n    shutil.copy2(a, b)\n",
                encoding="utf-8",
            )
            # 2. plugins/hunter/ from shutil import copy2 -> 拦截（不豁免 hunter）
            (root / "plugins" / "hunter").mkdir(parents=True, exist_ok=True)
            (root / "plugins" / "hunter" / "bad_hunter.py").write_text(
                "from shutil import copy2 as c2\ndef g(a, b):\n    c2(a, b)\n",
                encoding="utf-8",
            )
            # 3. # noqa: raw-copy 单行豁免 -> 放行
            (root / "plugins" / "demo").mkdir(parents=True, exist_ok=True)
            (root / "plugins" / "demo" / "ok_noqa.py").write_text(
                "import shutil\nfrom shutil import copyfile\n"
                "def h(a, b):\n"
                "    shutil.copy2(a, b)  # noqa: raw-copy\n"
                "    copyfile(a, b)  # noqa: raw-copy\n",
                encoding="utf-8",
            )
            # 4. core/plugin_sdk.py 与 tools/ -> 豁免放行
            (root / "core" / "plugin_sdk.py").write_text(
                "import shutil\ndef p(a, b):\n    shutil.copyfile(a, b)\n",
                encoding="utf-8",
            )
            (root / "tools").mkdir(parents=True, exist_ok=True)
            (root / "tools" / "migration_helper.py").write_text(
                "import shutil\ndef m(a, b):\n    shutil.copytree(a, b)\n",
                encoding="utf-8",
            )

            issues = lint_arch.check_no_raw_file_copy(root)
            flagged = {(i.path, i.rule) for i in issues}
            self.assertEqual(
                flagged,
                {
                    ("core/bad_core.py", "no-raw-file-copy"),
                    ("plugins/hunter/bad_hunter.py", "no-raw-file-copy"),
                },
            )


if __name__ == "__main__":
    unittest.main()
