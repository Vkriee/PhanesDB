"""Tests for Bilibili plugin scaffold, config, web device identity, WBI signer, and risk control."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from core.db.capabilities import SourceCapabilities

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "bilibili"


class TestBilibiliManifestAndConfig(unittest.TestCase):
  def test_manifest_json_matches_spec_and_capabilities(self) -> None:
    manifest = json.loads((PLUGIN_DIR / "manifest.json").read_text(encoding="utf-8"))
    self.assertEqual(manifest["id"], "bilibili")
    self.assertEqual(manifest["source"], "bilibili")
    self.assertEqual(manifest["name"], "Bilibili")
    self.assertEqual(manifest["short_name"], "Bilibili")
    self.assertEqual(manifest["badge"], "BL")
    self.assertEqual(manifest["badge_tone"], "info")
    self.assertEqual(manifest["sort_order"], 6)
    self.assertEqual(manifest["work_noun"], "视频")
    self.assertEqual(manifest["entry"], "plugin_runner.py")
    self.assertEqual(manifest["config_file"], "config.json")
    self.assertEqual(manifest["schema_file"], "config_schema.json")
    self.assertEqual(manifest["db_file"], "data/library.db")
    self.assertEqual(manifest["library_path_key"], "paths.library_path")
    self.assertEqual(manifest["default_library_dir"], "PhanesDBDB/bilibili")
    self.assertEqual(manifest["scan_mode"], "standard")
    self.assertEqual(manifest["favorites_subdir_name"], "收藏夹")
    self.assertTrue(manifest["match_favorites_by_folder"])
    self.assertFalse(manifest["unfavorite_cascades_favorite_folders"])
    self.assertTrue(manifest["supports_single_creator_crawl"])
    self.assertFalse(manifest["supports_browser_probe"])
    self.assertTrue(manifest["supports_cookie_sync"])
    self.assertTrue(manifest["supports_collects_sync"])
    self.assertTrue(manifest["supports_online_unfavorite"])
    self.assertTrue(manifest["supports_move_favorite"])
    self.assertTrue(manifest["supports_work_metrics_refresh"])
    self.assertTrue(manifest["supports_video_sidecars"])
    self.assertTrue(manifest["supports_long_video_ui"])
    self.assertEqual(manifest["cookie_domains"], ["bilibili.com", "www.bilibili.com", "api.bilibili.com"])
    self.assertEqual(manifest["urls"]["author_prefix"], "UP主: ")
    self.assertEqual(manifest["urls"]["author_id_field"], "external_id")
    self.assertEqual(manifest["metrics_ui"]["view_label"], "播放")
    self.assertEqual(
      manifest["metrics_ui"]["extra_metrics"],
      [{"key": "danmaku_count", "label": "弹幕"}, {"key": "coin_count", "label": "投币"}],
    )
    self.assertEqual(manifest["target_ui"]["id_prefix"], "UID:")
    self.assertEqual([m["id"] for m in manifest["modes"]], ["update", "traverse"])

    caps = SourceCapabilities.from_manifest(manifest)
    self.assertTrue(caps.supports_video_sidecars)
    self.assertTrue(caps.supports_long_video_ui)
    self.assertEqual(caps.favorites_subdir_name, "收藏夹")
    self.assertTrue(caps.match_favorites_by_folder)
    self.assertFalse(caps.unfavorite_cascades_favorite_folders)
    self.assertEqual(
      caps.format_work_url("BV1xx411c7mD"),
      "https://www.bilibili.com/video/BV1xx411c7mD",
    )

  def test_default_config_and_schema_shapes(self) -> None:
    default_cfg = json.loads((PLUGIN_DIR / "default_config.json").read_text(encoding="utf-8"))
    schema = json.loads((PLUGIN_DIR / "config_schema.json").read_text(encoding="utf-8"))

    self.assertEqual(schema["plugin_id"], "bilibili")
    page_ids = [p["id"] for p in schema["pages"]]
    self.assertEqual(page_ids, ["targets", "favorites", "core", "network"])

    fav_sec = schema["pages"][1]["sections"][0]
    self.assertEqual(fav_sec["type"], "collects_selector")
    self.assertEqual(fav_sec["key"], "crawler.disabled_collects_ids")
    self.assertEqual(fav_sec["handle_prefix"], "fav_")
    self.assertFalse(fav_sec["show_uncategorized_toggle"])
    self.assertEqual(fav_sec["master_switch_key"], "crawler.crawl_favorites")

    auth_sec = next(s for s in schema["pages"][2]["sections"] if s["id"] == "auth")
    self.assertEqual(auth_sec["env_widgets"], ["cookie_sync"])
    cookie_field = next(f for f in auth_sec["fields"] if f["key"] == "auth.cookies")
    self.assertEqual(cookie_field["type"], "secret_textarea")
    self.assertTrue(cookie_field["mask_in_response"])

    self.assertEqual(default_cfg["crawler"]["video_quality"], "4k")
    self.assertEqual(default_cfg["crawler"]["video_codec"], "avc")
    self.assertEqual(default_cfg["crawler"]["api_impersonate"], "chrome136")
    self.assertEqual(default_cfg["crawler"]["api_delay"], 1.0)
    self.assertEqual(default_cfg["downloader"]["concurrency"], 2)
    self.assertEqual(default_cfg["downloader"]["mux_concurrency"], 2)

  def test_config_normalization_and_cookie_helpers(self) -> None:
    from plugins.bilibili.config import (
      CODEC_PREF_TO_ID,
      QUALITY_TO_QN,
      format_bilibili_cookie_status,
      inspect_bilibili_cookies,
      load_bilibili_config,
      normalize_bilibili_config,
      parse_cookie_header,
    )

    self.assertEqual(
      QUALITY_TO_QN,
      {"4k": 120, "1080p60": 116, "1080p+": 112, "1080p": 80, "720p": 64, "480p": 32},
    )
    self.assertEqual(CODEC_PREF_TO_ID, {"avc": 7, "hevc": 12, "av1": 13})

    with tempfile.TemporaryDirectory() as tmp:
      pdir = Path(tmp)
      (pdir / "default_config.json").write_text((PLUGIN_DIR / "default_config.json").read_text(encoding="utf-8"), encoding="utf-8")
      (pdir / "config.json").write_text(
        json.dumps(
          {
            "crawler": {
              "video_quality": "invalid_q",
              "video_codec": "invalid_c",
              "comments_max_pages": 99,
              "api_delay": 0.01,
              "update_stop_consecutive": 0,
            },
            "downloader": {"concurrency": 10, "mux_concurrency": 0},
          }
        ),
        encoding="utf-8",
      )
      cfg = load_bilibili_config(pdir)
      self.assertEqual(cfg["crawler"]["video_quality"], "4k")
      self.assertEqual(cfg["crawler"]["video_codec"], "avc")
      self.assertEqual(cfg["crawler"]["comments_max_pages"], 10)
      self.assertEqual(cfg["crawler"]["api_delay"], 0.2)
      self.assertEqual(cfg["crawler"]["update_stop_consecutive"], 1)
      self.assertEqual(cfg["downloader"]["concurrency"], 4)
      self.assertEqual(cfg["downloader"]["mux_concurrency"], 1)

    parsed = parse_cookie_header("SESSDATA=mock_sess; bili_jct=mock_jct; DedeUserID=100001")
    self.assertEqual(parsed, {"SESSDATA": "mock_sess", "bili_jct": "mock_jct", "DedeUserID": "100001"})
    meta = inspect_bilibili_cookies("SESSDATA=mock_sess; bili_jct=mock_jct; DedeUserID=100001")
    self.assertTrue(meta["logged_in"])
    self.assertTrue(meta["has_sessdata"])
    self.assertTrue(meta["has_bili_jct"])
    self.assertEqual(meta["uid"], "100001")
    self.assertIn("100001", format_bilibili_cookie_status(meta))

    guest_meta = inspect_bilibili_cookies("buvid3=abc")
    self.assertFalse(guest_meta["logged_in"])
    self.assertIn("SESSDATA", format_bilibili_cookie_status(guest_meta))

  def test_normalize_preserves_null_global_proxy_inheritance(self) -> None:
    from plugins.bilibili.config import normalize_bilibili_config

    default_cfg = json.loads((PLUGIN_DIR / "default_config.json").read_text(encoding="utf-8"))
    with patch(
      "core.plugin_sdk.load_plugins_global_config",
      return_value={"network": {"proxy": "http://127.0.0.1:7890", "use_system_proxy": False}},
    ):
      normalized = normalize_bilibili_config(
        {"downloader": {"proxy": None, "use_system_proxy": None}},
        default_cfg,
      )
      self.assertIsNone(normalized["downloader"]["proxy"])
      self.assertIsNone(normalized["downloader"]["use_system_proxy"])

      normalized_blank = normalize_bilibili_config(
        {"downloader": {"proxy": "   ", "use_system_proxy": ""}},
        default_cfg,
      )
      self.assertIsNone(normalized_blank["downloader"]["proxy"])
      self.assertIsNone(normalized_blank["downloader"]["use_system_proxy"])


class TestWbiSigner(unittest.TestCase):
  def test_derive_mixin_key_and_sign_params(self) -> None:
    from plugins.bilibili.wbi import MIXIN_KEY_ENC_TAB, WbiSigner, derive_mixin_key

    img_key = "0123456789abcdefghijklmnopqrstuv"
    sub_key = "wxyzABCDEFGHIJKLMNOPQRSTUVWXYZ01"
    img_url = f"https://i0.hdslb.com/bfs/wbi/{img_key}.png"
    sub_url = f"https://i0.hdslb.com/bfs/wbi/{sub_key}.png"

    expected_orig = img_key + sub_key
    expected_mixin = "".join(expected_orig[i] for i in MIXIN_KEY_ENC_TAB)[:32]
    mixin_key = derive_mixin_key(img_url, sub_url)
    self.assertEqual(len(mixin_key), 32)
    self.assertEqual(mixin_key, expected_mixin)

    signer = WbiSigner()
    signed = signer.sign_params(
      {"mid": 100001, "keyword": "a!b'c(d)e*f", "pn": 1},
      mixin_key,
      now_ts=1700000000,
    )
    self.assertEqual(signed["keyword"], "abcdef")
    self.assertEqual(signed["wts"], "1700000000")
    query = urlencode([("keyword", "abcdef"), ("mid", "100001"), ("pn", "1"), ("wts", "1700000000")])
    expected_rid = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    self.assertEqual(signed["w_rid"], expected_rid)

  def test_single_flight_and_invalidate(self) -> None:
    from plugins.bilibili.wbi import WbiSigner

    calls = 0

    async def nav_fetcher() -> dict:
      nonlocal calls
      calls += 1
      await asyncio.sleep(0.02)
      return {
        "code": -101,
        "data": {
          "wbi_img": {
            "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
            "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
          }
        },
      }

    async def scenario() -> None:
      signer = WbiSigner(ttl_sec=3600.0)
      k1, k2, k3 = await asyncio.gather(
        signer.get_mixin_key(nav_fetcher),
        signer.get_mixin_key(nav_fetcher),
        signer.get_mixin_key(nav_fetcher),
      )
      self.assertEqual(calls, 1)
      self.assertEqual(k1, k2)
      self.assertEqual(k2, k3)
      self.assertEqual(len(k1), 32)

      signer.invalidate()
      k4 = await signer.get_mixin_key(nav_fetcher)
      self.assertEqual(calls, 2)
      self.assertEqual(k4, k1)

    asyncio.run(scenario())


class TestWebDeviceManager(unittest.TestCase):
  def test_single_flight_init_atomic_persist_and_reload(self) -> None:
    from plugins.bilibili.web_device import WebDeviceManager, is_valid_web_device

    calls: list[tuple[str, str, dict]] = []

    async def fetcher(method: str, url: str, **kwargs) -> dict:
      calls.append((method, url, kwargs))
      await asyncio.sleep(0.02)
      if method == "GET":
        return {"code": 0, "data": {"b_3": "BUVID3_TEST_XYZ", "b_4": "BUVID4_TEST_ABC"}}
      return {"code": 0, "data": {}}

    async def scenario() -> None:
      with tempfile.TemporaryDirectory() as tmp:
        data_dir = Path(tmp) / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        # Seed corrupt web_device.json to verify recovery
        (data_dir / "web_device.json").write_text("{corrupt", encoding="utf-8")

        mgr = WebDeviceManager(data_dir)
        d1, d2 = await asyncio.gather(mgr.ensure_device(fetcher), mgr.ensure_device(fetcher))
        self.assertEqual(d1, d2)
        self.assertTrue(is_valid_web_device(d1))
        self.assertEqual(d1.buvid3, "BUVID3_TEST_XYZ")
        self.assertEqual(d1.buvid4, "BUVID4_TEST_ABC")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "GET")
        self.assertIn("/x/frontend/finger/spi", calls[0][1])
        self.assertEqual(calls[1][0], "POST")
        self.assertIn("/x/internal/gaia-gateway/ExClimbWuzhi", calls[1][1])
        sent_payload = json.loads(calls[1][2]["json"]["payload"])
        self.assertEqual(sent_payload["3c43"]["adca"], "windows")
        self.assertEqual(calls[1][2]["cookies"]["buvid3"], "BUVID3_TEST_XYZ")

        # Subsequent manager instance loads from disk without network
        mgr2 = WebDeviceManager(data_dir)
        d3 = await mgr2.ensure_device(fetcher)
        self.assertEqual(d3.buvid3, d1.buvid3)
        self.assertEqual(len(calls), 2)

    asyncio.run(scenario())


class TestApiRiskControl(unittest.TestCase):
  def test_risk_signals_raise_verification_and_set_cooldown(self) -> None:
    from plugins.bilibili.risk_control import (
      ApiRiskControl,
      BilibiliApiError,
      BilibiliAuthError,
      RiskCooldownError,
      VerificationRequiredError,
      compute_backoff_delay,
      find_v_voucher,
      parse_retry_after,
    )

    self.assertEqual(parse_retry_after("45"), 45.0)
    self.assertEqual(parse_retry_after(None, default=30.0), 30.0)
    self.assertEqual(parse_retry_after("inf", default=30.0), 30.0)
    self.assertEqual(parse_retry_after("-inf", default=30.0), 30.0)
    self.assertEqual(parse_retry_after("nan", default=30.0), 30.0)
    future_dt = datetime.now(timezone.utc) + timedelta(seconds=60)
    parsed_http_date = parse_retry_after(format_datetime(future_dt, usegmt=True))
    self.assertGreater(parsed_http_date, 50.0)
    self.assertLessEqual(parsed_http_date, 65.0)

    self.assertEqual(find_v_voucher({"data": {"v_voucher": "voucher_xyz"}}), "voucher_xyz")
    self.assertEqual(find_v_voucher({"result": {"nested": {"v_voucher": "voucher_nested"}}}), "voucher_nested")
    self.assertEqual(find_v_voucher({"data": {"v_voucher": "   "}}), "")

    rc = ApiRiskControl(max_entries=128)
    for idx, (status, payload) in enumerate(
      [
        (412, {"code": -412, "message": "precondition"}),
        (429, {"code": 0, "message": "too many"}),
        (200, {"code": -352, "message": "risk"}),
        (200, {"code": -412, "message": "risk"}),
        (200, {"code": -509, "message": "rate"}),
        (200, {"code": -799, "message": "rate"}),
        (200, {"code": 0, "data": {"v_voucher": "voucher_xyz"}}),
      ]
    ):
      path = f"/x/test/{idx}"
      with self.assertRaises(VerificationRequiredError):
        rc.classify_response(status, payload, {"Retry-After": "45"}, host="api.bilibili.com", path=path)
      with self.assertRaises(RiskCooldownError) as ctx:
        rc.check_cooldown("api.bilibili.com", path)
      self.assertGreater(ctx.exception.wait_sec, 0.0)

    # Auth errors vs guest -101 exception
    with self.assertRaises(BilibiliAuthError):
      rc.classify_response(200, {"code": -101, "message": "not login"}, {}, host="api.bilibili.com", path="/x/fav")
    with self.assertRaises(BilibiliAuthError):
      rc.classify_response(200, {"code": -111, "message": "csrf"}, {}, host="api.bilibili.com", path="/x/deal")
    rc.classify_response(
      200,
      {"code": -101, "data": {"wbi_img": {"img_url": "a", "sub_url": "b"}}},
      {},
      host="api.bilibili.com",
      path="/x/web-interface/nav",
      allow_guest_101=True,
    )

    # Malformed numeric string "--352" must not crash lstrip("-").isdigit()
    from plugins.bilibili.risk_control import parse_api_code
    self.assertIsNone(parse_api_code("--352"))
    self.assertEqual(parse_api_code("-403"), -403)
    rc.classify_response(200, {"code": "--352", "message": "malformed"}, {}, host="api.bilibili.com", path="/x/bad")

    # WBI -403 should raise BilibiliApiError (not VerificationRequiredError)
    with self.assertRaises(BilibiliApiError) as wbi_ctx:
      rc.classify_response(200, {"code": -403, "message": "wbi"}, {}, host="api.bilibili.com", path="/x/space/wbi/arc/search")
    self.assertNotIsInstance(wbi_ctx.exception, VerificationRequiredError)
    self.assertEqual(wbi_ctx.exception.code, -403)

    # LRU eviction beyond 128 entries
    lru_rc = ApiRiskControl(max_entries=128)
    for i in range(130):
      lru_rc.record_cooldown("api.bilibili.com", f"/p/{i}", 60.0)
    # Oldest 2 (/p/0, /p/1) evicted; /p/2..129 remain
    lru_rc.check_cooldown("api.bilibili.com", "/p/0")
    lru_rc.check_cooldown("api.bilibili.com", "/p/1")
    with self.assertRaises(RiskCooldownError):
      lru_rc.check_cooldown("api.bilibili.com", "/p/2")

    with patch("plugins.bilibili.risk_control.random.uniform", return_value=0.05):
      self.assertAlmostEqual(compute_backoff_delay(0), 0.25)
      self.assertAlmostEqual(compute_backoff_delay(2), 0.85)


if __name__ == "__main__":
  unittest.main()
