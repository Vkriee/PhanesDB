"""迁移 033（主题预设收敛为 dark / light / system 三态）备份、切换与幂等测试。"""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest

from core import theme_config


def _load_migration_033():
    mig_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "tools",
        "migrations",
        "033_theme_presets_three_state.py",
    )
    spec = importlib.util.spec_from_file_location("phanes_mig_033_test", mig_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestMigration033ThemePresets(unittest.TestCase):
    def test_deprecated_presets_switch_cleanly_to_new_dark_with_backup_and_idempotency(self) -> None:
        mig = _load_migration_033()
        for legacy_preset in ("fluent-dark", "spatial-dark", "contrast", "glass", "glass-light"):
            with self.subTest(legacy_preset=legacy_preset):
                with tempfile.TemporaryDirectory() as tmp:
                    theme_path = os.path.join(tmp, "data", "config", "theme.json")
                    os.makedirs(os.path.dirname(theme_path), exist_ok=True)
                    with open(theme_path, "w", encoding="utf-8") as f:
                        json.dump(
                            {
                                "version": 1,
                                "preset": legacy_preset,
                                "seed": {"accent": "#60cdff", "neutral": "#1c1c1e", "mode": "dark"},
                                "overrides": {"--bg-card": "#223344"},
                                "appBgOpacity": 0.78,
                            },
                            f,
                        )

                    res1 = mig.migrate(tmp)
                    self.assertTrue(res1["migrated"])
                    self.assertFalse(res1["skipped"])
                    self.assertEqual(res1["previous_preset"], legacy_preset)
                    self.assertEqual(res1["new_preset"], "dark")
                    self.assertIsNotNone(res1["backup_dir"])
                    self.assertTrue(os.path.isdir(res1["backup_dir"]))

                    # 必须是干净的新版 dark 体系，不沿用旧色板或覆盖层
                    loaded = theme_config.load_theme_config(path=theme_path)
                    self.assertEqual(loaded, theme_config.create_default_theme_config("dark"))
                    self.assertEqual(loaded["seed"]["accent"], "#f07197")
                    self.assertEqual(loaded["seed"]["neutral"], "#0e0e11")
                    self.assertEqual(loaded["overrides"], {})

                    # 二次运行严格幂等
                    res2 = mig.migrate(tmp)
                    self.assertFalse(res2["migrated"])
                    self.assertTrue(res2["skipped"])
                    self.assertIsNone(res2["backup_dir"])

    def test_valid_three_state_presets_are_untouched(self) -> None:
        mig = _load_migration_033()
        for valid_preset in ("dark", "light", "system"):
            with self.subTest(preset=valid_preset):
                with tempfile.TemporaryDirectory() as tmp:
                    theme_path = os.path.join(tmp, "data", "config", "theme.json")
                    os.makedirs(os.path.dirname(theme_path), exist_ok=True)
                    custom = {
                        "version": 1,
                        "preset": valid_preset,
                        "seed": {"accent": "#4cd7c4", "neutral": "#13171f", "mode": "dark"},
                        "overrides": {"--bg-card": "#101218"},
                        "appBgOpacity": 1.0,
                    }
                    with open(theme_path, "w", encoding="utf-8") as f:
                        json.dump(custom, f)

                    res = mig.migrate(tmp)
                    self.assertFalse(res["migrated"])
                    self.assertTrue(res["skipped"])
                    self.assertIsNone(res["backup_dir"])
                    self.assertEqual(theme_config.load_theme_config(path=theme_path), custom)

    def test_missing_or_corrupt_theme_file_handled_safely(self) -> None:
        mig = _load_migration_033()
        with tempfile.TemporaryDirectory() as tmp:
            res_missing = mig.migrate(tmp)
            self.assertFalse(res_missing["migrated"])
            self.assertTrue(res_missing["skipped"])
            self.assertEqual(res_missing["reason"], "no_theme_file")

            theme_path = os.path.join(tmp, "data", "config", "theme.json")
            os.makedirs(os.path.dirname(theme_path), exist_ok=True)
            with open(theme_path, "w", encoding="utf-8") as f:
                f.write("{corrupt json")

            res_corrupt = mig.migrate(tmp)
            self.assertTrue(res_corrupt["migrated"])
            self.assertIsNotNone(res_corrupt["backup_dir"])
            self.assertEqual(
                theme_config.load_theme_config(path=theme_path),
                theme_config.create_default_theme_config("dark"),
            )


if __name__ == "__main__":
    unittest.main()
