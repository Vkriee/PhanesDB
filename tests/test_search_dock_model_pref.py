"""搜索框模型快切隐藏偏好单测。"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from core.app_config import (
    get_default_app_settings,
    load_app_settings,
    reset_app_settings,
    save_app_settings,
    update_app_settings,
)


class TestSearchDockModelPref(unittest.TestCase):
    def test_default_is_false(self):
        defaults = get_default_app_settings()
        self.assertIs(defaults["preferences"]["hide_search_dock_model_switcher"], False)
        with tempfile.TemporaryDirectory() as td:
            loaded = load_app_settings(str(Path(td) / "missing.json"))
            self.assertIs(loaded["preferences"]["hide_search_dock_model_switcher"], False)

    def test_persist_and_reload_bool_values(self):
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "app_settings.json")
            saved = update_app_settings(
                {"preferences": {"hide_search_dock_model_switcher": True}},
                path,
            )
            self.assertIs(saved["preferences"]["hide_search_dock_model_switcher"], True)
            self.assertIs(
                load_app_settings(path)["preferences"]["hide_search_dock_model_switcher"],
                True,
            )
            saved_off = update_app_settings(
                {"preferences": {"hide_search_dock_model_switcher": False}},
                path,
            )
            self.assertIs(saved_off["preferences"]["hide_search_dock_model_switcher"], False)
            self.assertIs(
                load_app_settings(path)["preferences"]["hide_search_dock_model_switcher"],
                False,
            )

    def test_non_bool_values_fall_back_to_false(self):
        invalid_values = ("true", "false", "1", "0", 1, 0, 1.0, None, [], {})
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "app_settings.json")
            for bad in invalid_values:
                with self.subTest(bad=bad):
                    res = save_app_settings(
                        {"preferences": {"hide_search_dock_model_switcher": bad}},
                        path,
                    )
                    self.assertIs(res["preferences"]["hide_search_dock_model_switcher"], False)
                    # 同时验证磁盘含非法值时的 load 回落
                    Path(path).write_text(
                        json.dumps({"preferences": {"hide_search_dock_model_switcher": bad}}),
                        encoding="utf-8",
                    )
                    loaded = load_app_settings(path)
                    self.assertIs(loaded["preferences"]["hide_search_dock_model_switcher"], False)

    def test_reset_restores_false_and_preserves_nl_search_config(self):
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "app_settings.json")
            update_app_settings(
                {
                    "preferences": {"hide_search_dock_model_switcher": True},
                    "plugins_global": {"nl_search": {"model": "qwen3:8b", "reasoning_effort": "low"}},
                },
                path,
            )
            # 切换开关为 True 时不应清空已保存的 nl_search 模型配置
            cur = load_app_settings(path)
            self.assertEqual(cur["plugins_global"]["nl_search"]["model"], "qwen3:8b")
            self.assertEqual(cur["plugins_global"]["nl_search"]["reasoning_effort"], "low")
            self.assertIs(cur["preferences"]["hide_search_dock_model_switcher"], True)

            reset = reset_app_settings(path)
            self.assertIs(reset["preferences"]["hide_search_dock_model_switcher"], False)
            self.assertIs(
                load_app_settings(path)["preferences"]["hide_search_dock_model_switcher"],
                False,
            )


if __name__ == "__main__":
    unittest.main()
