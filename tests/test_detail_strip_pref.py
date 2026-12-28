"""preferences.detail_strip_mode 缺省补全与类型容错离线测试。"""

from __future__ import annotations

import json
import os
import unittest

from core.app_config import _FALLBACK_APP_SETTINGS, _normalize_preferences


class DetailStripPrefTests(unittest.TestCase):
    def test_default_false_when_missing(self) -> None:
        self.assertIs(_normalize_preferences({})["detail_strip_mode"], False)
        self.assertIs(_normalize_preferences(None)["detail_strip_mode"], False)
        self.assertIs(_FALLBACK_APP_SETTINGS["preferences"]["detail_strip_mode"], False)

    def test_invalid_types_fall_back(self) -> None:
        for bad in ("true", "false", None, 1, 0, [], {}):
            self.assertIs(_normalize_preferences({"detail_strip_mode": bad})["detail_strip_mode"], False, bad)

    def test_valid_bool_kept_and_unknown_fields_preserved(self) -> None:
        out = _normalize_preferences({"detail_strip_mode": True, "custom_x": 5})
        self.assertIs(out["detail_strip_mode"], True)
        self.assertEqual(out["custom_x"], 5)

    def test_legacy_wheel_action_in_detail_stripped(self) -> None:
        out = _normalize_preferences({"wheel_action_in_detail": "zoom", "custom_x": 5})
        self.assertNotIn("wheel_action_in_detail", out)
        self.assertEqual(out["custom_x"], 5)

    def test_default_app_settings_json_preferences_aligned(self) -> None:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "core", "default_app_settings.json")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        prefs = data["preferences"]
        self.assertNotIn("glass_color", prefs)
        self.assertNotIn("wheel_action_in_detail", prefs)
        self.assertEqual(prefs["accent_color"], "#60cdff")
        self.assertIs(prefs["detail_strip_mode"], False)
        self.assertEqual(set(prefs.keys()), set(_FALLBACK_APP_SETTINGS["preferences"].keys()))


if __name__ == "__main__":
    unittest.main()
