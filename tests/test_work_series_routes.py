"""Phase 3 离线单测：系列折叠查询、/api/series/* REST 路由与移动/回收站/取消收藏联动。"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.db import MediaDatabase, MultiSourceDatabaseHub
from core.db.capabilities import SourceCapabilities
from core.routes import RequestContext, dispatch_api_request
from core.series import SeriesAutoLinkJobManager


class _FakeServer:
    def __init__(self, hub: MultiSourceDatabaseHub, *, settings: dict | None = None):
        self.db = hub
        self.events: list[dict] = []
        self.responses: list[tuple[int, dict]] = []
        self.plugin_manager = SimpleNamespace(get_plugin=lambda _src: None)
        self._settings = settings or {"plugins_global": {"llm": {}}}
        self.series_job_manager = SeriesAutoLinkJobManager(
            db_provider=self.db.get_db,
            broadcast_cb=self.broadcast_sync,
            settings_provider=lambda: self._settings,
        )

    def broadcast_sync(self, message: dict) -> None:
        self.events.append(message)

    async def _send_json(self, _writer, payload, *, status: int = 200, **_kwargs) -> None:
        self.responses.append((status, payload))


async def _call_api(
    srv: _FakeServer,
    method: str,
    path: str,
    *,
    qs: dict[str, list[str]] | None = None,
    body: dict | None = None,
) -> tuple[bool, int, dict]:
    srv.responses.clear()
    body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
    ctx = RequestContext(
        server=srv,  # type: ignore[arg-type]
        method=method,
        path=path,
        qs=qs or {},
        headers={},
        body_bytes=body_bytes,
        writer=None,  # type: ignore[arg-type]
        keep_alive=False,
    )
    handled = await dispatch_api_request(ctx)
    if not srv.responses:
        return handled, 0, {}
    status, payload = srv.responses[-1]
    return handled, status, payload


def _seed_work(
    db: MediaDatabase,
    *,
    source: str,
    creator_id: int,
    work_id: str,
    title: str,
    published_at: int,
    media_count: int = 10,
    is_favorite: int = 0,
    folder_rel: str = "fav_a",
    extra_metadata: dict | None = None,
    create_disk_dir: bool = False,
) -> int:
    work_dir_rel = f"{folder_rel}/{work_id}"
    cover_rel = f"{work_dir_rel}/001.jpg"
    if create_disk_dir and db.get_library_root():
        abs_dir = os.path.join(db.get_library_root(), *work_dir_rel.split("/"))
        os.makedirs(abs_dir, exist_ok=True)
        with open(os.path.join(abs_dir, "001.jpg"), "wb") as f:
            f.write(b"\xff\xd8\xff\xd9")

    conn = db._get_conn()
    cur = conn.execute(
        """
        INSERT INTO works (
            source, work_id, creator_id, title, content_text,
            is_favorite, favorited_at, published_at, crawled_at,
            media_count, has_video, cover_rel_path, cover_type,
            cover_width, cover_height, cover_duration_ms,
            tags_json, extra_metadata_json, author_handle, author_name,
            like_count, retweet_count, view_count, trashed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 'image', 800, 1200, 0, '[]', ?, 'artist1', 'Artist One', 0, 0, 0, 0)
        """,
        (
            source,
            work_id,
            creator_id,
            title,
            title,
            is_favorite,
            published_at if is_favorite else 0,
            published_at,
            published_at,
            media_count,
            cover_rel,
            json.dumps(extra_metadata or {}, ensure_ascii=False),
        ),
    )
    wid = int(cur.lastrowid)
    conn.execute(
        """
        INSERT INTO media_files (work_id, media_index, rel_path, media_type, width, height, duration_ms, file_size)
        VALUES (?, 0, ?, 'image', 800, 1200, 0, 4)
        """,
        (wid, cover_rel),
    )
    conn.execute(
        """
        INSERT INTO works_fts (rowid, title, content_text, tags_text, author_text)
        VALUES (?, ?, ?, '', 'artist1 Artist One')
        """,
        (wid, title, title),
    )
    conn.commit()
    return wid


def _seed_creator(db: MediaDatabase, *, source: str, handle: str, name: str, folder_rel: str) -> int:
    conn = db._get_conn()
    cur = conn.execute(
        """
        INSERT INTO creators (source, handle, display_name, folder_rel_path)
        VALUES (?, ?, ?, ?)
        """,
        (source, handle, name, folder_rel),
    )
    conn.commit()
    return int(cur.lastrowid)


class TestWorkSeriesFoldingAndRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.lib_root = os.path.join(self._tmp.name, "library")
        os.makedirs(self.lib_root, exist_ok=True)

        self.eh_db_path = os.path.join(self._tmp.name, "ehentai.db")
        self.tw_db_path = os.path.join(self._tmp.name, "twitter.db")

        self.hub = MultiSourceDatabaseHub()
        self.eh_db = self.hub.register_db(
            "ehentai",
            self.eh_db_path,
            library_root=self.lib_root,
            capabilities=SourceCapabilities(work_as_folder=True),
        )
        self.tw_db = self.hub.register_db(
            "twitter",
            self.tw_db_path,
            library_root=self.lib_root,
            capabilities=SourceCapabilities(work_as_folder=False),
        )

        self.eh_fav1 = _seed_creator(self.eh_db, source="ehentai", handle="fav1", name="Fav 1", folder_rel="fav1")
        self.eh_fav2 = _seed_creator(self.eh_db, source="ehentai", handle="fav2", name="Fav 2", folder_rel="fav2")
        self.tw_creator = _seed_creator(self.tw_db, source="twitter", handle="tw_user", name="TW User", folder_rel="tw_user")

    def tearDown(self) -> None:
        self.hub.close_all()
        self._tmp.cleanup()

    def test_folding_query_stream_search_favorites_and_gallery_previews(self) -> None:
        w1 = _seed_work(
            self.eh_db,
            source="ehentai",
            creator_id=self.eh_fav1,
            work_id="eh_101",
            title="Starlight Chronicle Ch.1",
            published_at=1000,
            media_count=20,
            is_favorite=0,
            folder_rel="fav1",
            extra_metadata={"chapters": [{"dir_name": "01", "index": 1}, {"dir_name": "02", "index": 2}]},
        )
        w2 = _seed_work(
            self.eh_db,
            source="ehentai",
            creator_id=self.eh_fav1,
            work_id="eh_102",
            title="Starlight Chronicle Ch.2 SpecialKeyword",
            published_at=3000,
            media_count=25,
            is_favorite=1,
            folder_rel="fav1",
        )
        w3 = _seed_work(
            self.eh_db,
            source="ehentai",
            creator_id=self.eh_fav1,
            work_id="eh_103",
            title="Standalone Oneshot",
            published_at=2000,
            media_count=12,
            is_favorite=0,
            folder_rel="fav1",
        )
        # Non-series DB fast path check
        _seed_work(
            self.tw_db,
            source="twitter",
            creator_id=self.tw_creator,
            work_id="tw_1",
            title="Tweet 1",
            published_at=1500,
            media_count=1,
            folder_rel="tw_user",
        )
        self.assertFalse(self.tw_db.has_any_series())
        tw_stream = self.tw_db.query_works_stream(creator_id=self.tw_creator, source="twitter")
        self.assertEqual(tw_stream["total"], 1)
        self.assertNotIn("series_id", tw_stream["items"][0])

        created = self.eh_db.create_series(
            source="ehentai",
            creator_id=self.eh_fav1,
            work_ids=[w1, w2],
            title="Starlight Custom Series",
            origin="manual",
            is_locked=True,
        )
        sid = int(created["id"])

        # 1. Folder stream: folded to 2 cards; series card sorted FIRST (max published_at=3000 > 2000)
        res = self.eh_db.query_works_stream(creator_id=self.eh_fav1, source="ehentai", sort_by="published_desc")
        self.assertEqual(res["total"], 2)
        self.assertEqual(len(res["items"]), 2)
        first, second = res["items"][0], res["items"][1]
        self.assertEqual(first["id"], w1)  # cover & id from chapter 1
        self.assertEqual(first["series_id"], sid)
        self.assertEqual(first["series_title"], "Starlight Custom Series")
        self.assertEqual(first["title"], "Starlight Custom Series")
        self.assertEqual(first["published_at"], 3000)  # max published_at
        self.assertEqual(first["media_count"], 45)  # 20 + 25
        self.assertEqual(first["series_work_count"], 2)
        self.assertEqual(first["series_chapter_count"], 3)  # 2 internal chapters + 1
        self.assertTrue(first["is_favorite"])  # any member favorite
        self.assertTrue(first["series_is_locked"])
        self.assertEqual(second["id"], w3)
        self.assertNotIn("series_id", second)

        # 2. FTS5 search hitting ch.2 folds to ch.1 representative card
        s_res = self.eh_db.query_works_stream(source="ehentai", query="SpecialKeyword")
        self.assertEqual(s_res["total"], 1)
        self.assertEqual(s_res["items"][0]["id"], w1)
        self.assertEqual(s_res["items"][0]["series_id"], sid)

        # 3. Search by custom renamed series title also hits folded series
        t_res = self.eh_db.query_works_stream(source="ehentai", query="Custom Series")
        self.assertEqual(t_res["total"], 1)
        self.assertEqual(t_res["items"][0]["series_id"], sid)

        # 4. Favorites stream folds to series card
        fav_res = self.eh_db.query_works_stream(source="ehentai", favorites_only=True)
        self.assertEqual(fav_res["total"], 1)
        self.assertEqual(fav_res["items"][0]["series_id"], sid)
        self.assertEqual(fav_res["items"][0]["id"], w1)

        # 5. Gallery preview row folds series
        gal = self.eh_db.query_gallery_creators(source="ehentai")
        fav1_card = next(c for c in gal["items"] if c["id"] == self.eh_fav1)
        previews = fav1_card["preview_works"]
        self.assertEqual(len(previews), 2)
        self.assertEqual(previews[0]["id"], w1)
        self.assertEqual(previews[0]["series_id"], sid)
        self.assertEqual(previews[0]["series_work_count"], 2)
        self.assertEqual(previews[0]["media_count"], 45)

    def test_series_rest_crud_and_autolink_validation(self) -> None:
        w1 = _seed_work(self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="eh_201", title="Vol 1", published_at=100, folder_rel="fav1")
        w2 = _seed_work(self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="eh_202", title="Vol 2", published_at=200, folder_rel="fav1")
        w3 = _seed_work(self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="eh_203", title="Vol 3", published_at=300, folder_rel="fav1")

        srv = _FakeServer(
            self.hub,
            settings={
                "plugins_global": {
                    "llm": {
                        "api_base": "http://127.0.0.1:11434/v1",
                        "api_key": "",
                        "model": "qwen2.5:7b",
                    }
                }
            },
        )

        async def _run() -> None:
            # Non-work_as_folder source rejected
            _, st, resp = await _call_api(
                srv, "POST", "/api/series/auto-link", body={"source": "twitter", "creator_id": self.tw_creator}
            )
            self.assertEqual(st, 400)
            self.assertIn("source_not_work_as_folder", resp["error"])

            # Unconfigured remote LLM returns 400
            srv._settings = {"plugins_global": {"llm": {"api_base": "https://api.example.com/v1", "api_key": "", "model": "gpt"}}}
            _, st, resp = await _call_api(
                srv, "POST", "/api/series/auto-link", body={"source": "ehentai", "creator_id": self.eh_fav1}
            )
            self.assertEqual(st, 400)
            self.assertEqual(resp["error"], "llm_not_configured")

            # Empty folder (0 candidate buckets) returns 200 immediate completed
            srv._settings = {"plugins_global": {"llm": {"api_base": "http://127.0.0.1:11434/v1", "api_key": "", "model": "local"}}}
            _, st, resp = await _call_api(
                srv, "POST", "/api/series/auto-link", body={"source": "ehentai", "creator_id": self.eh_fav2}
            )
            self.assertEqual(st, 200)
            self.assertTrue(resp["ok"])
            self.assertEqual(resp["total_buckets"], 0)
            self.assertEqual(resp["status"], "completed")
            jid = resp["job_id"]

            _, st, job_resp = await _call_api(srv, "GET", f"/api/series/auto-link/{jid}")
            self.assertEqual(st, 200)
            self.assertEqual(job_resp["job_id"], jid)

            # POST /api/series manual create
            _, st, c_resp = await _call_api(
                srv,
                "POST",
                "/api/series",
                body={"source": "ehentai", "creator_id": self.eh_fav1, "work_ids": [w1, w2], "title": "My Series"},
            )
            self.assertEqual(st, 200)
            sid = int(c_resp["series_id"])
            self.assertTrue(any(e["type"] == "series_updated" for e in srv.events))

            # GET /api/series/{id} missing source -> 400; with source -> 200
            _, st, _ = await _call_api(srv, "GET", f"/api/series/{sid}")
            self.assertEqual(st, 400)
            _, st, d_resp = await _call_api(srv, "GET", f"/api/series/{sid}", qs={"source": ["ehentai"]})
            self.assertEqual(st, 200)
            self.assertEqual(d_resp["title"], "My Series")
            self.assertEqual(len(d_resp["members"]), 2)

            # PATCH rename + add_work_ids + reorder
            _, st, p_resp = await _call_api(
                srv,
                "PATCH",
                f"/api/series/{sid}",
                body={
                    "source": "ehentai",
                    "title": "Renamed Series",
                    "add_work_ids": [w3],
                    "ordered_work_ids": [w3, w1, w2],
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(p_resp["work_ids"], [w3, w1, w2])
            self.assertEqual(p_resp["title"], "Renamed Series")

            # POST /api/series/{id}/favorite
            srv.events.clear()
            _, st, fav_resp = await _call_api(
                srv, "POST", f"/api/series/{sid}/favorite", body={"source": "ehentai", "is_favorite": True}
            )
            self.assertEqual(st, 200)
            self.assertEqual(fav_resp["is_favorite"], 1)
            self.assertEqual(len([e for e in srv.events if e["type"] == "favorite_toggled"]), 3)
            self.assertTrue(any(e["type"] == "series_updated" for e in srv.events))

            # PATCH remove_work_id twice -> second remove dissolves (<2 left)
            _, st, r1 = await _call_api(
                srv, "PATCH", f"/api/series/{sid}", body={"source": "ehentai", "remove_work_id": w3}
            )
            self.assertEqual(st, 200)
            self.assertFalse(r1["dissolved"])
            _, st, r2 = await _call_api(
                srv, "PATCH", f"/api/series/{sid}", body={"source": "ehentai", "remove_work_id": w2}
            )
            self.assertEqual(st, 200)
            self.assertTrue(r2["dissolved"])

            # Recreate and DELETE /api/series/{id}
            _, st, c2 = await _call_api(
                srv, "POST", "/api/series", body={"source": "ehentai", "creator_id": self.eh_fav1, "work_ids": [w1, w2]}
            )
            sid2 = int(c2["series_id"])
            _, st, del_resp = await _call_api(
                srv, "DELETE", f"/api/series/{sid2}", qs={"source": ["ehentai"]}
            )
            self.assertEqual(st, 200)
            self.assertTrue(del_resp["dissolved"])

        asyncio.run(_run())

    def test_trash_and_move_series_integration_with_partial_remote_failure(self) -> None:
        w1 = _seed_work(
            self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="eh_301",
            title="Arc 1", published_at=100, folder_rel="fav1", create_disk_dir=True,
        )
        w2 = _seed_work(
            self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="eh_302",
            title="Arc 2", published_at=200, folder_rel="fav1", create_disk_dir=True,
        )
        w3 = _seed_work(
            self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="eh_303",
            title="Arc 3", published_at=300, folder_rel="fav1", create_disk_dir=True,
        )
        created = self.eh_db.create_series(
            source="ehentai", creator_id=self.eh_fav1, work_ids=[w1, w2, w3], title="Arc Series", origin="manual"
        )
        sid = int(created["id"])

        fake_plugin = SimpleNamespace(load_config=lambda: {}, manifest={})
        srv = _FakeServer(self.hub)
        srv.plugin_manager = SimpleNamespace(get_plugin=lambda _src: fake_plugin)

        target_folders = [
            {"folder_id": "fav2", "name": "Fav 2", "handle": "fav2", "folder_rel_path": "fav2", "creator_id": self.eh_fav2, "can_be_target": True}
        ]

        # Fault injection: remote move fails on w3, succeeds on w1 & w2
        async def _fake_remote_move(_srv, _src, detail, _target, **_kwargs):
            if int(detail["id"]) == w3:
                raise RuntimeError("remote_timeout")
            return {"queued": False, "message": "ok", "extra_metadata_patch": {"moved_remote": True}}

        async def _run() -> None:
            with (
                patch("core.routes.move_actions.resolve_creator_folder_capabilities", return_value={"supports_move_favorite": True}),
                patch("core.routes.move_actions.list_plugin_favorite_folders", return_value=target_folders),
                patch("core.routes.move_actions.execute_plugin_move_favorite", side_effect=_fake_remote_move),
            ):
                _, st, resp = await _call_api(
                    srv,
                    "POST",
                    "/api/works/move-favorite",
                    body={"source": "ehentai", "series_ids": [sid], "target_folder_id": "fav2", "throttle_sec": 0},
                )
            self.assertEqual(st, 200)
            self.assertTrue(resp["partial"])
            self.assertEqual(resp["moved_count"], 2)
            self.assertEqual(len(resp["failed"]), 1)
            self.assertTrue(any(e["type"] == "series_updated" for e in srv.events))

            # Verify target folder has a preserved 2-work series, and source folder has NO ghost series
            target_series = self.eh_db.list_folder_series_summary(self.eh_fav2)
            self.assertEqual(len(target_series), 1)
            self.assertEqual(sorted(target_series[0]["work_ids"]), sorted([w1, w2]))
            source_series = self.eh_db.list_folder_series_summary(self.eh_fav1)
            self.assertEqual(source_series, [])

            # Now POST /api/trash with series_ids on the migrated target series
            target_sid = int(target_series[0]["id"])
            srv.events.clear()
            _, st, t_resp = await _call_api(
                srv,
                "POST",
                "/api/trash",
                body={"source": "ehentai", "series_ids": [target_sid], "action_type": "delete"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(t_resp["trashed_count"], 2)
            self.assertEqual(sorted(t_resp["trashed_work_ids"]), sorted([w1, w2]))
            self.assertTrue(any(e["type"] == "trash_updated" for e in srv.events))
            self.assertTrue(any(e["type"] == "series_updated" for e in srv.events))
            self.assertEqual(self.eh_db.list_folder_series_summary(self.eh_fav2), [])

        asyncio.run(_run())

    def test_batch_online_unfavorite_with_series_ids(self) -> None:
        w1 = _seed_work(self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="eh_401", title="U1", published_at=100, folder_rel="fav1")
        w2 = _seed_work(self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="eh_402", title="U2", published_at=200, folder_rel="fav1")
        created = self.eh_db.create_series(
            source="ehentai", creator_id=self.eh_fav1, work_ids=[w1, w2], title="Unfav Series", origin="manual"
        )
        sid = int(created["id"])

        fake_hooks = SimpleNamespace(has=lambda name: name == "unfavorite_work")
        fake_plugin = SimpleNamespace(load_config=lambda: {}, get_hooks=lambda: fake_hooks)
        srv = _FakeServer(self.hub)
        srv.plugin_manager = SimpleNamespace(get_plugin=lambda _src: fake_plugin)

        async def _run() -> None:
            with (
                patch("core.routes.work_actions.resolve_creator_folder_capabilities", return_value={"supports_online_unfavorite": True}),
                patch("core.routes.work_actions.execute_plugin_unfavorite", new=AsyncMock(return_value={"results": {"bookmark": "ok"}})),
            ):
                _, st, resp = await _call_api(
                    srv,
                    "POST",
                    "/api/works/batch-online-unfavorite",
                    body={"source": "ehentai", "series_ids": [sid], "also_delete_local": True, "throttle_sec": 0},
                )
            self.assertEqual(st, 200)
            self.assertTrue(resp["ok"])
            self.assertEqual(sorted(resp["deleted_work_ids"]), sorted([w1, w2]))
            self.assertTrue(any(e["type"] == "series_updated" for e in srv.events))
            self.assertEqual(self.eh_db.list_folder_series_summary(self.eh_fav1), [])

        asyncio.run(_run())

    def test_toggle_series_favorite_broadcasts_full_payload_and_global_count(self) -> None:
        w1 = _seed_work(self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="eh_501", title="Fav1", published_at=100, folder_rel="fav1")
        w2 = _seed_work(self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="eh_502", title="Fav2", published_at=200, folder_rel="fav1")
        created = self.eh_db.create_series(
            source="ehentai", creator_id=self.eh_fav1, work_ids=[w1, w2], title="Fav Series", origin="manual"
        )
        sid = int(created["id"])
        srv = _FakeServer(self.hub)

        async def _run() -> None:
            _, st, resp = await _call_api(
                srv,
                "POST",
                f"/api/series/{sid}/favorite",
                body={"source": "ehentai", "is_favorite": True},
            )
            self.assertEqual(st, 200)
            self.assertTrue(resp["ok"])
            self.assertEqual(resp["favorite_count"], 2)
            self.assertEqual(resp["external_work_ids"], ["eh_501", "eh_502"])

            fav_events = [e["data"] for e in srv.events if e["type"] == "favorite_toggled"]
            self.assertEqual(len(fav_events), 2)
            self.assertEqual({ev["work_id"] for ev in fav_events}, {"eh_501", "eh_502"})
            for ev in fav_events:
                self.assertIs(ev["is_favorite"], True)
                self.assertEqual(ev["favorite_count"], 2)
                self.assertEqual(ev["source"], "ehentai")

        asyncio.run(_run())

    def test_per_folder_series_fast_path_and_window_total_pagination(self) -> None:
        # fav1 有系列，fav2 无系列：验证 fav2 走非折叠快路径，且 fav1 折叠分页与越界 offset 的 total 均精确一致
        w1 = _seed_work(self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="p_1", title="P1", published_at=100, folder_rel="fav1")
        w2 = _seed_work(self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="p_2", title="P2", published_at=200, folder_rel="fav1")
        _seed_work(self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="p_3", title="P3", published_at=300, folder_rel="fav1")
        _seed_work(self.eh_db, source="ehentai", creator_id=self.eh_fav2, work_id="p_4", title="P4", published_at=400, folder_rel="fav2")
        self.eh_db.create_series(source="ehentai", creator_id=self.eh_fav1, work_ids=[w1, w2], title="Paginated Series", origin="manual")

        # fav1 折叠后共 2 项（1 系列 + 1 单本）
        page1 = self.eh_db.query_works_stream(creator_id=self.eh_fav1, limit=1, offset=0)
        self.assertEqual(page1["total"], 2)
        self.assertEqual(len(page1["items"]), 1)

        # 越界 offset 仍应返回精确 total=2
        page_oob = self.eh_db.query_works_stream(creator_id=self.eh_fav1, limit=10, offset=50)
        self.assertEqual(page_oob["total"], 2)
        self.assertEqual(page_oob["items"], [])

        # fav2 无系列：断言不会进入 _query_works_stream_folded
        with patch.object(self.eh_db, "_query_works_stream_folded", side_effect=AssertionError("should bypass folded query")):
            fav2_res = self.eh_db.query_works_stream(creator_id=self.eh_fav2, limit=10, offset=0)
        self.assertEqual(fav2_res["total"], 1)
        self.assertEqual(len(fav2_res["items"]), 1)

    def test_blacklist_and_delete_work_broadcast_series_updated(self) -> None:
        w1 = _seed_work(self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="eh_bl_1", title="Bl Ch 1", published_at=1000)
        w2 = _seed_work(self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="eh_bl_2", title="Bl Ch 2", published_at=2000)
        w3 = _seed_work(self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="eh_del_1", title="Del Ch 1", published_at=3000)
        w4 = _seed_work(self.eh_db, source="ehentai", creator_id=self.eh_fav1, work_id="eh_del_2", title="Del Ch 2", published_at=4000)

        sid1 = self.eh_db.create_series(source="ehentai", creator_id=self.eh_fav1, title="Blacklist Series", work_ids=[w1, w2])["id"]
        sid2 = self.eh_db.create_series(source="ehentai", creator_id=self.eh_fav1, title="Delete Series", work_ids=[w3, w4])["id"]

        srv = _FakeServer(self.hub)

        async def _run() -> None:
            # 1) POST /api/works/blacklist with series_ids -> expands & broadcasts series_updated
            srv.events.clear()
            _, st, resp = await _call_api(
                srv,
                "POST",
                "/api/works/blacklist",
                body={"source": "ehentai", "ids": [], "series_ids": [sid1], "delete_files": False},
            )
            self.assertEqual(st, 200)
            self.assertEqual(set(resp["deleted_work_ids"]), {w1, w2})
            self.assertIsNone(self.eh_db.get_series_detail(sid1))
            su_bl = [e for e in srv.events if e["type"] == "series_updated"]
            self.assertEqual(len(su_bl), 1)
            self.assertEqual(su_bl[0]["data"]["action"], "works_blacklisted")
            self.assertEqual(su_bl[0]["data"]["series_ids"], [sid1])

            # 2) DELETE /api/works/{id} -> broadcasts series_updated and auto-dissolves <2 series
            srv.events.clear()
            _, st, _ = await _call_api(
                srv,
                "DELETE",
                f"/api/works/{w3}",
                qs={"source": ["ehentai"], "delete_files": ["0"]},
            )
            self.assertEqual(st, 200)
            self.assertIsNone(self.eh_db.get_series_detail(sid2))
            su_del = [e for e in srv.events if e["type"] == "series_updated"]
            self.assertEqual(len(su_del), 1)
            self.assertEqual(su_del[0]["data"]["action"], "work_deleted")
            self.assertEqual(su_del[0]["data"]["work_ids"], [w3])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
