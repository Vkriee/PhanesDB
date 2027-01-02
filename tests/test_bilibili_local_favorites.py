"""Tests for Bilibili local favorites (auto-unfavorite after download)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from core.db.sidecars import write_folder_marker
from plugins.bilibili.config import normalize_bilibili_config
from plugins.bilibili.risk_control import BilibiliApiError, BilibiliAuthError, RiskCooldownError
from plugins.bilibili.spider import BilibiliSpider


PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugins" / "bilibili"


def _make_png_bytes(width: int = 16, height: int = 9) -> bytes:
  import struct
  import zlib

  def _chunk(ctype: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

  raw = b"".join(b"\x00" + b"\x11\x22\x33" * width for _ in range(height))
  ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
  return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")


def _make_cfg(lib_root: Path, *, crawler_extra: dict[str, object] | None = None) -> dict[str, object]:
  crawler: dict[str, object] = {
    "crawl_favorites": True,
    "disabled_collects_ids": [],
    "download_danmaku": False,
    "download_subtitles": False,
    "download_comments": False,
    "update_stop_consecutive": 2,
  }
  if crawler_extra:
    crawler.update(crawler_extra)
  return {
    "run_mode": "update",
    "paths": {"library_path": str(lib_root)},
    "targets": {"creators": []},
    "auth": {"uid": "123456", "cookies": "SESSDATA=abc; bili_jct=csrf; DedeUserID=123456"},
    "crawler": crawler,
    "downloader": {"concurrency": 1, "mux_concurrency": 1},
  }


class _FakeClient:
  has_sessdata = True

  async def ensure_web_device(self) -> None:
    return None

  async def aclose(self) -> None:
    return None


class _FakeDownloader:
  async def download_cover(self, _url: str, dst_dir: Path) -> dict[str, object]:
    dst_dir.mkdir(parents=True, exist_ok=True)
    fp = dst_dir / "cover.png"
    fp.write_bytes(_make_png_bytes())
    return {"path": str(fp), "ext": "png", "width": 16, "height": 9, "file_size": fp.stat().st_size}

  async def download_part_video(self, _bvid: str, _cid: int, dst_path: Path, **_kw: object) -> dict[str, object]:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    dst_path.write_bytes(b"MP4DATA")
    return {"size": 7, "qn": 80, "mode": "dash"}

  async def aclose(self) -> None:
    return None


def _make_view(bvid: str, aid: int) -> dict[str, object]:
  return {
    "aid": aid,
    "bvid": bvid,
    "title": f"Title {bvid}",
    "desc": "",
    "pic": "https://i0.hdslb.com/bfs/archive/cover.png",
    "pubdate": 1700000000,
    "owner": {"mid": 10001, "name": "UP", "face": ""},
    "stat": {"view": 1, "like": 1, "favorite": 1, "share": 0, "reply": 0, "danmaku": 0, "coin": 0},
    "pages": [{"cid": aid + 100, "part": "P1", "duration": 10, "dimension": {"width": 1280, "height": 720}}],
  }


class TestBilibiliLocalFavoritesConfig(unittest.TestCase):
  def test_default_config_schema_and_normalization(self) -> None:
    default_cfg = json.loads((PLUGIN_ROOT / "default_config.json").read_text(encoding="utf-8"))
    self.assertIs(default_cfg["crawler"]["enable_local_favorites"], False)

    schema = json.loads((PLUGIN_ROOT / "config_schema.json").read_text(encoding="utf-8"))
    core_page = next(p for p in schema["pages"] if p["id"] == "core")
    switches_sec = next(s for s in core_page["sections"] if s["id"] == "switches")
    field = next(f for f in switches_sec["fields"] if f["key"] == "crawler.enable_local_favorites")
    self.assertEqual(field["label"], "开启本地收藏夹功能")
    self.assertEqual(field["type"], "boolean")

    self.assertIs(normalize_bilibili_config({}, default_cfg)["crawler"]["enable_local_favorites"], False)
    self.assertIs(
      normalize_bilibili_config({"crawler": {"enable_local_favorites": True}}, default_cfg)["crawler"]["enable_local_favorites"],
      True,
    )


class TestBilibiliLocalFavoritesSpider(unittest.IsolatedAsyncioTestCase):
  async def test_disabled_or_non_matching_or_unchecked_never_unfavorites(self) -> None:
    cases = [
      ("switch_off", {"enable_local_favorites": False}, "本地收藏夹", None),
      ("other_name", {"enable_local_favorites": True}, "我的本地收藏夹", None),
      ("unchecked_single", {"enable_local_favorites": True, "disabled_collects_ids": ["555"]}, "本地收藏夹", "fav_555"),
    ]
    for label, cr_extra, title, single in cases:
      with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
        plugin_dir = Path(tmp) / "plugin"
        lib_root = Path(tmp) / "lib"
        plugin_dir.mkdir(parents=True)
        unfav = AsyncMock(return_value={})
        spider = BilibiliSpider(
          _make_cfg(lib_root, crawler_extra=cr_extra),
          plugin_dir,
          mode="update",
          single_creator=single,
          client=_FakeClient(),  # type: ignore[arg-type]
          downloader=_FakeDownloader(),  # type: ignore[arg-type]
          emitter=lambda _et, _d: None,
        )
        with (
          patch("plugins.bilibili.spider.fetch_nav", AsyncMock(return_value={"mid": 123456})),
          patch("plugins.bilibili.spider.fetch_fav_folders", AsyncMock(return_value=[{"id": 555, "title": title}])),
          patch(
            "plugins.bilibili.spider.fetch_fav_resources",
            AsyncMock(return_value={"items": [{"bvid": "BV1000000001", "id": 1001}], "has_more": False}),
          ),
          patch("plugins.bilibili.spider.fetch_video_view", AsyncMock(return_value=_make_view("BV1000000001", 1001))),
          patch("plugins.bilibili.spider.fetch_video_tags", AsyncMock(return_value=[])),
          patch("plugins.bilibili.spider.fetch_playurl", AsyncMock(return_value={"mode": "dash", "qn": 80})),
          patch("plugins.bilibili.spider.batch_deal_fav", unfav),
        ):
          await spider.run()
        unfav.assert_not_awaited()

  async def test_unfavorites_after_all_pages_for_fresh_reused_existing_and_skips_failed_blacklisted(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      plugin_dir = Path(tmp) / "plugin"
      lib_root = Path(tmp) / "lib"
      plugin_dir.mkdir(parents=True)

      # Seed already-existing work in 本地收藏夹
      local_dir = lib_root / "收藏夹" / "本地收藏夹"
      local_dir.mkdir(parents=True)
      write_folder_marker(str(local_dir), handle="fav_555", external_id="555", display_name="本地收藏夹", group_type="favorites")
      (local_dir / "BV1EXIST00001-0.mp4").write_bytes(b"EXIST1")
      (local_dir / "BV1EXIST00002-0.mp4").write_bytes(b"EXIST2")
      (local_dir / "BV1EXIST00003-0.mp4").write_bytes(b"EXIST3")

      # Seed reusable work in another folder
      other_dir = lib_root / "SeedUP(10001)"
      other_dir.mkdir(parents=True)
      (other_dir / "BV1REUSE00001-0.mp4").write_bytes(b"REUSE1")

      events_order: list[str] = []

      async def fake_pages(_c: object, _mid: str, pn: int = 1, ps: int = 20) -> dict[str, object]:
        events_order.append(f"page:{pn}")
        if pn == 1:
          return {
            "items": [
              {"bvid": "BV1EXIST00001", "id": 101},
              {"bvid": "BV1EXIST00002", "id": 102},
              {"bvid": "BV1EXIST00003", "id": 103},
            ],
            "has_more": True,
          }
        return {
          "items": [
            {"bvid": "BV1REUSE00001", "id": 104},
            {"bvid": "BV1FRESH00001", "id": 105},
            {"bvid": "BV1FAIL000001", "id": 106},
            {"bvid": "BV1BLACK00001", "id": 107},
            {"bvid": "BV1NOAID00001"},
          ],
          "has_more": False,
        }

      async def fake_view(_c: object, bvid: str) -> dict[str, object]:
        if bvid == "BV1FAIL000001":
          raise BilibiliApiError(-403, "rejected")
        aid_map = {"BV1REUSE00001": 104, "BV1FRESH00001": 105, "BV1NOAID00001": 108}
        return _make_view(bvid, aid_map[bvid])

      async def fake_unfav(_c: object, aid: int | str, *, add_media_id: str = "", del_media_id: str = "") -> dict[str, object]:
        events_order.append(f"unfav:{aid}:{del_media_id}")
        return {}

      spider = BilibiliSpider(
        _make_cfg(lib_root, crawler_extra={"enable_local_favorites": True, "update_stop_consecutive": 2}),
        plugin_dir,
        mode="update",
        client=_FakeClient(),  # type: ignore[arg-type]
        downloader=_FakeDownloader(),  # type: ignore[arg-type]
        emitter=lambda _et, _d: None,
      )
      spider._blacklisted_ids = {"BV1BLACK00001"}
      with (
        patch("plugins.bilibili.spider.fetch_nav", AsyncMock(return_value={"mid": 123456})),
        patch("plugins.bilibili.spider.fetch_fav_folders", AsyncMock(return_value=[{"id": 555, "title": "本地收藏夹"}])),
        patch("plugins.bilibili.spider.fetch_fav_resources", side_effect=fake_pages),
        patch("plugins.bilibili.spider.fetch_video_view", side_effect=fake_view),
        patch("plugins.bilibili.spider.fetch_video_tags", AsyncMock(return_value=[])),
        patch("plugins.bilibili.spider.fetch_playurl", AsyncMock(return_value={"mode": "dash", "qn": 80})),
        patch("plugins.bilibili.spider.batch_deal_fav", side_effect=fake_unfav),
      ):
        await spider.run()

      # Both pages must finish before any unfavorite call (no mid-page offset shift)
      first_unfav_idx = next(i for i, e in enumerate(events_order) if e.startswith("unfav:"))
      self.assertLess(events_order.index("page:1"), first_unfav_idx)
      self.assertLess(events_order.index("page:2"), first_unfav_idx)

      unfav_entries = [e for e in events_order if e.startswith("unfav:")]
      self.assertEqual(
        unfav_entries,
        [
          "unfav:101:555",
          "unfav:102:555",
          "unfav:103:555",
          "unfav:104:555",
          "unfav:105:555",
          "unfav:108:555",
        ],
      )

  async def test_fault_injection_persists_failed_and_retries_only_when_switch_on(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      plugin_dir = Path(tmp) / "plugin"
      lib_root = Path(tmp) / "lib"
      plugin_dir.mkdir(parents=True)
      pending_path = plugin_dir / "data" / "pending_unfavorite.json"

      # Run 1: 1st video fails transiently (BilibiliApiError), 2nd hits RiskCooldownError -> both persisted
      calls_r1: list[str] = []

      async def unfav_r1(_c: object, aid: int | str, *, add_media_id: str = "", del_media_id: str = "") -> dict[str, object]:
        calls_r1.append(f"{aid}:{del_media_id}")
        if int(aid) == 201:
          raise BilibiliApiError(-500, "temp fail")
        raise RiskCooldownError(429, "cooldown", wait_sec=60.0)

      spider1 = BilibiliSpider(
        _make_cfg(lib_root, crawler_extra={"enable_local_favorites": True}),
        plugin_dir,
        mode="update",
        client=_FakeClient(),  # type: ignore[arg-type]
        downloader=_FakeDownloader(),  # type: ignore[arg-type]
        emitter=lambda _et, _d: None,
      )
      with (
        patch("plugins.bilibili.spider.fetch_nav", AsyncMock(return_value={"mid": 123456})),
        patch("plugins.bilibili.spider.fetch_fav_folders", AsyncMock(return_value=[{"id": 555, "title": "本地收藏夹"}])),
        patch(
          "plugins.bilibili.spider.fetch_fav_resources",
          AsyncMock(
            return_value={
              "items": [
                {"bvid": "BV1RETRY00001", "id": 201},
                {"bvid": "BV1RETRY00002", "id": 202},
                {"bvid": "BV1RETRY00003", "id": 203},
              ],
              "has_more": False,
            }
          ),
        ),
        patch("plugins.bilibili.spider.fetch_video_view", side_effect=lambda _c, b: _make_view(b, {"BV1RETRY00001": 201, "BV1RETRY00002": 202, "BV1RETRY00003": 203}[b])),
        patch("plugins.bilibili.spider.fetch_video_tags", AsyncMock(return_value=[])),
        patch("plugins.bilibili.spider.fetch_playurl", AsyncMock(return_value={"mode": "dash", "qn": 80})),
        patch("plugins.bilibili.spider.batch_deal_fav", side_effect=unfav_r1),
      ):
        await spider1.run()

      # Cooldown stops further calls immediately and persists remaining items (201, 202, 203)
      self.assertEqual(calls_r1, ["201:555", "202:555"])
      saved = json.loads(pending_path.read_text(encoding="utf-8"))
      self.assertEqual([it["bvid"] for it in saved], ["BV1RETRY00001", "BV1RETRY00002", "BV1RETRY00003"])

      # Run 2: switch OFF must NOT flush pending_unfavorite.json
      unfav_off = AsyncMock(return_value={})
      spider_off = BilibiliSpider(
        _make_cfg(lib_root, crawler_extra={"enable_local_favorites": False}),
        plugin_dir,
        mode="update",
        client=_FakeClient(),  # type: ignore[arg-type]
        downloader=_FakeDownloader(),  # type: ignore[arg-type]
        emitter=lambda _et, _d: None,
      )
      with (
        patch("plugins.bilibili.spider.fetch_nav", AsyncMock(return_value={"mid": 123456})),
        patch("plugins.bilibili.spider.fetch_fav_folders", AsyncMock(return_value=[{"id": 555, "title": "本地收藏夹"}])),
        patch("plugins.bilibili.spider.fetch_fav_resources", AsyncMock(return_value={"items": [], "has_more": False})),
        patch("plugins.bilibili.spider.batch_deal_fav", unfav_off),
      ):
        await spider_off.run()
      unfav_off.assert_not_awaited()
      self.assertEqual(len(json.loads(pending_path.read_text(encoding="utf-8"))), 3)

      # Run 3: auth error during retry keeps remaining items persisted
      async def unfav_auth(_c: object, aid: int | str, *, add_media_id: str = "", del_media_id: str = "") -> dict[str, object]:
        if int(aid) == 201:
          return {}
        raise BilibiliAuthError(-101, "expired")

      spider_auth = BilibiliSpider(
        _make_cfg(lib_root, crawler_extra={"enable_local_favorites": True}),
        plugin_dir,
        mode="update",
        client=_FakeClient(),  # type: ignore[arg-type]
        downloader=_FakeDownloader(),  # type: ignore[arg-type]
        emitter=lambda _et, _d: None,
      )
      with (
        patch("plugins.bilibili.spider.fetch_nav", AsyncMock(return_value={"mid": 123456})),
        patch("plugins.bilibili.spider.fetch_fav_folders", AsyncMock(return_value=[{"id": 555, "title": "本地收藏夹"}])),
        patch("plugins.bilibili.spider.fetch_fav_resources", AsyncMock(return_value={"items": [], "has_more": False})),
        patch("plugins.bilibili.spider.batch_deal_fav", side_effect=unfav_auth),
      ):
        await spider_auth.run()
      saved_after_auth = json.loads(pending_path.read_text(encoding="utf-8"))
      self.assertEqual([it["bvid"] for it in saved_after_auth], ["BV1RETRY00002", "BV1RETRY00003"])

      # Run 4: switch ON succeeds and clears queue
      unfav_ok = AsyncMock(return_value={})
      spider_ok = BilibiliSpider(
        _make_cfg(lib_root, crawler_extra={"enable_local_favorites": True}),
        plugin_dir,
        mode="update",
        client=_FakeClient(),  # type: ignore[arg-type]
        downloader=_FakeDownloader(),  # type: ignore[arg-type]
        emitter=lambda _et, _d: None,
      )
      with (
        patch("plugins.bilibili.spider.fetch_nav", AsyncMock(return_value={"mid": 123456})),
        patch("plugins.bilibili.spider.fetch_fav_folders", AsyncMock(return_value=[{"id": 555, "title": "本地收藏夹"}])),
        patch("plugins.bilibili.spider.fetch_fav_resources", AsyncMock(return_value={"items": [], "has_more": False})),
        patch("plugins.bilibili.spider.batch_deal_fav", unfav_ok),
      ):
        await spider_ok.run()
      self.assertEqual([call.args[1] for call in unfav_ok.await_args_list], [202, 203])
      self.assertEqual(json.loads(pending_path.read_text(encoding="utf-8")), [])
