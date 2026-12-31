"""图库文件夹聚簇缩放倍率配置 defaults、持久化、重置、向后兼容与故障注入测试。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from core import app_config

class TestFolderClusterZoomConfig(unittest.TestCase):
  def test_default_zoom_is_one(self) -> None:
    defaults = app_config.get_default_app_settings()
    self.assertEqual(defaults["preferences"]["folder_cluster_zoom"], 1.0)

  def test_persist_roundtrip_and_reset(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      path = os.path.join(tmp, "app_settings.json")
      saved = app_config.update_app_settings({"preferences": {"folder_cluster_zoom": 1.35}}, path=path)
      self.assertEqual(saved["preferences"]["folder_cluster_zoom"], 1.35)

      reloaded = app_config.load_app_settings(path=path)
      self.assertEqual(reloaded["preferences"]["folder_cluster_zoom"], 1.35)

      reset = app_config.reset_app_settings(path=path)
      self.assertEqual(reset["preferences"]["folder_cluster_zoom"], 1.0)

  def test_fault_injection_clamps_bounds_and_rejects_invalid_types(self) -> None:
    self.assertEqual(app_config.normalize_folder_cluster_zoom(0.1), 0.6)
    self.assertEqual(app_config.normalize_folder_cluster_zoom(-2.0), 0.6)
    self.assertEqual(app_config.normalize_folder_cluster_zoom(3.5), 1.8)
    self.assertEqual(app_config.normalize_folder_cluster_zoom(1.236), 1.24)
    self.assertEqual(app_config.normalize_folder_cluster_zoom("1.45"), 1.45)
    self.assertEqual(app_config.normalize_folder_cluster_zoom("invalid"), 1.0)
    self.assertEqual(app_config.normalize_folder_cluster_zoom(""), 1.0)
    self.assertEqual(app_config.normalize_folder_cluster_zoom(None), 1.0)
    self.assertEqual(app_config.normalize_folder_cluster_zoom(True), 1.0)
    self.assertEqual(app_config.normalize_folder_cluster_zoom(False), 1.0)
    self.assertEqual(app_config.normalize_folder_cluster_zoom(float("nan")), 1.0)
    self.assertEqual(app_config.normalize_folder_cluster_zoom(float("inf")), 1.0)
    self.assertEqual(app_config.normalize_folder_cluster_zoom(float("-inf")), 1.0)

  def test_fault_injection_missing_and_corrupt_key_on_disk(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      path_missing = os.path.join(tmp, "legacy.json")
      with open(path_missing, "w", encoding="utf-8") as f:
        json.dump({"preferences": {"ui_layout": "spatial"}}, f)
      loaded_missing = app_config.load_app_settings(path=path_missing)
      self.assertEqual(loaded_missing["preferences"]["folder_cluster_zoom"], 1.0)

      path_corrupt = os.path.join(tmp, "corrupt.json")
      with open(path_corrupt, "w", encoding="utf-8") as f:
        json.dump({"preferences": {"folder_cluster_zoom": "bad_value"}}, f)
      loaded_corrupt = app_config.load_app_settings(path=path_corrupt)
      self.assertEqual(loaded_corrupt["preferences"]["folder_cluster_zoom"], 1.0)

      path_out_of_range = os.path.join(tmp, "oor.json")
      with open(path_out_of_range, "w", encoding="utf-8") as f:
        json.dump({"preferences": {"folder_cluster_zoom": 9.9}}, f)
      loaded_oor = app_config.load_app_settings(path=path_out_of_range)
      self.assertEqual(loaded_oor["preferences"]["folder_cluster_zoom"], 1.8)

class TestFolderClusterWideCanvasConfig(unittest.TestCase):
  def test_default_wide_canvas_is_false(self) -> None:
    defaults = app_config.get_default_app_settings()
    self.assertIs(defaults["preferences"]["folder_cluster_wide_canvas"], False)

  def test_persist_roundtrip_and_reset(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      path = os.path.join(tmp, "app_settings.json")
      saved = app_config.update_app_settings({"preferences": {"folder_cluster_wide_canvas": True}}, path=path)
      self.assertIs(saved["preferences"]["folder_cluster_wide_canvas"], True)

      reloaded = app_config.load_app_settings(path=path)
      self.assertIs(reloaded["preferences"]["folder_cluster_wide_canvas"], True)

      reset = app_config.reset_app_settings(path=path)
      self.assertIs(reset["preferences"]["folder_cluster_wide_canvas"], False)

  def test_fault_injection_missing_and_non_bool_values_normalize_to_false(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      path_missing = os.path.join(tmp, "missing.json")
      with open(path_missing, "w", encoding="utf-8") as f:
        json.dump({"preferences": {"ui_layout": "spatial"}}, f)
      loaded_missing = app_config.load_app_settings(path=path_missing)
      self.assertIs(loaded_missing["preferences"]["folder_cluster_wide_canvas"], False)

      for idx, raw_value in enumerate(("true", "false", 1, 0, None, [])):
        path_case = os.path.join(tmp, f"invalid_{idx}.json")
        with open(path_case, "w", encoding="utf-8") as f:
          json.dump({"preferences": {"folder_cluster_wide_canvas": raw_value}}, f)
        loaded = app_config.load_app_settings(path=path_case)
        self.assertIs(
          loaded["preferences"]["folder_cluster_wide_canvas"],
          False,
          f"expected raw value {raw_value!r} to normalize to False",
        )

if __name__ == "__main__":
  unittest.main()
