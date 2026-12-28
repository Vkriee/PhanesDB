"""阶段三：远程收藏夹状态自动同步本地迁移、回收站/黑名单协同与故障注入离线测试。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.db import MediaDatabase, MultiSourceDatabaseHub
from core.plugin_manager.event_processor import _PluginEventMixin
from core.plugin_manager.models import ManagedPlugin, PluginInstance
from core.plugin_sdk import get_spider_blacklisted_ids, load_blacklisted_work_ids, load_trashed_work_ids
from plugins.douyin.fav_sync import (
    load_douyin_local_favorite_state,
    reconcile_douyin_collection_renames,
    reconcile_douyin_custom_collection_moves,
    reconcile_douyin_uncategorized_moves,
)
from plugins.douyin.models import DouyinCollection
from plugins.ehentai.favcat_sync import reconcile_favcat_folder_moves
from plugins.ehentai.gallery_downloader import load_local_gallery_states
from plugins.jmcomic.album_downloader import load_local_album_states
from plugins.jmcomic.fav_sync import reconcile_album_folder_moves


def _make_db(tmp_path: Path, source: str) -> tuple[MediaDatabase, Path, Path]:
    lib = tmp_path / f"{source}_lib"
    lib.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / f"{source}.db"
    db = MediaDatabase(str(db_path), library_root=str(lib))
    return db, lib, db_path


class TestRemoteFavoriteSync(unittest.TestCase):
    def test_01_ehentai_move_rename_merge_and_trash_blacklist_guard(self) -> None:
        """EHentai：跨夹迁移+冲突安全合并+收藏夹改名+works_relocated 事件，同时跳过回收站与黑名单图集。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db, lib, db_path = _make_db(tmp, "ehentai")
            try:
                # 图集 1001：活跃，需从 favcat 0 -> 2（且目标已有部分页面，验证安全合并）
                old_dir_1 = lib / "0_旧精选" / "GalleryOne(1001)"
                old_dir_1.mkdir(parents=True)
                (old_dir_1 / "001.jpg").write_bytes(b"IMG_1001_PAGE1_FULL")
                (old_dir_1 / "002.jpg").write_bytes(b"IMG_1001_PAGE2_BIGGER")
                pre_dst_1 = lib / "2_新分类" / "GalleryOne(1001)"
                pre_dst_1.mkdir(parents=True)
                (pre_dst_1 / "002.jpg").write_bytes(b"tiny")
                (pre_dst_1 / "003.jpg").write_bytes(b"EXISTING_PAGE3")

                # 图集 1002：已在回收站等待取消收藏 -> 绝不能被迁移
                old_dir_2 = lib / "0_旧精选" / "TrashedGal(1002)"
                old_dir_2.mkdir(parents=True)
                (old_dir_2 / "001.jpg").write_bytes(b"IMG_1002")

                # 图集 1003：保持在 favcat 0，随后 favcat 0 改名为「0_精选改名」
                old_dir_3 = lib / "0_旧精选" / "StayGal(1003)"
                old_dir_3.mkdir(parents=True)
                (old_dir_3 / "001.jpg").write_bytes(b"IMG_1003")

                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "ehentai",
                            "work_id": "1001",
                            "creator_handle": "favcat_0",
                            "creator_display_name": "旧精选",
                            "creator_favcat": 0,
                            "creator_favcat_name": "旧精选",
                            "library_root": str(lib),
                            "folder_rel_path": "0_旧精选",
                            "title": "GalleryOne",
                            "extra_metadata": {"favcat": 0, "favcat_name": "旧精选", "download_completed": True},
                            "media_files": [
                                {"media_index": 0, "rel_path": "0_旧精选/GalleryOne(1001)/001.jpg", "file_size": 19},
                                {"media_index": 1, "rel_path": "0_旧精选/GalleryOne(1001)/002.jpg", "file_size": 21},
                            ],
                        },
                        {
                            "source": "ehentai",
                            "work_id": "1002",
                            "creator_handle": "favcat_0",
                            "creator_display_name": "旧精选",
                            "creator_favcat": 0,
                            "creator_favcat_name": "旧精选",
                            "library_root": str(lib),
                            "folder_rel_path": "0_旧精选",
                            "title": "TrashedGal",
                            "extra_metadata": {"favcat": 0, "favcat_name": "旧精选", "download_completed": True},
                            "media_files": [
                                {"media_index": 0, "rel_path": "0_旧精选/TrashedGal(1002)/001.jpg", "file_size": 8},
                            ],
                        },
                        {
                            "source": "ehentai",
                            "work_id": "1003",
                            "creator_handle": "favcat_0",
                            "creator_display_name": "旧精选",
                            "creator_favcat": 0,
                            "creator_favcat_name": "旧精选",
                            "library_root": str(lib),
                            "folder_rel_path": "0_旧精选",
                            "title": "StayGal",
                            "extra_metadata": {"favcat": 0, "favcat_name": "旧精选", "download_completed": True},
                            "media_files": [
                                {"media_index": 0, "rel_path": "0_旧精选/StayGal(1003)/001.jpg", "file_size": 8},
                            ],
                        },
                    ]
                )
                row_1002 = db._get_conn().execute(
                    "SELECT id FROM works WHERE source = 'ehentai' AND work_id = '1002'"
                ).fetchone()
                db.move_works_to_trash([int(row_1002["id"])], action_type="unfavorite")

                # load_local_gallery_states 不得包含回收站图集
                states, cat_counts = load_local_gallery_states(str(db_path))
                self.assertIn("1001", states)
                self.assertIn("1003", states)
                self.assertNotIn("1002", states)
                self.assertEqual(cat_counts.get(0), 2)

                events: list[tuple[str, dict]] = []
                moved = reconcile_favcat_folder_moves(
                    str(db_path),
                    str(lib),
                    {
                        "1001": (2, "新分类", "https://e-hentai.org/g/1001/aaa/"),
                        "1002": (2, "新分类", "https://e-hentai.org/g/1002/bbb/"),
                        "1003": (0, "精选改名", "https://e-hentai.org/g/1003/ccc/"),
                    },
                    emit_fn=lambda et, d: events.append((et, d)),
                )
                self.assertGreaterEqual(moved, 2)

                # 1001 已合并迁移至 2_新分类，且 002.jpg 保留较大完好文件、003.jpg 完好保留
                self.assertFalse(old_dir_1.exists())
                self.assertEqual((pre_dst_1 / "001.jpg").read_bytes(), b"IMG_1001_PAGE1_FULL")
                self.assertEqual((pre_dst_1 / "002.jpg").read_bytes(), b"IMG_1001_PAGE2_BIGGER")
                self.assertEqual((pre_dst_1 / "003.jpg").read_bytes(), b"EXISTING_PAGE3")

                # 1003 与改名目录一起迁入 0_精选改名；1002 虽随 favcat 0 改名更新路径但仍留在回收站且未迁入 favcat 2
                self.assertTrue((lib / "0_精选改名" / "StayGal(1003)" / "001.jpg").is_file())
                self.assertFalse((lib / "2_新分类" / "TrashedGal(1002)").exists())
                d1002 = db._get_conn().execute(
                    "SELECT trashed_at, cover_rel_path, creator_id FROM works WHERE source='ehentai' AND work_id='1002'"
                ).fetchone()
                self.assertGreater(int(d1002["trashed_at"]), 0)
                self.assertEqual(d1002["cover_rel_path"], "0_精选改名/TrashedGal(1002)/001.jpg")
                self.assertTrue((lib / "0_精选改名" / "TrashedGal(1002)" / "001.jpg").is_file())

                # creators.work_count 不含回收站作品
                c0 = db._get_conn().execute(
                    "SELECT work_count, display_name FROM creators WHERE source='ehentai' AND handle='favcat_0'"
                ).fetchone()
                c2 = db._get_conn().execute(
                    "SELECT work_count FROM creators WHERE source='ehentai' AND handle='favcat_2'"
                ).fetchone()
                self.assertEqual(int(c0["work_count"]), 1)
                self.assertEqual(c0["display_name"], "精选改名")
                self.assertEqual(int(c2["work_count"]), 1)

                # 已发射 works_relocated 事件
                reloc_events = [d for et, d in events if et == "works_relocated"]
                self.assertEqual(len(reloc_events), 1)
                self.assertEqual(reloc_events[0]["source"], "ehentai")
                self.assertTrue(reloc_events[0]["invalidate_all"])
            finally:
                db.close_all()

    def test_02_jmcomic_multichapter_relocate_and_trash_disk_fallback_guard(self) -> None:
        """JMComic：多话章节 folder_rel_path 同步重写 + 回收站本子在 DB 与磁盘兜底扫描中均不被误移。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db, lib, db_path = _make_db(tmp, "jmcomic")
            try:
                # 活跃多话本子 50001：从「本地收藏」迁入「精选」
                ch1_dir = lib / "本地收藏" / "连载本(50001)" / "001_第1话"
                ch2_dir = lib / "本地收藏" / "连载本(50001)" / "002_第2话"
                ch1_dir.mkdir(parents=True)
                ch2_dir.mkdir(parents=True)
                (ch1_dir / "001.webp").write_bytes(b"CH1_P1")
                (ch2_dir / "001.webp").write_bytes(b"CH2_P1")

                # 回收站本子 50002：目录仍在磁盘「本地收藏」中，绝不能被 DB 迁移或磁盘兜底扫描移走
                trash_dir = lib / "本地收藏" / "已删本(50002)"
                trash_dir.mkdir(parents=True)
                (trash_dir / "001.webp").write_bytes(b"TRASH_P1")

                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "jmcomic",
                            "work_id": "50001",
                            "creator_handle": "local_favorites",
                            "creator_display_name": "本地收藏",
                            "library_root": str(lib),
                            "folder_rel_path": "本地收藏",
                            "title": "连载本",
                            "extra_metadata": {
                                "download_completed": True,
                                "chapters": [
                                    {"index": 0, "title": "第1话", "folder_rel_path": "本地收藏/连载本(50001)/001_第1话"},
                                    {"index": 1, "title": "第2话", "folder_rel_path": "本地收藏/连载本(50001)/002_第2话"},
                                ],
                            },
                            "media_files": [
                                {"media_index": 0, "rel_path": "本地收藏/连载本(50001)/001_第1话/001.webp", "file_size": 6},
                                {"media_index": 1, "rel_path": "本地收藏/连载本(50001)/002_第2话/001.webp", "file_size": 6},
                            ],
                        },
                        {
                            "source": "jmcomic",
                            "work_id": "50002",
                            "creator_handle": "local_favorites",
                            "creator_display_name": "本地收藏",
                            "library_root": str(lib),
                            "folder_rel_path": "本地收藏",
                            "title": "已删本",
                            "media_files": [
                                {"media_index": 0, "rel_path": "本地收藏/已删本(50002)/001.webp", "file_size": 8},
                            ],
                        },
                    ]
                )
                row_50002 = db._get_conn().execute(
                    "SELECT id FROM works WHERE source='jmcomic' AND work_id='50002'"
                ).fetchone()
                db.move_works_to_trash([int(row_50002["id"])], action_type="unfavorite")

                # load_local_album_states 不含回收站本子
                l_states = load_local_album_states(str(db_path))
                self.assertIn("50001", l_states)
                self.assertNotIn("50002", l_states)

                events: list[tuple[str, dict]] = []
                moved = reconcile_album_folder_moves(
                    str(db_path),
                    str(lib),
                    {
                        "50001": ("88", "精选", "精选"),
                        "50002": ("88", "精选", "精选"),
                    },
                    emit_fn=lambda et, d: events.append((et, d)),
                )
                self.assertEqual(moved, 1)

                # 50001 目录与多话 chapters[].folder_rel_path 全部同步重写
                self.assertFalse((lib / "本地收藏" / "连载本(50001)").exists())
                self.assertTrue((lib / "精选" / "连载本(50001)" / "001_第1话" / "001.webp").is_file())
                self.assertTrue((lib / "精选" / "连载本(50001)" / "002_第2话" / "001.webp").is_file())
                w1 = db._get_conn().execute(
                    "SELECT extra_metadata_json, cover_rel_path FROM works WHERE source='jmcomic' AND work_id='50001'"
                ).fetchone()
                meta1 = json.loads(w1["extra_metadata_json"])
                self.assertEqual(
                    [c["folder_rel_path"] for c in meta1["chapters"]],
                    ["精选/连载本(50001)/001_第1话", "精选/连载本(50001)/002_第2话"],
                )
                self.assertEqual(w1["cover_rel_path"], "精选/连载本(50001)/001_第1话/001.webp")

                # 50002 回收站本子纹丝未动（连磁盘兜底扫描也未误移）
                self.assertTrue((trash_dir / "001.webp").is_file())
                self.assertFalse((lib / "精选" / "已删本(50002)").exists())

                # works_relocated 已发射
                self.assertTrue(any(et == "works_relocated" and d["source"] == "jmcomic" for et, d in events))
            finally:
                db.close_all()

    def test_03_douyin_rename_uncat_custom_move_coexistence_and_fault_guards(self) -> None:
        """抖音：改名迁移、默认收藏→自定义夹、A→B 迁移、多夹共存保护、不完整快照与待办/回收站防误迁。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db, lib, db_path = _make_db(tmp, "douyin")
            try:
                # 准备四个场景的本地文件
                # 1) 7001 在默认收藏（含伴随音频），远端归入 col_B
                d_def = lib / "收藏夹" / "默认收藏"
                d_def.mkdir(parents=True)
                (d_def / "7001-0.mp4").write_bytes(b"VID_7001")
                (d_def / "7001-audio.mp3").write_bytes(b"AUD_7001")

                # 2) 7002 在 col_A，远端从 col_A 移至 col_B（不再在 col_A 中）
                # 3) 7003 在 col_A 且远端同时存在于 col_A 与 col_B（多收藏夹共存 -> 不可删除 col_A）
                # 4) 7004 在 col_A，但位于 pending_move skip 集 -> 不可被远程同步覆盖
                # 5) 7005 在 col_A，但位于回收站 -> 不可迁移
                d_a = lib / "收藏夹" / "旧夹A"
                d_a.mkdir(parents=True)
                for aid in ("7002", "7003", "7004", "7005"):
                    (d_a / f"{aid}-0.mp4").write_bytes(f"VID_{aid}".encode())
                (d_a / "7002-audio.mp3").write_bytes(b"AUD_7002")

                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "douyin",
                            "work_id": "7001",
                            "creator_handle": "favorites",
                            "creator_display_name": "默认收藏",
                            "creator_group_name": "收藏夹",
                            "creator_group_type": "favorites",
                            "library_root": str(lib),
                            "folder_rel_path": "收藏夹/默认收藏",
                            "extra_metadata": {"audio": {"rel_path": "收藏夹/默认收藏/7001-audio.mp3", "file_size": 8}},
                            "media_files": [
                                {"media_index": 0, "rel_path": "收藏夹/默认收藏/7001-0.mp4", "media_type": "video", "file_size": 8},
                            ],
                        },
                        *[
                            {
                                "source": "douyin",
                                "work_id": aid,
                                "creator_handle": "favorites_101",
                                "creator_display_name": "旧夹A",
                                "creator_group_name": "收藏夹",
                                "creator_group_type": "favorites",
                                "library_root": str(lib),
                                "folder_rel_path": "收藏夹/旧夹A",
                                "extra_metadata": (
                                    {"audio": {"rel_path": "收藏夹/旧夹A/7002-audio.mp3", "file_size": 8}}
                                    if aid == "7002"
                                    else {}
                                ),
                                "media_files": [
                                    {"media_index": 0, "rel_path": f"收藏夹/旧夹A/{aid}-0.mp4", "media_type": "video", "file_size": 8},
                                ],
                            }
                            for aid in ("7002", "7003", "7004", "7005")
                        ],
                    ]
                )
                row_7005 = db._get_conn().execute(
                    "SELECT id FROM works WHERE source='douyin' AND work_id='7005'"
                ).fetchone()
                db.move_works_to_trash([int(row_7005["id"])], action_type="unfavorite")

                col_a = DouyinCollection(collects_id="101", name="新名A", total_number=1)
                col_b = DouyinCollection(collects_id="202", name="收藏夹B", total_number=4)
                events: list[tuple[str, dict]] = []

                # Step 1: 收藏夹 A 改名「旧夹A -> 新名A」
                r_cnt = reconcile_douyin_collection_renames(
                    str(db_path), str(lib), [col_a, col_b], emit_fn=lambda et, d: events.append((et, d))
                )
                self.assertEqual(r_cnt, 1)
                self.assertFalse((lib / "收藏夹" / "旧夹A").exists())
                self.assertTrue((lib / "收藏夹" / "新名A" / "7002-0.mp4").is_file())
                # 回收站作品 7005 路径随改名同步保持有效
                self.assertTrue((lib / "收藏夹" / "新名A" / "7005-0.mp4").is_file())

                # Step 2: 默认收藏 7001 -> 收藏夹B 即时迁移（含伴随音频）
                u_cnt = reconcile_douyin_uncategorized_moves(
                    str(db_path),
                    str(lib),
                    target_col=col_b,
                    remote_aweme_ids={"7001"},
                    emit_fn=lambda et, d: events.append((et, d)),
                )
                self.assertEqual(u_cnt, 1)
                self.assertFalse((d_def / "7001-0.mp4").exists())
                self.assertTrue((lib / "收藏夹" / "收藏夹B" / "7001-0.mp4").is_file())
                self.assertTrue((lib / "收藏夹" / "收藏夹B" / "7001-audio.mp3").is_file())

                # Step 3a (故障注入): col_A 扫描不完整（不在 complete_handles）-> 绝不误删/误移任何作品
                c_incomplete = reconcile_douyin_custom_collection_moves(
                    str(db_path),
                    str(lib),
                    collections_by_handle={"favorites_101": col_a, "favorites_202": col_b},
                    remote_ids_by_handle={"favorites_101": set(), "favorites_202": {"7002", "7003", "7004", "7005"}},
                    complete_handles={"favorites_202"},  # 缺少 favorites_101
                    skip_aweme_ids={"7004"},
                )
                self.assertEqual(c_incomplete, 0)
                self.assertTrue((lib / "收藏夹" / "新名A" / "7002-0.mp4").is_file())

                # Step 3b: col_A 完整扫描确认仅含 7003；col_B 含 7002/7003/7004/7005
                c_moved = reconcile_douyin_custom_collection_moves(
                    str(db_path),
                    str(lib),
                    collections_by_handle={"favorites_101": col_a, "favorites_202": col_b},
                    remote_ids_by_handle={"favorites_101": {"7003"}, "favorites_202": {"7002", "7003", "7004", "7005"}},
                    complete_handles={"favorites_101", "favorites_202"},
                    skip_aweme_ids={"7004"},
                    emit_fn=lambda et, d: events.append((et, d)),
                )
                self.assertEqual(c_moved, 1)

                # 7002（含伴随音频）已从 新名A 迁移至 收藏夹B
                self.assertFalse((lib / "收藏夹" / "新名A" / "7002-0.mp4").exists())
                self.assertFalse((lib / "收藏夹" / "新名A" / "7002-audio.mp3").exists())
                self.assertTrue((lib / "收藏夹" / "收藏夹B" / "7002-0.mp4").is_file())
                self.assertTrue((lib / "收藏夹" / "收藏夹B" / "7002-audio.mp3").is_file())

                # 7003 多收藏夹共存 -> 保留在 新名A 绝不误删
                self.assertTrue((lib / "收藏夹" / "新名A" / "7003-0.mp4").is_file())
                # 7004 待办移动跳过 -> 保留在 新名A
                self.assertTrue((lib / "收藏夹" / "新名A" / "7004-0.mp4").is_file())
                # 7005 回收站保护 -> 保留在 新名A 且仍在回收站
                self.assertTrue((lib / "收藏夹" / "新名A" / "7005-0.mp4").is_file())
                self.assertFalse((lib / "收藏夹" / "收藏夹B" / "7005-0.mp4").exists())

                local_state = load_douyin_local_favorite_state(str(db_path))
                self.assertNotIn("7005", local_state["by_aweme"])
                self.assertIn("7002", local_state["by_handle"].get("favorites_202", {}))
                self.assertNotIn("7002", local_state["by_handle"].get("favorites_101", {}))
            finally:
                db.close_all()

    def test_04_plugin_sdk_and_ingest_block_trashed_works(self) -> None:
        """plugin_sdk.get_spider_blacklisted_ids 与 ingest.upsert_crawled_works_batch 全面拦截回收站作品。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db, lib, db_path = _make_db(tmp, "ehentai")
            try:
                (lib / "0_Fav" / "Gal(9001)").mkdir(parents=True)
                (lib / "0_Fav" / "Gal(9001)" / "001.jpg").write_bytes(b"JPG")
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "ehentai",
                            "work_id": "9001",
                            "creator_handle": "favcat_0",
                            "creator_display_name": "Fav",
                            "creator_favcat": 0,
                            "library_root": str(lib),
                            "folder_rel_path": "0_Fav",
                            "media_files": [{"media_index": 0, "rel_path": "0_Fav/Gal(9001)/001.jpg", "file_size": 3}],
                        }
                    ]
                )
                row = db._get_conn().execute(
                    "SELECT id FROM works WHERE source='ehentai' AND work_id='9001'"
                ).fetchone()
                db.move_works_to_trash([int(row["id"])], action_type="unfavorite")

                # load_blacklisted_work_ids 仅查黑名单表；load_trashed_work_ids 与 get_spider_blacklisted_ids 含回收站
                self.assertEqual(load_blacklisted_work_ids(str(db_path), "ehentai"), set())
                self.assertEqual(load_trashed_work_ids(str(db_path), "ehentai"), {"9001"})

                class _DummySpider:
                    pass

                sp = _DummySpider()
                excluded = get_spider_blacklisted_ids(sp, db_path=str(db_path), source="ehentai")
                self.assertIn("9001", excluded)

                # ingest 兜底：即便爬虫尝试将 9001 写入新收藏夹 favcat_3，也必须直接跳过不复活、不迁移
                res = db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "ehentai",
                            "work_id": "9001",
                            "creator_handle": "favcat_3",
                            "creator_display_name": "Fav3",
                            "creator_favcat": 3,
                            "library_root": str(lib),
                            "folder_rel_path": "3_Fav3",
                            "media_files": [{"media_index": 0, "rel_path": "3_Fav3/Gal(9001)/001.jpg", "file_size": 3}],
                        }
                    ]
                )
                self.assertEqual(res["works"], 0)
                after = db._get_conn().execute(
                    "SELECT w.trashed_at, c.handle FROM works w JOIN creators c ON c.id = w.creator_id WHERE w.work_id='9001'"
                ).fetchall()
                self.assertEqual(len(after), 1)
                self.assertGreater(int(after[0]["trashed_at"]), 0)
                self.assertEqual(after[0]["handle"], "favcat_0")
            finally:
                db.close_all()

    def test_05_event_processor_works_relocated_invalidates_lru_and_broadcasts_ws(self) -> None:
        """PluginManager 收到 works_relocated 后精准失效父进程 LRU 缓存并广播 WS work_moved。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db, lib, _db_path = _make_db(tmp, "ehentai")
            hub = MultiSourceDatabaseHub({"ehentai": db})
            ws_msgs: list[dict] = []
            marked = []

            class _FakePM(_PluginEventMixin):
                def __init__(self) -> None:
                    self.db = hub
                    self.on_library_changed = lambda: marked.append(True)
                    self._custom_event_handlers: dict = {}

                def _emit_ws(self, msg_type: str, plugin_id: str, payload, *, instance_id=None) -> None:
                    ws_msgs.append({"type": msg_type, "plugin_id": plugin_id, "data": payload, "instance_id": instance_id})

                def _append_log(self, *args, **kwargs) -> None:
                    pass

            pm = _FakePM()
            plugin = ManagedPlugin(
                plugin_dir=tmp,
                manifest={"id": "ehentai", "source": "ehentai", "name": "EHentai"},
            )
            inst = PluginInstance(instance_id="default")

            try:
                # 预填父进程 _media_path_cache
                db._media_path_cache[(10, 0)] = {"abs_path": "old/10.jpg"}
                db._media_path_cache[(20, 0)] = {"abs_path": "old/20.jpg"}

                asyncio.run(
                    pm._handle_plugin_event(
                        plugin,
                        inst,
                        {
                            "type": "works_relocated",
                            "data": {
                                "source": "ehentai",
                                "work_ids": [10],
                                "from_creator_ids": [1],
                                "to_creator_ids": [2],
                                "invalidate_all": False,
                                "moved_count": 1,
                            },
                        },
                    )
                )
                self.assertNotIn((10, 0), db._media_path_cache)
                self.assertIn((20, 0), db._media_path_cache)
                self.assertTrue(marked)
                moved_ws = [m for m in ws_msgs if m["type"] == "work_moved"]
                self.assertEqual(len(moved_ws), 1)
                self.assertEqual(moved_ws[0]["data"]["source"], "ehentai")
                self.assertEqual(moved_ws[0]["data"]["work_ids"], [10])
                self.assertTrue(moved_ws[0]["data"]["remote_sync"])

                # invalidate_all=True 时清空整库路径缓存
                asyncio.run(
                    pm._handle_plugin_event(
                        plugin,
                        inst,
                        {
                            "type": "works_relocated",
                            "data": {
                                "source": "ehentai",
                                "work_ids": [],
                                "from_creator_ids": [1],
                                "to_creator_ids": [1],
                                "invalidate_all": True,
                                "moved_count": 1,
                            },
                        },
                    )
                )
                self.assertEqual(len(db._media_path_cache), 0)
            finally:
                pm._cancel_library_emit_tasks()
                db.close_all()

    def test_06_douyin_favorites_spider_incremental_detects_a_to_b_move(self) -> None:
        """端到端：抖音增量模式下发现旧夹 A 作品现身新夹 B，自动对 A 补全成员校验并原子迁移文件。"""
        from plugins.douyin import config as dy_cfg, spider as dy_spider
        from plugins.douyin.library_index import Library

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db, lib, db_path = _make_db(tmp, "douyin")
            try:
                # 本地 8001 与 8002 都在夹 A；用户远端把 8002 从 A 移到 B
                dir_a = lib / "收藏夹" / "夹A"
                dir_b = lib / "收藏夹" / "夹B"
                dir_a.mkdir(parents=True)
                dir_b.mkdir(parents=True)
                (dir_a / "8001-0.mp4").write_bytes(b"VID_8001")
                (dir_a / "8002-0.mp4").write_bytes(b"VID_8002")
                (dir_b / "8003-0.mp4").write_bytes(b"VID_8003")

                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "douyin",
                            "work_id": "8001",
                            "creator_handle": "favorites_11",
                            "creator_display_name": "夹A",
                            "creator_group_name": "收藏夹",
                            "creator_group_type": "favorites",
                            "library_root": str(lib),
                            "folder_rel_path": "收藏夹/夹A",
                            "media_files": [{"media_index": 0, "rel_path": "收藏夹/夹A/8001-0.mp4", "media_type": "video", "file_size": 8}],
                        },
                        {
                            "source": "douyin",
                            "work_id": "8002",
                            "creator_handle": "favorites_11",
                            "creator_display_name": "夹A",
                            "creator_group_name": "收藏夹",
                            "creator_group_type": "favorites",
                            "library_root": str(lib),
                            "folder_rel_path": "收藏夹/夹A",
                            "media_files": [{"media_index": 0, "rel_path": "收藏夹/夹A/8002-0.mp4", "media_type": "video", "file_size": 8}],
                        },
                        {
                            "source": "douyin",
                            "work_id": "8003",
                            "creator_handle": "favorites_22",
                            "creator_display_name": "夹B",
                            "creator_group_name": "收藏夹",
                            "creator_group_type": "favorites",
                            "library_root": str(lib),
                            "folder_rel_path": "收藏夹/夹B",
                            "media_files": [{"media_index": 0, "rel_path": "收藏夹/夹B/8003-0.mp4", "media_type": "video", "file_size": 8}],
                        },
                    ]
                )
                Library.load(str(lib), force=True)

                def _aweme_json(aid: str) -> dict:
                    return {
                        "aweme_id": aid,
                        "desc": f"work {aid}",
                        "create_time": 1700000000,
                        "author": {"uid": "u1", "sec_uid": "sec1", "nickname": "nick"},
                        "video": {
                            "bit_rate": [
                                {
                                    "gear_name": "normal_1080",
                                    "bit_rate": 1000000,
                                    "play_addr": {"url_list": [f"https://cdn.test/{aid}.mp4"], "width": 720, "height": 1280},
                                }
                            ]
                        },
                    }

                class _FakeTab:
                    def __init__(self) -> None:
                        self.self_profile = None
                        self.self_profile_ready = asyncio.Event()
                        self.self_profile_ready.set()
                        self.passive_collects = []
                        self.blocked_media_count = 0

                    async def navigate(self, *args, **kwargs) -> None:
                        return None

                class _FakeChrome:
                    async def get_tab(self):
                        return _FakeTab()

                    async def release_tab(self, tab) -> None:
                        return None

                    async def fetch_all_collections(self, tab):
                        # 故意设 total_number=0，模拟 API 未给总数时依靠 夹B 发现 8002 触发 夹A 二次确认
                        return [
                            DouyinCollection(collects_id="11", name="夹A", total_number=0),
                            DouyinCollection(collects_id="22", name="夹B", total_number=0),
                        ]

                    async def fetch_collection_videos_page(self, tab, collects_id: str, cursor: int = 0, count: int = 10):
                        if collects_id == "11":
                            # 夹A 第 1 页是 8001（已存在 -> 增量早停，has_more=True），第 2 页空结束
                            if cursor == 0:
                                return 200, {"status_code": 0, "aweme_list": [_aweme_json("8001")], "has_more": 1, "cursor": 10}, ""
                            return 200, {"status_code": 0, "aweme_list": [], "has_more": 0, "cursor": 10}, ""
                        if collects_id == "22":
                            return 200, {"status_code": 0, "aweme_list": [_aweme_json("8002"), _aweme_json("8003")], "has_more": 0, "cursor": 10}, ""
                        return 200, {"status_code": 0, "aweme_list": [], "has_more": 0, "cursor": 0}, ""

                emitted: list[tuple[str, dict]] = []

                def _emit_and_ingest(et: str, data: dict) -> None:
                    emitted.append((et, data))
                    if et == "works_batch":
                        db.upsert_crawled_works_batch(data.get("items") or [])

                async def _noop_unfav(*args, **kwargs):
                    return set()

                async def _noop_moves(*args, **kwargs):
                    return 0

                sp = dy_spider.FavoritesSpider()
                with (
                    patch.object(dy_spider, "chrome", _FakeChrome()),
                    patch.object(dy_spider, "flush_pending_unfavorites", _noop_unfav),
                    patch.object(dy_spider, "flush_pending_moves", _noop_moves),
                    patch.object(dy_cfg, "DB_PATH", str(db_path)),
                    patch.object(dy_cfg, "library_path", str(lib)),
                    patch.object(dy_cfg, "run_mode", dy_cfg.MODE_UPDATE),
                    patch.object(dy_cfg, "update_stop_batches", 1),
                    patch.object(dy_cfg, "crawl_uncategorized_favorites", False),
                    patch.object(dy_cfg, "scroll_delay", 0.01),
                    patch.object(dy_cfg, "disabled_collects_ids", set()),
                    patch.object(dy_cfg, "persist_known_collects", lambda *a, **k: None),
                    patch.object(dy_cfg, "load_pending_moves", lambda *a, **k: []),
                ):
                    dy_spider.set_event_emitter(_emit_and_ingest)
                    try:
                        asyncio.run(sp._run())
                    finally:
                        dy_spider.set_event_emitter(None)

                # 8002 应从 夹A 迁移/合并到 夹B，夹A 不再残留 8002 文件与记录；8001 保留在 夹A
                self.assertTrue((dir_a / "8001-0.mp4").is_file())
                self.assertFalse((dir_a / "8002-0.mp4").exists())
                self.assertTrue((dir_b / "8002-0.mp4").is_file())
                self.assertTrue((dir_b / "8003-0.mp4").is_file())

                rows_8002 = db._get_conn().execute(
                    "SELECT c.handle FROM works w JOIN creators c ON c.id = w.creator_id WHERE w.work_id='8002' AND w.trashed_at=0"
                ).fetchall()
                self.assertEqual([r["handle"] for r in rows_8002], ["favorites_22"])
                self.assertTrue(any(et == "works_relocated" and d["source"] == "douyin" for et, d in emitted))
            finally:
                db.close_all()


if __name__ == "__main__":
    unittest.main()
