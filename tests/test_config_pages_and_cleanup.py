"""验证插件双栏子页面 Schema、脱敏字段提取与迁移 020 清理逻辑。"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.plugin_manager.helpers import extract_masked_schema_keys


def _load_migration_020():
    path = os.path.join(PROJECT_ROOT, "tools", "migrations", "020_cleanup_obsolete_plugin_configs.py")
    spec = importlib.util.spec_from_file_location("mig_020_test", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_migration_022():
    path = os.path.join(PROJECT_ROOT, "tools", "migrations", "022_cleanup_pixiv_twitter_targets.py")
    spec = importlib.util.spec_from_file_location("mig_022_test", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestPluginPagesSchemaAndCleanup(unittest.TestCase):
    def test_all_plugin_schemas_use_pages_and_strip_obsolete_keys(self) -> None:
        obsolete_keys = {
            "crawler.media_filter_mode",
            "paths.extra_dedup_dirs",
            "crawler.backfill_existing_metadata",
            "sources.pixiv_enabled",
            "sources.pixiv_mode",
            "paths.mascot_riv_path",
            "runtime.max_concurrent_sessions",
            "targets.bookmark_uids",
            "targets.likes",
            "targets.saved_medias_backup",
        }
        expected_page_titles = {
            "twitter": ["目标列表", "核心配置", "网络配置"],
            "pixiv": ["目标列表", "核心配置", "网络配置"],
            "ehentai": ["收藏夹", "核心配置", "网络配置"],
            "hunter": ["核心配置", "图源与账号", "质量门槛"],
        }

        for pid, titles in expected_page_titles.items():
            pdir = os.path.join(PROJECT_ROOT, "plugins", pid)
            with open(os.path.join(pdir, "config_schema.json"), "r", encoding="utf-8") as f:
                schema = json.load(f)
            with open(os.path.join(pdir, "default_config.json"), "r", encoding="utf-8") as f:
                dcfg = json.load(f)

            self.assertNotIn("cards", schema, f"{pid} 不应残留旧 cards 结构")
            pages = schema.get("pages") or []
            self.assertEqual([p.get("title") for p in pages], titles)

            all_field_keys: set[str] = set()
            for pg in pages:
                for sec in pg.get("sections") or []:
                    for fld in sec.get("fields") or []:
                        if isinstance(fld, dict) and fld.get("key"):
                            all_field_keys.add(str(fld["key"]))
                    for lst in sec.get("lists") or []:
                        if isinstance(lst, dict) and lst.get("key"):
                            all_field_keys.add(str(lst["key"]))
                        self.assertNotIn("backup_key", lst, f"{pid} 目标列表不应残留 backup_key")
                        self.assertNotIn("backup_button_label", lst, f"{pid} 目标列表不应残留 backup_button_label")

            self.assertTrue(
                all_field_keys.isdisjoint(obsolete_keys),
                f"{pid} Schema 残留已下线字段: {all_field_keys & obsolete_keys}",
            )
            for dotted in obsolete_keys:
                sec_k, fld_k = dotted.split(".", 1)
                sub = dcfg.get(sec_k)
                if isinstance(sub, dict):
                    self.assertNotIn(fld_k, sub, f"{pid} default_config.json 残留旧字段 {dotted}")

        # 验证 Pixiv 目标列表无冗余标题/计数文本且核心配置不暴露 auth.uid
        with open(os.path.join(PROJECT_ROOT, "plugins", "pixiv", "config_schema.json"), "r", encoding="utf-8") as f:
            px_schema = json.load(f)
        px_targets_page = next(p for p in px_schema["pages"] if p["id"] == "targets")
        self.assertFalse(px_targets_page.get("description"))
        px_target_sec = px_targets_page["sections"][0]
        self.assertNotIn("title", px_target_sec)
        self.assertNotIn("description_template", px_target_sec)
        px_core_keys = {
            fld["key"]
            for sec in next(p for p in px_schema["pages"] if p["id"] == "core")["sections"]
            for fld in (sec.get("fields") or [])
        }
        self.assertNotIn("auth.uid", px_core_keys)

        # 验证 Twitter 的 CDP 占位图与视频屏蔽位于网络配置子页，核心配置含「下载喜欢列表」开关
        with open(os.path.join(PROJECT_ROOT, "plugins", "twitter", "config_schema.json"), "r", encoding="utf-8") as f:
            tw_schema = json.load(f)
        core_page = next(p for p in tw_schema["pages"] if p["id"] == "core")
        core_fields = {
            fld["key"]: fld
            for sec in core_page["sections"]
            for fld in (sec.get("fields") or [])
        }
        self.assertIn("crawler.crawl_likes", core_fields)
        self.assertEqual(core_fields["crawler.crawl_likes"]["label"], "下载喜欢列表")
        self.assertEqual(core_fields["crawler.traverse_skip_likes"]["label"], "遍历模式跳过喜欢的作品")

        net_page = next(p for p in tw_schema["pages"] if p["id"] == "network")
        net_keys = {
            fld["key"]
            for sec in net_page["sections"]
            for fld in (sec.get("fields") or [])
        }
        self.assertIn("browser.stub_browser_images", net_keys)
        self.assertIn("browser.block_browser_videos", net_keys)

        # 验证 Hunter 的 secret_text 字段在 pages 结构下仍被正确提取脱敏
        with open(os.path.join(PROJECT_ROOT, "plugins", "hunter", "config_schema.json"), "r", encoding="utf-8") as f:
            hunter_schema = json.load(f)
        masked = set(extract_masked_schema_keys(hunter_schema))
        self.assertEqual(masked, {"vlm.api_key", "sources.danbooru_api_key"})

    def test_migration_020_cleans_obsolete_keys_and_is_idempotent(self) -> None:
        mig = _load_migration_020()
        with tempfile.TemporaryDirectory() as tmp:
            for pid, payload in [
                (
                    "twitter",
                    {"crawler": {"image_quality": "orig", "media_filter_mode": "both"}},
                ),
                (
                    "pixiv",
                    {
                        "paths": {"library_path": "E:/pixiv", "extra_dedup_dirs": ["F:/old"]},
                        "crawler": {"ugoira_format": "mp4", "backfill_existing_metadata": True},
                    },
                ),
                (
                    "hunter",
                    {
                        "paths": {"library_path": "", "mascot_riv_path": "assets/hajimi.riv"},
                        "sources": {"pixiv_enabled": True, "pixiv_mode": "all", "pixiv_filter_ai": True},
                        "runtime": {"max_concurrent_sessions": 2, "write_session_tags": True},
                    },
                ),
            ]:
                pdir = os.path.join(tmp, "plugins", pid)
                os.makedirs(pdir, exist_ok=True)
                with open(os.path.join(pdir, "config.json"), "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=2)

            res1 = mig.migrate(tmp)
            self.assertFalse(res1["skipped"])
            self.assertEqual(res1["cleaned"], 3)
            self.assertTrue(res1["backup_dir"] and os.path.isdir(res1["backup_dir"]))

            with open(os.path.join(tmp, "plugins", "twitter", "config.json"), "r", encoding="utf-8") as f:
                tw_after = json.load(f)
            self.assertNotIn("media_filter_mode", tw_after["crawler"])
            self.assertEqual(tw_after["crawler"]["image_quality"], "orig")

            with open(os.path.join(tmp, "plugins", "pixiv", "config.json"), "r", encoding="utf-8") as f:
                px_after = json.load(f)
            self.assertNotIn("extra_dedup_dirs", px_after["paths"])
            self.assertNotIn("backfill_existing_metadata", px_after["crawler"])

            with open(os.path.join(tmp, "plugins", "hunter", "config.json"), "r", encoding="utf-8") as f:
                hu_after = json.load(f)
            self.assertNotIn("mascot_riv_path", hu_after["paths"])
            self.assertNotIn("pixiv_enabled", hu_after["sources"])
            self.assertNotIn("pixiv_mode", hu_after["sources"])
            self.assertNotIn("max_concurrent_sessions", hu_after["runtime"])
            self.assertTrue(hu_after["runtime"]["write_session_tags"])

            # 二次执行幂等跳过
            res2 = mig.migrate(tmp)
            self.assertTrue(res2["skipped"])
            self.assertEqual(res2["cleaned"], 0)
            self.assertIsNone(res2["backup_dir"])

    def test_migration_022_cleans_pixiv_and_twitter_targets_and_is_idempotent(self) -> None:
        mig = _load_migration_022()
        with tempfile.TemporaryDirectory() as tmp:
            tw_dir = os.path.join(tmp, "plugins", "twitter")
            px_dir = os.path.join(tmp, "plugins", "pixiv")
            os.makedirs(tw_dir, exist_ok=True)
            os.makedirs(px_dir, exist_ok=True)

            with open(os.path.join(tw_dir, "config.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "targets": {
                            "likes": ["https://x.com/MyHandle/likes"],
                            "medias": ["artistA"],
                            "saved_medias_backup": ["oldArtist"],
                        },
                        "auth": {"cookies": "auth_token=a; ct0=b", "uid": "999"},
                        "crawler": {"traverse_skip_likes": False},
                    },
                    f,
                    ensure_ascii=False,
                    indent=2,
                )
            with open(os.path.join(px_dir, "config.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "targets": {
                            "artist_uids": ["12345"],
                            "bookmark_uids": ["67890"],
                            "crawl_my_bookmarks": True,
                        }
                    },
                    f,
                    ensure_ascii=False,
                    indent=2,
                )

            res1 = mig.migrate(tmp)
            self.assertFalse(res1["skipped"])
            self.assertEqual(res1["cleaned"], 2)
            self.assertTrue(res1["backup_dir"] and os.path.isdir(res1["backup_dir"]))

            with open(os.path.join(tw_dir, "config.json"), "r", encoding="utf-8") as f:
                tw_after = json.load(f)
            self.assertNotIn("likes", tw_after["targets"])
            self.assertNotIn("saved_medias_backup", tw_after["targets"])
            self.assertEqual(tw_after["targets"]["medias"], ["artistA"])
            self.assertTrue(tw_after["crawler"]["crawl_likes"])
            self.assertEqual(tw_after["auth"]["account_name"], "MyHandle")

            with open(os.path.join(px_dir, "config.json"), "r", encoding="utf-8") as f:
                px_after = json.load(f)
            self.assertNotIn("bookmark_uids", px_after["targets"])
            self.assertEqual(px_after["targets"]["artist_uids"], ["12345"])

            # 二次执行严格幂等跳过
            res2 = mig.migrate(tmp)
            self.assertTrue(res2["skipped"])
            self.assertEqual(res2["cleaned"], 0)
            self.assertIsNone(res2["backup_dir"])

        # 验证原 targets.likes 显式为空列表时迁移后 crawl_likes 保持 False
        with tempfile.TemporaryDirectory() as tmp2:
            tw_dir = os.path.join(tmp2, "plugins", "twitter")
            os.makedirs(tw_dir, exist_ok=True)
            with open(os.path.join(tw_dir, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"targets": {"likes": [], "medias": ["artistA"]}}, f)
            res = mig.migrate(tmp2)
            self.assertFalse(res["skipped"])
            with open(os.path.join(tw_dir, "config.json"), "r", encoding="utf-8") as f:
                tw_after = json.load(f)
            self.assertFalse(tw_after["crawler"]["crawl_likes"])

    def test_target_regex_normalization_and_creator_preview_lookup(self) -> None:
        from core.db import MediaDatabase
        from plugins.pixiv.core_hooks import normalize_pixiv_uid_list as _normalize_pixiv_uid_list
        from plugins.twitter.core_hooks import normalize_target_list as _normalize_target_list

        tw_out = _normalize_target_list(
            [
                "https://x.com/artist_one/media",
                "https://x.com/artist_one",
                "artist_one",
                "https://x.com/artist_one/reposts",
                "https://mobile.x.com/@Artist_Two/likes?s=20",
                "https://x.com/home",
                "https://x.com/explore",
                "https://example.com/not_twitter",
                "bad/path",
                "too_long_twitter_handle_name",
                "@invalid-char!",
            ]
        )
        self.assertEqual(tw_out, ["artist_one", "Artist_Two"])

        px_out = _normalize_pixiv_uid_list(
            [
                "https://www.pixiv.net/users/123456",
                "https://www.pixiv.net/en/users/123456/artworks",
                "https://www.pixiv.net/member.php?id=789012",
                "https://www.pixiv.net/u/345678",
                "画师名(999888)",
                "789012",
            ]
        )
        self.assertEqual(px_out, ["123456", "789012", "345678", "999888"])

        with tempfile.TemporaryDirectory() as tmp:
            db = MediaDatabase(os.path.join(tmp, "test.db"))
            try:
                db.upsert_creator_profile(
                    {
                        "source": "twitter",
                        "handle": "Artist_One",
                        "display_name": "ArtistOne",
                        "external_id": "10001",
                        "folder_rel_path": "ArtistOne(Artist_One)",
                    }
                )
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "twitter",
                            "creator_handle": "Artist_One",
                            "work_id": f"w_{i}",
                            "title": f"Work {i}",
                            "published_at": 1700000000 + i,
                            "media": [
                                {
                                    "media_index": 0,
                                    "rel_path": f"ArtistOne(Artist_One)/w_{i}.jpg",
                                    "media_type": "photo",
                                    "width": 1200,
                                    "height": 800,
                                }
                            ],
                        }
                        for i in range(6)
                    ]
                )
                tw_map = db.query_creators_by_handles(
                    source="twitter",
                    handles=["artist_one", "not_crawled_yet"],
                    preview_limit=5,
                )
                self.assertIn("artist_one", tw_map)
                self.assertNotIn("not_crawled_yet", tw_map)
                self.assertEqual(len(tw_map["artist_one"]["preview_works"]), 5)

                db.upsert_creator_profile(
                    {
                        "source": "ehentai",
                        "handle": "favcat_2",
                        "display_name": "My Fav 2",
                        "favcat": 2,
                        "favcat_name": "My Fav 2",
                        "folder_rel_path": "2_My Fav 2",
                    }
                )
                eh_map = db.query_creators_by_handles(source="ehentai", handles=None, preview_limit=6)
                self.assertIn("favcat_2", eh_map)
                self.assertEqual(eh_map["favcat_2"]["favcat_name"], "My Fav 2")
            finally:
                db.close_all()

    def test_stage3_manifest_ui_declarations_integrity(self) -> None:
        """阶段三验收：内置插件 manifest.json 均正确声明前端外链、在线取消收藏与目标展示元数据。"""
        plugins_dir = os.path.join(PROJECT_ROOT, "plugins")
        manifests: dict[str, dict] = {}
        for pid in ("twitter", "pixiv", "ehentai", "douyin", "hunter"):
            mpath = os.path.join(plugins_dir, pid, "manifest.json")
            with open(mpath, "r", encoding="utf-8") as f:
                manifests[pid] = json.load(f)

        # 所有插件均声明 urls 对象（hunter 为空对象走多源兜底）
        for pid, m in manifests.items():
            self.assertIsInstance(m.get("urls"), dict, f"{pid} 缺少 urls 声明")

        # 外链关键模板完整性
        self.assertIn("{handle}", manifests["twitter"]["urls"]["creator_url"])
        self.assertIn("{work_id}", manifests["twitter"]["urls"]["work_url"])
        self.assertIn("{creator_id}", manifests["pixiv"]["urls"]["creator_url"])
        self.assertTrue(manifests["pixiv"]["urls"]["author_numeric_only"])
        self.assertIn("{favcat}", manifests["ehentai"]["urls"]["creator_url"])
        self.assertIn("author_tag_search", manifests["ehentai"]["urls"])
        self.assertTrue(manifests["douyin"]["urls"]["favorites_url"].startswith("https://"))
        self.assertIn("images", manifests["douyin"]["urls"]["work_url_by_kind"])

        # 支持在线取消收藏的插件均声明 online_unfav_ui
        for pid, m in manifests.items():
            if m.get("supports_online_unfavorite"):
                ui = m.get("online_unfav_ui")
                self.assertIsInstance(ui, dict, f"{pid} 支持在线取消收藏但缺少 online_unfav_ui")
                self.assertTrue(ui.get("title"), f"{pid} online_unfav_ui 缺少 title")
                self.assertTrue(ui.get("button_tip"), f"{pid} online_unfav_ui 缺少 button_tip")
                self.assertTrue(ui.get("batch_item_label"), f"{pid} online_unfav_ui 缺少 batch_item_label")

        self.assertEqual(
            [o["id"] for o in manifests["twitter"]["online_unfav_ui"]["options"]],
            ["like", "bookmark"],
        )
        self.assertTrue(manifests["douyin"]["online_unfav_ui"].get("queued_hint"))

        # 目标列表 UI 声明
        self.assertEqual(manifests["twitter"]["target_ui"]["id_prefix"], "@")
        self.assertTrue(manifests["twitter"]["target_ui"]["case_insensitive"])
        self.assertEqual(manifests["pixiv"]["target_ui"]["id_prefix"], "UID ")
        self.assertTrue(manifests["douyin"]["target_ui"]["compact_long_id"])
        self.assertEqual(manifests["douyin"]["target_ui"]["thumb_height"], 120)


if __name__ == "__main__":
    unittest.main()
