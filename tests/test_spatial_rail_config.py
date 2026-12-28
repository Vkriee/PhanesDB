"""沉浸空间横向图片排列配置 defaults、持久化、部分更新与异常输入回退测试。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from core import app_config


class TestSpatialRailConfig(unittest.TestCase):
    def test_defaults_present_and_match_computed_baselines(self) -> None:
        defaults = app_config.get_default_app_settings()
        rail = defaults["preferences"]["spatial_rail"]
        self.assertEqual(
            rail,
            {
                "rows": 3,
                "row_gap": 10,
                "col_gap": 10,
                "padding_top": 16,
                "padding_bottom": 11,
                "padding_left": 97,
                "padding_right": 97,
                "mosaic_edge_padding": 36,
                "layout_mode": "interlocked",
            },
        )

    def test_persist_partial_update_and_reset_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "app_settings.json")
            saved = app_config.update_app_settings(
                {
                    "preferences": {
                        "spatial_rail": {
                            "rows": 4,
                            "row_gap": 10,
                            "mosaic_edge_padding": 64,
                            "layout_mode": "separated",
                        }
                    }
                },
                path=path,
            )
            self.assertEqual(saved["preferences"]["spatial_rail"]["rows"], 4)
            self.assertEqual(saved["preferences"]["spatial_rail"]["row_gap"], 10)
            self.assertEqual(saved["preferences"]["spatial_rail"]["col_gap"], 10)
            self.assertEqual(saved["preferences"]["spatial_rail"]["padding_left"], 97)
            self.assertEqual(saved["preferences"]["spatial_rail"]["mosaic_edge_padding"], 64)
            self.assertEqual(saved["preferences"]["spatial_rail"]["layout_mode"], "separated")

            reloaded = app_config.load_app_settings(path=path)
            self.assertEqual(reloaded["preferences"]["spatial_rail"], saved["preferences"]["spatial_rail"])

            reset = app_config.reset_app_settings(path=path)
            self.assertEqual(reset["preferences"]["spatial_rail"]["rows"], 3)
            self.assertEqual(reset["preferences"]["spatial_rail"]["mosaic_edge_padding"], 36)
            self.assertEqual(reset["preferences"]["spatial_rail"]["layout_mode"], "interlocked")

    def test_fault_injection_clamps_ranges_and_rejects_invalid_types(self) -> None:
        bad = {
            "rows": 99,
            "row_gap": -15,
            "col_gap": "invalid",
            "padding_top": True,
            "padding_bottom": float("nan"),
            "padding_left": float("inf"),
            "padding_right": 9999,
            "mosaic_edge_padding": 500,
            "layout_mode": "diagonal",
        }
        norm = app_config.normalize_spatial_rail_config(bad)
        self.assertEqual(norm["rows"], 6)
        self.assertEqual(norm["row_gap"], 0)
        self.assertEqual(norm["col_gap"], 10)
        self.assertEqual(norm["padding_top"], 16)
        self.assertEqual(norm["padding_bottom"], 11)
        self.assertEqual(norm["padding_left"], 97)
        self.assertEqual(norm["padding_right"], 240)
        self.assertEqual(norm["mosaic_edge_padding"], 160)
        self.assertEqual(norm["layout_mode"], "interlocked")
        self.assertEqual(app_config.normalize_spatial_rail_config({"mosaic_edge_padding": -12})["mosaic_edge_padding"], 0)
        self.assertEqual(app_config.normalize_spatial_rail_config({"mosaic_edge_padding": True})["mosaic_edge_padding"], 36)
        self.assertEqual(app_config.normalize_spatial_rail_config({"mosaic_edge_padding": "bad"})["mosaic_edge_padding"], 36)
        self.assertEqual(app_config.normalize_spatial_rail_config({"mosaic_edge_padding": float("nan")})["mosaic_edge_padding"], 36)

    def test_fault_injection_non_dict_and_missing_key_on_disk(self) -> None:
        self.assertEqual(
            app_config.normalize_spatial_rail_config("broken")["rows"],
            3,
        )
        self.assertEqual(
            app_config.normalize_spatial_rail_config(None)["layout_mode"],
            "interlocked",
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "app_settings.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"preferences": {"ui_layout": "spatial", "spatial_rail": "corrupt"}}, f)
            loaded = app_config.load_app_settings(path=path)
            self.assertEqual(loaded["preferences"]["spatial_rail"]["rows"], 3)
            self.assertEqual(loaded["preferences"]["spatial_rail"]["padding_left"], 97)
            self.assertEqual(loaded["preferences"]["spatial_rail"]["mosaic_edge_padding"], 36)
            self.assertEqual(loaded["preferences"]["spatial_rail"]["layout_mode"], "interlocked")

            # 老配置存在 spatial_rail 但缺少 mosaic_edge_padding 时应自动补全默认值 36
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"preferences": {"spatial_rail": {"rows": 2, "padding_left": 48}}}, f)
            legacy_loaded = app_config.load_app_settings(path=path)
            self.assertEqual(legacy_loaded["preferences"]["spatial_rail"]["rows"], 2)
            self.assertEqual(legacy_loaded["preferences"]["spatial_rail"]["padding_left"], 48)
            self.assertEqual(legacy_loaded["preferences"]["spatial_rail"]["mosaic_edge_padding"], 36)


if __name__ == "__main__":
    unittest.main()
