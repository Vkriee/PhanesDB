"""解耦阶段二回归与故障注入测试：SourceCapabilities 声明驱动、零改 core 接入 mock 插件与显式 source 校验。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.db import (
    DEFAULT_SOURCE_CAPABILITIES,
    MediaDatabase,
    MultiSourceDatabaseHub,
    SourceCapabilities,
    load_manifest_capabilities,
)
from core.plugin_manager import PluginManager
from core.thumbs import ThumbnailService


def _write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


class TestStage2Capabilities(unittest.TestCase):
    def test_01_mock_plugins_end_to_end_without_touching_core(self):
        """验收项：仅通过 manifest.json 能力声明新增两个 mock 插件，即可完成发现、排序、扫盘、入库与检索。"""
        with tempfile.TemporaryDirectory() as td:
            plugins_dir = os.path.join(td, "plugins")
            blog_lib = os.path.join(td, "lib_mockblog")
            gal_lib = os.path.join(td, "lib_mockgallery")

            # 1. mockblog（标准库 + snowflake + 外链模板 + 伴随音频 + 自定义收藏夹子目录）
            blog_dir = os.path.join(plugins_dir, "mockblog")
            _write_json(
                os.path.join(blog_dir, "manifest.json"),
                {
                    "id": "mockblog",
                    "source": "mockblog",
                    "name": "MockBlog",
                    "short_name": "MockBlog",
                    "badge": "MB",
                    "version": "1.0.0",
                    "description": "Mock standard plugin",
                    "sort_order": 20,
                    "work_noun": "动态",
                    "scan_mode": "standard",
                    "id_timestamp_codec": "snowflake",
                    "work_url_templates": {
                        "default": "https://mockblog.test/{author_handle}/p/{work_id}",
                        "note": "https://mockblog.test/note/{work_id}",
                        "video": "https://mockblog.test/video/{work_id}",
                    },
                    "supports_sidecar_audio": True,
                    "match_favorites_by_folder": True,
                    "favorites_subdir_name": "我的收藏",
                    "modes": [{"id": "update", "title": "增量", "description": "desc"}],
                },
            )
            _write_json(
                os.path.join(blog_dir, "default_config.json"),
                {"paths": {"library_path": blog_lib}},
            )

            # 2. mockgallery（两级图集库 + 跨收藏夹迁移 + favcat 排序 + 删除清空目录）
            gal_dir = os.path.join(plugins_dir, "mockgallery")
            _write_json(
                os.path.join(gal_dir, "manifest.json"),
                {
                    "id": "mockgallery",
                    "source": "mockgallery",
                    "name": "MockGallery",
                    "short_name": "MockGallery",
                    "badge": "MG",
                    "version": "1.0.0",
                    "description": "Mock two-level gallery plugin",
                    "sort_order": 5,
                    "work_noun": "图册页",
                    "scan_mode": "two_level_gallery",
                    "work_as_folder": True,
                    "work_moves_across_creators": True,
                    "gallery_order_by_favcat": True,
                    "modes": [{"id": "update", "title": "增量", "description": "desc"}],
                },
            )
            _write_json(
                os.path.join(gal_dir, "default_config.json"),
                {"paths": {"library_path": gal_lib}},
            )

            # 准备磁盘媒体
            fav_folder = os.path.join(blog_lib, "我的收藏", "精选集")
            artist_folder = os.path.join(blog_lib, "Alice(alice_id)")
            os.makedirs(fav_folder, exist_ok=True)
            os.makedirs(artist_folder, exist_ok=True)
            with open(os.path.join(fav_folder, "1865772000000000000-0.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff\xe0mockjpg")
            with open(os.path.join(fav_folder, "1865772000000000000-audio.mp3"), "wb") as f:
                f.write(b"ID3mockaudio")
            with open(os.path.join(artist_folder, "1865772000000000001-0.mp4"), "wb") as f:
                f.write(b"\x00\x00\x00\x18ftypmp42mock")

            gal_book = os.path.join(gal_lib, "1_精选一", "Mock Book(40001)")
            os.makedirs(gal_book, exist_ok=True)
            with open(os.path.join(gal_book, "001.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff\xe0page1")

            hub = MultiSourceDatabaseHub()
            thumbs = ThumbnailService(os.path.join(td, "thumbs"), os.path.join(td, "avatars"))
            try:
                pm = PluginManager(plugins_dir, hub, thumbs)
                # sort_order=5 的 mockgallery 应排在 sort_order=20 的 mockblog 前面
                self.assertEqual(list(pm.plugins.keys()), ["mockgallery", "mockblog"])

                # 扫盘 mockblog：先预置一条收藏夹记录验证 match_favorites_by_folder 复用
                hub.upsert_creator_profile(
                    {
                        "source": "mockblog",
                        "handle": "favorites_77",
                        "display_name": "精选集",
                        "folder_rel_path": "我的收藏/精选集",
                        "group_name": "我的收藏",
                        "group_type": "favorites",
                        "library_root": blog_lib,
                    }
                )
                blog_scan = hub.scan_library_folder("mockblog", blog_lib, probe_dimensions=False)
                self.assertTrue(blog_scan["ok"])

                fav_map = hub.query_creators_by_handles(source="mockblog", handles=None)
                self.assertIn("favorites_77", fav_map)

                stream_blog = hub.query_works_stream(source="mockblog")
                by_wid = {w["work_id"]: w for w in stream_blog["items"]}
                self.assertIn("1865772000000000000", by_wid)
                self.assertIn("1865772000000000001", by_wid)
                # Snowflake 时间戳解码生效
                self.assertGreater(by_wid["1865772000000000000"]["published_at"], 1700000000)
                # 外链模板按 note/video 区分渲染
                d_note = hub.get_work_detail(by_wid["1865772000000000000"]["id"], source="mockblog")
                d_vid = hub.get_work_detail(by_wid["1865772000000000001"]["id"], source="mockblog")
                self.assertEqual(d_note["source_url"], "https://mockblog.test/note/1865772000000000000")
                self.assertTrue(d_note["has_audio"])
                self.assertEqual(d_vid["source_url"], "https://mockblog.test/video/1865772000000000001")

                # 扫盘 mockgallery：scan_library_folder 自动识别 scan_mode=two_level_gallery
                gal_scan = hub.scan_library_folder("mockgallery", gal_lib, probe_dimensions=False)
                self.assertTrue(gal_scan["ok"])
                gal_map = hub.query_creators_by_handles(source="mockgallery", handles=None)
                self.assertIn("favcat_1", gal_map)

                # work_moves_across_creators: 图集迁移至新收藏夹不产生重复 work 行
                hub.upsert_creator_profile(
                    {
                        "source": "mockgallery",
                        "handle": "favcat_3",
                        "display_name": "精选三",
                        "favcat": 3,
                        "favcat_name": "精选三",
                        "folder_rel_path": "3_精选三",
                        "library_root": gal_lib,
                    }
                )
                hub.upsert_crawled_works_batch(
                    [
                        {
                            "source": "mockgallery",
                            "work_id": "40001",
                            "creator_handle": "favcat_3",
                            "folder_rel_path": "3_精选三",
                            "library_root": gal_lib,
                            "media_files": [
                                {"media_index": 0, "rel_path": "1_精选一/Mock Book(40001)/001.jpg", "media_type": "image"}
                            ],
                        }
                    ]
                )
                gal_works = hub.query_works_stream(source="mockgallery")["items"]
                self.assertEqual(len(gal_works), 1)

                # work_as_folder: 删除图集后自动清理空图集子目录
                hub.delete_work(gal_works[0]["id"], delete_disk_files=True, source="mockgallery")
                self.assertFalse(os.path.exists(gal_book))

                # event_processor 日志使用 manifest 声明的 work_noun ("动态")
                plugin_blog = pm.get_plugin("mockblog")
                inst = plugin_blog.get_instance()
                asyncio.run(
                    pm._handle_plugin_event(
                        plugin_blog,
                        inst,
                        {
                            "type": "works_batch",
                            "data": {
                                "items": [
                                    {
                                        "source": "mockblog",
                                        "work_id": "1865772000000000099",
                                        "creator_handle": "alice_id",
                                        "folder_rel_path": "Alice(alice_id)",
                                        "library_root": blog_lib,
                                        "media_files": [
                                            {
                                                "media_index": 0,
                                                "rel_path": "Alice(alice_id)/1865772000000000099-0.jpg",
                                                "media_type": "image",
                                            }
                                        ],
                                    }
                                ]
                            },
                        },
                    )
                )
                self.assertTrue(any("完整动态" in str(entry.get("message") or "") for entry in inst.logs))
            finally:
                hub.close_all()

    def test_02_missing_or_unknown_source_raises_instead_of_silent_fallback(self):
        """故障注入：缺 source 或未知 source 严禁静默回退至 twitter / 首个分库，防止跨库污染。"""
        with tempfile.TemporaryDirectory() as td:
            tw_db = MediaDatabase(os.path.join(td, "twitter.db"))
            px_db = MediaDatabase(os.path.join(td, "pixiv.db"))
            hub = MultiSourceDatabaseHub({"twitter": tw_db, "pixiv": px_db})
            try:
                with self.assertRaises(ValueError):
                    hub.get_db(None)
                with self.assertRaises(ValueError):
                    hub.get_db("")
                with self.assertRaises(KeyError):
                    hub.get_db("unknown_site")

                with self.assertRaises(ValueError):
                    hub.upsert_creator_profile({"handle": "alice"})
                with self.assertRaises(ValueError):
                    hub.upsert_crawled_works_batch([{"work_id": "101", "creator_handle": "alice"}])
                with self.assertRaises(ValueError):
                    tw_db.upsert_creator_profile({"handle": "alice"})
                with self.assertRaises(ValueError):
                    tw_db.upsert_crawled_works_batch([{"work_id": "101", "creator_handle": "alice"}])

                # 跨库缺失 ID 不得静默回退至 twitter 分库
                with self.assertRaises(KeyError):
                    hub.patch_work_extra_metadata(99999, {"flag": True})
                with self.assertRaises(KeyError):
                    hub.delete_work(99999)

                # event_processor._update_saved_file_probe 缺少 source 且无 default_source 时显式报错
                thumbs = ThumbnailService(os.path.join(td, "thumbs"), os.path.join(td, "avatars"))
                pm = PluginManager(os.path.join(td, "empty_plugins"), hub, thumbs)
                with self.assertRaises(ValueError):
                    pm._update_saved_file_probe({"rel_path": "a/1.jpg"})
            finally:
                hub.close_all()

    def test_03_malformed_manifest_and_bad_url_template_safe_degradation(self):
        """故障注入：畸形 manifest 字段、非法 URL 占位符与越界路径不会导致崩溃。"""
        caps = SourceCapabilities.from_manifest(
            {
                "sort_order": True,
                "work_noun": "   ",
                "scan_mode": "invalid_mode",
                "work_url_templates": {
                    "default": "https://bad.test/{nonexistent_key}",
                    "numeric_id_only": True,
                },
            }
        )
        self.assertEqual(caps.sort_order, 100)
        self.assertEqual(caps.work_noun, "作品")
        self.assertEqual(caps.scan_mode, "standard")
        self.assertEqual(caps.format_work_url("12345", author_handle="u"), "")
        self.assertEqual(caps.format_work_url("abc", author_handle="u"), "")

        caps_str_sort = SourceCapabilities.from_manifest({"sort_order": "not_int", "work_url_templates": "bad"})
        self.assertEqual(caps_str_sort.sort_order, 100)
        self.assertEqual(caps_str_sort.work_url_templates, {})

        self.assertEqual(load_manifest_capabilities("../twitter"), DEFAULT_SOURCE_CAPABILITIES)
        self.assertEqual(load_manifest_capabilities("nonexistent_plugin_xyz"), DEFAULT_SOURCE_CAPABILITIES)

    def test_04_cross_source_same_row_id_strict_isolation(self):
        """验证不同分库同自增 ID（id=1）在显式 source 路由下严格隔离不串库。"""
        with tempfile.TemporaryDirectory() as td:
            db_a = MediaDatabase(os.path.join(td, "a.db"), capabilities=SourceCapabilities())
            db_b = MediaDatabase(os.path.join(td, "b.db"), capabilities=SourceCapabilities())
            hub = MultiSourceDatabaseHub({"site_a": db_a, "site_b": db_b})
            try:
                for src in ("site_a", "site_b"):
                    hub.upsert_crawled_works_batch(
                        [
                            {
                                "source": src,
                                "work_id": f"{src}_w1",
                                "creator_handle": f"{src}_u1",
                                "title": f"title_{src}",
                                "media_files": [
                                    {"media_index": 0, "rel_path": f"{src}_u1/{src}_w1.jpg", "media_type": "image"}
                                ],
                            }
                        ]
                    )
                hub.patch_work_extra_metadata(1, {"marker": "only_b"}, source="site_b")
                det_a = hub.get_work_detail(1, source="site_a")
                det_b = hub.get_work_detail(1, source="site_b")
                self.assertEqual(det_a["source"], "site_a")
                self.assertEqual(det_b["source"], "site_b")
                self.assertNotIn("marker", det_a["extra_metadata"])
                self.assertEqual(det_b["extra_metadata"].get("marker"), "only_b")
            finally:
                hub.close_all()


if __name__ == "__main__":
    unittest.main()
