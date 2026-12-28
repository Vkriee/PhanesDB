"""preferences.info_visibility 缺省补全、枚举校验与读写容错离线测试。"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from core.app_config import (
    _FALLBACK_APP_SETTINGS,
    _normalize_preferences,
    load_app_settings,
    save_app_settings,
)


class InfoVisibilityPrefTests(unittest.TestCase):
    def test_default_detailed_when_missing(self) -> None:
        self.assertEqual(_normalize_preferences({})["info_visibility"], "detailed")
        self.assertEqual(_normalize_preferences(None)["info_visibility"], "detailed")
        self.assertEqual(_FALLBACK_APP_SETTINGS["preferences"]["info_visibility"], "detailed")

    def test_default_template_matches_fallback(self) -> None:
        tpl_path = Path(__file__).resolve().parent.parent / "core" / "default_app_settings.json"
        tpl = json.loads(tpl_path.read_text(encoding="utf-8"))
        self.assertEqual(tpl["preferences"]["info_visibility"], "detailed")

    def test_invalid_values_fall_back_to_detailed(self) -> None:
        for bad in ("", "verbose", "COMPACT", "minimal", None, True, False, 0, 1, [], {}):
            self.assertEqual(
                _normalize_preferences({"info_visibility": bad})["info_visibility"],
                "detailed",
                f"failed for {bad!r}",
            )

    def test_valid_values_kept_and_unknown_fields_preserved(self) -> None:
        out_compact = _normalize_preferences({"info_visibility": "compact", "custom_x": 7})
        self.assertEqual(out_compact["info_visibility"], "compact")
        self.assertEqual(out_compact["custom_x"], 7)

        out_detailed = _normalize_preferences({"info_visibility": "detailed"})
        self.assertEqual(out_detailed["info_visibility"], "detailed")

    def test_load_and_save_roundtrip_and_corrupt_value_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_path = base / "data" / "app_settings.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(
                json.dumps({"preferences": {"info_visibility": "bogus_mode"}}),
                encoding="utf-8",
            )
            loaded = load_app_settings(str(cfg_path))
            self.assertEqual(loaded["preferences"]["info_visibility"], "detailed")

            loaded["preferences"]["info_visibility"] = "compact"
            saved = save_app_settings(loaded, str(cfg_path))
            self.assertEqual(saved["preferences"]["info_visibility"], "compact")

            reloaded = load_app_settings(str(cfg_path))
            self.assertEqual(reloaded["preferences"]["info_visibility"], "compact")


if __name__ == "__main__":
    unittest.main()
