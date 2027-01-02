"""通用视频伴随资产 HTTP 路由与 stats_extra 指标刷新单元测试。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from urllib.parse import unquote, urlparse

from core.db import MediaDatabase, MultiSourceDatabaseHub
from core.db.capabilities import SourceCapabilities
from core.db.sidecars import SIDECARS_DIR_NAME, SUBTITLE_LAN_RE
from core.routes import RequestContext, dispatch_api_request
from core.routes.work_metrics import _INFLIGHT, _RECENT_FAIL_AT, handle_refresh_work_metrics

_TEST_SOURCE = "mockvid"


def _make_video_caps() -> SourceCapabilities:
  return SourceCapabilities(
    sort_order=50,
    work_noun="视频",
    scan_mode="standard",
    supports_video_sidecars=True,
    supports_long_video_ui=True,
    favorites_subdir_name="收藏夹",
    match_favorites_by_folder=True,
    work_moves_across_creators=True,
  )


class _FakeServer:
  def __init__(self, hub: MultiSourceDatabaseHub):
    self.db = hub
    self.events: list[dict] = []
    self.responses: list[tuple[int, dict | bytes, dict[str, str]]] = []
    self.plugin_manager = SimpleNamespace(get_plugin=lambda _src: None)

  def broadcast_sync(self, message: dict) -> None:
    self.events.append(message)

  async def _send_json(self, _writer, payload, *, status: int = 200, **_kwargs) -> None:
    self.responses.append((status, payload, {}))

  async def _send_response(self, _writer, status: int, body: bytes, *,
    content_type: str = "application/json; charset=utf-8", extra_headers: dict[str, str] | None = None,
    **_kwargs) -> None:
    hdrs = {"Content-Type": content_type, **(extra_headers or {})}
    try:
      parsed = json.loads(body.decode("utf-8"))
    except Exception:
      parsed = body
    self.responses.append((status, parsed, hdrs))


class _DummyWriter:
  def is_closing(self) -> bool:
    return False


async def _call_api(srv: _FakeServer, method: str, raw_path: str, *, qs: dict[str, list[str]] | None = None,
  body: dict | None = None, decode_path: bool = False) -> tuple[bool, int, dict | bytes, dict[str, str]]:
  srv.responses.clear()
  path = unquote(urlparse(raw_path).path) if decode_path else raw_path
  body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
  ctx = RequestContext(
    server=srv,  # type: ignore[arg-type]
    method=method,
    path=path,
    qs=qs or {},
    headers={},
    body_bytes=body_bytes,
    writer=_DummyWriter(),  # type: ignore[arg-type]
    keep_alive=False,
  )
  handled = await dispatch_api_request(ctx)
  if not srv.responses:
    return handled, 0, {}, {}
  status, payload, hdrs = srv.responses[-1]
  return handled, status, payload, hdrs


def _write_json(path: str, data: object) -> None:
  os.makedirs(os.path.dirname(path), exist_ok=True)
  with open(path, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False)


class VideoSidecarRoutesTests(unittest.IsolatedAsyncioTestCase):
  def setUp(self) -> None:
    _INFLIGHT.clear()
    _RECENT_FAIL_AT.clear()
    self._tmp = tempfile.TemporaryDirectory()
    self.lib_root = os.path.join(self._tmp.name, "library")
    os.makedirs(self.lib_root, exist_ok=True)
    self.hub = MultiSourceDatabaseHub()
    self.db = self.hub.register_db(
      _TEST_SOURCE,
      os.path.join(self._tmp.name, "mockvid.db"),
      library_root=self.lib_root,
      capabilities=_make_video_caps(),
    )
    self.srv = _FakeServer(self.hub)

    with self.db._write_lock:
      conn = self.db._get_conn()
      self.cid = int(conn.execute(
        "INSERT INTO creators (source, handle, display_name, folder_rel_path, updated_at) VALUES (?, ?, ?, ?, 1)",
        (_TEST_SOURCE, "up_100", "MockUploader", "up_100"),
      ).lastrowid)
      conn.commit()

    self.work_id_str = "VID1001"
    self.sc_rel = f"up_100/{SIDECARS_DIR_NAME}/{self.work_id_str}"
    self.sc_abs = os.path.join(self.lib_root, "up_100", SIDECARS_DIR_NAME, self.work_id_str)
    _write_json(os.path.join(self.sc_abs, "p000.danmaku.json"),
      {"v": 1, "items": [[1200, 1, 25, 16777215, "hello", 5]]})
    _write_json(os.path.join(self.sc_abs, "p000.sub.ai-zh.json"),
      {"v": 1, "lan": "ai-zh", "lan_doc": "中文（自动生成）", "is_ai": True, "cues": [[0, 2500, "你好"]]})
    _write_json(os.path.join(self.sc_abs, "comments.json"), {
      "v": 1,
      "total_count": 42,
      "fetched_at": 1700000000,
      "pinned": {"id": "pin1", "author": "UP", "text": "置顶评论"},
      "items": [
        {"id": "c1", "text": "评论1"},
        {"id": "c2", "text": "评论2"},
        {"id": "c3", "text": "评论3"},
      ],
    })

    self.extra_meta = {
      "parts": [{
        "index": 0,
        "page": 1,
        "title": "P1",
        "danmaku_rel_path": f"{self.sc_rel}/p000.danmaku.json",
        "subtitles": [{"lan": "ai-zh", "lan_doc": "中文（自动生成）", "is_ai": True,
          "rel_path": f"{self.sc_rel}/p000.sub.ai-zh.json"}],
      }],
      "comments": {"rel_path": f"{self.sc_rel}/comments.json", "total_count": 42, "archived_count": 3},
      "stats_extra": {"share_count": 7},
    }
    with self.db._write_lock:
      conn = self.db._get_conn()
      self.wid = int(conn.execute(
        """
        INSERT INTO works (
          source, creator_id, work_id, author_handle, author_name, title, content_text,
          published_at, crawled_at, media_count, cover_rel_path, has_video, is_favorite,
          tags_json, extra_metadata_json
        ) VALUES (?, ?, ?, 'up_100', 'MockUploader', 'Test Video', '', 100, 100, 1, '', 1, 0, '[]', ?)
        """,
        (_TEST_SOURCE, self.cid, self.work_id_str, json.dumps(self.extra_meta, ensure_ascii=False)),
      ).lastrowid)
      conn.execute(
        "INSERT INTO work_ai_summary (work_id, rating_level, updated_at) VALUES (?, 'r18', 100)",
        (self.wid,),
      )
      conn.commit()

  def tearDown(self) -> None:
    self.hub.close_all()
    self._tmp.cleanup()

  async def test_danmaku_route_success_missing_invalid_and_rating_blocked(self) -> None:
    handled, status, payload, hdrs = await _call_api(
      self.srv, "GET", f"/api/works/{self.wid}/danmaku",
      qs={"media_index": ["0"], "source": [_TEST_SOURCE]},
    )
    self.assertTrue(handled)
    self.assertEqual(status, 200)
    self.assertEqual(hdrs.get("Cache-Control"), "public, max-age=3600")
    self.assertEqual(payload["items"][0][4], "hello")

    # Missing part -> 404
    _, status_missing, _, _ = await _call_api(
      self.srv, "GET", f"/api/works/{self.wid}/danmaku",
      qs={"media_index": ["1"], "source": [_TEST_SOURCE]},
    )
    self.assertEqual(status_missing, 404)

    # Invalid media_index -> 400
    for bad_idx in ("abc", "-1"):
      _, status_bad, _, _ = await _call_api(
        self.srv, "GET", f"/api/works/{self.wid}/danmaku",
        qs={"media_index": [bad_idx], "source": [_TEST_SOURCE]},
      )
      self.assertEqual(status_bad, 400)

    # Rating-restricted -> 404
    self.hub.set_allowed_ratings(frozenset({"general"}))
    _, status_blocked, _, _ = await _call_api(
      self.srv, "GET", f"/api/works/{self.wid}/danmaku",
      qs={"media_index": ["0"], "source": [_TEST_SOURCE]},
    )
    self.assertEqual(status_blocked, 404)

  async def test_subtitles_route_valid_and_rejects_traversal_and_newline(self) -> None:
    self.assertIsNone(SUBTITLE_LAN_RE.match("zh-CN\n"))

    # Valid ai-zh
    handled, status, payload, hdrs = await _call_api(
      self.srv, "GET", f"/api/works/{self.wid}/subtitles/ai-zh",
      qs={"media_index": ["0"], "source": [_TEST_SOURCE]},
    )
    self.assertTrue(handled)
    self.assertEqual(status, 200)
    self.assertEqual(hdrs.get("Cache-Control"), "public, max-age=3600")
    self.assertEqual(payload["cues"][0][2], "你好")

    # Path traversal & trailing newline -> 400 (both raw and URL-decoded)
    for bad_lan, decode in (
      ("..%2Fsecret", False),
      ("..%2Fsecret", True),
      ("../foo", False),
      ("zh-CN%0A", True),
      ("zh-CN\n", False),
    ):
      handled, status_bad, _, _ = await _call_api(
        self.srv, "GET", f"/api/works/{self.wid}/subtitles/{bad_lan}",
        qs={"media_index": ["0"], "source": [_TEST_SOURCE]},
        decode_path=decode,
      )
      self.assertTrue(handled, msg=f"Route did not match bad lan={bad_lan!r} decode={decode}")
      self.assertEqual(status_bad, 400, msg=f"Expected 400 for bad lan={bad_lan!r} decode={decode}")

    # Valid format but missing file -> 404
    _, status_missing, _, _ = await _call_api(
      self.srv, "GET", f"/api/works/{self.wid}/subtitles/en-US",
      qs={"media_index": ["0"], "source": [_TEST_SOURCE]},
    )
    self.assertEqual(status_missing, 404)

    # Rating-restricted -> 404
    self.hub.set_allowed_ratings(frozenset({"general"}))
    _, status_blocked, _, _ = await _call_api(
      self.srv, "GET", f"/api/works/{self.wid}/subtitles/ai-zh",
      qs={"media_index": ["0"], "source": [_TEST_SOURCE]},
    )
    self.assertEqual(status_blocked, 404)

  async def test_comments_route_pagination_clamping_and_corrupt_json(self) -> None:
    # Page 1: offset=0, limit=2 -> has_more=True
    handled, status1, page1, _ = await _call_api(
      self.srv, "GET", f"/api/works/{self.wid}/comments",
      qs={"source": [_TEST_SOURCE], "offset": ["0"], "limit": ["2"]},
    )
    self.assertTrue(handled)
    self.assertEqual(status1, 200)
    self.assertEqual(page1["total_count"], 42)
    self.assertEqual(page1["archived_count"], 3)
    self.assertEqual(page1["offset"], 0)
    self.assertEqual(page1["limit"], 2)
    self.assertTrue(page1["has_more"])
    self.assertEqual(page1["pinned"]["id"], "pin1")
    self.assertEqual([it["id"] for it in page1["items"]], ["c1", "c2"])

    # Page 2: offset=2, limit=500 -> clamps limit to 50, has_more=False
    _, status2, page2, _ = await _call_api(
      self.srv, "GET", f"/api/works/{self.wid}/comments",
      qs={"source": [_TEST_SOURCE], "offset": ["2"], "limit": ["500"]},
    )
    self.assertEqual(status2, 200)
    self.assertEqual(page2["offset"], 2)
    self.assertEqual(page2["limit"], 50)
    self.assertFalse(page2["has_more"])
    self.assertEqual([it["id"] for it in page2["items"]], ["c3"])

    # Corrupt JSON -> safe 422 without crashing
    with open(os.path.join(self.sc_abs, "comments.json"), "w", encoding="utf-8") as f:
      f.write("{broken json")
    _, status_corrupt, _, _ = await _call_api(
      self.srv, "GET", f"/api/works/{self.wid}/comments",
      qs={"source": [_TEST_SOURCE]},
    )
    self.assertIn(status_corrupt, (404, 422))

    # Missing file -> 404
    os.remove(os.path.join(self.sc_abs, "comments.json"))
    _, status_missing, _, _ = await _call_api(
      self.srv, "GET", f"/api/works/{self.wid}/comments",
      qs={"source": [_TEST_SOURCE]},
    )
    self.assertEqual(status_missing, 404)

  async def test_refresh_metrics_sanitizes_and_persists_stats_extra_and_broadcasts(self) -> None:
    many_keys = {f"k_{i}": i for i in range(20)}

    async def fake_fetch(detail, cfg):
      return {
        "ok": True,
        "metrics": {"view_count": 1000, "like_count": 50},
        "stats_extra": {
          "danmaku_count": 88,
          "coin_count": 42,
          "bad-key!": 1,
          "neg": -5,
          "bool_val": True,
          "UPPER": 9,
          "a" * 41: 1,
          "float_val": 1.5,
        },
      }

    plugin = SimpleNamespace(
      manifest={"supports_work_metrics_refresh": True},
      get_hooks=lambda: SimpleNamespace(get=lambda name: fake_fetch if name == "fetch_work_metrics" else None),
      load_raw_config=lambda: {},
    )
    self.srv.plugin_manager = SimpleNamespace(get_plugin=lambda src: plugin if src == _TEST_SOURCE else None)

    ctx = RequestContext(
      server=self.srv,  # type: ignore[arg-type]
      method="POST",
      path=f"/api/works/{self.wid}/refresh-metrics",
      qs={},
      headers={},
      body_bytes=json.dumps({"source": _TEST_SOURCE}).encode("utf-8"),
      writer=_DummyWriter(),  # type: ignore[arg-type]
      keep_alive=False,
    )
    await handle_refresh_work_metrics(ctx, self.wid)
    self.assertEqual(len(self.srv.responses), 1)
    status, resp, _ = self.srv.responses[0]
    self.assertEqual(status, 200)
    self.assertTrue(resp["ok"])
    self.assertEqual(resp["metrics"], {"view_count": 1000, "like_count": 50})
    self.assertEqual(resp["stats_extra"], {"share_count": 7, "danmaku_count": 88, "coin_count": 42})

    detail = self.db.get_work_detail(self.wid)
    self.assertEqual(detail["view_count"], 1000)
    self.assertEqual(detail["like_count"], 50)
    self.assertEqual(detail["extra_metadata"]["stats_extra"], {
      "share_count": 7,
      "danmaku_count": 88,
      "coin_count": 42,
    })

    self.assertEqual(len(self.srv.events), 1)
    ev = self.srv.events[0]
    self.assertEqual(ev["type"], "work_online_updated")
    self.assertEqual(ev["data"]["stats_extra"], {"share_count": 7, "danmaku_count": 88, "coin_count": 42})
    self.assertEqual(ev["data"]["extra_metadata"]["stats_extra"]["danmaku_count"], 88)

    # Max 16 keys cap prioritizes newer keys and persists the same merged dict
    patched_cap = self.hub.patch_work_metrics(self.wid, {}, stats_extra=many_keys, source=_TEST_SOURCE)
    self.assertEqual(len(patched_cap["stats_extra"]), 16)
    self.assertIn("k_19", patched_cap["stats_extra"])
    self.assertNotIn("share_count", patched_cap["stats_extra"])
    detail_cap = self.db.get_work_detail(self.wid)
    self.assertEqual(detail_cap["extra_metadata"]["stats_extra"], patched_cap["stats_extra"])


if __name__ == "__main__":
  unittest.main()
