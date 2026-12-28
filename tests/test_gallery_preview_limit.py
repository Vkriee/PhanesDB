"""/api/gallery 多图预览 preview_limit 批量查询、多库隔离与故障注入单测。"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from core.db.hub import MultiSourceDatabaseHub
from core.routes import RequestContext
from core.routes.library import handle_library_routes


class _FakeServer:
    def __init__(self, hub: MultiSourceDatabaseHub):
        self.db = hub
        self.responses: list[tuple[int, dict]] = []

    async def _send_json(self, writer, payload, *, status=200, keep_alive=True, cors_origin=None):
        self.responses.append((status, payload))


def _make_ctx(srv: _FakeServer, path: str, qs: dict[str, list[str]] | None = None) -> RequestContext:
    return RequestContext(
        server=srv,  # type: ignore[arg-type]
        method="GET",
        path=path,
        qs=qs or {},
        headers={},
        body_bytes=b"",
        writer=SimpleNamespace(is_closing=lambda: False),  # type: ignore[arg-type]
        keep_alive=True,
    )


def _seed_creator_with_works(
    hub: MultiSourceDatabaseHub,
    *,
    source: str,
    handle: str,
    display_name: str,
    work_count: int,
    base_ts: int,
) -> int:
    cid = hub.upsert_creator_profile(
        {
            "source": source,
            "external_id": f"{source}_{handle}",
            "handle": handle,
            "display_name": display_name,
            "folder_rel_path": handle,
        }
    )
    if work_count <= 0:
        return cid

    works_payload = []
    for i in range(work_count):
        works_payload.append(
            {
                "source": source,
                "work_id": f"{source}_{handle}_w{i}",
                "creator_handle": handle,
                "creator_display_name": display_name,
                "folder_rel_path": handle,
                "author_handle": handle,
                "author_name": display_name,
                "title": f"{display_name} work {i}",
                "published_at": base_ts + i * 100,
                "media_files": [
                    {
                        "media_index": 0,
                        "rel_path": f"{handle}/img_{i}.jpg",
                        "media_type": "image",
                        "width": 800 + (i % 3) * 200,
                        "height": 600 + ((i + 1) % 3) * 250,
                        "file_size": 1024,
                    }
                ],
            }
        )
    hub.upsert_crawled_works_batch(works_payload, source=source)
    return cid


class TestGalleryPreviewLimit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.hub = MultiSourceDatabaseHub()
        self.site_a_db = os.path.join(self._tmp.name, "site_a.db")
        self.site_b_db = os.path.join(self._tmp.name, "site_b.db")
        self.hub.register_db("site_a", self.site_a_db, library_root=os.path.join(self._tmp.name, "lib_a"))
        self.hub.register_db("site_b", self.site_b_db, library_root=os.path.join(self._tmp.name, "lib_b"))

    def tearDown(self) -> None:
        self.hub.close_all()
        self._tmp.cleanup()

    def test_preview_limit_returns_up_to_requested_count_and_preserves_default_4(self) -> None:
        _seed_creator_with_works(
            self.hub,
            source="site_a",
            handle="alpha",
            display_name="Alpha Artist (Main)",
            work_count=9,
            base_ts=1700000000,
        )
        _seed_creator_with_works(
            self.hub,
            source="site_b",
            handle="beta",
            display_name="Beta Artist (Sub)",
            work_count=7,
            base_ts=1700010000,
        )

        # Default preview_limit = 4 (backward compatible)
        default_res = self.hub.query_gallery_creators(offset=0, limit=20)
        self.assertEqual(default_res["total"], 2)
        for item in default_res["items"]:
            self.assertEqual(len(item["preview_works"]), 4)

        # Explicit preview_limit = 6 across multi-source aggregation
        res_6 = self.hub.query_gallery_creators(offset=0, limit=20, preview_limit=6)
        self.assertEqual(res_6["total"], 2)
        by_source = {it["source"]: it for it in res_6["items"]}
        self.assertEqual(len(by_source["site_a"]["preview_works"]), 6)
        self.assertEqual(len(by_source["site_b"]["preview_works"]), 6)

        # Ordered by published_at DESC and preserves cover dimensions
        a_previews = by_source["site_a"]["preview_works"]
        a_timestamps = [p["published_at"] for p in a_previews]
        self.assertEqual(a_timestamps, sorted(a_timestamps, reverse=True))
        self.assertTrue(all(p["source"] == "site_a" for p in a_previews))
        self.assertTrue(all(p["cover_width"] > 0 and p["cover_height"] > 0 for p in a_previews))

    def test_multi_source_isolation_with_identical_creator_ids(self) -> None:
        cid_a = _seed_creator_with_works(
            self.hub, source="site_a", handle="same_id", display_name="Creator A", work_count=5, base_ts=1700000000
        )
        cid_b = _seed_creator_with_works(
            self.hub, source="site_b", handle="same_id", display_name="Creator B", work_count=3, base_ts=1700020000
        )
        self.assertEqual(cid_a, 1)
        self.assertEqual(cid_b, 1)

        only_a = self.hub.query_gallery_creators(source="site_a", preview_limit=6)
        self.assertEqual(only_a["total"], 1)
        self.assertEqual(only_a["items"][0]["source"], "site_a")
        self.assertEqual(len(only_a["items"][0]["preview_works"]), 5)
        self.assertTrue(all(w["source"] == "site_a" for w in only_a["items"][0]["preview_works"]))

        only_b = self.hub.query_gallery_creators(source="site_b", preview_limit=6)
        self.assertEqual(only_b["total"], 1)
        self.assertEqual(only_b["items"][0]["source"], "site_b")
        self.assertEqual(len(only_b["items"][0]["preview_works"]), 3)
        self.assertTrue(all(w["source"] == "site_b" for w in only_b["items"][0]["preview_works"]))

    def test_fault_unknown_source_returns_404_via_route(self) -> None:
        with self.assertRaises(KeyError):
            self.hub.query_gallery_creators(source="nonexistent_site", preview_limit=6)

        srv = _FakeServer(self.hub)
        ctx = _make_ctx(srv, "/api/gallery", qs={"source": ["nonexistent_site"], "preview_limit": ["6"]})
        handled = asyncio.run(handle_library_routes(ctx))
        self.assertTrue(handled)
        self.assertEqual(len(srv.responses), 1)
        status, payload = srv.responses[0]
        self.assertEqual(status, 404)
        self.assertIn("error", payload)

    def test_fault_empty_hub_and_zero_work_creator_return_safely(self) -> None:
        empty_hub = MultiSourceDatabaseHub()
        try:
            empty_res = empty_hub.query_gallery_creators(offset=0, limit=40, preview_limit=6)
            self.assertEqual(empty_res, {"total": 0, "offset": 0, "limit": 40, "items": []})
        finally:
            empty_hub.close_all()

        _seed_creator_with_works(
            self.hub, source="site_a", handle="empty_folder", display_name="Empty Folder", work_count=0, base_ts=0
        )
        res = self.hub.query_gallery_creators(source="site_a", preview_limit=6)
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["preview_works"], [])

    def test_fault_out_of_bounds_params_are_clamped_safely(self) -> None:
        _seed_creator_with_works(
            self.hub, source="site_a", handle="many", display_name="Many Works", work_count=15, base_ts=1700000000
        )
        srv = _FakeServer(self.hub)

        # Negative offset + excessive preview_limit -> clamped safely
        ctx_high = _make_ctx(
            srv, "/api/gallery", qs={"source": ["site_a"], "offset": ["-25"], "limit": ["999"], "preview_limit": ["999"]}
        )
        self.assertTrue(asyncio.run(handle_library_routes(ctx_high)))
        status_high, payload_high = srv.responses[-1]
        self.assertEqual(status_high, 200)
        self.assertEqual(payload_high["offset"], 0)
        self.assertEqual(payload_high["limit"], 200)
        self.assertEqual(len(payload_high["items"][0]["preview_works"]), 12)

        # Zero/negative preview_limit -> clamped to 1
        ctx_low = _make_ctx(
            srv, "/api/gallery", qs={"source": ["site_a"], "preview_limit": ["-3"]}
        )
        self.assertTrue(asyncio.run(handle_library_routes(ctx_low)))
        status_low, payload_low = srv.responses[-1]
        self.assertEqual(status_low, 200)
        self.assertEqual(len(payload_low["items"][0]["preview_works"]), 1)


if __name__ == "__main__":
    unittest.main()
