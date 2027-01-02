"""通用视频伴随资产能力声明与长视频播放偏好归一化单元测试 (tests/test_video_sidecars_config.py)。"""

from __future__ import annotations

import json
import math
import os
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
  sys.path.insert(0, PROJECT_ROOT)

from core import app_config
from core.db.capabilities import SourceCapabilities


class TestVideoSidecarsConfig(unittest.TestCase):
  def test_source_capabilities_parses_video_sidecar_and_long_video_flags(self):
    caps = SourceCapabilities.from_manifest({"supports_video_sidecars": True, "supports_long_video_ui": True})
    self.assertTrue(caps.supports_video_sidecars)
    self.assertTrue(caps.supports_long_video_ui)

    default_caps = SourceCapabilities.from_manifest({})
    self.assertFalse(default_caps.supports_video_sidecars)
    self.assertFalse(default_caps.supports_long_video_ui)

    none_caps = SourceCapabilities.from_manifest(None)
    self.assertFalse(none_caps.supports_video_sidecars)
    self.assertFalse(none_caps.supports_long_video_ui)

  def test_normalize_long_video_config_defaults_and_default_settings_json(self):
    expected_defaults = {
      "volume": 0.85,
      "muted": False,
      "playback_rate": 1.0,
      "loop": False,
      "danmaku_enabled": True,
      "danmaku_opacity": 0.85,
      "danmaku_font_size": 22,
      "danmaku_area": 0.5,
      "danmaku_speed": 1.0,
      "danmaku_block_top": False,
      "danmaku_block_bottom": False,
      "danmaku_block_scroll": False,
      "danmaku_block_color": False,
      "subtitle_enabled": True,
      "subtitle_preferred_lan": "zh-CN",
      "edge_nav_enabled": False,
    }
    self.assertEqual(app_config.DEFAULT_LONG_VIDEO_CONFIG, expected_defaults)
    self.assertEqual(app_config.normalize_long_video_config(None), expected_defaults)

    default_json_path = os.path.join(PROJECT_ROOT, "core", "default_app_settings.json")
    with open(default_json_path, "r", encoding="utf-8") as f:
      raw_defaults = json.load(f)
    self.assertEqual(raw_defaults["preferences"]["long_video"], expected_defaults)

  def test_normalize_long_video_config_clamps_and_rejects_invalid_values(self):
    norm_low = app_config.normalize_long_video_config({
      "volume": -1,
      "playback_rate": 3.0,
      "danmaku_opacity": 0.05,
      "danmaku_font_size": 99,
      "danmaku_area": 0.33,
      "danmaku_speed": 5.0,
      "subtitle_preferred_lan": "../x",
    })
    self.assertEqual(norm_low["volume"], 0.0)
    self.assertEqual(norm_low["playback_rate"], 1.0)
    self.assertEqual(norm_low["danmaku_opacity"], 0.2)
    self.assertEqual(norm_low["danmaku_font_size"], 32)
    self.assertEqual(norm_low["danmaku_area"], 0.5)
    self.assertEqual(norm_low["danmaku_speed"], 1.5)
    self.assertEqual(norm_low["subtitle_preferred_lan"], "zh-CN")

    norm_high = app_config.normalize_long_video_config({
      "volume": 2,
      "playback_rate": 1.25,
      "danmaku_opacity": 1.5,
      "danmaku_font_size": 8,
      "danmaku_area": 0.75,
      "danmaku_speed": 0.2,
      "subtitle_preferred_lan": "en-US",
    })
    self.assertEqual(norm_high["volume"], 1.0)
    self.assertEqual(norm_high["playback_rate"], 1.25)
    self.assertEqual(app_config.normalize_long_video_config({"playback_rate": 1.75})["playback_rate"], 1.75)
    self.assertEqual(norm_high["danmaku_opacity"], 1.0)
    self.assertEqual(norm_high["danmaku_font_size"], 14)
    self.assertEqual(norm_high["danmaku_area"], 0.75)
    self.assertEqual(norm_high["danmaku_speed"], 0.75)
    self.assertEqual(norm_high["subtitle_preferred_lan"], "en-US")

    # Fault-injection: bool / NaN / inf / path-like language strings
    norm_bad = app_config.normalize_long_video_config({
      "volume": True,
      "playback_rate": False,
      "danmaku_font_size": True,
      "danmaku_speed": math.nan,
      "danmaku_opacity": math.inf,
      "danmaku_area": True,
      "subtitle_preferred_lan": "..\\secret",
      "edge_nav_enabled": "invalid",
    })
    self.assertEqual(norm_bad, app_config.DEFAULT_LONG_VIDEO_CONFIG)

  def test_normalize_preferences_preserves_partial_long_video_overrides(self):
    prefs = app_config._normalize_preferences({"long_video": {"volume": 0.4, "danmaku_enabled": False, "edge_nav_enabled": True}})
    lv = prefs["long_video"]
    self.assertEqual(lv["volume"], 0.4)
    self.assertFalse(lv["danmaku_enabled"])
    self.assertTrue(lv["edge_nav_enabled"])
    self.assertEqual(lv["playback_rate"], 1.0)
    self.assertEqual(lv["danmaku_font_size"], 22)
    self.assertEqual(lv["subtitle_preferred_lan"], "zh-CN")
    self.assertEqual(set(lv.keys()), set(app_config.DEFAULT_LONG_VIDEO_CONFIG.keys()))


if __name__ == "__main__":
  unittest.main()
