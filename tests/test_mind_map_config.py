"""图库导图站点文件夹高度配置 defaults、持久化、向后兼容与故障注入测试。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from core import app_config


class TestMindMapConfig(unittest.TestCase):
    def test_default_panel_height_is_150_percent_of_560(self) -> None:
        defaults = app_config.get_default_app_settings()
        self.assertEqual(defaults["preferences"]["mind_map_panel_height"], 840)

    def test_persist_roundtrip_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "app_settings.json")
            saved = app_config.update_app_settings(
                {"preferences": {"mind_map_panel_height": 960}},
                path=path,
            )
            self.assertEqual(saved["preferences"]["mind_map_panel_height"], 960)

            reloaded = app_config.load_app_settings(path=path)
            self.assertEqual(reloaded["preferences"]["mind_map_panel_height"], 960)

            reset = app_config.reset_app_settings(path=path)
            self.assertEqual(reset["preferences"]["mind_map_panel_height"], 840)

    def test_fault_injection_clamps_bounds_and_rejects_invalid_types(self) -> None:
        self.assertEqual(app_config.normalize_mind_map_panel_height(100), 320)
        self.assertEqual(app_config.normalize_mind_map_panel_height(-50), 320)
        self.assertEqual(app_config.normalize_mind_map_panel_height(5000), 1200)
        self.assertEqual(app_config.normalize_mind_map_panel_height(725.6), 726)
        self.assertEqual(app_config.normalize_mind_map_panel_height("invalid"), 840)
        self.assertEqual(app_config.normalize_mind_map_panel_height(None), 840)
        self.assertEqual(app_config.normalize_mind_map_panel_height(True), 840)
        self.assertEqual(app_config.normalize_mind_map_panel_height(False), 840)
        self.assertEqual(app_config.normalize_mind_map_panel_height(float("nan")), 840)
        self.assertEqual(app_config.normalize_mind_map_panel_height(float("inf")), 840)

    def test_fault_injection_missing_and_corrupt_key_on_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path_missing = os.path.join(tmp, "legacy.json")
            with open(path_missing, "w", encoding="utf-8") as f:
                json.dump({"preferences": {"ui_layout": "spatial"}}, f)
            loaded_missing = app_config.load_app_settings(path=path_missing)
            self.assertEqual(loaded_missing["preferences"]["mind_map_panel_height"], 840)

            path_corrupt = os.path.join(tmp, "corrupt.json")
            with open(path_corrupt, "w", encoding="utf-8") as f:
                json.dump({"preferences": {"mind_map_panel_height": "bad_value"}}, f)
            loaded_corrupt = app_config.load_app_settings(path=path_corrupt)
            self.assertEqual(loaded_corrupt["preferences"]["mind_map_panel_height"], 840)

    def test_default_scrim_opacity(self) -> None:
        defaults = app_config.get_default_app_settings()
        self.assertEqual(defaults["preferences"]["mind_map_scrim_opacity"], 0.72)

    def test_scrim_opacity_persist_roundtrip_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "app_settings.json")
            saved = app_config.update_app_settings(
                {"preferences": {"mind_map_scrim_opacity": 0.48}},
                path=path,
            )
            self.assertEqual(saved["preferences"]["mind_map_scrim_opacity"], 0.48)

            reloaded = app_config.load_app_settings(path=path)
            self.assertEqual(reloaded["preferences"]["mind_map_scrim_opacity"], 0.48)

            reset = app_config.reset_app_settings(path=path)
            self.assertEqual(reset["preferences"]["mind_map_scrim_opacity"], 0.72)

    def test_scrim_opacity_fault_injection_and_legacy_file(self) -> None:
        self.assertEqual(app_config.normalize_mind_map_scrim_opacity(-0.2), 0.0)
        self.assertEqual(app_config.normalize_mind_map_scrim_opacity(1.5), 0.95)
        self.assertEqual(app_config.normalize_mind_map_scrim_opacity(0.456), 0.46)
        self.assertEqual(app_config.normalize_mind_map_scrim_opacity("0.3"), 0.3)
        self.assertEqual(app_config.normalize_mind_map_scrim_opacity("invalid"), 0.72)
        self.assertEqual(app_config.normalize_mind_map_scrim_opacity(None), 0.72)
        self.assertEqual(app_config.normalize_mind_map_scrim_opacity(True), 0.72)
        self.assertEqual(app_config.normalize_mind_map_scrim_opacity(False), 0.72)
        self.assertEqual(app_config.normalize_mind_map_scrim_opacity(float("nan")), 0.72)
        self.assertEqual(app_config.normalize_mind_map_scrim_opacity(float("inf")), 0.72)

        with tempfile.TemporaryDirectory() as tmp:
            path_missing = os.path.join(tmp, "legacy.json")
            with open(path_missing, "w", encoding="utf-8") as f:
                json.dump({"preferences": {"ui_layout": "spatial"}}, f)
            loaded_missing = app_config.load_app_settings(path=path_missing)
            self.assertEqual(loaded_missing["preferences"]["mind_map_scrim_opacity"], 0.72)

            path_corrupt = os.path.join(tmp, "corrupt.json")
            with open(path_corrupt, "w", encoding="utf-8") as f:
                json.dump({"preferences": {"mind_map_scrim_opacity": "bad"}}, f)
            loaded_corrupt = app_config.load_app_settings(path=path_corrupt)
            self.assertEqual(loaded_corrupt["preferences"]["mind_map_scrim_opacity"], 0.72)


if __name__ == "__main__":
    unittest.main()
