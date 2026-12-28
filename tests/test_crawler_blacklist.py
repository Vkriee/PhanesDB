"""Card 9 离线测试：爬虫侧黑名单拦截、入库兜底拦截与插件在线取消收藏能力声明。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.db import MediaDatabase
from core.plugin_sdk import get_spider_blacklisted_ids, load_blacklisted_work_ids


def _load_twitter_media_pipeline():
    tw_dir = str(PROJECT_ROOT / "plugins" / "twitter")
    if tw_dir not in sys.path:
        sys.path.insert(0, tw_dir)
    spec = importlib.util.spec_from_file_location(
        "twitter_media_pipeline_test",
        PROJECT_ROOT / "plugins" / "twitter" / "media_pipeline.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestCrawlerBlacklistAndManifests(unittest.TestCase):
    def test_plugin_manifests_declare_supports_online_unfavorite(self):
        expected = {
            "twitter": True,
            "pixiv": True,
            "ehentai": True,
            "douyin": True,
            "jmcomic": True,
            "hunter": False,
        }
        for pid, want in expected.items():
            manifest_path = PROJECT_ROOT / "plugins" / pid / "manifest.json"
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertIn("supports_online_unfavorite", data, f"{pid} 缺少 supports_online_unfavorite 声明")
            self.assertIs(data["supports_online_unfavorite"], want)

    def test_sdk_load_and_cache_blacklisted_work_ids(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            missing = tmp_path / "missing.db"
            self.assertEqual(load_blacklisted_work_ids(str(missing), "twitter"), set())

            # 无 work_blacklist 表的旧库应安全返回空集合
            legacy_db = tmp_path / "legacy.db"
            conn = sqlite3.connect(legacy_db)
            try:
                conn.execute("CREATE TABLE dummy (id INTEGER PRIMARY KEY)")
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(load_blacklisted_work_ids(str(legacy_db), "twitter"), set())

            # 真实分库读取与 spider 缓存
            db_path = tmp_path / "twitter.db"
            db = MediaDatabase(str(db_path))
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "twitter",
                            "work_id": "10001",
                            "creator_handle": "alice",
                            "library_root": str(tmp_path),
                            "folder_rel_path": "alice(alice)",
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "alice(alice)/10001-0.jpg",
                                    "media_type": "image",
                                    "width": 100,
                                    "height": 100,
                                }
                            ],
                        }
                    ]
                )
                works = db.query_works_stream(source="twitter")["items"]
                self.assertEqual(len(works), 1)
                db.blacklist_works([works[0]["id"]], delete_disk_files=False)
            finally:
                db.close_all()

            self.assertEqual(load_blacklisted_work_ids(str(db_path), "twitter"), {"10001"})
            self.assertEqual(load_blacklisted_work_ids(str(db_path), "pixiv"), set())

            spider = SimpleNamespace(blacklist_db_path=str(db_path))
            first = get_spider_blacklisted_ids(spider, db_path="ignored.db", source="twitter")
            self.assertEqual(first, {"10001"})
            self.assertEqual(spider._blacklisted_ids_cache[True], {"10001"})

    def test_ingest_upsert_skips_blacklisted_works(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            db_path = tmp_path / "pixiv.db"
            db = MediaDatabase(str(db_path))
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "pixiv",
                            "work_id": "777001",
                            "creator_handle": "12345",
                            "library_root": str(tmp_path),
                            "folder_rel_path": "artist(12345)",
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "artist(12345)/777001_p0.jpg",
                                    "media_type": "image",
                                    "width": 100,
                                    "height": 100,
                                }
                            ],
                        }
                    ]
                )
                wid = db.query_works_stream(source="pixiv")["items"][0]["id"]
                db.blacklist_works([wid], delete_disk_files=False)
                self.assertEqual(db.query_works_stream(source="pixiv")["total"], 0)

                # 再次入库：777001 应被兜底跳过，777002 正常入库
                res = db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "pixiv",
                            "work_id": "777001",
                            "creator_handle": "12345",
                            "library_root": str(tmp_path),
                            "folder_rel_path": "artist(12345)",
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "artist(12345)/777001_p0.jpg",
                                    "media_type": "image",
                                    "width": 100,
                                    "height": 100,
                                }
                            ],
                        },
                        {
                            "source": "pixiv",
                            "work_id": "777002",
                            "creator_handle": "12345",
                            "library_root": str(tmp_path),
                            "folder_rel_path": "artist(12345)",
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "artist(12345)/777002_p0.jpg",
                                    "media_type": "image",
                                    "width": 100,
                                    "height": 100,
                                }
                            ],
                        },
                    ]
                )
                self.assertEqual(res["works"], 1)
                items = db.query_works_stream(source="pixiv")["items"]
                self.assertEqual([it["work_id"] for it in items], ["777002"])
            finally:
                db.close_all()

    def test_twitter_pipeline_skips_blacklisted_work(self):
        media_pipeline = _load_twitter_media_pipeline()
        planned: list[str] = []
        emitted: list[tuple[str, dict]] = []

        with tempfile.TemporaryDirectory() as td:
            class _FakeSpider:
                def __init__(self):
                    self.subpath = td
                    self.stats = {"tags": 0, "skipped": 0, "copied": 0}
                    self.blacklisted_ids = {"2001"}

                def _serialize_like_for_db(self, like):
                    return {"work_id": str(like.entryId)}

                def _plan_media(self, url, filename, **kwargs):
                    planned.append(kwargs["work_id"])
                    return "queued", None

            blocked = SimpleNamespace(
                entryId="2001",
                hashtags=["a"],
                images=["https://pbs.twimg.com/media/1.jpg"],
                videos=[],
                image_metas=[{"width": 100, "height": 100}],
                video_metas=[],
            )
            allowed = SimpleNamespace(
                entryId="2002",
                hashtags=["b", "c"],
                images=["https://pbs.twimg.com/media/2.jpg"],
                videos=[],
                image_metas=[{"width": 100, "height": 100}],
                video_metas=[],
            )
            spider = _FakeSpider()
            media_cnt, queued_cnt, copied_cnt = asyncio.run(
                media_pipeline.process_likes_batch(
                    spider,
                    [blocked, allowed],
                    lambda ev, data: emitted.append((ev, data)),
                )
            )
            self.assertEqual(media_cnt, 1)
            self.assertEqual(queued_cnt, 1)
            self.assertEqual(copied_cnt, 0)
            self.assertEqual(planned, ["2002"])
            self.assertEqual(spider.stats["skipped"], 1)
            self.assertEqual(spider.stats["tags"], 2)
            self.assertEqual(len(emitted), 1)
            self.assertEqual([it["work_id"] for it in emitted[0][1]["items"]], ["2002"])

    def test_pixiv_downloader_skips_blacklisted_work(self):
        from plugins.pixiv.work_downloader import process_works_batch

        checked: list[str] = []
        downloaded: list[str] = []
        emitted: list[tuple[str, dict]] = []

        class _FakeDedup:
            def check_work_in_dir(self, pid, target_dir, page_count, is_ugoira):
                checked.append(pid)
                return {"complete_in_target": False, "reusable_files": [], "existing_target_files": []}

        class _FakeSpider:
            def __init__(self):
                self.dedup = _FakeDedup()
                self.target_dir = "unused"
                self.folder_rel = "artist(1)"
                self.stats = {"skipped": 0}
                self.blacklisted_ids = {"9001"}

            async def _download_static_work(self, work, downloader, pending_db_works, tag_translations):
                downloaded.append(str(work["id"]))
                pending_db_works.append({"work_id": str(work["id"])})

        spider = _FakeSpider()
        works = [
            {"id": "9001", "illustType": 0, "pageCount": 3},
            {"id": "9002", "illustType": 0, "pageCount": 1},
        ]
        new_cnt = asyncio.run(
            process_works_batch(
                spider,
                works,
                downloader=None,
                tag_translations=None,
                emit_fn=lambda ev, data: emitted.append((ev, data)),
            )
        )
        self.assertEqual(new_cnt, 1)
        self.assertEqual(checked, ["9002"])
        self.assertEqual(downloaded, ["9002"])
        self.assertEqual(spider.stats["skipped"], 3)
        self.assertEqual(len(emitted), 1)
        self.assertEqual([it["work_id"] for it in emitted[0][1]["items"]], ["9002"])

    def test_ehentai_downloader_skips_blacklisted_gallery(self):
        from plugins.ehentai.gallery_downloader import crawl_gallery

        fetched: list[str] = []
        emitted: list[tuple[str, dict]] = []

        class _FakeSpider:
            def __init__(self):
                self.base_url = "https://e-hentai.org"
                self.stats = {"skipped": 0}
                self.blacklisted_ids = {"3456789"}

            async def _fetch_html(self, url: str) -> str:
                fetched.append(url)
                return ""

        spider = _FakeSpider()
        asyncio.run(
            crawl_gallery(
                spider,
                {"gid": "3456789", "url": "https://e-hentai.org/g/3456789/abcdef/", "favcat": 0},
                parse_gallery_page=lambda html, base: {},
                classify_gallery_group=lambda tags, fav: ("favcat", fav),
                emit_fn=lambda ev, data: emitted.append((ev, data)),
            )
        )
        self.assertEqual(fetched, [])
        self.assertEqual(emitted, [])
        self.assertEqual(spider.stats["skipped"], 1)


if __name__ == "__main__":
    unittest.main()
