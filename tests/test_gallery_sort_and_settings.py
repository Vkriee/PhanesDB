"""图库 4 排序、多库归并、ui_state 持久化与回收站跨库清理广播单元测试。"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.app_config import load_app_settings, update_app_settings
from core.db import MediaDatabase
from core.db.hub_merge import sort_and_slice_gallery_creators
from core.routes.context import RequestContext
from core.routes.system import handle_system_routes
from core.routes.trash import execute_trash_purge


def _seed_three_creators(db_path: str) -> MediaDatabase:
    """按任务契约写入 3 位画师及对应作品与媒体记录，并刷新 creators 预存列。"""
    db = MediaDatabase(db_path)
    conn = db._get_conn()
    specs = [
        # (handle, display_name, pub_at, crawl_at, work_count, rating)
        ("c1", "Beta", 5000, 6000, 1, "r18"),
        ("c2", "Alpha", 1000, 9000, 2, "all_ages"),
        ("c3", "Gamma", 0, 7000, 5, "all_ages"),
    ]
    for handle, display_name, pub_at, crawl_at, work_count, rating in specs:
        cur = conn.execute(
            "INSERT INTO creators(source, handle, display_name, work_count, latest_published_at, latest_crawled_at) "
            "VALUES ('twitter', ?, ?, ?, ?, ?)",
            (handle, display_name, work_count, pub_at, crawl_at),
        )
        cid = int(cur.lastrowid)
        for i in range(work_count):
            w_pub = pub_at if i == 0 else max(0, pub_at - i)
            w_crawl = crawl_at if i == 0 else max(0, crawl_at - i)
            wcur = conn.execute(
                "INSERT INTO works(source, work_id, creator_id, published_at, crawled_at, trashed_at) "
                "VALUES ('twitter', ?, ?, ?, ?, 0)",
                (f"{handle}_w{i}", cid, w_pub, w_crawl),
            )
            wid = int(wcur.lastrowid)
            conn.execute(
                "INSERT INTO media_files(work_id, media_index, rel_path, media_type, file_size) "
                "VALUES (?, 0, ?, 'image', 100)",
                (wid, f"{handle}/{handle}_w{i}-0.jpg"),
            )
            conn.execute(
                "INSERT INTO work_ai_summary(work_id, rating_level) VALUES (?, ?)",
                (wid, rating),
            )
    conn.commit()
    return db


class TestGallerySortAndSettings(unittest.TestCase):
    def test_gallery_four_sorts_and_legacy_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = _seed_three_creators(os.path.join(tmp, "gal.db"))
            try:
                expected_orders = {
                    "published_desc": ["c1", "c2", "c3"],
                    "crawled_desc": ["c2", "c3", "c1"],
                    "updated_desc": ["c2", "c3", "c1"],
                    "works_desc": ["c3", "c2", "c1"],
                    "name_asc": ["c2", "c1", "c3"],
                }
                for sort_key, expected_handles in expected_orders.items():
                    res = db.query_gallery_creators(sort_by=sort_key, fetch_previews=False)
                    items = res["items"]
                    self.assertEqual([it["handle"] for it in items], expected_handles, sort_key)
                    for it in items:
                        self.assertIn("latest_published_at", it)
                        self.assertIn("latest_crawled_at", it)
                        self.assertEqual(it["latest_updated_at"], it["latest_crawled_at"])
                by_handle = {
                    it["handle"]: it
                    for it in db.query_gallery_creators(sort_by="published_desc", fetch_previews=False)["items"]
                }
                self.assertEqual(by_handle["c1"]["latest_published_at"], 5000)
                self.assertEqual(by_handle["c1"]["latest_crawled_at"], 6000)
                self.assertEqual(by_handle["c3"]["latest_published_at"], 0)
                self.assertEqual(by_handle["c3"]["latest_crawled_at"], 7000)
            finally:
                db.close_all()

    def test_gallery_rating_filter_strictly_separates_published_and_crawled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = _seed_three_creators(os.path.join(tmp, "gal_rf.db"))
            try:
                db.set_allowed_ratings(["all_ages"])
                res_pub = db.query_gallery_creators(sort_by="published_desc", fetch_previews=False)
                self.assertEqual([it["handle"] for it in res_pub["items"]], ["c2", "c3"])
                by_handle = {it["handle"]: it for it in res_pub["items"]}
                self.assertEqual(by_handle["c2"]["latest_published_at"], 1000)
                self.assertEqual(by_handle["c2"]["latest_crawled_at"], 9000)
                self.assertEqual(by_handle["c2"]["latest_updated_at"], 9000)
                self.assertEqual(by_handle["c3"]["latest_published_at"], 0)
                self.assertEqual(by_handle["c3"]["latest_crawled_at"], 7000)
                self.assertEqual(by_handle["c3"]["latest_updated_at"], 7000)

                res_crawl = db.query_gallery_creators(sort_by="crawled_desc", fetch_previews=False)
                self.assertEqual([it["handle"] for it in res_crawl["items"]], ["c2", "c3"])
                # 若 c3 的某条可见作品更新，published_at 仍严格分离不污染
                conn = db._get_conn()
                conn.execute(
                    "UPDATE works SET crawled_at = 12000 WHERE work_id = 'c3_w0'"
                )
                conn.commit()
                res_crawl2 = db.query_gallery_creators(sort_by="crawled_desc", fetch_previews=False)
                self.assertEqual([it["handle"] for it in res_crawl2["items"]], ["c3", "c2"])
                self.assertEqual(res_crawl2["items"][0]["latest_published_at"], 0)
                self.assertEqual(res_crawl2["items"][0]["latest_crawled_at"], 12000)
                self.assertEqual(res_crawl2["items"][0]["latest_updated_at"], 12000)
            finally:
                db.close_all()

    def test_hub_merge_four_sorts_and_tiebreaker(self) -> None:
        rows = [
            {
                "source": "pixiv",
                "handle": "p_beta",
                "display_name": "Beta",
                "work_count": 3,
                "latest_published_at": 5000,
                "latest_crawled_at": 8000,
                "latest_updated_at": 8000,
            },
            {
                "source": "twitter",
                "handle": "t_alpha",
                "display_name": "alpha",
                "work_count": 3,
                "latest_published_at": 5000,
                "latest_crawled_at": 8000,
                "latest_updated_at": 8000,
            },
            {
                "source": "twitter",
                "handle": "t_gamma",
                "display_name": "Gamma",
                "work_count": 5,
                "latest_published_at": 5000,
                "latest_crawled_at": 8000,
                "latest_updated_at": 8000,
            },
            {
                "source": "pixiv",
                "handle": "p_top_pub",
                "display_name": "Zed",
                "work_count": 1,
                "latest_published_at": 9000,
                "latest_crawled_at": 1000,
                "latest_updated_at": 1000,
            },
            {
                "source": "twitter",
                "handle": "t_top_crawl",
                "display_name": "Mid",
                "work_count": 2,
                "latest_published_at": 100,
                "latest_crawled_at": 9500,
                "latest_updated_at": 9500,
            },
        ]
        # tie-breaker: (-ts, -work_count, display_name.lower())
        pub_sorted = sort_and_slice_gallery_creators(list(rows), sort_by="published_desc", offset=0, limit=10)
        self.assertEqual(
            [r["handle"] for r in pub_sorted],
            ["p_top_pub", "t_gamma", "t_alpha", "p_beta", "t_top_crawl"],
        )
        crawl_sorted = sort_and_slice_gallery_creators(list(rows), sort_by="crawled_desc", offset=0, limit=10)
        self.assertEqual(
            [r["handle"] for r in crawl_sorted],
            ["t_top_crawl", "t_gamma", "t_alpha", "p_beta", "p_top_pub"],
        )
        legacy_sorted = sort_and_slice_gallery_creators(list(rows), sort_by="updated_desc", offset=0, limit=10)
        self.assertEqual([r["handle"] for r in legacy_sorted], [r["handle"] for r in crawl_sorted])

    def test_app_settings_persists_gallery_source_and_normalizes_sort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "app_settings.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "ui_state": {
                            "gallery_sort_by": "updated_desc",
                            "gallery_source": "  Pixiv  ",
                        }
                    },
                    f,
                )
            loaded = load_app_settings(cfg_path)
            self.assertEqual(loaded["ui_state"]["gallery_sort_by"], "crawled_desc")
            self.assertEqual(loaded["ui_state"]["gallery_source"], "pixiv")

            updated = update_app_settings(
                {"ui_state": {"gallery_sort_by": "published_desc", "gallery_source": "twitter"}},
                cfg_path,
            )
            self.assertEqual(updated["ui_state"]["gallery_sort_by"], "published_desc")
            self.assertEqual(updated["ui_state"]["gallery_source"], "twitter")

            reloaded = load_app_settings(cfg_path)
            self.assertEqual(reloaded["ui_state"]["gallery_sort_by"], "published_desc")
            self.assertEqual(reloaded["ui_state"]["gallery_source"], "twitter")

            from core.db.helpers import GALLERY_SORT_VALUES, normalize_gallery_sort_by
            for candidate in (*GALLERY_SORT_VALUES, "updated_desc", "invalid_sort", ""):
                with open(cfg_path, "w", encoding="utf-8") as f:
                    json.dump({"ui_state": {"gallery_sort_by": candidate}}, f)
                self.assertEqual(
                    load_app_settings(cfg_path)["ui_state"]["gallery_sort_by"],
                    normalize_gallery_sort_by(candidate),
                    candidate,
                )

    def test_execute_trash_purge_broadcasts_sourced_purged_items(self) -> None:
        events: list[dict] = []
        deleted: list[tuple[str, int]] = []

        class _FakeDb:
            def delete_work(self, wid: int, *, delete_disk_files: bool = True, source: str = ""):
                deleted.append((source, wid))
                return {"removed_disk_files": 1}

            def count_trash_items(self, *, source: str | None = None) -> int:
                return 0

        fake_srv = SimpleNamespace(
            db=_FakeDb(),
            broadcast_sync=events.append,
            schedule_bootstrap_snapshot_refresh=lambda: None,
        )
        groups = [
            {"source": "twitter", "work_id": "tw_1", "work_row_ids": [1], "primary_work_row_id": 1, "action_type": "delete"},
            {"source": "pixiv", "work_id": "px_1", "work_row_ids": [1], "primary_work_row_id": 1, "action_type": "delete"},
        ]
        res = asyncio.run(execute_trash_purge(fake_srv, groups, force_local=True, throttle_sec=0.0))
        self.assertEqual(res["purged_work_ids"], [1, 1])
        self.assertEqual(
            res["purged_items"],
            [{"id": 1, "source": "twitter"}, {"id": 1, "source": "pixiv"}],
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "trash_updated")
        self.assertEqual(events[0]["data"]["action"], "purged")
        self.assertEqual(events[0]["data"]["purged_work_ids"], [1, 1])
        self.assertEqual(
            sorted((it["source"], it["id"]) for it in events[0]["data"]["purged_items"]),
            [("pixiv", 1), ("twitter", 1)],
        )
        self.assertEqual(deleted, [("twitter", 1), ("pixiv", 1)])

    def test_post_settings_schedules_bootstrap_refresh_on_gallery_sort_change(self) -> None:
        refreshes: list[float] = []
        sent: list[dict] = []

        async def _send_json(_writer, payload, status=200, **_kw):
            sent.append(payload)

        fake_srv = SimpleNamespace(
            settings={"preferences": {}, "ui_state": {"gallery_sort_by": "works_desc"}},
            schedule_bootstrap_snapshot_refresh=lambda *, delay_sec=1.5: refreshes.append(delay_sec),
            broadcast_sync=lambda _evt: None,
            _send_json=_send_json,
        )
        fake_writer = SimpleNamespace(is_closing=lambda: False, transport=None)

        def _fake_update(patch):
            merged = json.loads(json.dumps(fake_srv.settings))
            merged.setdefault("ui_state", {}).update(patch.get("ui_state") or {})
            if merged["ui_state"].get("gallery_sort_by") == "updated_desc":
                merged["ui_state"]["gallery_sort_by"] = "crawled_desc"
            return merged

        ctx = RequestContext(
            server=fake_srv,
            method="POST",
            path="/api/settings",
            qs={},
            headers={},
            body_bytes=json.dumps({"ui_state": {"gallery_sort_by": "updated_desc"}}).encode("utf-8"),
            writer=fake_writer,
            keep_alive=False,
        )
        with patch("core.routes.system.update_app_settings", side_effect=_fake_update):
            handled = asyncio.run(handle_system_routes(ctx))
        self.assertTrue(handled)
        self.assertEqual(refreshes, [1.5])
        self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main()
