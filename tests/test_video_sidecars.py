"""通用视频伴随资产模块与生命周期接入单元测试 (tests/test_video_sidecars.py)。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
  sys.path.insert(0, PROJECT_ROOT)

from core.db.capabilities import SourceCapabilities
from core.db.database import MediaDatabase
from core.db.hub import MultiSourceDatabaseHub
from core.db.move_ops import move_work_to_creator
from core.db.scanner_probe import _scan_standard_disk_tree
from core.db.sidecars import (FOLDER_MARKER_FILENAME, SIDECARS_DIR_NAME, extract_sidecar_cover_override,
  merge_sibling_video_sidecars_extra, move_or_link_work_video_sidecars, read_folder_marker,
  reconcile_work_video_sidecars, remove_work_video_sidecars, resolve_sidecar_abs_path,
  rewrite_sidecar_extra_metadata_paths, write_folder_marker)
from core.routes.media import handle_media_routes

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


def _write_test_image(path: str, size: tuple[int, int] = (1920, 1080)) -> None:
  os.makedirs(os.path.dirname(path), exist_ok=True)
  img = Image.new("RGB", size, (32, 64, 96))
  img.save(path, format="JPEG")


def _write_bytes(path: str, data: bytes = b"0" * 128) -> None:
  os.makedirs(os.path.dirname(path), exist_ok=True)
  with open(path, "wb") as f:
    f.write(data)


def _write_json(path: str, obj: object) -> None:
  os.makedirs(os.path.dirname(path), exist_ok=True)
  with open(path, "w", encoding="utf-8") as f:
    json.dump(obj, f, ensure_ascii=False)


class _FakeContext:
  def __init__(self, server: object, path: str, *, method: str = "GET", query: dict[str, str] | None = None):
    self.server = server
    self.path = path
    self.method = method
    self._query = query or {}
    self.responses: list[tuple[int, bytes, str, dict[str, str]]] = []
    self.json_responses: list[tuple[int, object]] = []

  def q_int(self, name: str, default: int = 0) -> int:
    try:
      return int(self._query.get(name, default))
    except (TypeError, ValueError):
      return default

  def q_str(self, name: str, default: str = "") -> str:
    return str(self._query.get(name, default))

  def is_disconnected(self) -> bool:
    return False

  async def send_response(self, status: int, body: bytes, *, content_type: str = "",
    extra_headers: dict[str, str] | None = None, head_only: bool = False) -> None:
    self.responses.append((status, body, content_type, dict(extra_headers or {})))

  async def send_json(self, data: object, status: int = 200) -> None:
    self.json_responses.append((status, data))

  async def stream_file(self, full_path: str, *, head_only: bool = False, cache_control: str = "") -> None:
    self.responses.append((200, b"", "stream", {"Cache-Control": cache_control}))


class _FakeThumbs:
  async def ensure_thumbnail_result(self, full_path: str, **kwargs: object) -> tuple[bytes, bool]:
    return b"WEBP", False

  def make_video_fallback_poster(self, width: int, height: int) -> bytes:
    return b"FALLBACK"


class _FakeServer:
  def __init__(self, db: object):
    self.db = db
    self.thumbs = _FakeThumbs()


class TestVideoSidecars(unittest.TestCase):
  def setUp(self) -> None:
    self._tmp = tempfile.TemporaryDirectory()
    self.root = os.path.join(self._tmp.name, "library")
    os.makedirs(self.root, exist_ok=True)
    self.db_path = os.path.join(self._tmp.name, "mockvid.db")
    self.caps = _make_video_caps()
    self.db = MediaDatabase(self.db_path, library_root=self.root, capabilities=self.caps)

  def tearDown(self) -> None:
    self.db.close_all()
    self._tmp.cleanup()

  def test_folder_marker_write_read_and_scanner_probe_prefers_marker(self) -> None:
    fav_dir = os.path.join(self.root, "收藏夹", "我的精选")
    os.makedirs(fav_dir, exist_ok=True)
    _write_bytes(os.path.join(fav_dir, "BV1mark001-0.mp4"), b"video-data")
    self.assertIsNone(read_folder_marker(fav_dir))

    write_folder_marker(fav_dir, handle="fav_1001", external_id="1001", display_name="自定义精选",
      group_type="favorites")
    marker_path = os.path.join(fav_dir, FOLDER_MARKER_FILENAME)
    self.assertTrue(os.path.isfile(marker_path))
    self.assertFalse(os.path.exists(marker_path + ".tmp"))
    marker = read_folder_marker(fav_dir)
    self.assertEqual(marker, {"handle": "fav_1001", "external_id": "1001", "display_name": "自定义精选",
      "group_type": "favorites"})

    # Fault injection: corrupt marker JSON returns None gracefully
    bad_dir = os.path.join(self.root, "收藏夹", "损坏目录")
    os.makedirs(bad_dir, exist_ok=True)
    with open(os.path.join(bad_dir, FOLDER_MARKER_FILENAME), "w", encoding="utf-8") as f:
      f.write("{broken-json")
    self.assertIsNone(read_folder_marker(bad_dir))

    grouped, _folders, _files, aborted = _scan_standard_disk_tree(_TEST_SOURCE, self.root, None,
      favorites_subdir_name="收藏夹")
    self.assertFalse(aborted)
    bucket = grouped["fav:收藏夹/我的精选"]
    self.assertEqual(bucket["handle"], "fav_1001")
    self.assertEqual(bucket["external_id"], "1001")
    self.assertEqual(bucket["display_name"], "自定义精选")
    self.assertEqual(bucket["group_type"], "favorites")

    # End-to-end scan stores creator external_id in DB
    res = self.db.scan_library_folder(_TEST_SOURCE, self.root, probe_dimensions=False)
    self.assertTrue(res["ok"])
    conn = self.db._get_conn()
    crow = conn.execute("SELECT handle, external_id, display_name FROM creators WHERE source = ? AND handle = ?",
      (_TEST_SOURCE, "fav_1001")).fetchone()
    self.assertIsNotNone(crow)
    self.assertEqual(crow["external_id"], "1001")
    self.assertEqual(crow["display_name"], "自定义精选")

  def test_sparse_multip_scan_preserves_media_index_and_maps_sidecars(self) -> None:
    fav_dir = os.path.join(self.root, "收藏夹", "分P夹")
    os.makedirs(fav_dir, exist_ok=True)
    write_folder_marker(fav_dir, handle="fav_2001", external_id="2001", display_name="分P夹", group_type="favorites")
    # Missing P0 (-0.mp4) intentionally; only P1 and P2 exist on disk
    _write_bytes(os.path.join(fav_dir, "BV1sparse1-1.mp4"), b"p1-video")
    _write_bytes(os.path.join(fav_dir, "BV1sparse1-2.mp4"), b"p2-video")
    sc_dir = os.path.join(fav_dir, SIDECARS_DIR_NAME, "BV1sparse1")
    _write_test_image(os.path.join(sc_dir, "cover.jpg"), (1920, 1080))
    _write_json(os.path.join(sc_dir, "p001.danmaku.json"), [{"t": 1.0, "text": "hello"}])
    _write_json(os.path.join(sc_dir, "p001.sub.zh-CN.json"), [{"from": 0, "to": 2, "content": "你好"}])
    _write_json(os.path.join(sc_dir, "comments.json"), [{"id": 1, "content": "top"}])

    res = self.db.scan_library_folder(_TEST_SOURCE, self.root, probe_dimensions=False)
    self.assertTrue(res["ok"])
    conn = self.db._get_conn()
    wrow = conn.execute("SELECT id, cover_rel_path, cover_width, cover_height, has_video FROM works WHERE work_id = ?",
      ("BV1sparse1",)).fetchone()
    self.assertIsNotNone(wrow)
    wid = int(wrow["id"])
    self.assertEqual(wrow["has_video"], 1)
    self.assertEqual(wrow["cover_width"], 1920)
    self.assertEqual(wrow["cover_height"], 1080)
    self.assertTrue(str(wrow["cover_rel_path"]).endswith(".sidecars/BV1sparse1/cover.jpg"))

    m_indices = [
      int(r["media_index"])
      for r in conn.execute("SELECT media_index FROM media_files WHERE work_id = ? ORDER BY media_index ASC",
        (wid,)).fetchall()
    ]
    self.assertEqual(m_indices, [1, 2])

    # Review Focus #3: thumbnail lookup at index 0 still returns cover.jpg even when -0.mp4 is missing
    thumb = self.db.resolve_thumb_source_by_work(wid, 0)
    self.assertIsNotNone(thumb)
    self.assertTrue(thumb["is_sidecar_cover"])
    self.assertEqual(thumb["media_type"], "image")
    self.assertEqual(thumb["width"], 1920)
    self.assertEqual(thumb["height"], 1080)
    self.assertTrue(thumb["full_path"].endswith("cover.jpg"))

    # Missing cover on sparse multi-P work falls back to first existing media_file (P1) with sidecar_cover_missing=True
    os.remove(os.path.join(sc_dir, "cover.jpg"))
    thumb_fb = self.db.resolve_thumb_source_by_work(wid, 0)
    self.assertIsNotNone(thumb_fb)
    self.assertTrue(thumb_fb.get("sidecar_cover_missing"))
    self.assertTrue(thumb_fb["full_path"].endswith("BV1sparse1-1.mp4"))

    dm = self.db.resolve_sidecar_file_by_work(wid, "danmaku", media_index=1)
    self.assertIsNotNone(dm)
    self.assertTrue(dm["full_path"].endswith("p001.danmaku.json"))
    self.assertIsNone(self.db.resolve_sidecar_file_by_work(wid, "danmaku", media_index=0))

    sub = self.db.resolve_sidecar_file_by_work(wid, "subtitle", media_index=1, lan="zh-CN")
    self.assertIsNotNone(sub)
    self.assertTrue(sub["full_path"].endswith("p001.sub.zh-CN.json"))
    self.assertIsNone(self.db.resolve_sidecar_file_by_work(wid, "subtitle", media_index=1, lan="../x"))

    cm = self.db.resolve_sidecar_file_by_work(wid, "comments")
    self.assertIsNotNone(cm)
    self.assertTrue(cm["full_path"].endswith("comments.json"))

  def test_refresh_cover_and_counts_sets_cover_dims_and_summed_duration(self) -> None:
    folder_rel = "收藏夹/时长夹"
    folder_abs = os.path.join(self.root, *folder_rel.split("/"))
    cover_abs = os.path.join(folder_abs, SIDECARS_DIR_NAME, "BV1dur001", "cover.jpg")
    _write_test_image(cover_abs, (1920, 1080))
    _write_bytes(os.path.join(folder_abs, "BV1dur001-0.mp4"), b"v0")
    _write_bytes(os.path.join(folder_abs, "BV1dur001-1.mp4"), b"v1")

    self.db.upsert_crawled_works_batch([{
      "source": _TEST_SOURCE,
      "work_id": "BV1dur001",
      "creator_handle": "fav_3001",
      "creator_external_id": "3001",
      "creator_display_name": "时长夹",
      "creator_group_type": "favorites",
      "folder_rel_path": folder_rel,
      "title": "多P时长测试",
      "media_files": [
        {"media_index": 0, "rel_path": f"{folder_rel}/BV1dur001-0.mp4", "media_type": "video",
         "width": 1280, "height": 720, "duration_ms": 12000},
        {"media_index": 1, "rel_path": f"{folder_rel}/BV1dur001-1.mp4", "media_type": "video",
         "width": 1280, "height": 720, "duration_ms": 18000},
      ],
      "extra_metadata": {
        "cover": {"rel_path": f"{folder_rel}/.sidecars/BV1dur001/cover.jpg", "width": 1920, "height": 1080},
        "total_duration_ms": 50000,
      },
    }])
    conn = self.db._get_conn()
    wrow = conn.execute(
      "SELECT cover_rel_path, cover_type, cover_width, cover_height, cover_duration_ms, has_video FROM works WHERE work_id = ?",
      ("BV1dur001",)).fetchone()
    self.assertEqual(wrow["has_video"], 1)
    self.assertEqual(wrow["cover_type"], "image")
    self.assertEqual(wrow["cover_width"], 1920)
    self.assertEqual(wrow["cover_height"], 1080)
    self.assertEqual(wrow["cover_duration_ms"], 30000)
    self.assertEqual(wrow["cover_rel_path"], f"{folder_rel}/.sidecars/BV1dur001/cover.jpg")

    # Fallback to extra.total_duration_ms when media durations are 0
    conn.execute("UPDATE media_files SET duration_ms = 0")
    self.db._refresh_work_cover_and_counts(conn, conn.execute("SELECT id FROM works WHERE work_id = ?", ("BV1dur001",)).fetchone()["id"])
    wrow2 = conn.execute("SELECT cover_duration_ms FROM works WHERE work_id = ?", ("BV1dur001",)).fetchone()
    self.assertEqual(wrow2["cover_duration_ms"], 50000)

  def test_resolve_thumb_source_override_missing_and_trash_remap(self) -> None:
    folder_rel = "收藏夹/封面夹"
    folder_abs = os.path.join(self.root, *folder_rel.split("/"))
    cover_abs = os.path.join(folder_abs, SIDECARS_DIR_NAME, "BV1cov001", "cover.jpg")
    _write_test_image(cover_abs, (1600, 900))
    _write_bytes(os.path.join(folder_abs, "BV1cov001-0.mp4"), b"v0")
    _write_bytes(os.path.join(folder_abs, "BV1nocov-0.mp4"), b"v1")
    _write_json(os.path.join(folder_abs, SIDECARS_DIR_NAME, "BV1cov001", "comments.json"), [{"id": 1}])

    self.db.upsert_crawled_works_batch([
      {
        "source": _TEST_SOURCE,
        "work_id": "BV1cov001",
        "creator_handle": "fav_4001",
        "creator_group_type": "favorites",
        "folder_rel_path": folder_rel,
        "media_files": [{"media_index": 0, "rel_path": f"{folder_rel}/BV1cov001-0.mp4", "media_type": "video",
                         "width": 1280, "height": 720, "duration_ms": 5000}],
        "extra_metadata": {
          "cover": {"rel_path": f"{folder_rel}/.sidecars/BV1cov001/cover.jpg", "width": 1600, "height": 900},
          "comments": {"rel_path": f"{folder_rel}/.sidecars/BV1cov001/comments.json"},
        },
      },
      {
        "source": _TEST_SOURCE,
        "work_id": "BV1nocov",
        "creator_handle": "fav_4001",
        "creator_group_type": "favorites",
        "folder_rel_path": folder_rel,
        "media_files": [{"media_index": 0, "rel_path": f"{folder_rel}/BV1nocov-0.mp4", "media_type": "video",
                         "width": 1280, "height": 720, "duration_ms": 5000}],
      },
    ])
    conn = self.db._get_conn()
    wid_cov = int(conn.execute("SELECT id FROM works WHERE work_id = ?", ("BV1cov001",)).fetchone()["id"])
    wid_nocov = int(conn.execute("SELECT id FROM works WHERE work_id = ?", ("BV1nocov",)).fetchone()["id"])

    thumb_cov = self.db.resolve_thumb_source_by_work(wid_cov, 0)
    self.assertIsNotNone(thumb_cov)
    self.assertEqual(thumb_cov["media_type"], "image")
    self.assertTrue(thumb_cov["is_sidecar_cover"])
    self.assertEqual(thumb_cov["width"], 1600)
    self.assertEqual(thumb_cov["height"], 900)

    thumb_nocov = self.db.resolve_thumb_source_by_work(wid_nocov, 0)
    self.assertIsNotNone(thumb_nocov)
    self.assertTrue(thumb_nocov.get("sidecar_cover_missing"))

    # /api/thumb route sends Cache-Control: no-store, max-age=0 when sidecar_cover_missing
    hub = MultiSourceDatabaseHub({_TEST_SOURCE: self.db})
    srv = _FakeServer(hub)
    ctx = _FakeContext(srv, f"/api/thumb/{wid_nocov}/0", query={"source": _TEST_SOURCE})
    handled = asyncio.run(handle_media_routes(ctx))
    self.assertTrue(handled)
    self.assertEqual(len(ctx.responses), 1)
    self.assertEqual(ctx.responses[0][3].get("Cache-Control"), "no-store, max-age=0")

    # Trash folder remap for both cover thumb and sidecar comments
    trashed_rel = ".phanes_trash/folder_4001"
    trashed_abs = os.path.join(self.root, *trashed_rel.split("/"))
    os.makedirs(os.path.dirname(trashed_abs), exist_ok=True)
    os.replace(folder_abs, trashed_abs)
    cid = int(conn.execute("SELECT id FROM creators WHERE handle = ?", ("fav_4001",)).fetchone()["id"])
    conn.execute("UPDATE creators SET trashed_at = 100 WHERE id = ?", (cid,))
    conn.execute("UPDATE works SET trashed_at = 100 WHERE creator_id = ?", (cid,))
    conn.execute(
      """
      INSERT INTO trash_folders(source, creator_id, handle, display_name, folder_rel_path, trashed_rel_path, trashed_at, expires_at)
      VALUES (?, ?, ?, ?, ?, ?, 100, 999999999)
      """,
      (_TEST_SOURCE, cid, "fav_4001", "封面夹", folder_rel, trashed_rel),
    )
    conn.commit()

    thumb_trashed = self.db.resolve_thumb_source_by_work(wid_cov, 0)
    self.assertIsNotNone(thumb_trashed)
    self.assertTrue(thumb_trashed["is_sidecar_cover"])
    self.assertIn(".phanes_trash", thumb_trashed["full_path"])

    comments_trashed = self.db.resolve_sidecar_file_by_work(wid_cov, "comments")
    self.assertIsNotNone(comments_trashed)
    self.assertIn(".phanes_trash", comments_trashed["full_path"])

  def test_path_traversal_rejected_and_sibling_delete_and_merge_isolation(self) -> None:
    outside_jpg = os.path.join(self._tmp.name, "outside.jpg")
    _write_test_image(outside_jpg, (300, 200))
    self.assertIsNone(resolve_sidecar_abs_path(self.root, "../outside.jpg"))
    self.assertIsNone(resolve_sidecar_abs_path(self.root, "a/../../outside.jpg"))
    self.assertIsNone(extract_sidecar_cover_override({"cover": {"rel_path": "../outside.jpg"}}, self.root))

    dir_a_rel = "收藏夹/夹A"
    dir_b_rel = "收藏夹/夹B"
    dir_a_abs = os.path.join(self.root, *dir_a_rel.split("/"))
    dir_b_abs = os.path.join(self.root, *dir_b_rel.split("/"))
    _write_bytes(os.path.join(dir_a_abs, "BV1sib001-0.mp4"), b"a-vid")
    _write_bytes(os.path.join(dir_b_abs, "BV1sib001-0.mp4"), b"b-vid")
    _write_test_image(os.path.join(dir_a_abs, SIDECARS_DIR_NAME, "BV1sib001", "cover.jpg"), (800, 450))
    _write_test_image(os.path.join(dir_b_abs, SIDECARS_DIR_NAME, "BV1sib001", "cover.jpg"), (800, 450))
    _write_json(os.path.join(dir_a_abs, SIDECARS_DIR_NAME, "BV1sib001", "p000.danmaku.json"), [{"t": 1}])
    _write_json(os.path.join(dir_b_abs, SIDECARS_DIR_NAME, "BV1sib001", "p000.danmaku.json"), [{"t": 2}])
    _write_json(os.path.join(dir_a_abs, SIDECARS_DIR_NAME, "BV1sib001", "p000.sub.zh-CN.json"), [{"c": "A"}])
    _write_json(os.path.join(dir_b_abs, SIDECARS_DIR_NAME, "BV1sib001", "p000.sub.zh-CN.json"), [{"c": "B"}])
    _write_json(os.path.join(dir_a_abs, SIDECARS_DIR_NAME, "BV1sib001", "comments.json"), [{"c": "A"}])
    _write_json(os.path.join(dir_b_abs, SIDECARS_DIR_NAME, "BV1sib001", "comments.json"), [{"c": "B"}])

    # Disable work_moves_across_creators to keep two independent sibling rows in Folder A and Folder B
    self.db.set_capabilities(SourceCapabilities(
      scan_mode="standard", supports_video_sidecars=True, favorites_subdir_name="收藏夹",
      match_favorites_by_folder=True, work_moves_across_creators=False,
    ))
    self.db.upsert_crawled_works_batch([{
      "source": _TEST_SOURCE,
      "work_id": "BV1sib001",
      "creator_handle": "fav_a",
      "creator_external_id": "5001",
      "creator_group_type": "favorites",
      "folder_rel_path": dir_a_rel,
      "media_files": [{"media_index": 0, "rel_path": f"{dir_a_rel}/BV1sib001-0.mp4", "media_type": "video"}],
      "extra_metadata": {
        "cover": {"rel_path": f"{dir_a_rel}/.sidecars/BV1sib001/cover.jpg", "width": 800, "height": 450},
        "parts": [{"index": 0, "title": "旧标题", "danmaku_rel_path": f"{dir_a_rel}/.sidecars/BV1sib001/p000.danmaku.json",
                   "subtitles": [{"lan": "zh-CN", "rel_path": f"{dir_a_rel}/.sidecars/BV1sib001/p000.sub.zh-CN.json"}]}],
        "comments": {"rel_path": f"{dir_a_rel}/.sidecars/BV1sib001/comments.json"},
      },
    }])
    # Upsert Folder B sibling with richer shared metadata
    self.db.upsert_crawled_works_batch([{
      "source": _TEST_SOURCE,
      "work_id": "BV1sib001",
      "creator_handle": "fav_b",
      "creator_group_type": "favorites",
      "folder_rel_path": dir_b_rel,
      "media_files": [{"media_index": 0, "rel_path": f"{dir_b_rel}/BV1sib001-0.mp4", "media_type": "video"}],
      "extra_metadata": {
        "cover": {"rel_path": f"{dir_b_rel}/.sidecars/BV1sib001/cover.jpg", "width": 800, "height": 450},
        "parts": [{"index": 0, "title": "新标题", "cid": 999, "duration_ms": 42000, "danmaku_count": 88,
                   "danmaku_rel_path": f"{dir_b_rel}/.sidecars/BV1sib001/p000.danmaku.json",
                   "subtitles": [{"lan": "zh-CN", "lan_doc": "中文", "rel_path": f"{dir_b_rel}/.sidecars/BV1sib001/p000.sub.zh-CN.json"}]}],
        "comments": {"rel_path": f"{dir_b_rel}/.sidecars/BV1sib001/comments.json"},
        "stats_extra": {"coin": 12, "share": 5},
        "total_duration_ms": 42000,
      },
    }])

    conn = self.db._get_conn()
    row_a = conn.execute(
      "SELECT w.id, w.extra_metadata_json FROM works w JOIN creators c ON c.id = w.creator_id WHERE c.handle = 'fav_a'"
    ).fetchone()
    extra_a = json.loads(row_a["extra_metadata_json"])
    self.assertEqual(extra_a["cover"]["rel_path"], f"{dir_a_rel}/.sidecars/BV1sib001/cover.jpg")
    self.assertEqual(extra_a["comments"]["rel_path"], f"{dir_a_rel}/.sidecars/BV1sib001/comments.json")
    self.assertEqual(extra_a["parts"][0]["danmaku_rel_path"], f"{dir_a_rel}/.sidecars/BV1sib001/p000.danmaku.json")
    self.assertEqual(extra_a["parts"][0]["subtitles"][0]["rel_path"],
      f"{dir_a_rel}/.sidecars/BV1sib001/p000.sub.zh-CN.json")
    # Shared metadata WAS backfilled into Folder A
    self.assertEqual(extra_a["parts"][0]["title"], "新标题")
    self.assertEqual(extra_a["parts"][0]["cid"], 999)
    self.assertEqual(extra_a["parts"][0]["duration_ms"], 42000)
    self.assertEqual(extra_a["parts"][0]["danmaku_count"], 88)
    self.assertEqual(extra_a["stats_extra"], {"coin": 12, "share": 5})
    self.assertEqual(extra_a["total_duration_ms"], 42000)

    # Deleting Folder A work deletes ONLY Folder A's .sidecars/BV1sib001 and prunes empty .sidecars/
    self.db.delete_work(int(row_a["id"]), delete_disk_files=True)
    self.assertFalse(os.path.exists(os.path.join(dir_a_abs, SIDECARS_DIR_NAME, "BV1sib001")))
    self.assertFalse(os.path.exists(os.path.join(dir_a_abs, SIDECARS_DIR_NAME)))
    self.assertTrue(os.path.isfile(os.path.join(dir_b_abs, SIDECARS_DIR_NAME, "BV1sib001", "cover.jpg")))

  def test_sibling_merge_blocks_missing_local_paths_and_cover_stat_leakage(self) -> None:
    cur_a = {
      "cover": {"rel_path": "夹A/.sidecars/BV1leak/cover.jpg", "width": 800, "height": 450, "file_size": 111},
      "parts": [
        {"index": 0, "title": "旧P1", "subtitles": [{"lan": "zh-CN", "rel_path": "夹A/.sidecars/BV1leak/p000.sub.zh-CN.json", "file_size": 22}]},
      ],
    }
    inc_b = {
      "cover": {"rel_path": "夹B/.sidecars/BV1leak/cover.jpg", "width": 1920, "height": 1080, "file_size": 9999, "url": "https://example.invalid/c.jpg"},
      "comments": {"rel_path": "夹B/.sidecars/BV1leak/comments.json", "file_size": 888},
      "parts": [
        {
          "index": 0, "title": "新P1", "cid": 77,
          "danmaku_rel_path": "夹B/.sidecars/BV1leak/p000.danmaku.json",
          "subtitles": [
            {"lan": "zh-CN", "lan_doc": "中文", "rel_path": "夹B/.sidecars/BV1leak/p000.sub.zh-CN.json", "file_size": 555},
            {"lan": "en-US", "lan_doc": "English", "rel_path": "夹B/.sidecars/BV1leak/p000.sub.en-US.json", "file_size": 666},
          ],
        },
      ],
    }
    merged_a = merge_sibling_video_sidecars_extra(cur_a, inc_b, is_primary=False)
    # Folder A retains its own cover stats & rel_path, backfills shared url
    self.assertEqual(merged_a["cover"], {
      "rel_path": "夹A/.sidecars/BV1leak/cover.jpg", "width": 800, "height": 450, "file_size": 111,
      "url": "https://example.invalid/c.jpg",
    })
    # Missing comments/danmaku/en-US subtitle MUST NOT copy Folder B's rel_path into Folder A
    self.assertNotIn("comments", merged_a)
    self.assertNotIn("danmaku_rel_path", merged_a["parts"][0])
    self.assertEqual(merged_a["parts"][0]["title"], "新P1")
    self.assertEqual(merged_a["parts"][0]["cid"], 77)
    self.assertEqual(merged_a["parts"][0]["subtitles"], [{
      "lan": "zh-CN", "lan_doc": "中文", "rel_path": "夹A/.sidecars/BV1leak/p000.sub.zh-CN.json", "file_size": 22,
    }])

    # When Folder A has no cover/comments at all, foreign file-local fields must not be inserted
    merged_empty = merge_sibling_video_sidecars_extra({}, inc_b, is_primary=False)
    self.assertEqual(merged_empty["cover"], {"url": "https://example.invalid/c.jpg"})
    self.assertNotIn("comments", merged_empty)
    self.assertNotIn("danmaku_rel_path", merged_empty["parts"][0])
    self.assertNotIn("subtitles", merged_empty["parts"][0])

    # File-local-only cover from Folder B is omitted entirely when Folder A has no cover
    inc_local_only = {"cover": {"rel_path": "夹B/.sidecars/BV1leak/cover.jpg", "width": 1920, "height": 1080, "file_size": 9999}}
    self.assertNotIn("cover", merge_sibling_video_sidecars_extra({}, inc_local_only, is_primary=False))

  def test_cross_folder_move_non_shared_shared_and_rollback(self) -> None:
    src_rel = "收藏夹/源夹"
    dst_rel = "收藏夹/目标夹"
    src_abs = os.path.join(self.root, *src_rel.split("/"))
    dst_abs = os.path.join(self.root, *dst_rel.split("/"))
    _write_bytes(os.path.join(src_abs, "BV1mov001-0.mp4"), b"mov-vid")
    _write_test_image(os.path.join(src_abs, SIDECARS_DIR_NAME, "BV1mov001", "cover.jpg"), (640, 360))
    _write_json(os.path.join(src_abs, SIDECARS_DIR_NAME, "BV1mov001", "p000.danmaku.json"), [{"t": 1}])
    _write_json(os.path.join(src_abs, SIDECARS_DIR_NAME, "BV1mov001", "p000.sub.en.json"), [{"c": "hi"}])
    _write_json(os.path.join(src_abs, SIDECARS_DIR_NAME, "BV1mov001", "comments.json"), [{"id": 9}])

    self.db.upsert_crawled_works_batch([{
      "source": _TEST_SOURCE,
      "work_id": "BV1mov001",
      "creator_handle": "fav_src",
      "creator_group_type": "favorites",
      "folder_rel_path": src_rel,
      "media_files": [{"media_index": 0, "rel_path": f"{src_rel}/BV1mov001-0.mp4", "media_type": "video"}],
      "extra_metadata": {
        "cover": {"rel_path": f"{src_rel}/.sidecars/BV1mov001/cover.jpg", "width": 640, "height": 360},
        "parts": [{"index": 0, "danmaku_rel_path": f"{src_rel}/.sidecars/BV1mov001/p000.danmaku.json",
                   "subtitles": [{"lan": "en", "rel_path": f"{src_rel}/.sidecars/BV1mov001/p000.sub.en.json"}]}],
        "comments": {"rel_path": f"{src_rel}/.sidecars/BV1mov001/comments.json"},
      },
    }])
    conn = self.db._get_conn()
    wid = int(conn.execute("SELECT id FROM works WHERE work_id = ?", ("BV1mov001",)).fetchone()["id"])

    # Inject failure during disk phase after sidecar move -> rollback must restore source .sidecars/BV1mov001
    with patch("core.db.move_ops.rewrite_sidecar_extra_metadata_paths", side_effect=RuntimeError("disk-phase-boom")):
      with self.assertRaises(RuntimeError):
        move_work_to_creator(self.db, wid, {"handle": "fav_dst", "name": "目标夹", "folder_rel_path": dst_rel})
    self.assertTrue(os.path.isfile(os.path.join(src_abs, SIDECARS_DIR_NAME, "BV1mov001", "cover.jpg")))
    self.assertFalse(os.path.exists(os.path.join(dst_abs, SIDECARS_DIR_NAME, "BV1mov001")))

    # Successful non-shared move
    res = move_work_to_creator(self.db, wid, {"handle": "fav_dst", "name": "目标夹", "folder_rel_path": dst_rel})
    self.assertTrue(res["moved"])
    self.assertFalse(os.path.exists(os.path.join(src_abs, SIDECARS_DIR_NAME, "BV1mov001")))
    self.assertTrue(os.path.isfile(os.path.join(dst_abs, SIDECARS_DIR_NAME, "BV1mov001", "cover.jpg")))
    row_after = conn.execute("SELECT cover_rel_path, extra_metadata_json FROM works WHERE id = ?", (wid,)).fetchone()
    self.assertEqual(row_after["cover_rel_path"], f"{dst_rel}/.sidecars/BV1mov001/cover.jpg")
    extra_after = json.loads(row_after["extra_metadata_json"])
    self.assertEqual(extra_after["cover"]["rel_path"], f"{dst_rel}/.sidecars/BV1mov001/cover.jpg")
    self.assertEqual(extra_after["comments"]["rel_path"], f"{dst_rel}/.sidecars/BV1mov001/comments.json")
    self.assertEqual(extra_after["parts"][0]["danmaku_rel_path"], f"{dst_rel}/.sidecars/BV1mov001/p000.danmaku.json")
    self.assertEqual(extra_after["parts"][0]["subtitles"][0]["rel_path"], f"{dst_rel}/.sidecars/BV1mov001/p000.sub.en.json")

    # Inject failure during DB phase after disk move -> rollback must restore files AND DB cover_rel_path
    dst3_rel = "收藏夹/目标夹3"
    dst3_abs = os.path.join(self.root, *dst3_rel.split("/"))
    with patch.object(self.db, "_refresh_creator_stats", side_effect=RuntimeError("db-phase-boom")):
      with self.assertRaises(RuntimeError):
        move_work_to_creator(self.db, wid, {"handle": "fav_dst3", "name": "目标夹3", "folder_rel_path": dst3_rel})
    self.assertTrue(os.path.isfile(os.path.join(dst_abs, "BV1mov001-0.mp4")))
    self.assertTrue(os.path.isfile(os.path.join(dst_abs, SIDECARS_DIR_NAME, "BV1mov001", "cover.jpg")))
    self.assertFalse(os.path.exists(os.path.join(dst3_abs, "BV1mov001-0.mp4")))
    self.assertFalse(os.path.exists(os.path.join(dst3_abs, SIDECARS_DIR_NAME, "BV1mov001")))
    row_rb = conn.execute("SELECT cover_rel_path FROM works WHERE id = ?", (wid,)).fetchone()
    self.assertEqual(row_rb["cover_rel_path"], f"{dst_rel}/.sidecars/BV1mov001/cover.jpg")

    # Shared keep_source move preserves source .sidecars/ and rollback cleans destination copy
    dst2_abs = os.path.join(self.root, "收藏夹", "目标夹2")
    rollback_ops: list[tuple[str, str, bool]] = []
    changed = move_or_link_work_video_sidecars(dst_abs, dst2_abs, "BV1mov001", keep_source=True,
      rollback_ops=rollback_ops)
    self.assertTrue(changed)
    self.assertTrue(os.path.isfile(os.path.join(dst_abs, SIDECARS_DIR_NAME, "BV1mov001", "cover.jpg")))
    self.assertTrue(os.path.isfile(os.path.join(dst2_abs, SIDECARS_DIR_NAME, "BV1mov001", "cover.jpg")))
    from core.db.sidecars import rollback_move_ops_entries
    rollback_move_ops_entries(rollback_ops)
    self.assertTrue(os.path.isfile(os.path.join(dst_abs, SIDECARS_DIR_NAME, "BV1mov001", "cover.jpg")))
    self.assertFalse(os.path.exists(os.path.join(dst2_abs, SIDECARS_DIR_NAME, "BV1mov001")))

  def test_stage2_probe_preserves_sidecar_cover_and_summed_duration(self) -> None:
    folder_rel = "收藏夹/探测夹"
    folder_abs = os.path.join(self.root, *folder_rel.split("/"))
    os.makedirs(folder_abs, exist_ok=True)
    _write_bytes(os.path.join(folder_abs, "BV1prb001-0.mp4"), b"v0")
    _write_bytes(os.path.join(folder_abs, "BV1prb001-1.mp4"), b"v1")
    _write_test_image(os.path.join(folder_abs, SIDECARS_DIR_NAME, "BV1prb001", "cover.jpg"), (1920, 1080))
    from core.media_probe import MediaProbeResult
    fake_probe = lambda path, file_size=0: MediaProbeResult(
      media_type="video", width=1280, height=720, duration_ms=10000 if path.endswith("-0.mp4") else 25000, bitrate=1000)
    with patch("core.db.scanner_probe.probe_media_file", side_effect=fake_probe):
      res = self.db.scan_library_folder(_TEST_SOURCE, self.root, probe_dimensions=True)
    self.assertTrue(res["ok"])
    conn = self.db._get_conn()
    wrow = conn.execute(
      "SELECT cover_type, cover_width, cover_height, cover_duration_ms, has_video FROM works WHERE work_id = 'BV1prb001'"
    ).fetchone()
    self.assertEqual(wrow["has_video"], 1)
    self.assertEqual(wrow["cover_type"], "image")
    self.assertEqual(wrow["cover_width"], 1920)
    self.assertEqual(wrow["cover_height"], 1080)
    self.assertEqual(wrow["cover_duration_ms"], 35000)

  def test_ingest_stores_and_backfills_creator_external_id(self) -> None:
    self.db.upsert_crawled_works_batch([{
      "source": _TEST_SOURCE,
      "work_id": "BV1ext001",
      "creator_handle": "fav_ext",
      "creator_group_type": "favorites",
      "folder_rel_path": "收藏夹/外部ID",
      "media_files": [{"media_index": 0, "rel_path": "收藏夹/外部ID/BV1ext001-0.mp4", "media_type": "video"}],
    }])
    conn = self.db._get_conn()
    self.assertEqual(conn.execute("SELECT external_id FROM creators WHERE handle = 'fav_ext'").fetchone()["external_id"], "")

    self.db.upsert_crawled_works_batch([{
      "source": _TEST_SOURCE,
      "work_id": "BV1ext001",
      "creator_handle": "fav_ext",
      "creator_external_id": "998877",
      "creator_group_type": "favorites",
      "folder_rel_path": "收藏夹/外部ID",
      "media_files": [{"media_index": 0, "rel_path": "收藏夹/外部ID/BV1ext001-0.mp4", "media_type": "video"}],
    }])
    self.assertEqual(conn.execute("SELECT external_id FROM creators WHERE handle = 'fav_ext'").fetchone()["external_id"],
      "998877")


if __name__ == "__main__":
  unittest.main()
