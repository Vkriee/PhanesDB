"""搜索结果「作品 / 图集」work_kind 筛选与跨库剪枝离线单测 (tests/test_search_work_kind.py)。"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.db import MediaDatabase, MultiSourceDatabaseHub
from core.db.capabilities import (
    SourceCapabilities,
    db_matches_work_kind,
    filter_sources_by_work_kind,
    normalize_work_kind,
    matches_work_kind,
)
from core.server import PhanesDBCoreServer


def _seed_work(
    db: MediaDatabase,
    *,
    source: str,
    creator_handle: str,
    creator_name: str,
    work_id: str,
    title: str,
    published_at: int,
    is_favorite: bool = False,
    cover_rel_path: str = "",
) -> tuple[int, int]:
    """向指定 DB 写入一条带非空封面的最小可用作品记录，返回 (creator_id, work_row_id)。"""
    conn = db._get_conn()
    cur = conn.execute(
        """
        INSERT INTO creators (source, handle, display_name, folder_rel_path)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(source, handle) DO UPDATE SET display_name = excluded.display_name
        """,
        (source, creator_handle, creator_name, creator_handle),
    )
    row = conn.execute(
        "SELECT id FROM creators WHERE source = ? AND handle = ?",
        (source, creator_handle),
    ).fetchone()
    creator_id = int(row["id"])
    rel = cover_rel_path or f"{creator_handle}/{work_id}.jpg"
    wcur = conn.execute(
        """
        INSERT INTO works (
            source, work_id, creator_id, title, content_text,
            is_favorite, favorited_at, published_at, crawled_at,
            media_count, cover_rel_path, cover_type, cover_width, cover_height,
            tags_json, author_handle, author_name, like_count
        )
        VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, 1, ?, 'image', 800, 1200, '[]', ?, ?, ?)
        """,
        (
            source,
            work_id,
            creator_id,
            title,
            1 if is_favorite else 0,
            published_at if is_favorite else 0,
            published_at,
            published_at,
            rel,
            creator_handle,
            creator_name,
            10,
        ),
    )
    conn.commit()
    _ = cur
    return creator_id, int(wcur.lastrowid)


class SearchWorkKindTestSuite(unittest.TestCase):
    def test_01_normalize_and_matches_work_kind(self):
        self.assertEqual(normalize_work_kind(None), "all")
        self.assertEqual(normalize_work_kind(""), "all")
        self.assertEqual(normalize_work_kind("  ALL "), "all")
        self.assertEqual(normalize_work_kind("Works"), "works")
        self.assertEqual(normalize_work_kind("galleries"), "galleries")
        self.assertEqual(normalize_work_kind("unknown_value"), "all")
        self.assertEqual(normalize_work_kind("gallery"), "all")

        # 真实 manifest 能力判定（ehentai/jmcomic 为 work_as_folder=True；twitter/pixiv 为 False）
        self.assertTrue(matches_work_kind("twitter", "all"))
        self.assertTrue(matches_work_kind("ehentai", "all"))
        self.assertTrue(matches_work_kind("twitter", "works"))
        self.assertTrue(matches_work_kind("pixiv", "works"))
        self.assertFalse(matches_work_kind("ehentai", "works"))
        self.assertFalse(matches_work_kind("jmcomic", "works"))
        self.assertTrue(matches_work_kind("ehentai", "galleries"))
        self.assertTrue(matches_work_kind("jmcomic", "galleries"))
        self.assertFalse(matches_work_kind("twitter", "galleries"))
        self.assertFalse(matches_work_kind("pixiv", "galleries"))
        self.assertTrue(matches_work_kind("twitter", "invalid"))

        # 注入自定义 capabilities 时优先使用注入值（零站点名硬编码）
        folder_caps = SourceCapabilities(work_as_folder=True)
        flat_caps = SourceCapabilities(work_as_folder=False)
        self.assertTrue(matches_work_kind("custom_a", "galleries", capabilities=folder_caps))
        self.assertFalse(matches_work_kind("custom_a", "works", capabilities=folder_caps))
        self.assertTrue(matches_work_kind("custom_b", "works", capabilities=flat_caps))
        self.assertFalse(matches_work_kind("custom_b", "galleries", capabilities=flat_caps))

        sources = ["twitter", "ehentai", "pixiv", "jmcomic", ""]
        self.assertEqual(filter_sources_by_work_kind(sources, "all"), ["twitter", "ehentai", "pixiv", "jmcomic"])
        self.assertEqual(filter_sources_by_work_kind(sources, "works"), ["twitter", "pixiv"])
        self.assertEqual(filter_sources_by_work_kind(sources, "galleries"), ["ehentai", "jmcomic"])

        with tempfile.TemporaryDirectory() as tmp:
            db = MediaDatabase(os.path.join(tmp, "custom.db"))
            try:
                db.set_capabilities(folder_caps)
                self.assertTrue(db_matches_work_kind(db, "custom_x", "galleries"))
                self.assertFalse(db_matches_work_kind(db, "custom_x", "works"))
                db.set_capabilities(flat_caps)
                self.assertTrue(db_matches_work_kind(db, "custom_x", "works"))
                self.assertFalse(db_matches_work_kind(db, "custom_x", "galleries"))
            finally:
                db.close_all()

    def test_02_hub_explicit_source_creator_and_cross_db_pruning(self):
        with tempfile.TemporaryDirectory() as tmp:
            tw_db = MediaDatabase(os.path.join(tmp, "tw.db"))
            px_db = MediaDatabase(os.path.join(tmp, "px.db"))
            eh_db = MediaDatabase(os.path.join(tmp, "eh.db"))
            jm_db = MediaDatabase(os.path.join(tmp, "jm.db"))

            hub = MultiSourceDatabaseHub()
            hub.register_db("twitter", tw_db)
            hub.register_db("pixiv", px_db)
            hub.register_db("ehentai", eh_db)
            hub.register_db("jmcomic", jm_db)

            try:
                tw_db.set_capabilities(SourceCapabilities(work_as_folder=False))
                px_db.set_capabilities(SourceCapabilities(work_as_folder=False))
                eh_db.set_capabilities(SourceCapabilities(work_as_folder=True))
                jm_db.set_capabilities(SourceCapabilities(work_as_folder=True))

                tw_cid, _ = _seed_work(
                    tw_db, source="twitter", creator_handle="tw_a", creator_name="TW_A",
                    work_id="tw_1", title="tw work 1", published_at=1700000100, is_favorite=True,
                )
                _seed_work(
                    px_db, source="pixiv", creator_handle="px_a", creator_name="PX_A",
                    work_id="px_1", title="px work 1", published_at=1700000300, is_favorite=False,
                )
                eh_cid, _ = _seed_work(
                    eh_db, source="ehentai", creator_handle="eh_a", creator_name="EH_A",
                    work_id="eh_1", title="eh gallery 1", published_at=1700000200, is_favorite=True,
                )
                _seed_work(
                    jm_db, source="jmcomic", creator_handle="jm_a", creator_name="JM_A",
                    work_id="jm_1", title="jm gallery 1", published_at=1700000400, is_favorite=True,
                )
                # 1) 显式 source 分支：不匹配时直接返回空结果且不查询底层 DB
                with patch.object(tw_db, "query_works_stream", wraps=tw_db.query_works_stream) as tw_spy:
                    res = hub.query_works_stream(source="twitter", work_kind="galleries")
                    self.assertEqual(res["total"], 0)
                    self.assertEqual(res["items"], [])
                    self.assertEqual(res["timeline"], [])
                    self.assertEqual(res["date_range"], "")
                    self.assertEqual(tw_spy.call_count, 0)

                res_tw_ok = hub.query_works_stream(source="twitter", work_kind="works")
                self.assertEqual(res_tw_ok["total"], 1)
                self.assertEqual(res_tw_ok["items"][0]["work_id"], "tw_1")

                res_eh_block = hub.query_works_stream(source="ehentai", work_kind="works")
                self.assertEqual(res_eh_block["total"], 0)
                self.assertEqual(res_eh_block["items"], [])
                self.assertEqual(res_eh_block["timeline"], [])

                res_eh_ok = hub.query_works_stream(source="ehentai", work_kind="galleries")
                self.assertEqual(res_eh_ok["total"], 1)
                self.assertEqual(res_eh_ok["items"][0]["work_id"], "eh_1")

                # 2) creator_id 分支：使用独立 hub 避免各库自增 creator_id=1 碰撞
                single_tw_hub = MultiSourceDatabaseHub({"twitter": tw_db})
                res_cid_ok = single_tw_hub.query_works_stream(creator_id=tw_cid, work_kind="works")
                self.assertEqual(res_cid_ok["total"], 1)
                res_cid_empty = single_tw_hub.query_works_stream(creator_id=tw_cid, work_kind="galleries")
                self.assertEqual(res_cid_empty["total"], 0)
                self.assertEqual(res_cid_empty["items"], [])
                self.assertEqual(res_cid_empty["timeline"], [])

                single_eh_hub = MultiSourceDatabaseHub({"ehentai": eh_db})
                self.assertEqual(single_eh_hub.query_works_stream(creator_id=eh_cid, work_kind="galleries")["total"], 1)
                self.assertEqual(single_eh_hub.query_works_stream(creator_id=eh_cid, work_kind="works")["total"], 0)

                # 3) 跨库 all_dbs() 分支 + 剪枝断言
                res_all = hub.query_works_stream(sort_by="published_desc")
                self.assertEqual(res_all["total"], 4)
                self.assertEqual([i["work_id"] for i in res_all["items"]], ["jm_1", "px_1", "eh_1", "tw_1"])

                with (
                    patch.object(tw_db, "query_works_stream", wraps=tw_db.query_works_stream) as tw_spy,
                    patch.object(px_db, "query_works_stream", wraps=px_db.query_works_stream) as px_spy,
                    patch.object(eh_db, "query_works_stream", wraps=eh_db.query_works_stream) as eh_spy,
                    patch.object(jm_db, "query_works_stream", wraps=jm_db.query_works_stream) as jm_spy,
                ):
                    res_works = hub.query_works_stream(work_kind="works", sort_by="published_desc", offset=0, limit=1)
                    self.assertEqual(tw_spy.call_count, 1)
                    self.assertEqual(px_spy.call_count, 1)
                    self.assertEqual(eh_spy.call_count, 0)
                    self.assertEqual(jm_spy.call_count, 0)
                    self.assertEqual(res_works["total"], 2)
                    self.assertEqual([i["work_id"] for i in res_works["items"]], ["px_1"])
                    self.assertEqual(len(res_works["timeline"]), 1)

                    res_works_p2 = hub.query_works_stream(work_kind="works", sort_by="published_desc", offset=1, limit=1)
                    self.assertEqual(res_works_p2["total"], 2)
                    self.assertEqual([i["work_id"] for i in res_works_p2["items"]], ["tw_1"])

                with (
                    patch.object(tw_db, "query_works_stream", wraps=tw_db.query_works_stream) as tw_spy,
                    patch.object(px_db, "query_works_stream", wraps=px_db.query_works_stream) as px_spy,
                    patch.object(eh_db, "query_works_stream", wraps=eh_db.query_works_stream) as eh_spy,
                    patch.object(jm_db, "query_works_stream", wraps=jm_db.query_works_stream) as jm_spy,
                ):
                    res_gal = hub.query_works_stream(work_kind="galleries", sort_by="published_desc")
                    self.assertEqual(tw_spy.call_count, 0)
                    self.assertEqual(px_spy.call_count, 0)
                    self.assertEqual(eh_spy.call_count, 1)
                    self.assertEqual(jm_spy.call_count, 1)
                    self.assertEqual(res_gal["total"], 2)
                    self.assertEqual([i["work_id"] for i in res_gal["items"]], ["jm_1", "eh_1"])
                    self.assertTrue(len(res_gal["timeline"]) >= 1)

                # 收藏夹模式：不传或 all 保持全量返回，works/galleries 精确过滤
                fav_default = hub.query_works_stream(favorites_only=True)
                fav_all = hub.query_works_stream(favorites_only=True, work_kind="all")
                self.assertEqual(fav_default["total"], 3)
                self.assertEqual(fav_all["total"], 3)
                self.assertEqual(hub.query_works_stream(favorites_only=True, work_kind="works")["total"], 1)
                self.assertEqual(hub.query_works_stream(favorites_only=True, work_kind="galleries")["total"], 2)

                # 剪枝后 0 个 DB
                res_zero = hub.query_works_stream(query="source:twitter", work_kind="galleries")
                self.assertEqual(res_zero["total"], 0)
                self.assertEqual(res_zero["items"], [])
                self.assertEqual(res_zero["timeline"], [])

                # 剪枝后 1 个 DB（走单库直查）
                res_one = hub.query_works_stream(query="source:ehentai", work_kind="galleries")
                self.assertEqual(res_one["total"], 1)
                self.assertEqual(res_one["items"][0]["work_id"], "eh_1")
            finally:
                hub.close_all()

    def test_03_queries_works_mixed_source_single_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = MediaDatabase(os.path.join(tmp, "mixed.db"))
            try:
                # 不注入单源 capabilities，使每条来源按真实 manifest 判定
                _seed_work(
                    db, source="twitter", creator_handle="tw_u", creator_name="TW_U",
                    work_id="w_1", title="normal 1", published_at=1700000100, is_favorite=True,
                )
                _seed_work(
                    db, source="pixiv", creator_handle="px_u", creator_name="PX_U",
                    work_id="w_2", title="normal 2", published_at=1700000300, is_favorite=False,
                )
                _seed_work(
                    db, source="ehentai", creator_handle="eh_u", creator_name="EH_U",
                    work_id="g_1", title="gallery 1", published_at=1700000200, is_favorite=True,
                )
                _seed_work(
                    db, source="jmcomic", creator_handle="jm_u", creator_name="JM_U",
                    work_id="g_2", title="gallery 2", published_at=1700000400, is_favorite=True,
                )

                r_default = db.query_works_stream(sort_by="published_desc")
                self.assertEqual(r_default["total"], 4)

                r_works = db.query_works_stream(work_kind="works", sort_by="published_desc", offset=0, limit=1)
                self.assertEqual(r_works["total"], 2)
                self.assertEqual([i["work_id"] for i in r_works["items"]], ["w_2"])
                self.assertEqual(len(r_works["timeline"]), 1)

                r_works_p2 = db.query_works_stream(work_kind="works", sort_by="published_desc", offset=1, limit=1)
                self.assertEqual(r_works_p2["total"], 2)
                self.assertEqual([i["work_id"] for i in r_works_p2["items"]], ["w_1"])

                r_gal = db.query_works_stream(work_kind="galleries", sort_by="published_desc")
                self.assertEqual(r_gal["total"], 2)
                self.assertEqual([i["work_id"] for i in r_gal["items"]], ["g_2", "g_1"])
                self.assertTrue(len(r_gal["timeline"]) >= 1)

                # 显式传 source 且与 work_kind 冲突
                r_mismatch = db.query_works_stream(source="twitter", work_kind="galleries")
                self.assertEqual(r_mismatch["total"], 0)
                self.assertEqual(r_mismatch["items"], [])
                self.assertEqual(r_mismatch["timeline"], [])

                # 非法 work_kind 回退 all
                r_bad = db.query_works_stream(work_kind="bogus")
                self.assertEqual(r_bad["total"], 4)
            finally:
                db.close_all()

    def test_04_http_api_works_work_kind(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                tw_db = MediaDatabase(os.path.join(tmp, "tw.db"))
                eh_db = MediaDatabase(os.path.join(tmp, "eh.db"))
                try:
                    tw_db.set_capabilities(SourceCapabilities(work_as_folder=False))
                    eh_db.set_capabilities(SourceCapabilities(work_as_folder=True))
                    _seed_work(
                        tw_db, source="twitter", creator_handle="tw_h", creator_name="TW",
                        work_id="101", title="tw fav", published_at=1700001000, is_favorite=True,
                    )
                    _seed_work(
                        eh_db, source="ehentai", creator_handle="eh_h", creator_name="EH",
                        work_id="202", title="eh fav", published_at=1700002000, is_favorite=True,
                    )
                    _seed_work(
                        eh_db, source="ehentai", creator_handle="eh_h", creator_name="EH",
                        work_id="203", title="eh nonfav", published_at=1700003000, is_favorite=False,
                    )
                except Exception:
                    tw_db.close_all()
                    eh_db.close_all()
                    raise

                server = PhanesDBCoreServer(http_port=0, ws_port=0, auto_scan_on_start=False)
                server.db.close_all()
                server.db = MultiSourceDatabaseHub({"twitter": tw_db, "ehentai": eh_db})
                server.plugin_manager.db = server.db

                await server.start()
                try:
                    async with httpx.AsyncClient(base_url=server.base_url, timeout=10.0, trust_env=False) as client:
                        # 默认不传 / all / 非法回退
                        d0 = (await client.get("/api/works")).json()
                        self.assertEqual(d0["total"], 3)
                        d_all = (await client.get("/api/works", params={"work_kind": "all"})).json()
                        self.assertEqual(d_all["total"], 3)
                        d_bad = (await client.get("/api/works", params={"work_kind": "invalid"})).json()
                        self.assertEqual(d_bad["total"], 3)

                        # 作品 / 图集拆分
                        d_works = (await client.get("/api/works", params={"work_kind": "works"})).json()
                        self.assertEqual(d_works["total"], 1)
                        self.assertEqual([i["work_id"] for i in d_works["items"]], ["101"])

                        d_gal = (await client.get("/api/works", params={"work_kind": "galleries"})).json()
                        self.assertEqual(d_gal["total"], 2)
                        self.assertEqual([i["work_id"] for i in d_gal["items"]], ["203", "202"])

                        # 收藏夹模式：不传或 all 保持全量
                        f0 = (await client.get("/api/works", params={"favorites_only": "true"})).json()
                        f_all = (await client.get("/api/works", params={"favorites_only": "true", "work_kind": "all"})).json()
                        self.assertEqual(f0["total"], 2)
                        self.assertEqual(f_all["total"], 2)
                        f_gal = (await client.get("/api/works", params={"favorites_only": "true", "work_kind": "galleries"})).json()
                        self.assertEqual(f_gal["total"], 1)
                        self.assertEqual(f_gal["items"][0]["work_id"], "202")
                finally:
                    await server.stop()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
