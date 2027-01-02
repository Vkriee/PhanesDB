"""Bilibili 媒体下载器、硬链接库索引、爬虫暂停恢复、运行器与核心 Hook 单元测试。"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

from PIL import Image

from core.db.sidecars import read_folder_marker, write_folder_marker
from core.plugin_manager.hook_loader import MoveFavoriteContext, OnlineActionError, UnfavoriteContext
from plugins.bilibili import core_hooks, plugin_runner
from plugins.bilibili.library_index import BilibiliLibraryIndex, resolve_fav_folder_path
from plugins.bilibili.media_downloader import (
  BilibiliMediaDownloader,
  is_regular_upos_url,
  is_strong_etag,
  is_url_expired,
  prioritize_cdn_urls,
)
from plugins.bilibili.risk_control import BilibiliApiError, BilibiliAuthError, VerificationRequiredError
from plugins.bilibili.spider import BilibiliSpider
from plugins.bilibili.web_device import WebDeviceIdentity, WebDeviceManager

_SYNTH_COOKIE = "SESSDATA=synthetic_sess_val; bili_jct=synthetic_csrf_val; DedeUserID=123456"


def _make_config(library_path: str, **overrides: object) -> dict[str, object]:
  cfg: dict[str, object] = {
    "run_mode": "update",
    "paths": {"library_path": library_path},
    "targets": {"creators": []},
    "auth": {
      "uid": "123456",
      "account_name": "DemoUser",
      "account_status": "已登录",
      "cookies": _SYNTH_COOKIE,
      "cookie_updated_at": 0,
    },
    "crawler": {
      "auto_run_update_on_startup": False,
      "crawl_favorites": True,
      "traverse_skip_favorites": False,
      "disabled_collects_ids": [],
      "known_collects": [],
      "download_danmaku": True,
      "download_subtitles": True,
      "download_comments": True,
      "comments_max_pages": 2,
      "video_quality": "1080p",
      "video_codec": "avc",
      "allow_quality_downgrade": True,
      "api_impersonate": "",
      "api_delay": 0.0,
      "update_stop_consecutive": 5,
    },
    "downloader": {
      "concurrency": 2,
      "mux_concurrency": 2,
      "connect_timeout": 5.0,
      "read_timeout": 10.0,
      "retry_times": 1,
      "use_system_proxy": False,
      "proxy": None,
    },
  }
  for k, v in overrides.items():
    if isinstance(v, dict) and isinstance(cfg.get(k), dict):
      merged = dict(cfg[k])  # type: ignore[arg-type]
      merged.update(v)
      cfg[k] = merged
    else:
      cfg[k] = v
  return cfg


def _make_png_bytes(width: int = 32, height: int = 18) -> bytes:
  buf = io.BytesIO()
  Image.new("RGB", (width, height), color=(20, 40, 80)).save(buf, format="PNG")
  return buf.getvalue()


class _FakeStreamResponse:
  def __init__(self, status_code: int, headers: dict[str, str], chunks: list[bytes]) -> None:
    self.status_code = status_code
    self.headers = headers
    self._chunks = chunks

  async def aiter_bytes(self):
    for chunk in self._chunks:
      if isinstance(chunk, BaseException):
        raise chunk
      yield chunk

  async def __aenter__(self) -> _FakeStreamResponse:
    return self

  async def __aexit__(self, *_exc: object) -> None:
    return None


class _FakeStreamClient:
  def __init__(self, handler) -> None:
    self._handler = handler
    self.calls: list[tuple[str, str, dict[str, str]]] = []

  def stream(self, method: str, url: str, headers: dict[str, str] | None = None, **_kw: object):
    hdrs = dict(headers or {})
    self.calls.append((method, url, hdrs))
    return self._handler(method, url, hdrs)

  async def aclose(self) -> None:
    return None


class TestCdnSelectionAndResume(unittest.IsolatedAsyncioTestCase):
  def test_upos_priority_and_expiry_and_etag(self) -> None:
    upos_ali = "https://upos-sz-mirrorali.bilivideo.com/upgcxcode/v.m4s?deadline=1700000500"
    upos_akam = "https://upos-hz-mirrorakam.akamaized.net/upgcxcode/v.m4s?deadline=1700000500"
    proxy_tf = "https://proxy-tf-all-ws.bilivideo.com/?url=" + quote(
      "https://upos-sz-mirrorcos.bilivideo.com/v.m4s?deadline=1700000100",
      safe="",
    )
    upos_302 = "https://upos-sz-302cos.bilivideo.com/upgcxcode/v.m4s"
    mcdn_param = "https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/v.m4s?os=mcdn"
    pcdn_host = "https://12345.mcdn.bilivideo.cn/v.m4s"

    self.assertTrue(is_regular_upos_url(upos_ali))
    self.assertTrue(is_regular_upos_url(upos_akam))
    self.assertTrue(is_regular_upos_url(proxy_tf))
    self.assertFalse(is_regular_upos_url(upos_302))
    self.assertFalse(is_regular_upos_url(mcdn_param))
    self.assertFalse(is_regular_upos_url(pcdn_host))

    ordered = prioritize_cdn_urls([pcdn_host, upos_302, mcdn_param, upos_ali, upos_akam, proxy_tf])
    self.assertEqual(ordered[:3], [upos_ali, upos_akam, proxy_tf])
    self.assertEqual(ordered[3:], [pcdn_host, upos_302, mcdn_param])

    self.assertTrue(is_url_expired(upos_ali, now_ts=1700000450, margin_sec=60))
    self.assertFalse(is_url_expired(upos_ali, now_ts=1700000400, margin_sec=60))
    self.assertTrue(is_url_expired(proxy_tf, now_ts=1700000050, margin_sec=60))
    self.assertFalse(is_url_expired(proxy_tf, now_ts=1700000000, margin_sec=60))
    self.assertFalse(is_url_expired("https://upos-sz-mirrorali.bilivideo.com/v.m4s", now_ts=1700000000))

    self.assertTrue(is_strong_etag('"abc123"'))
    self.assertFalse(is_strong_etag('W/"abc123"'))
    self.assertFalse(is_strong_etag("abc123"))
    self.assertFalse(is_strong_etag(""))
    self.assertFalse(is_strong_etag(None))

  async def test_strong_etag_resume_appends_206_without_cookies(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      dst = Path(tmp) / "video.m4s"
      part = Path(f"{dst}.part")
      etag_file = Path(f"{part}.etag")
      part.write_bytes(b"HELLO")
      etag_file.write_text('"abc"', encoding="utf-8")

      def handler(_method: str, _url: str, hdrs: dict[str, str]):
        self.assertEqual(hdrs.get("Range"), "bytes=5-")
        self.assertEqual(hdrs.get("If-Range"), '"abc"')
        self.assertNotIn("Cookie", hdrs)
        self.assertNotIn("cookie", hdrs)
        self.assertEqual(hdrs.get("Referer"), "https://www.bilibili.com/video/BV1000000001")
        return _FakeStreamResponse(
          206,
          {"ETag": '"abc"', "Content-Range": "bytes 5-10/11", "Content-Length": "6"},
          [b" WORLD"],
        )

      fake_http = _FakeStreamClient(handler)
      dl = BilibiliMediaDownloader(_make_config(tmp), object(), http_client=fake_http)  # type: ignore[arg-type]
      await dl.download_stream(
        ["https://upos-sz-mirrorali.bilivideo.com/v.m4s"],
        part,
        bvid="BV1000000001",
      )
      self.assertEqual(part.read_bytes(), b"HELLO WORLD")
      self.assertFalse(etag_file.exists())

  async def test_weak_etag_and_200_ok_truncate_part_cleanly(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      # Case A: 206 with weak ETag must discard stale bytes and restart from 0
      part_a = Path(tmp) / "a.m4s.part"
      Path(f"{part_a}.etag").write_text('"abc"', encoding="utf-8")
      part_a.write_bytes(b"STALE")
      attempt_a = {"n": 0}

      def handler_a(_method: str, _url: str, hdrs: dict[str, str]):
        attempt_a["n"] += 1
        if attempt_a["n"] == 1:
          self.assertEqual(hdrs.get("Range"), "bytes=5-")
          return _FakeStreamResponse(
            206,
            {"ETag": 'W/"abc"', "Content-Range": "bytes 5-10/11"},
            [b"CORRUP"],
          )
        self.assertNotIn("Range", hdrs)
        return _FakeStreamResponse(200, {"Content-Length": "10"}, [b"FRESH_DATA"])

      dl_a = BilibiliMediaDownloader(_make_config(tmp), object(), http_client=_FakeStreamClient(handler_a))  # type: ignore[arg-type]
      await dl_a.download_stream(["https://upos-sz-mirrorali.bilivideo.com/a.m4s"], part_a, bvid="BV1000000001")
      self.assertEqual(part_a.read_bytes(), b"FRESH_DATA")
      self.assertEqual(attempt_a["n"], 2)

      # Case B: 200 OK ignoring Range must overwrite stale .part instead of appending
      part_b = Path(tmp) / "b.m4s.part"
      Path(f"{part_b}.etag").write_text('"xyz"', encoding="utf-8")
      part_b.write_bytes(b"OLD_BYTES")

      def handler_b(_method: str, _url: str, hdrs: dict[str, str]):
        self.assertEqual(hdrs.get("Range"), "bytes=9-")
        return _FakeStreamResponse(200, {"ETag": '"new"', "Content-Length": "8"}, [b"NEW_BODY"])

      dl_b = BilibiliMediaDownloader(_make_config(tmp), object(), http_client=_FakeStreamClient(handler_b))  # type: ignore[arg-type]
      await dl_b.download_stream(["https://upos-sz-mirrorali.bilivideo.com/b.m4s"], part_b, bvid="BV1000000001")
      self.assertEqual(part_b.read_bytes(), b"NEW_BODY")

      # Case C: 206 with matching strong ETag but missing Content-Range must truncate and restart
      part_c = Path(tmp) / "c.m4s.part"
      Path(f"{part_c}.etag").write_text('"same"', encoding="utf-8")
      part_c.write_bytes(b"STALE")
      attempt_c = {"n": 0}

      def handler_c(_method: str, _url: str, hdrs: dict[str, str]):
        attempt_c["n"] += 1
        if attempt_c["n"] == 1:
          self.assertEqual(hdrs.get("Range"), "bytes=5-")
          return _FakeStreamResponse(206, {"ETag": '"same"'}, [b"BAD_TAIL"])
        self.assertNotIn("Range", hdrs)
        return _FakeStreamResponse(200, {"Content-Length": "7"}, [b"CLEAN_0"])

      dl_c = BilibiliMediaDownloader(_make_config(tmp), object(), http_client=_FakeStreamClient(handler_c))  # type: ignore[arg-type]
      await dl_c.download_stream(["https://upos-sz-mirrorali.bilivideo.com/c.m4s"], part_c, bvid="BV1000000001")
      self.assertEqual(part_c.read_bytes(), b"CLEAN_0")
      self.assertEqual(attempt_c["n"], 2)

  async def test_dash_gather_cancels_sibling_stream_on_403(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      sibling_cancelled = asyncio.Event()
      audio_started = asyncio.Event()

      class _BlockingAudioResponse:
        status_code = 200
        headers = {"Content-Length": "100"}

        async def aiter_bytes(self):
          audio_started.set()
          try:
            await asyncio.sleep(30.0)
            yield b"NEVER"
          except asyncio.CancelledError:
            sibling_cancelled.set()
            raise

        async def __aenter__(self):
          return self

        async def __aexit__(self, *_exc: object) -> None:
          return None

      def handler(_method: str, url: str, _hdrs: dict[str, str]):
        if "fail_v.m4s" in url:
          return _FakeStreamResponse(403, {}, [b""])
        if "slow_a.m4s" in url:
          return _BlockingAudioResponse()
        return _FakeStreamResponse(200, {}, [b"OK"])

      dl = BilibiliMediaDownloader(_make_config(tmp), object(), http_client=_FakeStreamClient(handler))  # type: ignore[arg-type]
      with self.assertRaises(Exception):
        await asyncio.wait_for(
          dl.download_part_video(
            "BV1000000001",
            200001,
            Path(tmp) / "out.mp4",
            playurl_data={
              "mode": "dash",
              "qn": 80,
              "video": {"id": 80, "baseUrl": "https://upos-sz-mirrorali.bilivideo.com/fail_v.m4s"},
              "audio": {"id": 30280, "baseUrl": "https://upos-sz-mirrorali.bilivideo.com/slow_a.m4s"},
              "is_silent": False,
            },
          ),
          timeout=3.0,
        )
      self.assertTrue(sibling_cancelled.is_set())

  async def test_expired_403_triggers_single_playurl_refresh_and_remux_and_cover(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      refresh_calls = {"n": 0}
      now_clock = {"t": 100.0}

      def handler(_method: str, url: str, hdrs: dict[str, str]):
        self.assertNotIn("Cookie", hdrs)
        if "cover.png" in url:
          return _FakeStreamResponse(200, {"Content-Type": "image/png"}, [_make_png_bytes(40, 20)])
        if "old.m4s" in url:
          return _FakeStreamResponse(403, {}, [b""])
        if "new_v.m4s" in url:
          return _FakeStreamResponse(200, {"Content-Length": "5"}, [b"VIDEO"])
        return _FakeStreamResponse(200, {"Content-Length": "5"}, [b"AUDIO"])

      async def refresh_playurl() -> dict[str, object]:
        refresh_calls["n"] += 1
        return {
          "mode": "dash",
          "qn": 80,
          "video": {"id": 80, "baseUrl": "https://upos-sz-mirrorali.bilivideo.com/new_v.m4s"},
          "audio": {"id": 30280, "baseUrl": "https://upos-sz-mirrorali.bilivideo.com/new_a.m4s"},
          "is_silent": False,
        }

      captured_cmds: list[list[str]] = []
      captured_kwargs: list[dict[str, object]] = []

      class _FakeProc:
        returncode = 0

        async def communicate(self):
          return b"", b""

      async def fake_exec(*cmd: str, **kw: object):
        captured_cmds.append(list(cmd))
        captured_kwargs.append(dict(kw))
        out_path = Path(cmd[-1])
        out_path.write_bytes(b"MUXED_MP4")
        return _FakeProc()

      dl = BilibiliMediaDownloader(
        _make_config(tmp),
        object(),  # type: ignore[arg-type]
        http_client=_FakeStreamClient(handler),
        now_mono=lambda: now_clock["t"],
      )
      dst_mp4 = Path(tmp) / "BV1000000001-0.mp4"
      with patch("plugins.bilibili.media_downloader.asyncio.create_subprocess_exec", side_effect=fake_exec):
        res = await dl.download_part_video(
          "BV1000000001",
          200001,
          dst_mp4,
          playurl_data={
            "mode": "dash",
            "qn": 80,
            "video": {"id": 80, "baseUrl": "https://upos-sz-mirrorcos.bilivideo.com/old.m4s?deadline=1"},
            "audio": {"id": 30280, "baseUrl": "https://upos-sz-mirrorcos.bilivideo.com/old_a.m4s?deadline=1"},
            "is_silent": False,
          },
          refresh_playurl=refresh_playurl,
        )
      self.assertEqual(refresh_calls["n"], 1)
      self.assertEqual(dst_mp4.read_bytes(), b"MUXED_MP4")
      self.assertEqual(res["size"], 9)
      cmd = captured_cmds[0]
      for flag in ("-nostdin", "-y", "-probesize", "8M", "-analyzeduration", "10M", "-c", "copy", "-movflags", "+faststart"):
        self.assertIn(flag, cmd)
      self.assertEqual(captured_kwargs[0].get("stdin"), asyncio.subprocess.DEVNULL)
      self.assertEqual(captured_kwargs[0].get("creationflags"), getattr(subprocess, "CREATE_NO_WINDOW", 0))

      # Cover probe via Pillow
      sc_dir = Path(tmp) / ".sidecars" / "BV1000000001"
      cover = await dl.download_cover("//i0.hdslb.com/bfs/archive/cover.png", sc_dir)
      self.assertIsNotNone(cover)
      assert cover is not None
      self.assertEqual((cover["width"], cover["height"], cover["ext"]), (40, 20, "png"))
      self.assertTrue(Path(cover["path"]).is_file())

  async def test_download_cover_rejects_invalid_payloads(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      def bad_handler(_method: str, url: str, _hdrs: dict[str, str]):
        if "html" in url:
          return _FakeStreamResponse(200, {"Content-Type": "text/html; charset=utf-8"}, [b"<html>blocked</html>"])
        if "corrupt" in url:
          return _FakeStreamResponse(200, {"Content-Type": "image/png"}, [b"NOT_AN_IMAGE"])
        if "cl_huge" in url:
          return _FakeStreamResponse(200, {"Content-Type": "image/jpeg", "Content-Length": str(17 * 1024 * 1024)}, [b"x"])
        return _FakeStreamResponse(200, {"Content-Type": "application/octet-stream"}, [b"x" * (9 * 1024 * 1024), b"y" * (8 * 1024 * 1024)])

      dl = BilibiliMediaDownloader(_make_config(tmp), object(), http_client=_FakeStreamClient(bad_handler))  # type: ignore[arg-type]
      for idx, suffix in enumerate(("html.png", "corrupt.png", "cl_huge.jpg", "stream_huge.jpg")):
        sc_dir = Path(tmp) / f"bad_{idx}"
        self.assertIsNone(await dl.download_cover(f"https://i0.hdslb.com/bfs/archive/{suffix}", sc_dir))
        self.assertFalse((sc_dir / "cover.download.part").exists())
        self.assertFalse(any(p.name.startswith("cover.") for p in sc_dir.glob("*")))


class TestLibraryIndex(unittest.TestCase):
  def test_hardlink_reuse_and_fav_folder_collision_marker(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      src_dir = root / "DemoUP(10001)"
      src_sc = src_dir / ".sidecars" / "BV1000000001"
      src_sc.mkdir(parents=True)
      src_vid = src_dir / "BV1000000001-0.mp4"
      src_dm = src_sc / "p000.danmaku.json"
      src_vid.write_bytes(b"MP4_BYTES_123")
      src_dm.write_text('{"v":1,"items":[]}', encoding="utf-8")

      fav1_abs, fav1_rel = resolve_fav_folder_path(root, "555", "MyFav")
      fav2_abs, fav2_rel = resolve_fav_folder_path(root, "666", "MyFav")
      self.assertEqual(fav1_rel, "收藏夹/MyFav")
      self.assertEqual(fav2_rel, "收藏夹/MyFav(666)")
      self.assertEqual(read_folder_marker(str(fav1_abs))["external_id"], "555")
      self.assertEqual(read_folder_marker(str(fav2_abs))["handle"], "fav_666")
      # Resolving same id returns same folder
      fav1_again, _ = resolve_fav_folder_path(root, "555", "MyFav")
      self.assertEqual(fav1_again, fav1_abs)

      idx = BilibiliLibraryIndex(root)
      with patch("shutil.copy"), patch("shutil.copy2"), patch("shutil.copyfile"), patch("shutil.copytree"):
        reused = idx.try_reuse_work("BV1000000001", fav1_abs)

      self.assertIsNotNone(reused)
      assert reused is not None
      dst_vid = fav1_abs / "BV1000000001-0.mp4"
      dst_dm = fav1_abs / ".sidecars" / "BV1000000001" / "p000.danmaku.json"
      self.assertEqual(os.stat(src_vid).st_ino, os.stat(dst_vid).st_ino)
      self.assertEqual(os.stat(src_dm).st_ino, os.stat(dst_dm).st_ino)


class TestCoreHooks(unittest.IsolatedAsyncioTestCase):
  async def test_targets_readiness_and_folder_config_link_round_trip(self) -> None:
    cfg = _make_config("D:/unused")
    res = await core_hooks.resolve_targets(
      "https://space.bilibili.com/123456\nspace.bilibili.com/654321/video\n123456\nnot_a_uid",
      cfg,
    )
    self.assertEqual(res["targets"], ["123456", "654321"])
    self.assertEqual(res["failed"], ["not_a_uid"])

    ready = core_hooks.inspect_crawl_readiness(cfg)
    self.assertTrue(ready["ready"])
    self.assertEqual(ready["auth_kind"], "cookies")

    not_ready = core_hooks.inspect_crawl_readiness(_make_config("D:/unused", auth={"cookies": ""}))
    self.assertFalse(not_ready["ready"])

    # Link -> inspect -> unlink -> relink for UP creator
    up_info = {"handle": "987654", "external_id": "987654", "display_name": "UP987"}
    linked = core_hooks.link_folder_to_config(up_info, cfg)
    self.assertTrue(linked["ok"])
    self.assertTrue(linked["changed"])
    cfg2 = {**cfg, **linked["config_patch"]}
    inspected = core_hooks.inspect_folder_config_link(up_info, cfg2)
    self.assertTrue(inspected["in_target_list"])
    unlinked = core_hooks.unlink_folder_from_config(up_info, cfg2)
    self.assertTrue(unlinked["changed"])
    cfg3 = {**cfg2, **unlinked["config_patch"]}
    relinked = core_hooks.relink_folder_to_config(unlinked["restore_payload"], cfg3)
    self.assertTrue(relinked["changed"])
    self.assertEqual(relinked["config_patch"]["targets"]["creators"], ["987654"])

    # Link -> unlink -> relink for favorite folder
    fav_info = {"handle": "fav_555", "external_id": "555", "display_name": "Fav555"}
    self.assertTrue(core_hooks.inspect_folder_config_link(fav_info, cfg)["in_target_list"])
    fav_un = core_hooks.unlink_folder_from_config(fav_info, cfg)
    self.assertEqual(fav_un["config_patch"]["crawler"]["disabled_collects_ids"], ["555"])
    cfg_fav_off = {**cfg, "crawler": {**cfg["crawler"], **fav_un["config_patch"]["crawler"]}}  # type: ignore[dict-item]
    self.assertFalse(core_hooks.inspect_folder_config_link(fav_info, cfg_fav_off)["in_target_list"])
    fav_re = core_hooks.relink_folder_to_config(fav_un["restore_payload"], cfg_fav_off)
    self.assertEqual(fav_re["config_patch"]["crawler"]["disabled_collects_ids"], [])

    # Re-enable global crawl_favorites via link_folder_to_config when globally disabled
    cfg_global_off = _make_config("D:/unused", crawler={"crawl_favorites": False, "disabled_collects_ids": []})
    re_enabled = core_hooks.link_folder_to_config(fav_info, cfg_global_off)
    self.assertTrue(re_enabled["ok"])
    self.assertTrue(re_enabled["changed"])
    self.assertFalse(re_enabled["already_linked"])
    self.assertIs(re_enabled["config_patch"]["crawler"]["crawl_favorites"], True)

    cfg_both_off = _make_config("D:/unused", crawler={"crawl_favorites": False, "disabled_collects_ids": ["555"]})
    re_both = core_hooks.link_folder_to_config(fav_info, cfg_both_off)
    self.assertTrue(re_both["changed"])
    self.assertIs(re_both["config_patch"]["crawler"]["crawl_favorites"], True)
    self.assertEqual(re_both["config_patch"]["crawler"]["disabled_collects_ids"], [])

  async def test_unfavorite_move_batch_share_client_and_metrics(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      lib_root = Path(tmp) / "lib"
      fav_dir = lib_root / "收藏夹" / "SourceFav"
      write_folder_marker(str(fav_dir), handle="fav_777", external_id="777", display_name="SourceFav", group_type="favorites")
      cfg = _make_config(str(lib_root))

      post_calls: list[tuple[str, dict[str, str]]] = []
      clients_created: list[object] = []

      class _FakeApiClient:
        def __init__(self, *_a: object, **_kw: object) -> None:
          self.bili_jct = "synthetic_csrf_val"
          self.closed = False
          clients_created.append(self)

        async def post_form(self, url: str, data: dict[str, str], **_kw: object) -> dict[str, object]:
          post_calls.append((url, dict(data)))
          return {"code": 0, "data": {}}

        async def get_json(self, url: str, params: dict[str, str] | None = None, **_kw: object) -> dict[str, object]:
          if "/x/web-interface/view" in url:
            return {
              "code": 0,
              "data": {
                "aid": 420001,
                "bvid": (params or {}).get("bvid", "BV1000000001"),
                "stat": {
                  "view": 1000,
                  "like": 200,
                  "favorite": 50,
                  "share": 15,
                  "reply": 30,
                  "danmaku": 80,
                  "coin": 40,
                },
              },
            }
          return {"code": 0, "data": {}}

        async def aclose(self) -> None:
          self.closed = True

      work_with_marker = {
        "work_id": "BV1000000001",
        "library_root": str(lib_root),
        "creator_folder_rel_path": "收藏夹/SourceFav",
        "extra_metadata": {},
      }
      work_with_aid = {
        "work_id": "BV1000000002",
        "creator_handle": "fav_888",
        "creator_external_id": "888",
        "extra_metadata": {"aid": 420002},
      }

      with patch.object(core_hooks, "BilibiliApiClient", _FakeApiClient):
        batch_state: dict[str, object] = {}
        async with AsyncExitStack() as stack:
          uf_ctx = UnfavoriteContext(
            plugin_id="bilibili", source="bilibili", plugin_dir=Path(tmp) / "plugin",
            batch_stack=stack, batch_state=batch_state,
          )
          mv_ctx = MoveFavoriteContext(
            plugin_id="bilibili", source="bilibili", plugin_dir=Path(tmp) / "plugin",
            batch_stack=stack, batch_state=batch_state,
          )
          r1 = await core_hooks.unfavorite_work(work_with_marker, cfg, uf_ctx)
          r2 = await core_hooks.move_favorite_work(
            work_with_aid, {"folder_id": "999", "name": "DestFav"}, cfg, mv_ctx,
          )

        self.assertTrue(r1["ok"])
        self.assertTrue(r2["ok"])
        self.assertEqual(len(clients_created), 1)
        self.assertTrue(clients_created[0].closed)  # type: ignore[attr-defined]
        self.assertEqual(post_calls[0][1]["resources"], "420001:2")
        self.assertEqual(post_calls[0][1]["del_media_ids"], "777")
        self.assertEqual(post_calls[0][1]["add_media_ids"], "")
        self.assertEqual(post_calls[1][1]["resources"], "420002:2")
        self.assertEqual(post_calls[1][1]["del_media_ids"], "888")
        self.assertEqual(post_calls[1][1]["add_media_ids"], "999")

        metrics_res = await core_hooks.fetch_work_metrics(work_with_marker, cfg)
        self.assertTrue(metrics_res["ok"])
        self.assertEqual(metrics_res["metrics"], {
          "view_count": 1000, "like_count": 200, "bookmark_count": 50, "retweet_count": 15, "reply_count": 30,
        })
        self.assertEqual(metrics_res["stats_extra"], {"danmaku_count": 80, "coin_count": 40})

      # Failure raises desensitized OnlineActionError (never leaking cookie value)
      class _FailingClient(_FakeApiClient):
        async def post_form(self, *_a: object, **_kw: object) -> dict[str, object]:
          raise VerificationRequiredError(-352, f"bad {_SYNTH_COOKIE}", http_status=200, voucher="v123")

      with patch.object(core_hooks, "BilibiliApiClient", _FailingClient):
        with self.assertRaises(OnlineActionError) as ctx_err:
          await core_hooks.unfavorite_work(
            work_with_aid, cfg, UnfavoriteContext(plugin_id="bilibili", source="bilibili", plugin_dir=Path(tmp) / "p"),
          )
        self.assertNotIn("synthetic_sess_val", str(ctx_err.exception))
        self.assertNotIn("synthetic_csrf_val", str(ctx_err.exception))


class TestSpiderAndRunner(unittest.IsolatedAsyncioTestCase):
  async def test_verification_pause_resume_reloads_cookies_keeps_web_device(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      plugin_dir = Path(tmp) / "plugin"
      data_dir = plugin_dir / "data"
      lib_root = Path(tmp) / "lib"
      plugin_dir.mkdir(parents=True)
      cfg = _make_config(str(lib_root), targets={"creators": ["10001"]}, crawler={"crawl_favorites": False})
      (plugin_dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

      mgr = WebDeviceManager(data_dir)
      orig_dev = WebDeviceIdentity(buvid3="SYNTH_B3", buvid4="SYNTH_B4", b_nut="1700000000", updated_at=1700000000)
      mgr.save(orig_dev)

      events: list[tuple[str, dict[str, object]]] = []
      resume_event = asyncio.Event()
      reloaded_cookies: list[str] = []
      step_order: list[str] = []

      class _FakeClient:
        def __init__(self) -> None:
          self.web_device = mgr
          self.has_sessdata = True

        async def ensure_web_device(self) -> WebDeviceIdentity:
          return orig_dev

        def reload_cookies(self, cookie_str: str) -> None:
          reloaded_cookies.append(cookie_str)

        async def aclose(self) -> None:
          return None

      class _FakeDownloader:
        async def download_cover(self, _url: str, dst_dir: Path) -> dict[str, object]:
          step_order.append("cover")
          dst_dir.mkdir(parents=True, exist_ok=True)
          fp = dst_dir / "cover.png"
          fp.write_bytes(_make_png_bytes(16, 9))
          return {"path": str(fp), "ext": "png", "width": 16, "height": 9, "file_size": fp.stat().st_size}

        async def download_part_video(self, _bvid: str, _cid: int, dst_path: Path, **_kw: object) -> dict[str, object]:
          step_order.append("video")
          dst_path.parent.mkdir(parents=True, exist_ok=True)
          dst_path.write_bytes(b"MP4DATA")
          return {"size": 7, "qn": 80, "mode": "dash"}

        async def aclose(self) -> None:
          return None

      view_calls = {"n": 0}

      async def fake_up_card(_c: object, _mid: str) -> dict[str, object]:
        return {"card": {"mid": "10001", "name": "DemoUP", "face": "", "sign": "bio", "fans": 10, "attention": 2}}

      async def fake_up_videos(_c: object, _mid: str, pn: int = 1, ps: int = 30) -> dict[str, object]:
        return {"items": [{"bvid": "BV1000000001"}], "total": 1, "has_more": False}

      async def fake_video_view(_c: object, bvid: str) -> dict[str, object]:
        view_calls["n"] += 1
        if view_calls["n"] == 1:
          raise VerificationRequiredError(-352, "need verify", http_status=200, voucher="v_synth")
        return {
          "aid": 555001,
          "bvid": bvid,
          "title": "Demo Video",
          "desc": "Demo Desc",
          "pic": "https://i0.hdslb.com/bfs/archive/cover.png",
          "pubdate": 1700000000,
          "owner": {"mid": 10001, "name": "DemoUP", "face": ""},
          "stat": {"view": 100, "like": 20, "favorite": 5, "share": 2, "reply": 3, "danmaku": 9, "coin": 4},
          "pages": [{"cid": 200001, "part": "P1", "duration": 12}],
        }

      async def _trigger_resume() -> None:
        while not any(e[0] == "verification_required" for e in events):
          await asyncio.sleep(0.01)
        updated_cfg = _make_config(
          str(lib_root),
          targets={"creators": ["10001"]},
          auth={"cookies": "SESSDATA=reloaded_sess; bili_jct=reloaded_csrf; DedeUserID=123456"},
          crawler={"crawl_favorites": False},
        )
        (plugin_dir / "config.json").write_text(json.dumps(updated_cfg), encoding="utf-8")
        resume_event.set()

      spider = BilibiliSpider(
        cfg,
        plugin_dir,
        mode="update",
        client=_FakeClient(),  # type: ignore[arg-type]
        downloader=_FakeDownloader(),  # type: ignore[arg-type]
        emitter=lambda et, data: events.append((et, data)),
        resume_event=resume_event,
      )
      with (
        patch("plugins.bilibili.spider.fetch_up_card", side_effect=fake_up_card),
        patch("plugins.bilibili.spider.fetch_up_videos", side_effect=fake_up_videos),
        patch("plugins.bilibili.spider.fetch_video_view", side_effect=fake_video_view),
        patch("plugins.bilibili.spider.fetch_video_tags", AsyncMock(return_value=["tagA"])),
        patch("plugins.bilibili.spider.fetch_playurl", AsyncMock(return_value={"mode": "dash", "qn": 80})),
        patch("plugins.bilibili.spider.fetch_danmaku", AsyncMock(return_value={"source": "seg", "items": [[100, 1, 25, 16777215, "hi", 5]]})),
        patch("plugins.bilibili.spider.fetch_subtitles", AsyncMock(return_value=[{"lan": "zh-CN", "lan_doc": "中文", "ai_type": 0, "cues": [[0, 1000, "sub"]]}])),
        patch("plugins.bilibili.spider.fetch_hot_comments", AsyncMock(return_value={"version": 1, "fetched_at": 1700000000, "total_count": 1, "pinned": None, "replies": [{"rpid": "1", "message": "nice"}]})),
      ):
        resumer = asyncio.create_task(_trigger_resume())
        stats = await spider.run()
        await resumer

      ver_events = [d for et, d in events if et == "verification_required"]
      self.assertEqual(len(ver_events), 1)
      self.assertEqual(ver_events[0]["url"], "https://www.bilibili.com/")
      self.assertTrue(ver_events[0]["supports_cookie_sync"])
      self.assertEqual(reloaded_cookies, ["SESSDATA=reloaded_sess; bili_jct=reloaded_csrf; DedeUserID=123456"])
      self.assertEqual(mgr.load(), orig_dev)
      self.assertEqual(step_order, ["cover", "video"])
      self.assertEqual(stats["downloaded"], 1)

      batches = [d["items"][0] for et, d in events if et == "works_batch"]
      self.assertEqual(len(batches), 1)
      em = batches[0]["extra_metadata"]
      self.assertEqual(em["aid"], 555001)
      self.assertTrue(em["download_completed"])
      self.assertEqual(em["total_duration_ms"], 12000)
      self.assertEqual(em["stats_extra"], {"danmaku_count": 9, "coin_count": 4})

      sc_dir = lib_root / "DemoUP(10001)" / ".sidecars" / "BV1000000001"
      comments_json = json.loads((sc_dir / "comments.json").read_text(encoding="utf-8"))
      self.assertEqual(comments_json["items"], [{"rpid": "1", "message": "nice"}])
      dm_json = json.loads((sc_dir / "p000.danmaku.json").read_text(encoding="utf-8"))
      self.assertEqual(dm_json["v"], 1)
      self.assertEqual(dm_json["items"], [[100, 1, 25, 16777215, "hi", 5]])
      sub_json = json.loads((sc_dir / "p000.sub.zh-CN.json").read_text(encoding="utf-8"))
      self.assertEqual(sub_json["cues"], [[0, 1000, "sub"]])

  async def test_auth_error_emits_event_and_runner_cli_parse(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      plugin_dir = Path(tmp) / "plugin"
      plugin_dir.mkdir()
      cfg = _make_config(str(Path(tmp) / "lib"), targets={"creators": ["10001"]}, crawler={"crawl_favorites": False})
      events: list[tuple[str, dict[str, object]]] = []

      class _FakeClient:
        has_sessdata = True

        async def ensure_web_device(self) -> None:
          return None

        async def aclose(self) -> None:
          return None

      spider = BilibiliSpider(
        cfg,
        plugin_dir,
        client=_FakeClient(),  # type: ignore[arg-type]
        emitter=lambda et, data: events.append((et, data)),
      )
      with patch("plugins.bilibili.spider.fetch_up_card", AsyncMock(side_effect=BilibiliAuthError(-101, "expired"))):
        await spider.run()
      self.assertTrue(any(et == "auth_error" for et, _ in events))

    args = plugin_runner.parse_args(["--mode", "traverse", "--single-creator", "favorites_555", "--max-pages", "2"])
    self.assertEqual(args.mode, "traverse")
    self.assertEqual(args.single_creator, "favorites_555")
    self.assertEqual(args.max_pages, 2)

    args = plugin_runner.parse_args(["--mode", "traverse", "--single-creator", "favorites_555", "--max-pages", "2"])
    self.assertEqual(args.mode, "traverse")
    self.assertEqual(args.single_creator, "favorites_555")
    self.assertEqual(args.max_pages, 2)

  def test_plugin_runner_subprocess_help_smoke(self) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
      [sys.executable, "-u", "plugins/bilibili/plugin_runner.py", "--help"],
      cwd=str(repo_root),
      capture_output=True,
      text=True,
      timeout=15,
    )
    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
    self.assertIn("--mode", proc.stdout)

  async def test_reused_work_preserves_sidecar_metadata_and_single_error_continues(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      plugin_dir = Path(tmp) / "plugin"
      lib_root = Path(tmp) / "lib"
      plugin_dir.mkdir(parents=True)

      # Seed an existing UP folder with BV1000000001 + full sidecars to trigger hardlink reuse
      src_dir = lib_root / "SeedUP(10001)"
      src_sc = src_dir / ".sidecars" / "BV1000000001"
      src_sc.mkdir(parents=True)
      (src_dir / "BV1000000001-0.mp4").write_bytes(b"MP4SEED")
      (src_sc / "cover.png").write_bytes(_make_png_bytes(16, 9))
      (src_sc / "p000.danmaku.json").write_text(json.dumps({"v": 1, "items": [[10, 1, 25, 16777215, "seed", 5]]}), encoding="utf-8")
      (src_sc / "p000.sub.zh-CN.json").write_text(json.dumps({"v": 1, "lan": "zh-CN", "lan_doc": "中文", "is_ai": False, "cues": [[0, 500, "hi"]]}), encoding="utf-8")
      (src_sc / "comments.json").write_text(json.dumps({"v": 1, "total_count": 7, "fetched_at": 1700000123, "pinned": None, "items": [{"rpid": "1", "message": "ok"}]}), encoding="utf-8")

      cfg = _make_config(str(lib_root), targets={"creators": []}, crawler={"crawl_favorites": True})
      events: list[tuple[str, dict[str, object]]] = []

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
          fp.write_bytes(_make_png_bytes(16, 9))
          return {"path": str(fp), "ext": "png", "width": 16, "height": 9, "file_size": fp.stat().st_size}

        async def download_part_video(self, _bvid: str, _cid: int, dst_path: Path, **_kw: object) -> dict[str, object]:
          dst_path.parent.mkdir(parents=True, exist_ok=True)
          dst_path.write_bytes(b"MP4GOOD")
          return {"size": 7, "qn": 80, "mode": "dash"}

        async def aclose(self) -> None:
          return None

      async def fake_view(_c: object, bvid: str) -> dict[str, object]:
        if bvid == "BV1000000009":
          raise BilibiliApiError(-403, "preview video rejected")
        return {
          "aid": 777001 if bvid == "BV1000000001" else 777002,
          "bvid": bvid,
          "title": f"Title {bvid}",
          "desc": "",
          "pic": "https://i0.hdslb.com/bfs/archive/cover.png",
          "pubdate": 1700000000,
          "owner": {"mid": 10001, "name": "SeedUP", "face": ""},
          "stat": {"view": 10, "like": 2, "favorite": 1, "share": 0, "reply": 1, "danmaku": 1, "coin": 0},
          "pages": [{"cid": 300001, "part": "Part One", "duration": 15, "dimension": {"width": 1920, "height": 1080}}],
        }

      spider = BilibiliSpider(
        cfg,
        plugin_dir,
        mode="update",
        client=_FakeClient(),  # type: ignore[arg-type]
        downloader=_FakeDownloader(),  # type: ignore[arg-type]
        emitter=lambda et, data: events.append((et, data)),
      )
      with (
        patch("plugins.bilibili.spider.fetch_nav", AsyncMock(return_value={"mid": 123456})),
        patch("plugins.bilibili.spider.fetch_fav_folders", AsyncMock(return_value=[{"id": 555, "title": "FavA"}])),
        patch(
          "plugins.bilibili.spider.fetch_fav_resources",
          AsyncMock(return_value={"items": [{"bvid": "BV1000000001"}, {"bvid": "BV1000000009"}, {"bvid": "BV1000000002"}], "has_more": False}),
        ),
        patch("plugins.bilibili.spider.fetch_video_view", side_effect=fake_view),
        patch("plugins.bilibili.spider.fetch_video_tags", AsyncMock(return_value=[])),
        patch("plugins.bilibili.spider.fetch_playurl", AsyncMock(return_value={"mode": "dash", "qn": 80})),
        patch("plugins.bilibili.spider.fetch_danmaku", AsyncMock(return_value={"source": "seg", "items": []})),
        patch("plugins.bilibili.spider.fetch_subtitles", AsyncMock(return_value=[])),
        patch("plugins.bilibili.spider.fetch_hot_comments", AsyncMock(return_value={"total_count": 0, "pinned": None, "replies": []})),
      ):
        stats = await spider.run()

      self.assertEqual(stats["copied"], 1)
      self.assertEqual(stats["failed"], 1)
      self.assertEqual(stats["downloaded"], 1)
      batches = {d["items"][0]["work_id"]: d["items"][0] for et, d in events if et == "works_batch"}
      self.assertIn("BV1000000001", batches)
      self.assertIn("BV1000000002", batches)
      reused_item = batches["BV1000000001"]
      self.assertEqual(reused_item["media_files"][0]["width"], 1920)
      self.assertEqual(reused_item["media_files"][0]["height"], 1080)
      self.assertEqual(reused_item["media_files"][0]["duration_ms"], 15000)
      part0 = reused_item["extra_metadata"]["parts"][0]
      self.assertEqual(part0["title"], "Part One")
      self.assertEqual(part0["danmaku_count"], 1)
      self.assertTrue(part0["danmaku_rel_path"].endswith(".sidecars/BV1000000001/p000.danmaku.json"))
      self.assertEqual(part0["subtitles"][0]["lan"], "zh-CN")
      self.assertEqual(part0["subtitles"][0]["lan_doc"], "中文")
      cm_meta = reused_item["extra_metadata"]["comments"]
      self.assertEqual(cm_meta["total_count"], 7)
      self.assertEqual(cm_meta["archived_count"], 1)
      self.assertEqual(cm_meta["fetched_at"], 1700000123)
