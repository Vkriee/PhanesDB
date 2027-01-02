"""Tests for Douyin local favorites (auto-unfavorite after download)."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from plugins.douyin import config as dy_config
from plugins.douyin import media_pipeline as dy_mp
from plugins.douyin import media_serializer as dy_ms
from plugins.douyin import spider as dy_spider
from plugins.douyin.api_client import DouyinAuthError
from plugins.douyin.library_index import Library
from plugins.douyin.models import DouyinAudioItem, DouyinCollection, DouyinMediaItem, DouyinWork


PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugins" / "douyin"


class _FakeSpider:
  def __init__(self) -> None:
    self.name = "test_dy"
    self._queued: set[str] = set()
    self._pending_works: dict[tuple[str, str], dy_ms.PendingWorkState] = {}
    self.enqueued: list[object] = []
    self.blacklisted_ids: set[str] = set()
    self.stats: dict[str, int] = {
      "tweets": 0, "tags": 0, "queued": 0, "downloaded": 0, "copied": 0, "skipped": 0, "failed": 0, "bytes": 0,
    }

  def enqueue_request(self, req: object, *, front: bool = False) -> None:
    self.enqueued.append(req)

  async def resolve_original_play(self, request: object, response: object) -> None:
    pass

  async def save_media(self, request: object, response: object) -> None:
    pass

  async def on_download_error(self, request: object, exc: Exception) -> None:
    pass


class _FakeResponse:
  def __init__(self, *, url: str, meta: dict[str, object], status_code: int = 200,
    headers: dict[str, str] | None = None, saved_path: str = "", bytes_written: int = 0) -> None:
    self.meta = meta
    self.response = httpx.Response(status_code=status_code, headers=headers or {}, request=httpx.Request("GET", url))
    self.saved_path = saved_path
    self.bytes_written = bytes_written


def _make_work(aweme_id: str, *, num_images: int = 1, with_audio: bool = False, aweme_type: int = 68,
  empty_url_idx: int | None = None) -> DouyinWork:
  items = [
    DouyinMediaItem(
      index=i,
      media_type="image",
      urls=[] if i == empty_url_idx else [f"https://cdn.example.com/{aweme_id}-{i}.jpg"],
      ext="jpg",
      width=100,
      height=100,
    )
    for i in range(num_images)
  ]
  audio = DouyinAudioItem(urls=[f"https://cdn.example.com/{aweme_id}.mp3"], title="BGM", author="A", duration_ms=5000) if with_audio else None
  return DouyinWork(
    aweme_id=aweme_id,
    aweme_type=aweme_type,
    media_type=2 if num_images else 4,
    post_type="images" if num_images else "video",
    title=f"W {aweme_id}",
    content_text="",
    author_uid="u1",
    author_sec_uid="MS4wLjABAAAA_test_author",
    author_name="Author",
    author_avatar_url="",
    source_url=f"https://www.douyin.com/note/{aweme_id}",
    create_time=1700000000,
    media_items=items,
    audio=audio,
  )


class TestDouyinLocalFavoritesConfig(unittest.TestCase):
  def test_default_config_schema_and_reload(self) -> None:
    default_cfg = json.loads((PLUGIN_ROOT / "default_config.json").read_text(encoding="utf-8"))
    self.assertIs(default_cfg["crawler"]["enable_local_favorites"], False)

    schema = json.loads((PLUGIN_ROOT / "config_schema.json").read_text(encoding="utf-8"))
    core_page = next(p for p in schema["pages"] if p["id"] == "core")
    switches_sec = next(s for s in core_page["sections"] if s["id"] == "switches")
    field = next(f for f in switches_sec["fields"] if f["key"] == "crawler.enable_local_favorites")
    self.assertEqual(field["label"], "开启本地收藏夹功能")
    self.assertEqual(field["type"], "boolean")

    orig = dy_config.enable_local_favorites
    try:
      with tempfile.TemporaryDirectory() as td:
        (Path(td) / "default_config.json").write_text(json.dumps(default_cfg), encoding="utf-8")
        dy_config.reload(td)
        self.assertIs(dy_config.enable_local_favorites, False)

        cfg_on = json.loads(json.dumps(default_cfg))
        cfg_on["crawler"]["enable_local_favorites"] = True
        (Path(td) / "config.json").write_text(json.dumps(cfg_on), encoding="utf-8")
        dy_config.reload(td)
        self.assertIs(dy_config.enable_local_favorites, True)
    finally:
      dy_config.enable_local_favorites = orig


class TestDouyinLocalFavoritesCompletion(unittest.IsolatedAsyncioTestCase):
  async def test_marks_candidate_only_when_all_visuals_and_audio_succeed(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      lib_root = os.path.join(td, "lib")
      subpath = os.path.join(lib_root, "收藏夹", "本地收藏夹")
      os.makedirs(subpath, exist_ok=True)
      Library.load(lib_root, force=True)

      # Pre-seed existing and reusable works
      (Path(subpath) / "7400000000000000001-0.jpg").write_bytes(b"EXIST")
      seed_dir = Path(lib_root) / "SeedAuthor"
      seed_dir.mkdir(parents=True, exist_ok=True)
      (seed_dir / "7400000000000000002-0.jpg").write_bytes(b"REUSE")
      Library.load(lib_root, force=True)

      spider = _FakeSpider()
      spider.blacklisted_ids = {"7400000000000000005"}
      works = [
        _make_work("7400000000000000001", num_images=1, aweme_type=68),  # existing
        _make_work("7400000000000000002", num_images=1, aweme_type=68),  # reused
        _make_work("7400000000000000003", num_images=2, with_audio=True, aweme_type=68),  # fresh ok
        _make_work("7400000000000000004", num_images=2, with_audio=False, aweme_type=68),  # 1 fails
        _make_work("7400000000000000005", num_images=1, aweme_type=68),  # blacklisted
        _make_work("7400000000000000006", num_images=2, empty_url_idx=1, aweme_type=68),  # missing url
        _make_work("7400000000000000007", num_images=1, with_audio=True, aweme_type=0),  # audio fails
      ]
      res = await dy_mp.process_works_batch(
        spider,
        works,
        creator_handle="favorites_999",
        creator_display_name="本地收藏夹",
        subpath=subpath,
        folder_rel_path="收藏夹/本地收藏夹",
        library_root=lib_root,
        emit_fn=lambda _t, _d: None,
        creator_group_name="收藏夹",
        creator_group_type="favorites",
        creator_favcat_name="本地收藏夹",
        mark_local_fav_uncollect=True,
      )
      self.assertEqual(res["local_fav_queued"], 2)  # existing + reused (Wait: or all non-excluded eligible)

      # Before async downloads finish, only existing & reused are complete
      candidates = getattr(spider, "_local_fav_uncollect_candidates", {})
      self.assertEqual(set(candidates.keys()), {"7400000000000000001", "7400000000000000002"})

      # Complete work 3 (img0, img1, then audio) -> should appear only after audio
      req_map = {(r.meta["work_id"], r.meta.get("media_index"), bool(r.meta.get("is_audio"))): r for r in spider.enqueued}

      def _save_file(req: object, data: bytes) -> _FakeResponse:
        sp = str(req.meta["save_path"])
        Path(sp).write_bytes(data)
        return _FakeResponse(url=str(req.request.url), meta=req.meta, saved_path=sp, bytes_written=len(data))

      r3_0 = req_map[("7400000000000000003", 0, False)]
      r3_1 = req_map[("7400000000000000003", 1, False)]
      r3_a = req_map[("7400000000000000003", None, True)]
      await dy_mp.save_media_response(spider, r3_0, _save_file(r3_0, b"IMG0"), lambda _t, _d: None)
      await dy_mp.save_media_response(spider, r3_1, _save_file(r3_1, b"IMG1"), lambda _t, _d: None)
      self.assertNotIn("7400000000000000003", spider._local_fav_uncollect_candidates)
      await dy_mp.save_media_response(spider, r3_a, _save_file(r3_a, b"ID3AUDIO00000000"), lambda _t, _d: None)
      self.assertIn("7400000000000000003", spider._local_fav_uncollect_candidates)

      # Work 4: img0 succeeds, img1 fails -> must NOT be added
      r4_0 = req_map[("7400000000000000004", 0, False)]
      r4_1 = req_map[("7400000000000000004", 1, False)]
      await dy_mp.save_media_response(spider, r4_0, _save_file(r4_0, b"IMG0"), lambda _t, _d: None)
      await dy_mp.save_media_response(
        spider,
        r4_1,
        _FakeResponse(url=str(r4_1.request.url), meta={**r4_1.meta, "fallback_urls": []}, status_code=404),
        lambda _t, _d: None,
      )
      self.assertNotIn("7400000000000000004", spider._local_fav_uncollect_candidates)

      # Work 6: img0 succeeds, img1 had empty url -> must NOT be added
      r6_0 = req_map[("7400000000000000006", 0, False)]
      await dy_mp.save_media_response(spider, r6_0, _save_file(r6_0, b"IMG0"), lambda _t, _d: None)
      self.assertNotIn("7400000000000000006", spider._local_fav_uncollect_candidates)

      # Work 7: visual succeeds, audio fails -> must NOT be added
      r7_0 = req_map[("7400000000000000007", 0, False)]
      r7_a = req_map[("7400000000000000007", None, True)]
      await dy_mp.save_media_response(spider, r7_0, _save_file(r7_0, b"IMG0"), lambda _t, _d: None)
      await dy_mp.save_media_response(
        spider,
        r7_a,
        _FakeResponse(url=str(r7_a.request.url), meta={**r7_a.meta, "fallback_urls": []}, status_code=500),
        lambda _t, _d: None,
      )
      self.assertNotIn("7400000000000000007", spider._local_fav_uncollect_candidates)

  async def test_flush_local_favorite_unfavorites_fault_injection(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      qpath = os.path.join(td, "pending_unfavorite.json")
      candidates = {
        "7400000000000001001": 68,
        "7400000000000001002": 0,
        "7400000000000001003": 0,
      }
      called: list[str] = []

      async def _fake_uncollect(aid: str, *, aweme_type: int = 0, uid: str = "") -> tuple[bool, int, str]:
        called.append(aid)
        if aid == "7400000000000001001":
          return True, 0, ""
        if aid == "7400000000000001002":
          return False, 2154, "rate_limit"
        return True, 0, ""

      ok_count, queued_count = await dy_spider.flush_local_favorite_unfavorites(
        candidates, uid="u1", queue_path=qpath, delay_sec=0.0, uncollect_fn=_fake_uncollect,
      )
      self.assertEqual(ok_count, 2)
      self.assertEqual(queued_count, 1)
      self.assertEqual(called, ["7400000000000001001", "7400000000000001002", "7400000000000001003"])
      self.assertEqual([it["aweme_id"] for it in dy_config.load_pending_unfavorites(qpath)], ["7400000000000001002"])

      # Auth error persists all remaining items without calling further
      qpath2 = os.path.join(td, "pending_unfavorite2.json")

      async def _auth_fail(aid: str, *, aweme_type: int = 0, uid: str = "") -> tuple[bool, int, str]:
        raise DouyinAuthError("expired")

      ok2, queued2 = await dy_spider.flush_local_favorite_unfavorites(
        {"7400000000000002001": 0, "7400000000000002002": 68},
        uid="u1",
        queue_path=qpath2,
        delay_sec=0.0,
        uncollect_fn=_auth_fail,
      )
      self.assertEqual(ok2, 0)
      self.assertEqual(queued2, 2)
      self.assertEqual(
        [it["aweme_id"] for it in dy_config.load_pending_unfavorites(qpath2)],
        ["7400000000000002001", "7400000000000002002"],
      )

  async def test_crawl_single_collection_respects_switch_name_and_disabled(self) -> None:
    orig_on = dy_config.enable_local_favorites
    orig_disabled = set(dy_config.disabled_collects_ids)
    orig_lib = dy_config.library_path
    orig_mode = dy_config.run_mode
    try:
      with tempfile.TemporaryDirectory() as td:
        dy_config.library_path = td
        dy_config.run_mode = dy_config.MODE_UPDATE
        Library.load(td, force=True)

        body = {
          "status_code": 0,
          "has_more": 0,
          "cursor": 0,
          "aweme_list": [{
            "aweme_id": "7400000000000009001",
            "aweme_type": 0,
            "desc": "demo",
            "create_time": 1700000000,
            "author": {"uid": "1", "sec_uid": "MS4wLjABAAAA_a", "nickname": "A"},
            "video": {"play_addr": {"url_list": ["https://cdn.example.com/v.mp4"]}, "width": 720, "height": 1280},
          }],
        }

        for label, sw_on, col_name, disabled, expected_flag in [
          ("off", False, "本地收藏夹", set(), False),
          ("other_name", True, "日常", set(), False),
          ("disabled", True, "本地收藏夹", {"999"}, False),
          ("enabled", True, "本地收藏夹", set(), True),
        ]:
          with self.subTest(label=label):
            dy_config.enable_local_favorites = sw_on
            dy_config.disabled_collects_ids = disabled
            sp = dy_spider.FavoritesSpider(only_collects_id="999")
            captured: list[bool] = []

            async def _fake_batch(*_args: object, **kwargs: object) -> dict[str, int]:
              captured.append(bool(kwargs.get("mark_local_fav_uncollect")))
              return {"processed": 1, "new_queued": 0, "copied": 0, "non_top_total": 1, "non_top_with_new": 0, "local_fav_queued": 1 if kwargs.get("mark_local_fav_uncollect") else 0}

            async def _fake_page(_tab: object, _cid: str, *, cursor: int = 0, count: int = 10):
              return 200, body, ""

            with (
              patch.object(sp, "_fetch_collection_page", side_effect=_fake_page),
              patch.object(dy_spider, "process_works_batch", side_effect=_fake_batch),
            ):
              await sp._crawl_single_collection(
                None,
                DouyinCollection(collects_id="999", name=col_name, total_number=1),
                categorized_ids=set(),
              )
            self.assertEqual(captured, [expected_flag])
    finally:
      dy_config.enable_local_favorites = orig_on
      dy_config.disabled_collects_ids = orig_disabled
      dy_config.library_path = orig_lib
      dy_config.run_mode = orig_mode
