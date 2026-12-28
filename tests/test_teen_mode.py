"""青少年模式全链路过滤、直链拦截、故障注入与 EXPLAIN QUERY PLAN 单元测试。"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from typing import Any
from unittest import mock

from core.db import MultiSourceDatabaseHub
from core.db.database import MediaDatabase
from core.db.rating_filter import TEEN_MODE_ALLOWED_RATINGS, TEEN_MODE_ALLOWED_SQL
from core.db.series_queries import (
    get_series_detail,
    get_series_work_ids,
    get_work_series_info,
    list_folder_series_summary,
)
from core.db.trash_ops import count_trash_items, list_trash_items, move_works_to_trash
from core.routes.context import RequestContext
from core.routes.library import handle_library_routes
from core.routes.media import handle_media_routes


def _make_fake_server(db: Any, thumb_bytes: bytes = b"RIFFfakeWEBP"):
    class _FakeThumbs:
        async def ensure_thumbnail_bytes(self, *args: Any, **kwargs: Any) -> bytes:
            return thumb_bytes

        async def ensure_creator_avatar_bytes(
            self,
            source: str,
            handle: str,
            *,
            avatar_url: str = "",
            fallback_image_path: str | None = None,
        ) -> bytes | None:
            return b"RIFFfakeAVA" if (avatar_url or fallback_image_path) else None

    class _FakeWriter:
        def is_closing(self) -> bool:
            return False

        transport = None

    class _FakeServer:
        def __init__(self) -> None:
            self.db = db
            self.thumbs = _FakeThumbs()
            self.responses: list[dict[str, Any]] = []

        async def _send_json(
            self,
            writer: Any,
            payload: Any,
            *,
            status: int = 200,
            keep_alive: bool = False,
            cors_origin: str | None = None,
        ) -> None:
            self.responses.append({"kind": "json", "status": status, "payload": payload})

        async def _send_response(
            self,
            writer: Any,
            status: int,
            body: bytes,
            *,
            content_type: str = "",
            extra_headers: dict[str, str] | None = None,
            keep_alive: bool = False,
            head_only: bool = False,
            cors_origin: str | None = None,
        ) -> None:
            self.responses.append(
                {"kind": "bytes", "status": status, "body": body, "content_type": content_type}
            )

        async def _stream_file_with_range(
            self,
            writer: Any,
            file_path: str,
            headers: dict[str, str],
            *,
            keep_alive: bool = False,
            head_only: bool = False,
            cache_control: str = "",
            cors_origin: str | None = None,
        ) -> None:
            self.responses.append({"kind": "file", "status": 200, "file_path": file_path})

    return _FakeServer(), _FakeWriter()


async def _call_media(
    db: Any,
    path: str,
    qs: dict[str, list[str]] | None = None,
    method: str = "GET",
) -> dict[str, Any]:
    srv, writer = _make_fake_server(db)
    ctx = RequestContext(
        server=srv,  # type: ignore[arg-type]
        method=method,
        path=path,
        qs=qs or {},
        headers={},
        body_bytes=b"",
        writer=writer,  # type: ignore[arg-type]
        keep_alive=False,
    )
    handled = await handle_media_routes(ctx)
    assert handled is True
    assert srv.responses
    return srv.responses[-1]


class _TeenModeFixtureBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.lib_root = os.path.join(self._tmp.name, "library")
        os.makedirs(self.lib_root, exist_ok=True)
        self.db_path = os.path.join(self._tmp.name, "twitter.db")
        self.db = MediaDatabase(self.db_path, library_root=self.lib_root)
        self.hub = MultiSourceDatabaseHub()
        self.hub.register_db("twitter", self.db, library_root=self.lib_root)
        self.addCleanup(self.hub.close_all)
        self._build_dataset()

    def tearDown(self) -> None:
        pass

    def _touch_file(self, rel_path: str, content: bytes = b"\x89PNG\r\n\x1a\n") -> str:
        full = os.path.join(self.lib_root, rel_path.replace("/", os.sep))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(content)
        return full

    def _insert_creator(self, handle: str, display_name: str) -> int:
        conn = self.db._get_conn()
        cur = conn.execute(
            """
            INSERT INTO creators(source, handle, display_name, folder_rel_path, avatar_url)
            VALUES ('twitter', ?, ?, ?, '')
            """,
            (handle, display_name, handle),
        )
        conn.commit()
        return int(cur.lastrowid)

    def _insert_work(
        self,
        creator_id: int,
        work_id: str,
        *,
        rating: str | None,
        insert_summary: bool = True,
        title: str = "",
        author_handle: str = "",
        is_favorite: bool = False,
        tag_name: str | None = None,
        ai_tag_name: str | None = None,
        media_count: int = 1,
        has_audio: bool = False,
        published_at: int = 1_700_000_000,
    ) -> int:
        rel_img = f"c{creator_id}/{work_id}.png"
        self._touch_file(rel_img, b"img-" + work_id.encode("ascii"))
        extra: dict[str, Any] = {}
        if has_audio:
            rel_aud = f"c{creator_id}/{work_id}.mp3"
            self._touch_file(rel_aud, b"ID3audio")
            extra["audio"] = {"rel_path": rel_aud}

        conn = self.db._get_conn()
        tags_list = [tag_name] if tag_name else []
        cur = conn.execute(
            """
            INSERT INTO works(
                source, work_id, creator_id, author_handle, author_name,
                title, content_text, is_favorite, favorited_at,
                published_at, crawled_at, media_count, has_video,
                cover_rel_path, cover_type, cover_width, cover_height,
                cover_file_size, tags_json, extra_metadata_json, trashed_at
            ) VALUES (
                'twitter', ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, 0,
                ?, 'photo', 800, 600,
                100, ?, ?, 0
            )
            """,
            (
                work_id,
                creator_id,
                author_handle,
                author_handle,
                title or f"work-{work_id}",
                title or f"content-{work_id}",
                1 if is_favorite else 0,
                published_at if is_favorite else 0,
                published_at,
                published_at,
                media_count,
                rel_img,
                json.dumps(tags_list),
                json.dumps(extra),
            ),
        )
        wid = int(cur.lastrowid)
        for m_idx in range(media_count):
            m_rel = rel_img if m_idx == 0 else f"c{creator_id}/{work_id}_{m_idx}.png"
            if m_idx > 0:
                self._touch_file(m_rel, b"img-extra")
            conn.execute(
                """
                INSERT INTO media_files(
                    work_id, media_index, rel_path, media_type,
                    width, height, duration_ms, file_size, file_mtime
                ) VALUES (?, ?, ?, 'photo', 800, 600, 0, 100, ?)
                """,
                (wid, m_idx, m_rel, int(time.time())),
            )

        if insert_summary and rating is not None:
            conn.execute(
                "INSERT INTO work_ai_summary(work_id, rating_level, updated_at) VALUES (?, ?, ?)",
                (wid, rating, int(time.time())),
            )

        if tag_name:
            trow = conn.execute("SELECT id FROM tags WHERE name = ?", (tag_name,)).fetchone()
            if trow:
                tid = int(trow[0])
            else:
                tid = int(
                    conn.execute(
                        "INSERT INTO tags(name, translated_name, namespace) VALUES (?, ?, 'general')",
                        (tag_name, tag_name),
                    ).lastrowid
                )
            conn.execute("INSERT OR IGNORE INTO work_tags(work_id, tag_id) VALUES (?, ?)", (wid, tid))

        if ai_tag_name:
            conn.execute(
                """
                INSERT INTO ai_work_tags(work_id, tag_name, translated_name, namespace, tag_source, score, hit_pages, updated_at)
                VALUES (?, ?, ?, 'general', 'wd14', 0.9, 1, ?)
                """,
                (wid, ai_tag_name, ai_tag_name, int(time.time())),
            )

        self.db._sync_work_fts(conn, wid)
        self.db._refresh_creator_stats(conn, creator_id)
        conn.commit()
        return wid

    def _create_series(self, creator_id: int, title: str, work_ids: list[int]) -> int:
        now_ts = int(time.time())
        conn = self.db._get_conn()
        cur = conn.execute(
            """
            INSERT INTO work_series(source, creator_id, title, origin, is_locked, created_at, updated_at)
            VALUES ('twitter', ?, ?, 'manual', 1, ?, ?)
            """,
            (creator_id, title, now_ts, now_ts),
        )
        sid = int(cur.lastrowid)
        for idx, wid in enumerate(work_ids):
            conn.execute(
                "INSERT INTO work_series_items(series_id, work_id, sort_order, chapter_label, added_at) VALUES (?, ?, ?, ?, ?)",
                (sid, wid, idx, f"Ch{idx + 1}", now_ts),
            )
        conn.commit()
        return sid

    def _build_dataset(self) -> None:
        # 画师 1：混合（含全部 7 种分级状态 + 音频 + 收藏）
        self.c_mixed = self._insert_creator("mixed_artist", "Mixed Artist")
        # 画师 2：纯 R18/未打标（青少年模式下必须完全隐藏）
        self.c_nsfw_only = self._insert_creator("nsfw_only", "NSFW Only")
        # 画师 3：系列画师（含混合系列、单合规成员混合系列、纯 R18 系列）
        self.c_series = self._insert_creator("series_artist", "Series Artist")

        self.w_all_ages = self._insert_work(
            self.c_mixed, "w_all", rating="all_ages", is_favorite=True,
            tag_name="safe_flower", ai_tag_name="safe_ai_sky",
            has_audio=True, author_handle="safe_orphan", published_at=1_700_000_100,
        )
        self.w_r15 = self._insert_work(
            self.c_mixed, "w_r15", rating="r15", is_favorite=False,
            tag_name="mild_sunset", has_audio=True, published_at=1_700_000_200,
        )
        self.w_r18 = self._insert_work(
            self.c_mixed, "w_r18", rating="r18", is_favorite=True,
            tag_name="secret_nsfw_tag", ai_tag_name="secret_ai_tag",
            has_audio=True, author_handle="nsfw_orphan", published_at=1_700_000_300,
        )
        self.w_r18g = self._insert_work(
            self.c_mixed, "w_r18g", rating="r18g", is_favorite=True,
            tag_name="secret_g_tag", has_audio=True, published_at=1_700_000_400,
        )
        self.w_unrated = self._insert_work(
            self.c_mixed, "w_unrated", rating="unrated", is_favorite=True,
            tag_name="secret_unrated_tag", has_audio=True, published_at=1_700_000_500,
        )
        self.w_empty = self._insert_work(
            self.c_mixed, "w_empty", rating="", is_favorite=False,
            tag_name="secret_empty_tag", published_at=1_700_000_600,
        )
        self.w_no_row = self._insert_work(
            self.c_mixed, "w_norow", rating=None, insert_summary=False, is_favorite=True,
            tag_name="secret_norow_tag", published_at=1_700_000_700,
        )

        # 纯 NSFW 画师作品
        self.w_nsfw_c2 = self._insert_work(
            self.c_nsfw_only, "w_c2_r18", rating="r18", is_favorite=True,
            tag_name="only_nsfw_creator_tag", published_at=1_700_000_800,
        )

        # 混合系列：sort_order 0=r18(封面陷阱), 1=all_ages(2p), 2=r15(3p), 3=no_row(4p)
        self.ws_r18_head = self._insert_work(self.c_series, "s1_r18", rating="r18", media_count=1, published_at=1_700_001_000)
        self.ws_all_1 = self._insert_work(self.c_series, "s1_all", rating="all_ages", media_count=2, published_at=1_700_001_100)
        self.ws_r15_2 = self._insert_work(self.c_series, "s1_r15", rating="r15", media_count=3, published_at=1_700_001_200)
        self.ws_norow_3 = self._insert_work(self.c_series, "s1_norow", rating=None, insert_summary=False, media_count=4, published_at=1_700_001_300)
        self.sid_mixed = self._create_series(
            self.c_series,
            "Mixed Series",
            [self.ws_r18_head, self.ws_all_1, self.ws_r15_2, self.ws_norow_3],
        )

        # 仅 1 个合规成员的混合系列（青少年模式下应展平为单作品）
        self.ws2_r18 = self._insert_work(self.c_series, "s2_r18", rating="r18", media_count=1, published_at=1_700_002_000)
        self.ws2_all = self._insert_work(self.c_series, "s2_all", rating="all_ages", media_count=2, published_at=1_700_002_100)
        self.sid_single_safe = self._create_series(
            self.c_series,
            "Single Safe Series",
            [self.ws2_r18, self.ws2_all],
        )

        # 纯 R18/未打标系列（青少年模式下必须完全隐藏）
        self.ws3_r18 = self._insert_work(self.c_series, "s3_r18", rating="r18", media_count=1, published_at=1_700_003_000)
        self.ws3_unrated = self._insert_work(self.c_series, "s3_unrated", rating="unrated", media_count=1, published_at=1_700_003_100)
        self.sid_pure_nsfw = self._create_series(
            self.c_series,
            "Pure NSFW Series",
            [self.ws3_r18, self.ws3_unrated],
        )

        # 回收站样本：1 条 all_ages + 1 条 r18 + 1 条无 summary
        self.w_trash_safe = self._insert_work(self.c_mixed, "w_tr_safe", rating="all_ages", published_at=1_700_004_000)
        self.w_trash_r18 = self._insert_work(self.c_mixed, "w_tr_r18", rating="r18", published_at=1_700_004_100)
        self.w_trash_norow = self._insert_work(self.c_mixed, "w_tr_norow", rating=None, insert_summary=False, published_at=1_700_004_200)
        move_works_to_trash(
            self.db,
            [self.w_trash_safe, self.w_trash_r18, self.w_trash_norow],
            action_type="delete",
        )

        self.teen_allowed_set = frozenset(TEEN_MODE_ALLOWED_RATINGS)
        self.allowed_mixed_ids = {self.w_all_ages}
        self.blocked_mixed_ids = {self.w_r15, self.w_r18, self.w_r18g, self.w_unrated, self.w_empty, self.w_no_row}
        self.all_allowed_active_ids = {
            self.w_all_ages,
            self.ws_all_1,
            self.ws2_all,
        }
        self.unrated_mixed_ids = {self.w_unrated, self.w_empty, self.w_no_row}
        self.all_ages_r15_unrated_mixed_ids = {self.w_all_ages, self.w_r15} | self.unrated_mixed_ids
        self.r18_family_mixed_ids = {self.w_r18, self.w_r18g}


class TestTeenModeQueryFilters(_TeenModeFixtureBase):
    def test_works_stream_and_hydrate_whitelist(self) -> None:
        # None (全选 5 项) 模式下可见全部混合画师作品
        off_res = self.db.query_works_stream(creator_id=self.c_mixed, limit=100)
        self.assertEqual({it["id"] for it in off_res["items"]}, self.allowed_mixed_ids | self.blocked_mixed_ids)

        # 青少年模式收窄为仅 all_ages，严格排除 r15
        self.hub.set_allowed_ratings(self.teen_allowed_set)
        on_res = self.db.query_works_stream(creator_id=self.c_mixed, limit=100)
        self.assertEqual(on_res["total"], 1)
        self.assertEqual({it["id"] for it in on_res["items"]}, {self.w_all_ages})

        # 显式查询 rating:r15 / r18 / r18g / unrated 必须返回空
        for bad_q in ("rating:r15", "rating:r18", "rating:r18g", "rating:unrated", "#mild_sunset", "#secret_nsfw_tag"):
            with self.subTest(query=bad_q):
                r = self.db.query_works_stream(query=bad_q, limit=100)
                self.assertEqual(r["total"], 0)
                self.assertEqual(r["items"], [])
        self.assertEqual(self.db.query_works_stream(rating_level="r15")["total"], 0)
        self.assertEqual(self.db.query_works_stream(rating_level="r18")["total"], 0)

        # 全局收藏夹流仅返回 all_ages 收藏
        fav_res = self.db.query_works_stream(favorites_only=True, limit=100)
        self.assertEqual({it["id"] for it in fav_res["items"]}, {self.w_all_ages})

        # hydrate_works_by_ids 仅返回 all_ages
        hydrated = self.db.hydrate_works_by_ids(list(self.allowed_mixed_ids | self.blocked_mixed_ids))
        self.assertEqual(set(hydrated.keys()), {self.w_all_ages})

    def test_gallery_summary_favorites_creators_and_previews(self) -> None:
        self.hub.set_allowed_ratings(self.teen_allowed_set)

        # summary 与各分项计数严格一致（r15 已排除）
        summary = self.db.get_summary_counts()
        self.assertEqual(summary["creator_count"], 2)  # c_mixed + c_series，隐藏 c_nsfw_only
        self.assertEqual(summary["work_count"], len(self.all_allowed_active_ids))
        self.assertEqual(summary["favorite_count"], 1)
        self.assertEqual(self.db.get_favorite_works_count(), 1)
        self.assertEqual(self.db.get_favorite_works_count(source="twitter"), 1)
        self.assertEqual(summary["trash_count"], 1)

        # list_creators_tree 隐藏纯 NSFW 画师并修正计数
        tree = self.db.list_creators_tree()
        tree_ids = {c["id"] for c in tree["twitter"]}
        self.assertEqual(tree_ids, {self.c_mixed, self.c_series})
        by_id = {c["id"]: c for c in tree["twitter"]}
        self.assertEqual(by_id[self.c_mixed]["work_count"], 1)
        self.assertEqual(by_id[self.c_series]["work_count"], 2)

        # query_gallery_creators + attach_gallery_previews（普通画师与系列画师）
        gal = self.db.query_gallery_creators(fetch_previews=True, preview_limit=10)
        self.assertEqual(gal["total"], 2)
        gal_map = {c["id"]: c for c in gal["items"]}
        self.assertNotIn(self.c_nsfw_only, gal_map)
        self.assertEqual(
            {p["id"] for p in gal_map[self.c_mixed]["preview_works"]},
            {self.w_all_ages},
        )
        self.assertEqual(gal_map[self.c_mixed]["work_count"], 1)
        self.assertEqual(gal_map[self.c_series]["work_count"], 2)
        # 系列画师预览：混合系列仅剩 ws_all_1（r15 也被排除），两个系列各剩 1 个合规成员均展平
        series_previews = {p["id"]: p for p in gal_map[self.c_series]["preview_works"]}
        self.assertEqual(set(series_previews.keys()), {self.ws_all_1, self.ws2_all})
        self.assertNotIn("series_id", series_previews[self.ws_all_1])
        self.assertNotIn("series_id", series_previews[self.ws2_all])

        # query_creators_by_handles
        by_h = self.db.query_creators_by_handles(
            source="twitter",
            handles=["mixed_artist", "nsfw_only"],
            preview_limit=6,
        )
        self.assertIn("mixed_artist", by_h)
        self.assertNotIn("nsfw_only", by_h)
        self.assertEqual(by_h["mixed_artist"]["work_count"], 1)
        self.assertEqual(
            {p["id"] for p in by_h["mixed_artist"]["preview_works"]},
            {self.w_all_ages},
        )

        # get_creator_detail 与 /api/avatar 兜底头像
        self.assertIsNone(self.db.get_creator_detail(self.c_nsfw_only))
        mixed_det = self.db.get_creator_detail(self.c_mixed)
        assert mixed_det is not None
        self.assertEqual(mixed_det["work_count"], 1)
        # 最新合规图是 w_all，不是 published_at 更新的 w_r15/w_no_row/w_empty/w_unrated/w_r18
        self.assertTrue(str(mixed_det["fallback_avatar_media"]).endswith("w_all.png"))
        ava_nsfw = asyncio.run(_call_media(self.hub, f"/api/avatar/{self.c_nsfw_only}", {"source": ["twitter"]}))
        self.assertEqual(ava_nsfw["status"], 404)

    def test_detail_series_trash_and_search_suggestions(self) -> None:
        self.hub.set_allowed_ratings(self.teen_allowed_set)

        # get_work_detail
        self.assertIsNotNone(self.db.get_work_detail(self.w_all_ages))
        for bad_wid in self.blocked_mixed_ids:
            self.assertIsNone(self.db.get_work_detail(bad_wid))

        # series_queries（r15 已被排除，混合系列仅剩 ws_all_1）
        summaries = list_folder_series_summary(self.db, self.c_series)
        s_map = {s["id"]: s for s in summaries}
        self.assertEqual(set(s_map.keys()), {self.sid_mixed, self.sid_single_safe})
        self.assertEqual(s_map[self.sid_mixed]["work_ids"], [self.ws_all_1])
        self.assertEqual(s_map[self.sid_mixed]["work_count"], 1)
        self.assertEqual(s_map[self.sid_single_safe]["work_ids"], [self.ws2_all])

        self.assertIsNone(get_series_detail(self.db, self.sid_pure_nsfw))
        det_mixed = get_series_detail(self.db, self.sid_mixed)
        assert det_mixed is not None
        self.assertEqual([m["work_row_id"] for m in det_mixed["members"]], [self.ws_all_1])
        self.assertEqual(det_mixed["work_count"], 1)
        self.assertEqual(det_mixed["total_pages"], 2)
        self.assertEqual(get_series_work_ids(self.db, self.sid_mixed), [self.ws_all_1])
        ws_info = get_work_series_info(self.db, self.ws_all_1)
        assert ws_info is not None
        self.assertEqual(ws_info["work_count"], 1)

        # trash_ops
        self.assertEqual(count_trash_items(self.db), 1)
        tr = list_trash_items(self.db)
        self.assertEqual(tr["total"], 1)
        self.assertEqual([it["id"] for it in tr["items"]], [self.w_trash_safe])

        # queries_search: creators / orphan author_handles / tags / ai_work_tags
        sug_safe = self.db.query_search_suggestions("safe")
        self.assertIn("safe_flower", {t["name"] for t in sug_safe["tags"]})
        self.assertIn("safe_ai_sky", {t["name"] for t in sug_safe["tags"]})
        self.assertIn("safe_orphan", {c["handle"] for c in sug_safe["creators"]})

        sug_mild = self.db.query_search_suggestions("mild")
        self.assertEqual(sug_mild["tags"], [])
        sug_secret = self.db.query_search_suggestions("secret")
        self.assertEqual(sug_secret["tags"], [])
        sug_nsfw_creator = self.db.query_search_suggestions("nsfw")
        self.assertEqual(sug_nsfw_creator["creators"], [])
        self.assertEqual(sug_nsfw_creator["tags"], [])

    def test_unrated_subset_retains_missing_summary_rows(self) -> None:
        # 1) all_ages + r15 + unrated（不含 r18/r18g）：必须保留无 summary 行 / "" / "unrated"
        self.hub.set_allowed_ratings(frozenset({"all_ages", "r15", "unrated"}))

        stream = self.db.query_works_stream(creator_id=self.c_mixed, limit=100)
        self.assertEqual({it["id"] for it in stream["items"]}, self.all_ages_r15_unrated_mixed_ids)
        self.assertEqual(stream["total"], len(self.all_ages_r15_unrated_mixed_ids))

        # 折叠流（混合系列应含 ws_all_1, ws_r15_2, ws_norow_3 -> 3 话 9p；纯 NSFW 系列仍含 ws3_unrated -> 1 话展平）
        s_stream = self.db.query_works_stream(creator_id=self.c_series, limit=100)
        s_by_id = {it["id"]: it for it in s_stream["items"]}
        self.assertEqual(set(s_by_id.keys()), {self.ws_all_1, self.ws2_all, self.ws3_unrated})
        self.assertEqual(s_by_id[self.ws_all_1]["series_work_count"], 3)
        self.assertEqual(s_by_id[self.ws_all_1]["media_count"], 9)
        self.assertNotIn("series_id", s_by_id[self.ws2_all])
        self.assertNotIn("series_id", s_by_id[self.ws3_unrated])

        # hydrate_works_by_ids
        hyd = self.db.hydrate_works_by_ids(list(self.allowed_mixed_ids | self.blocked_mixed_ids))
        self.assertEqual(set(hyd.keys()), self.all_ages_r15_unrated_mixed_ids)

        # summary / tree / gallery / creators_by_handles / creator_detail / cover_prober
        summary = self.db.get_summary_counts()
        self.assertEqual(summary["creator_count"], 2)  # c_mixed + c_series（c_nsfw_only 只有 r18）
        self.assertEqual(summary["work_count"], 10)  # 5(mixed) + 3(mixed_series) + 1(single_safe) + 1(pure_nsfw:ws3_unrated)
        self.assertEqual(summary["trash_count"], 2)  # w_trash_safe + w_trash_norow
        self.assertEqual(summary["favorite_count"], 3)  # w_all + w_unrated + w_no_row

        tree = self.db.list_creators_tree()
        self.assertEqual({c["id"] for c in tree["twitter"]}, {self.c_mixed, self.c_series})
        tree_map = {c["id"]: c for c in tree["twitter"]}
        self.assertEqual(tree_map[self.c_mixed]["work_count"], 5)
        self.assertEqual(tree_map[self.c_series]["work_count"], 5)

        gal = self.db.query_gallery_creators(fetch_previews=True, preview_limit=10)
        self.assertEqual(gal["total"], 2)
        gal_map = {c["id"]: c for c in gal["items"]}
        self.assertEqual(
            {p["id"] for p in gal_map[self.c_mixed]["preview_works"]},
            self.all_ages_r15_unrated_mixed_ids,
        )
        self.assertEqual(
            {p["id"] for p in gal_map[self.c_series]["preview_works"]},
            {self.ws_all_1, self.ws2_all, self.ws3_unrated},
        )
        by_h = self.db.query_creators_by_handles(source="twitter", handles=["mixed_artist", "nsfw_only"])
        self.assertEqual(by_h["mixed_artist"]["work_count"], 5)
        self.assertNotIn("nsfw_only", by_h)

        mixed_det = self.db.get_creator_detail(self.c_mixed)
        assert mixed_det is not None
        self.assertEqual(mixed_det["work_count"], 5)
        self.assertTrue(str(mixed_det["fallback_avatar_media"]).endswith("w_norow.png"))
        self.assertIsNone(self.db.get_creator_detail(self.c_nsfw_only))

        # get_work_detail & cover_prober
        for ok_wid in self.all_ages_r15_unrated_mixed_ids:
            self.assertIsNotNone(self.db.get_work_detail(ok_wid))
        for bad_wid in self.r18_family_mixed_ids:
            self.assertIsNone(self.db.get_work_detail(bad_wid))

        # cover_prober _ensure_works_covers_probed 不应误杀无 summary 行
        conn = self.db._get_conn()
        conn.execute("UPDATE media_files SET width = 0, height = 0 WHERE work_id IN (?, ?)", (self.w_no_row, self.w_r18))
        conn.commit()
        real_probe = mock.MagicMock(
            return_value=mock.MagicMock(media_type="photo", width=320, height=240, duration_ms=0, bitrate=0)
        )
        with mock.patch("core.db.cover_prober.probe_media_file", real_probe):
            probed = self.db._ensure_works_covers_probed([self.w_no_row, self.w_r18])
        self.assertIn(self.w_no_row, probed)
        self.assertNotIn(self.w_r18, probed)

        # queries_search
        sug_norow = self.db.query_search_suggestions("secret_norow")
        self.assertIn("secret_norow_tag", {t["name"] for t in sug_norow["tags"]})
        sug_unrated = self.db.query_search_suggestions("secret_unrated")
        self.assertIn("secret_unrated_tag", {t["name"] for t in sug_unrated["tags"]})
        sug_empty = self.db.query_search_suggestions("secret_empty")
        self.assertIn("secret_empty_tag", {t["name"] for t in sug_empty["tags"]})
        sug_nsfw = self.db.query_search_suggestions("secret_nsfw")
        self.assertEqual(sug_nsfw["tags"], [])
        self.assertEqual(self.db.query_search_suggestions("nsfw_only")["creators"], [])

        # series_queries
        self.assertEqual(
            get_series_work_ids(self.db, self.sid_mixed),
            [self.ws_all_1, self.ws_r15_2, self.ws_norow_3],
        )
        self.assertEqual(get_series_work_ids(self.db, self.sid_pure_nsfw), [self.ws3_unrated])
        s_det = get_series_detail(self.db, self.sid_mixed)
        assert s_det is not None
        self.assertEqual(s_det["total_pages"], 9)
        self.assertEqual(get_work_series_info(self.db, self.ws_norow_3)["work_count"], 3)
        s_sum = {s["id"]: s for s in list_folder_series_summary(self.db, self.c_series)}
        self.assertEqual(set(s_sum.keys()), {self.sid_mixed, self.sid_single_safe, self.sid_pure_nsfw})

        # trash_ops
        self.assertEqual(count_trash_items(self.db), 2)
        self.assertEqual(
            {it["id"] for it in list_trash_items(self.db)["items"]},
            {self.w_trash_safe, self.w_trash_norow},
        )

        # /api/media/ 直链放行无 summary 行/空分级/unrated，严格拦截 r18/r18g
        for ok_wid in self.unrated_mixed_ids:
            self.assertEqual(
                asyncio.run(_call_media(self.hub, f"/api/media/{ok_wid}/0", {"source": ["twitter"]}))["status"],
                200,
            )
        for bad_wid in self.r18_family_mixed_ids:
            self.assertEqual(
                asyncio.run(_call_media(self.hub, f"/api/media/{bad_wid}/0", {"source": ["twitter"]}))["status"],
                404,
            )

        # 2) 仅 unrated 子集
        self.hub.set_allowed_ratings(frozenset({"unrated"}))
        only_u = self.db.query_works_stream(creator_id=self.c_mixed, limit=100)
        self.assertEqual({it["id"] for it in only_u["items"]}, self.unrated_mixed_ids)
        self.assertEqual(self.db.get_summary_counts()["work_count"], 5)  # 3(mixed) + ws_norow_3 + ws3_unrated
        self.assertEqual(self.db.get_summary_counts()["trash_count"], 1)  # w_trash_norow
        self.assertEqual(
            {c["id"] for c in self.db.query_gallery_creators(fetch_previews=True)["items"]},
            {self.c_mixed, self.c_series},
        )
        self.assertEqual(
            asyncio.run(_call_media(self.hub, f"/api/media/{self.w_no_row}/0", {"source": ["twitter"]}))["status"],
            200,
        )
        self.assertEqual(
            asyncio.run(_call_media(self.hub, f"/api/media/{self.w_all_ages}/0", {"source": ["twitter"]}))["status"],
            404,
        )

    def test_custom_rated_subset_without_unrated(self) -> None:
        self.hub.set_allowed_ratings(frozenset({"r18", "r18g"}))

        stream = self.db.query_works_stream(creator_id=self.c_mixed, limit=100)
        self.assertEqual({it["id"] for it in stream["items"]}, self.r18_family_mixed_ids)

        summary = self.db.get_summary_counts()
        self.assertEqual(summary["creator_count"], 3)  # c_mixed + c_nsfw_only + c_series
        self.assertEqual(summary["work_count"], 6)  # w_r18, w_r18g, w_c2_r18, ws_r18_head, ws2_r18, ws3_r18
        self.assertEqual(summary["trash_count"], 1)  # w_trash_r18

        self.assertIsNotNone(self.db.get_work_detail(self.w_r18))
        self.assertIsNotNone(self.db.get_work_detail(self.w_r18g))
        for bad_wid in ({self.w_all_ages, self.w_r15} | self.unrated_mixed_ids):
            self.assertIsNone(self.db.get_work_detail(bad_wid))

        gal = self.db.query_gallery_creators(fetch_previews=True, preview_limit=10)
        self.assertEqual(gal["total"], 3)
        gal_map = {c["id"]: c for c in gal["items"]}
        self.assertEqual({p["id"] for p in gal_map[self.c_mixed]["preview_works"]}, self.r18_family_mixed_ids)
        self.assertIn(self.c_nsfw_only, gal_map)

    def test_empty_allowed_ratings_returns_zero_everywhere(self) -> None:
        self.hub.set_allowed_ratings(frozenset())

        self.assertEqual(self.db.query_works_stream(limit=100)["total"], 0)
        self.assertEqual(self.db.query_works_stream(creator_id=self.c_series, limit=100)["items"], [])
        self.assertEqual(self.db.hydrate_works_by_ids([self.w_all_ages, self.w_r18, self.w_no_row]), {})

        summary = self.db.get_summary_counts()
        self.assertEqual(summary["creator_count"], 0)
        self.assertEqual(summary["work_count"], 0)
        self.assertEqual(summary["favorite_count"], 0)
        self.assertEqual(summary["trash_count"], 0)
        self.assertEqual(summary["tag_count"], 0)
        self.assertEqual(self.db.get_favorite_works_count(), 0)
        self.assertEqual(self.db.list_creators_tree(), {})
        self.assertIsNone(self.db.get_creator_detail(self.c_mixed))
        self.assertEqual(self.db.query_gallery_creators(fetch_previews=True)["total"], 0)
        self.assertEqual(self.db.query_creators_by_handles(source="twitter", handles=["mixed_artist"]), {})
        self.assertIsNone(self.db.get_work_detail(self.w_all_ages))
        self.assertEqual(self.db.query_search_suggestions("safe"), {"creators": [], "tags": []})
        self.assertEqual(list_folder_series_summary(self.db, self.c_series), [])
        self.assertIsNone(get_series_detail(self.db, self.sid_mixed))
        self.assertEqual(get_series_work_ids(self.db, self.sid_mixed), [])
        self.assertEqual(count_trash_items(self.db), 0)
        self.assertEqual(list_trash_items(self.db)["items"], [])
        self.assertEqual(
            asyncio.run(_call_media(self.hub, f"/api/media/{self.w_all_ages}/0", {"source": ["twitter"]}))["status"],
            404,
        )
        self.assertEqual(
            asyncio.run(_call_media(self.hub, f"/api/thumb/{self.w_all_ages}/0", {"source": ["twitter"]}))["status"],
            404,
        )
        self.assertEqual(
            asyncio.run(_call_media(self.hub, f"/api/audio/{self.w_all_ages}", {"source": ["twitter"]}))["status"],
            404,
        )


class TestTeenModeFaultInjection(_TeenModeFixtureBase):
    def test_fault_injection_cache_warmup_bypass_blocked(self) -> None:
        # 1. None (全选 5 项) 时预热全部 7 种分级作品的媒体路径缓存
        for wid in (self.w_all_ages, *self.blocked_mixed_ids):
            self.assertIsNotNone(self.hub.resolve_media_path_by_work(wid, 0, source="twitter"))
        self.assertGreaterEqual(len(self.db._media_path_cache), 7)

        # 2. 切换为 {"all_ages", "unrated"} -> 拦截 r18/r18g/r15，放行无摘要行/""/unrated/all_ages
        self.hub.set_allowed_ratings(frozenset({"all_ages", "unrated"}))
        for bad_wid in (self.w_r15, self.w_r18, self.w_r18g):
            self.assertIsNone(self.hub.resolve_media_path_by_work(bad_wid, 0, source="twitter"))
            self.assertEqual(
                asyncio.run(_call_media(self.hub, f"/api/media/{bad_wid}/0", {"source": ["twitter"]}))["status"],
                404,
            )
        for ok_wid in ({self.w_all_ages} | self.unrated_mixed_ids):
            self.assertEqual(
                asyncio.run(_call_media(self.hub, f"/api/media/{ok_wid}/0", {"source": ["twitter"]}))["status"],
                200,
            )

        # 3. 切换为 {"all_ages"} -> 全部非 all_ages（含 r15 与无摘要行）直链与路径解析必须返回 404 / None
        self.hub.set_allowed_ratings(self.teen_allowed_set)
        for bad_wid in self.blocked_mixed_ids:
            with self.subTest(blocked_wid=bad_wid):
                self.assertIsNone(self.hub.resolve_media_path_by_work(bad_wid, 0, source="twitter"))
                self.assertIsNone(self.hub.resolve_audio_path_by_work(bad_wid, source="twitter"))
                self.assertEqual(
                    asyncio.run(_call_media(self.hub, f"/api/thumb/{bad_wid}/0", {"source": ["twitter"]}))["status"],
                    404,
                )
                self.assertEqual(
                    asyncio.run(_call_media(self.hub, f"/api/media/{bad_wid}/0", {"source": ["twitter"]}))["status"],
                    404,
                )
                self.assertEqual(
                    asyncio.run(_call_media(self.hub, f"/api/audio/{bad_wid}", {"source": ["twitter"]}))["status"],
                    404,
                )

        # 4. all_ages 仍可正常访问，且二次命中 _media_path_cache 零 DB 查询
        self.assertEqual(
            asyncio.run(_call_media(self.hub, f"/api/thumb/{self.w_all_ages}/0", {"source": ["twitter"]}))["status"],
            200,
        )
        self.assertEqual(
            asyncio.run(_call_media(self.hub, f"/api/media/{self.w_all_ages}/0", {"source": ["twitter"]}))["status"],
            200,
        )
        self.assertEqual(
            asyncio.run(_call_media(self.hub, f"/api/audio/{self.w_all_ages}", {"source": ["twitter"]}))["status"],
            200,
        )
        with mock.patch.object(self.db, "_get_conn", side_effect=AssertionError("cache hit must not touch DB")):
            hit = self.hub.resolve_media_path_by_work(self.w_all_ages, 0, source="twitter")
            self.assertIsNotNone(hit)

        # 5. 切回 None -> 全部恢复
        self.hub.set_allowed_ratings(None)
        for wid in (self.w_all_ages, *self.blocked_mixed_ids):
            self.assertEqual(
                asyncio.run(_call_media(self.hub, f"/api/media/{wid}/0", {"source": ["twitter"]}))["status"],
                200,
            )

    def test_fault_injection_toggle_round_trip_no_stale_cache(self) -> None:
        sum_off_1 = self.db.get_summary_counts()
        self.assertEqual(sum_off_1["creator_count"], 3)
        self.assertEqual(sum_off_1["trash_count"], 3)
        self.assertIsNotNone(self.db.resolve_media_path_by_work(self.w_r18, 0))

        self.hub.set_allowed_ratings(frozenset({"all_ages", "unrated"}))
        sum_u = self.db.get_summary_counts()
        self.assertEqual(sum_u["creator_count"], 2)
        self.assertEqual(sum_u["work_count"], 8)
        self.assertEqual(sum_u["trash_count"], 2)
        self.assertIsNone(self.db.resolve_media_path_by_work(self.w_r18, 0))
        self.assertIsNotNone(self.db.resolve_media_path_by_work(self.w_no_row, 0))

        self.hub.set_allowed_ratings(self.teen_allowed_set)
        sum_on = self.db.get_summary_counts()
        self.assertEqual(sum_on["creator_count"], 2)
        self.assertEqual(sum_on["work_count"], 3)
        self.assertEqual(sum_on["trash_count"], 1)
        self.assertIsNone(self.db.resolve_media_path_by_work(self.w_r15, 0))
        self.assertIsNone(self.db.resolve_media_path_by_work(self.w_no_row, 0))

        self.hub.set_allowed_ratings(None)
        sum_off_2 = self.db.get_summary_counts()
        self.assertEqual(sum_off_2["creator_count"], sum_off_1["creator_count"])
        self.assertEqual(sum_off_2["work_count"], sum_off_1["work_count"])
        self.assertEqual(sum_off_2["trash_count"], sum_off_1["trash_count"])
        self.assertEqual(sum_off_2["favorite_count"], sum_off_1["favorite_count"])
        self.assertIsNotNone(self.db.resolve_media_path_by_work(self.w_r18, 0))

    def test_fault_injection_mixed_folded_series_and_pure_nsfw_series(self) -> None:
        # 1) all_ages + r15 折叠系列：sort_order=0 的 r18 封面被剔除，封面改为 ws_all_1，成员数=2，页数=5
        self.hub.set_allowed_ratings(frozenset({"all_ages", "r15"}))
        stream = self.db.query_works_stream(creator_id=self.c_series, limit=100)
        self.assertEqual(stream["total"], 2)
        by_id = {it["id"]: it for it in stream["items"]}

        self.assertIn(self.ws_all_1, by_id)
        self.assertEqual(by_id[self.ws_all_1]["series_id"], self.sid_mixed)
        self.assertEqual(by_id[self.ws_all_1]["series_work_count"], 2)
        self.assertEqual(by_id[self.ws_all_1]["media_count"], 5)

        # 单合规成员混合系列：展平为单作品 ws2_all
        self.assertIn(self.ws2_all, by_id)
        self.assertNotIn("series_id", by_id[self.ws2_all])

        # 纯 R18/未打标系列完全消失
        self.assertNotIn(self.ws3_r18, by_id)
        self.assertNotIn(self.ws3_unrated, by_id)
        self.assertNotIn(self.ws_r18_head, by_id)
        self.assertNotIn(self.ws_norow_3, by_id)

        # 2) 收窄为仅 all_ages：混合系列仅剩 ws_all_1 亦展平为单作品
        self.hub.set_allowed_ratings(self.teen_allowed_set)
        teen_stream = self.db.query_works_stream(creator_id=self.c_series, limit=100)
        self.assertEqual(teen_stream["total"], 2)
        teen_by_id = {it["id"]: it for it in teen_stream["items"]}
        self.assertEqual(set(teen_by_id.keys()), {self.ws_all_1, self.ws2_all})
        self.assertNotIn("series_id", teen_by_id[self.ws_all_1])
        self.assertNotIn("series_id", teen_by_id[self.ws2_all])

    def test_fault_injection_concurrent_toggle_does_not_cache_disallowed(self) -> None:
        # 模拟 resolve_media_path_by_work 在 DB 查询返回后、写缓存前发生 set_allowed_ratings({"all_ages"})
        real_join = self.db._join_library_path

        def _flip_during_join(rel: str) -> str:
            res = real_join(rel)
            if "w_r18.png" in rel:
                self.db.set_allowed_ratings(self.teen_allowed_set)
            return res

        with mock.patch.object(self.db, "_join_library_path", side_effect=_flip_during_join):
            self.db.resolve_media_path_by_work(self.w_r18, 0)

        self.assertNotIn((self.w_r18, 0), self.db._media_path_cache)
        self.assertIsNone(self.db.resolve_media_path_by_work(self.w_r18, 0))

    def test_fault_injection_thumb_encode_toctou_returns_404(self) -> None:
        srv, writer = _make_fake_server(self.hub)

        async def _flip_during_thumb(*args: Any, **kwargs: Any) -> bytes:
            self.hub.set_allowed_ratings(self.teen_allowed_set)
            return b"RIFFshouldNotLeak"

        srv.thumbs.ensure_thumbnail_bytes = _flip_during_thumb  # type: ignore[method-assign]
        ctx = RequestContext(
            server=srv,  # type: ignore[arg-type]
            method="GET",
            path=f"/api/thumb/{self.w_r18}/0",
            qs={"source": ["twitter"]},
            headers={},
            body_bytes=b"",
            writer=writer,  # type: ignore[arg-type]
            keep_alive=False,
        )
        asyncio.run(handle_media_routes(ctx))
        self.assertEqual(srv.responses[-1]["status"], 404)


class TestTeenModeQueryPlanAndZeroOverhead(_TeenModeFixtureBase):
    def _trace_sql(self, fn) -> list[str]:
        conn = self.db._get_conn()
        captured: list[str] = []
        conn.set_trace_callback(captured.append)
        try:
            fn()
        finally:
            conn.set_trace_callback(None)
        return captured

    def test_all_ratings_none_has_zero_filter_sql_clauses(self) -> None:
        self.hub.set_allowed_ratings(None)
        sqls = self._trace_sql(lambda: (
            self.db.query_works_stream(limit=100),
            self.db.get_summary_counts(),
        ))
        self.assertTrue(sqls)
        for sql in sqls:
            self.assertNotIn("was_rf", sql)
            self.assertNotIn("was_tm", sql)
            self.assertNotIn(TEEN_MODE_ALLOWED_SQL, sql)

    def test_explain_query_plan_rated_subset_uses_covering_index(self) -> None:
        conn = self.db._get_conn()
        self.hub.set_allowed_ratings(self.teen_allowed_set)

        # 1. query_works_stream (不含 unrated -> COVERING INDEX idx_work_ai_summary_rating_work)
        stream_sqls = [
            s for s in self._trace_sql(lambda: self.db.query_works_stream(limit=100))
            if "FROM works w" in s and TEEN_MODE_ALLOWED_SQL in s and "SELECT" in s
        ]
        self.assertTrue(stream_sqls)
        stream_main = max(stream_sqls, key=len)
        stream_plan = [str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + stream_main).fetchall()]
        self.assertTrue(
            any(("was_rf" in p or "was " in p) and "COVERING INDEX idx_work_ai_summary_rating_work" in p for p in stream_plan),
            f"Expected covering index on work_ai_summary in stream plan: {stream_plan}",
        )
        self.assertFalse(
            any(p.startswith("SCAN was_rf") or p.startswith("SCAN work_ai_summary") for p in stream_plan),
            f"Unexpected full table scan on work_ai_summary in stream plan: {stream_plan}",
        )

        # 2. get_summary_counts (不含 unrated -> COVERING INDEX idx_work_ai_summary_rating_work)
        self.db._invalidate_summary_cache()
        summary_sqls = [
            s for s in self._trace_sql(lambda: self.db.get_summary_counts())
            if "WITH ranked AS" in s and TEEN_MODE_ALLOWED_SQL in s
        ]
        self.assertTrue(summary_sqls)
        summary_plan = [str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + summary_sqls[0]).fetchall()]
        self.assertTrue(
            any("was_rf" in p and "COVERING INDEX idx_work_ai_summary_rating_work" in p for p in summary_plan),
            f"Expected covering index on was_rf in summary plan: {summary_plan}",
        )
        self.assertFalse(
            any(p.startswith("SCAN was_rf") or p.startswith("SCAN work_ai_summary") for p in summary_plan),
            f"Unexpected full table scan on work_ai_summary in summary plan: {summary_plan}",
        )

    def test_explain_query_plan_unrated_subset_no_full_scan(self) -> None:
        conn = self.db._get_conn()
        self.hub.set_allowed_ratings(frozenset({"all_ages", "r15", "unrated"}))

        # 1. query_works_stream (含 unrated -> NOT EXISTS 主键探查，无 SCAN work_ai_summary)
        stream_sqls = [
            s for s in self._trace_sql(lambda: self.db.query_works_stream(limit=100))
            if "FROM works w" in s and "NOT EXISTS" in s and "was_rf" in s
        ]
        self.assertTrue(stream_sqls)
        stream_main = max(stream_sqls, key=len)
        stream_plan = [str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + stream_main).fetchall()]
        self.assertTrue(
            any("was_rf" in p and "SEARCH" in p for p in stream_plan),
            f"Expected indexed/PK probe on was_rf in unrated stream plan: {stream_plan}",
        )
        self.assertFalse(
            any("SCAN was_rf" in p or "SCAN work_ai_summary" in p for p in stream_plan),
            f"Unexpected full table scan on work_ai_summary in unrated stream plan: {stream_plan}",
        )

        # 2. get_summary_counts (含 unrated -> NOT EXISTS 主键探查，无 SCAN work_ai_summary)
        self.db._invalidate_summary_cache()
        summary_sqls = [
            s for s in self._trace_sql(lambda: self.db.get_summary_counts())
            if "WITH ranked AS" in s and "NOT EXISTS" in s and "was_rf" in s
        ]
        self.assertTrue(summary_sqls)
        summary_plan = [str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + summary_sqls[0]).fetchall()]
        self.assertTrue(
            any("was_rf" in p and "SEARCH" in p for p in summary_plan),
            f"Expected indexed/PK probe on was_rf in unrated summary plan: {summary_plan}",
        )
        self.assertFalse(
            any("SCAN was_rf" in p or "SCAN work_ai_summary" in p for p in summary_plan),
            f"Unexpected full table scan on work_ai_summary in unrated summary plan: {summary_plan}",
        )


class TestBootstrapSnapshotTeenModeGuard(unittest.TestCase):
    def _make_bootstrap_server(self, snapshot: dict[str, Any], live_snap: dict[str, Any]):
        class _FakePM:
            plugins_root = "/tmp/plugins"

            def list_plugins(self, probe_env: bool = False) -> list[Any]:
                return []

        class _FakeUpdater:
            def get_status(self) -> dict[str, Any]:
                return {}

        class _FakeWriter:
            def is_closing(self) -> bool:
                return False

            transport = None

        class _FakeServer:
            ws_url = "ws://127.0.0.1:0"
            scan_state: dict[str, Any] = {"scanning": False}
            _cached_cache_stats: dict[str, Any] = {}
            _bootstrap_live_ready = False
            _snapshot_refresh_task = None
            plugin_manager = _FakePM()
            updater = _FakeUpdater()

            def __init__(self) -> None:
                self.settings: dict[str, Any] = {}
                self._bootstrap_snapshot = snapshot
                self.live_called = False
                self.responses: list[dict[str, Any]] = []

            def get_source_meta(self) -> dict[str, Any]:
                return {}

            async def _build_live_bootstrap_data(self, gallery_sort_by: str) -> dict[str, Any]:
                self.live_called = True
                return live_snap

            async def _refresh_live_snapshot_and_broadcast(self, gallery_sort_by: str) -> None:
                pass

            async def _send_json(self, writer: Any, payload: Any, **kwargs: Any) -> None:
                self.responses.append(payload)

        return _FakeServer(), _FakeWriter()

    def _call_bootstrap(self, prefs: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        unfiltered = {
            "version": 1,
            "gallery_sort_by": "works_desc",
            "summary": {"work_count": 99},
            "creators_tree": {"twitter": [{"id": 1}]},
            "initial_gallery": {"sort_by": "works_desc", "items": [{"id": 1}], "total": 1},
        }
        filtered = {
            "version": 1,
            "gallery_sort_by": "works_desc",
            "summary": {"work_count": 3},
            "creators_tree": {},
            "initial_gallery": {"sort_by": "works_desc", "items": [], "total": 0},
        }
        srv, writer = self._make_bootstrap_server(unfiltered, filtered)
        fake_settings = {"preferences": prefs, "ui_state": {"gallery_sort_by": "works_desc"}}
        ctx = RequestContext(
            server=srv,  # type: ignore[arg-type]
            method="GET",
            path="/api/bootstrap",
            qs={},
            headers={},
            body_bytes=b"",
            writer=writer,  # type: ignore[arg-type]
            keep_alive=False,
        )

        async def _run() -> bool:
            with (
                mock.patch("core.routes.library.load_app_settings", return_value=fake_settings),
                mock.patch("core.routes.library.reconcile_autostart_setting", side_effect=lambda s: s),
            ):
                handled = await handle_library_routes(ctx)
                # 清理可能创建的后台快照刷新任务，避免 Event loop 关闭警告
                if srv._snapshot_refresh_task is not None:
                    srv._snapshot_refresh_task.cancel()
                    try:
                        await srv._snapshot_refresh_task
                    except asyncio.CancelledError:
                        pass
                return handled

        handled = asyncio.run(_run())
        self.assertTrue(handled)
        return srv.responses[-1], srv.live_called

    def test_bootstrap_skips_unfiltered_snapshot_when_teen_mode_enabled(self) -> None:
        resp, live_called = self._call_bootstrap({"teen_mode": True})
        self.assertTrue(live_called)
        self.assertFalse(resp["from_snapshot"])
        self.assertEqual(resp["summary"]["work_count"], 3)

    def test_bootstrap_skips_unfiltered_snapshot_when_content_filter_subset(self) -> None:
        resp, live_called = self._call_bootstrap(
            {"teen_mode": False, "content_filter_ratings": ["all_ages", "r15"]}
        )
        self.assertTrue(live_called)
        self.assertFalse(resp["from_snapshot"])
        self.assertEqual(resp["summary"]["work_count"], 3)

    def test_bootstrap_uses_snapshot_when_filter_inactive(self) -> None:
        resp, live_called = self._call_bootstrap(
            {
                "teen_mode": False,
                "content_filter_ratings": ["all_ages", "r15", "r18", "r18g", "unrated"],
            }
        )
        self.assertFalse(live_called)
        self.assertTrue(resp["from_snapshot"])
        self.assertEqual(resp["summary"]["work_count"], 99)


if __name__ == "__main__":
    unittest.main()
