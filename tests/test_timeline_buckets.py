"""动态滚动条比例尺分桶 (Card 4 / #5) 离线单元测试。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import tempfile
import time
import unittest

from core.db import MediaDatabase
from core.db.hub_merge import merge_works_stream_results
from core.db.queries_works import build_timeline_buckets


def _ts(year: int, month: int, day: int) -> int:
    return int(datetime(year, month, day, 12, 0, 0).timestamp())


class TestDynamicTimelineBuckets(unittest.TestCase):
    def test_build_timeline_buckets_dynamic_modes(self) -> None:
        items = [
            {
                "id": 1,
                "published_at": _ts(2025, 3, 10),
                "crawled_at": _ts(2026, 12, 15),
                "favorited_at": _ts(2026, 11, 2),
                "like_count": 25000,
            },
            {
                "id": 2,
                "published_at": _ts(2024, 8, 20),
                "crawled_at": _ts(2026, 12, 10),
                "favorited_at": _ts(2026, 10, 1),
                "like_count": 1200,
            },
            {
                "id": 3,
                "published_at": _ts(2024, 8, 5),
                "crawled_at": _ts(2026, 11, 1),
                "favorited_at": 0,
                "like_count": 0,
            },
        ]

        pub_tl, date_range = build_timeline_buckets(items, "published_desc")
        self.assertEqual([b["mode"] for b in pub_tl], ["published", "published"])
        self.assertEqual([b["major_label"] for b in pub_tl], ["2025", "2024"])
        self.assertEqual(pub_tl[0]["label"], "发布 2025年3月")
        self.assertEqual(pub_tl[1]["count"], 2)
        self.assertIn("2024年08月05日", date_range)
        self.assertIn("2025年03月10日", date_range)

        likes_tl, _ = build_timeline_buckets(items, "likes_desc")
        self.assertEqual([b["mode"] for b in likes_tl], ["likes", "likes", "likes"])
        self.assertEqual([b["major_label"] for b in likes_tl], ["20K", "1K", "0"])
        self.assertEqual([b["first_index"] for b in likes_tl], [0, 1, 2])

        crawled_tl, _ = build_timeline_buckets(items, "crawled_desc")
        self.assertEqual([b["mode"] for b in crawled_tl], ["crawled", "crawled", "crawled"])
        self.assertEqual(
            [(b["year"], b["month"], b["day"]) for b in crawled_tl],
            [(2026, 12, 15), (2026, 12, 10), (2026, 11, 1)],
        )
        self.assertEqual(crawled_tl[0]["label"], "入库 2026年12月15日")

        fav_tl, _ = build_timeline_buckets(items, "favorited_desc")
        self.assertEqual(fav_tl[0]["mode"], "favorited")
        self.assertEqual(fav_tl[0]["label"], "收藏 2026年11月")

        page_tl, _ = build_timeline_buckets(items, "page_asc")
        self.assertEqual(len(page_tl), 1)
        self.assertEqual(page_tl[0]["mode"], "page")
        self.assertEqual(page_tl[0]["major_label"], "P1")

    def test_query_works_stream_and_hub_merge_return_crawled_at_and_dynamic_timeline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            db = MediaDatabase(str(tmp_path / "twitter.db"))
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "twitter",
                            "work_id": "1001",
                            "creator_handle": "artist_a",
                            "creator_display_name": "Artist A",
                            "library_root": str(tmp_path),
                            "folder_rel_path": "Artist A(artist_a)",
                            "published_at": _ts(2025, 1, 15),
                            "like_count": 56000,
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "Artist A(artist_a)/1001-0.jpg",
                                    "media_type": "image",
                                    "width": 1000,
                                    "height": 1000,
                                }
                            ],
                        },
                        {
                            "source": "twitter",
                            "work_id": "1002",
                            "creator_handle": "artist_a",
                            "creator_display_name": "Artist A",
                            "library_root": str(tmp_path),
                            "folder_rel_path": "Artist A(artist_a)",
                            "published_at": _ts(2024, 6, 1),
                            "like_count": 320,
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "Artist A(artist_a)/1002-0.jpg",
                                    "media_type": "image",
                                    "width": 1000,
                                    "height": 1000,
                                }
                            ],
                        },
                    ]
                )
                conn = db._get_conn()
                cid = int(
                    conn.execute("SELECT id FROM creators WHERE handle = 'artist_a'").fetchone()["id"]
                )
                conn.execute("UPDATE works SET crawled_at = ? WHERE work_id = '1001'", (_ts(2026, 12, 16),))
                conn.execute("UPDATE works SET crawled_at = ? WHERE work_id = '1002'", (_ts(2026, 11, 20),))
                conn.commit()

                res_crawled = db.query_works_stream(creator_id=cid, sort_by="crawled_desc")
                self.assertEqual(len(res_crawled["items"]), 2)
                self.assertEqual(res_crawled["items"][0]["crawled_at"], _ts(2026, 12, 16))
                self.assertEqual(res_crawled["timeline"][0]["mode"], "crawled")
                self.assertEqual(res_crawled["timeline"][0]["label"], "入库 2026年12月16日")

                res_likes = db.query_works_stream(creator_id=cid, sort_by="likes_desc")
                self.assertEqual([b["major_label"] for b in res_likes["timeline"]], ["50K", "200"])
                self.assertEqual(res_likes["timeline"][0]["mode"], "likes")

                merged = merge_works_stream_results(
                    list(res_likes["items"]),
                    total=2,
                    sort_by="likes_desc",
                    offset=0,
                    limit=50,
                    query="",
                    t0=time.perf_counter(),
                )
                self.assertEqual([b["major_label"] for b in merged["timeline"]], ["50K", "200"])
                self.assertEqual(merged["timeline"][0]["mode"], "likes")
            finally:
                db._get_conn().close()


if __name__ == "__main__":
    unittest.main()
