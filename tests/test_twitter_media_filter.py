"""Twitter 目标媒体类型筛选离线回归测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TWITTER_DIR = os.path.join(ROOT, "plugins", "twitter")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if TWITTER_DIR not in sys.path:
    sys.path.insert(0, TWITTER_DIR)

import config as tw_config
from graphql_models import Media
from media_pipeline import process_likes_batch, serialize_like_for_db
from plugins.twitter.core_hooks import normalize_config
from spider import MediasSpider


def _make_like(
    entry_id: str,
    *,
    images: list[str] | None = None,
    videos: list[str] | None = None,
    video_types: list[str] | None = None,
    hashtags: list[str] | None = None,
) -> Media:
    m = Media()
    m.entryId = entry_id
    m.author_handle = "ArtistOne"
    m.author_name = "Artist One"
    m.images = list(images or [])
    m.image_metas = [
        {"media_type": "image", "width": 1200, "height": 800, "alt_text": ""}
        for _ in m.images
    ]
    m.videos = list(videos or [])
    m.video_metas = [
        {
            "media_type": (video_types[i] if video_types and i < len(video_types) else "video"),
            "width": 1920,
            "height": 1080,
            "duration_ms": 5000,
            "bitrate": 800000,
            "alt_text": "",
        }
        for i in range(len(m.videos))
    ]
    m.hashtags = list(hashtags or [])
    return m


class _FakeSpider:
    def __init__(self, xid: str, subpath: str, media_filter: str = "all"):
        self.xid = xid
        self.username = xid
        self.subpath = subpath
        self.media_filter = media_filter
        self.stats = {
            "tweets": 0,
            "tags": 0,
            "queued": 0,
            "downloaded": 0,
            "copied": 0,
            "skipped": 0,
            "failed": 0,
            "bytes": 0,
        }
        self.planned: list[dict] = []

    def _serialize_like_for_db(self, like: Media, *, media_filter: str | None = None) -> dict:
        return serialize_like_for_db(
            like,
            xid=self.xid,
            username=self.username,
            subpath=self.subpath,
            library_path=os.path.dirname(self.subpath),
            media_filter=self.media_filter if media_filter is None else media_filter,
        )

    def _plan_media(
        self,
        url: str,
        filename: str,
        *,
        work_id: str = "",
        media_index: int = 0,
        width: int = 0,
        height: int = 0,
    ):
        self.planned.append(
            {
                "url": url,
                "filename": filename,
                "work_id": work_id,
                "media_index": media_index,
            }
        )
        return "queued", None


class TestTwitterMediaFilterConfig(unittest.TestCase):
    def test_schema_and_default_config_declarations(self):
        with open(os.path.join(TWITTER_DIR, "default_config.json"), "r", encoding="utf-8") as f:
            dcfg = json.load(f)
        self.assertEqual(dcfg["targets"]["medias"], [])
        self.assertEqual(dcfg["targets"]["media_types"], {})

        with open(os.path.join(TWITTER_DIR, "config_schema.json"), "r", encoding="utf-8") as f:
            schema = json.load(f)
        targets_page = next(p for p in schema["pages"] if p["id"] == "targets")
        targets_sec = next(s for s in targets_page["sections"] if s["id"] == "targets_card")
        medias_list = targets_sec["lists"][0]
        self.assertEqual(medias_list["key"], "targets.medias")
        self.assertEqual(
            medias_list["item_filter"],
            {
                "key": "targets.media_types",
                "default": "all",
                "options": [
                    {"label": "全部", "value": "all"},
                    {"label": "图片", "value": "image"},
                    {"label": "视频", "value": "video"},
                ],
            },
        )

    def test_normalize_config_and_save_config(self):
        raw = {
            "targets": {
                "medias": ["@Alice", "https://x.com/Bob/media", "Carol", "Dave"],
                "media_types": {
                    "@ALICE": "IMAGE",
                    "https://x.com/bob/media": "video",
                    "carol": "all",
                    "dave": "audio",
                    "orphan": "video",
                    "https://x.com/home": "image",
                },
            }
        }
        norm = normalize_config(raw, {})
        self.assertEqual(norm["targets"]["medias"], ["Alice", "Bob", "Carol", "Dave"])
        self.assertEqual(
            norm["targets"]["media_types"],
            {"alice": "image", "bob": "video"},
        )

        # 移除目标后孤儿键被裁剪
        norm_pruned = normalize_config(
            {
                "targets": {
                    "medias": ["Bob"],
                    "media_types": {"alice": "image", "bob": "video"},
                }
            },
            {},
        )
        self.assertEqual(norm_pruned["targets"]["media_types"], {"bob": "video"})

        # save_config / load_config 往返与清洗
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = os.path.join(tmp, "config.json")
            saved = tw_config.save_config(
                {
                    "targets": {
                        "medias": ["@UserA", "UserB", "UserC", "UserD"],
                        "media_types": {
                            "@UserA": "video",
                            "https://twitter.com/userb": "image",
                            "userc": "all",
                            "userd": "invalid",
                            "ghost": "image",
                        },
                    }
                },
                path=cfg_file,
            )
            self.assertEqual(
                saved["targets"]["media_types"],
                {"usera": "video", "userb": "image"},
            )
            loaded = tw_config.load_config(path=cfg_file, resolve_global=False)
            self.assertEqual(loaded["targets"]["medias"], ["UserA", "UserB", "UserC", "UserD"])
            self.assertEqual(
                loaded["targets"]["media_types"],
                {"usera": "video", "userb": "image"},
            )

    def test_get_target_media_filter_lookup(self):
        with patch.object(tw_config, "media_types", {"userone": "image", "usertwo": "video"}):
            self.assertEqual(tw_config.get_target_media_filter("@UserOne"), "image")
            self.assertEqual(tw_config.get_target_media_filter("userone"), "image")
            self.assertEqual(tw_config.get_target_media_filter("https://x.com/UserTwo/media"), "video")
            self.assertEqual(tw_config.get_target_media_filter("missing_user"), "all")
            self.assertEqual(tw_config.get_target_media_filter(""), "all")

    def test_medias_spider_urls_by_filter(self):
        sp_all = MediasSpider("ArtistX")
        self.assertEqual(sp_all.media_filter, "all")
        self.assertEqual(
            sp_all.urls,
            [
                "https://x.com/ArtistX/media?filter=photo",
                "https://x.com/ArtistX/media?filter=videos",
            ],
        )

        sp_img = MediasSpider("ArtistX", media_filter="image")
        self.assertEqual(sp_img.media_filter, "image")
        self.assertEqual(sp_img.urls, ["https://x.com/ArtistX/media?filter=photo"])

        sp_vid = MediasSpider("ArtistX", media_filter="VIDEO")
        self.assertEqual(sp_vid.media_filter, "video")
        self.assertEqual(sp_vid.urls, ["https://x.com/ArtistX/media?filter=videos"])

        sp_bad = MediasSpider("ArtistX", media_filter="bogus")
        self.assertEqual(sp_bad.media_filter, "all")
        self.assertEqual(len(sp_bad.urls), 2)


class TestTwitterMediaFilterPipeline(unittest.IsolatedAsyncioTestCase):
    async def _run_batch(self, media_filter: str):
        mixed = _make_like(
            "1001",
            images=["https://pbs.twimg.com/media/a.jpg", "https://pbs.twimg.com/media/b.jpg"],
            videos=["https://video.twimg.com/v1.mp4"],
            hashtags=["mixed"],
        )
        photo_only = _make_like(
            "1002",
            images=["https://pbs.twimg.com/media/c.jpg"],
            hashtags=["photo"],
        )
        video_only = _make_like(
            "1003",
            videos=["https://video.twimg.com/gif1.mp4"],
            video_types=["gif"],
            hashtags=["gif"],
        )
        likes = [mixed, photo_only, video_only]
        events: list[tuple[str, dict]] = []

        with tempfile.TemporaryDirectory() as tmp:
            subpath = os.path.join(tmp, "ArtistOne(ArtistOne)")
            os.makedirs(subpath, exist_ok=True)
            spider = _FakeSpider("ArtistOne", subpath, media_filter=media_filter)
            with patch("media_pipeline.get_spider_blacklisted_ids", return_value=set()):
                media_cnt, queued_cnt, copied_cnt = await process_likes_batch(
                    spider, likes, lambda et, payload: events.append((et, payload))
                )
        items = next(p["items"] for et, p in events if et == "works_batch")
        return media_cnt, queued_cnt, copied_cnt, spider.planned, items, spider.stats["tags"]

    async def test_all_filter_keeps_everything_with_aligned_indices(self):
        media_cnt, queued_cnt, copied_cnt, planned, items, tags = await self._run_batch("all")
        self.assertEqual((media_cnt, queued_cnt, copied_cnt), (5, 5, 0))
        self.assertEqual(tags, 3)
        self.assertEqual([it["work_id"] for it in items], ["1001", "1002", "1003"])

        mixed_db = items[0]["media_files"]
        mixed_plan = [p for p in planned if p["work_id"] == "1001"]
        self.assertEqual([m["media_index"] for m in mixed_db], [0, 1, 2])
        self.assertEqual([p["media_index"] for p in mixed_plan], [0, 1, 2])
        self.assertEqual(
            [p["filename"] for p in mixed_plan],
            ["1001-0.jpg", "1001-1.jpg", "1001-0.mp4"],
        )
        self.assertEqual(
            [os.path.basename(m["rel_path"]) for m in mixed_db],
            ["1001-0.jpg", "1001-1.jpg", "1001-0.mp4"],
        )

    async def test_image_filter_drops_videos_gifs_and_empty_tweets(self):
        media_cnt, queued_cnt, copied_cnt, planned, items, tags = await self._run_batch("image")
        self.assertEqual((media_cnt, queued_cnt, copied_cnt), (3, 3, 0))
        self.assertEqual(tags, 2)
        self.assertEqual([it["work_id"] for it in items], ["1001", "1002"])

        for it in items:
            db_files = it["media_files"]
            plan_files = [p for p in planned if p["work_id"] == it["work_id"]]
            self.assertEqual(
                [m["media_index"] for m in db_files],
                list(range(len(db_files))),
            )
            self.assertEqual(
                [p["media_index"] for p in plan_files],
                [m["media_index"] for m in db_files],
            )
            self.assertEqual(
                [p["filename"] for p in plan_files],
                [os.path.basename(m["rel_path"]) for m in db_files],
            )
            self.assertTrue(all(p["filename"].endswith(".jpg") for p in plan_files))

    async def test_video_filter_drops_images_keeps_gifs_and_reindexes_from_zero(self):
        media_cnt, queued_cnt, copied_cnt, planned, items, tags = await self._run_batch("video")
        self.assertEqual((media_cnt, queued_cnt, copied_cnt), (2, 2, 0))
        self.assertEqual(tags, 2)
        self.assertEqual([it["work_id"] for it in items], ["1001", "1003"])

        mixed_db = items[0]["media_files"]
        mixed_plan = [p for p in planned if p["work_id"] == "1001"]
        self.assertEqual([m["media_index"] for m in mixed_db], [0])
        self.assertEqual([p["media_index"] for p in mixed_plan], [0])
        self.assertEqual(mixed_plan[0]["filename"], "1001-0.mp4")
        self.assertEqual(os.path.basename(mixed_db[0]["rel_path"]), "1001-0.mp4")

        gif_db = items[1]["media_files"]
        self.assertEqual(gif_db[0]["media_index"], 0)
        self.assertEqual(gif_db[0]["media_type"], "video")


if __name__ == "__main__":
    unittest.main()
