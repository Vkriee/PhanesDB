"""迁移 032（空间 UI 默认布局、壁纸配置与默认主题升级）离线单元测试。"""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest


def _load_migration_032():
    mig_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "tools",
        "migrations",
        "032_spatial_ui_defaults.py",
    )
    spec = importlib.util.spec_from_file_location("phanes_mig_032_test", mig_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_json(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")


def _read_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _factory_fluent_dark_theme() -> dict:
    return {
        "version": 1,
        "preset": "fluent-dark",
        "seed": {"accent": "#60cdff", "neutral": "#1c1c1e", "mode": "dark"},
        "overrides": {},
        "appBgOpacity": 1.0,
    }


def _factory_settings() -> dict:
    return {
        "preferences": {
            "theme": "dark",
            "bg_opacity": 1.0,
            "accent_color": "#60cdff",
        },
        "ui_state": {"active_view": "gallery"},
    }


class TestMigration032SpatialDefaults(unittest.TestCase):
    def setUp(self) -> None:
        self.mig = _load_migration_032()

    def test_upgrades_factory_settings_and_untouched_fluent_dark_theme(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = os.path.join(tmp, "data", "app_settings.json")
            theme_path = os.path.join(tmp, "data", "config", "theme.json")
            _write_json(settings_path, _factory_settings())
            _write_json(theme_path, _factory_fluent_dark_theme())

            messages: list[str] = []
            res = self.mig.migrate(tmp, progress_cb=messages.append)

            self.assertTrue(res["migrated"])
            self.assertFalse(res["skipped"])
            self.assertTrue(res["updated_settings"])
            self.assertTrue(res["updated_theme"])
            self.assertIsNotNone(res["backup_dir"])
            self.assertTrue(os.path.isdir(res["backup_dir"]))
            backups_root = os.path.join(tmp, "data", "migration_backups")
            self.assertTrue(os.path.abspath(res["backup_dir"]).startswith(os.path.abspath(backups_root)))
            self.assertTrue(len(messages) > 0)

            updated_settings = _read_json(settings_path)
            self.assertEqual(updated_settings["preferences"]["ui_layout"], "spatial")
            self.assertIn("wallpaper", updated_settings["preferences"])
            self.assertEqual(updated_settings["preferences"]["wallpaper"]["mode"], "aurora")
            self.assertEqual(updated_settings["preferences"]["theme"], "dark")

            updated_theme = _read_json(theme_path)
            self.assertEqual(updated_theme["preset"], "spatial-dark")
            self.assertEqual(updated_theme["seed"]["accent"], "#6b9bff")
            self.assertEqual(updated_theme["seed"]["neutral"], "#0b0e14")
            self.assertEqual(updated_theme["appBgOpacity"], 0.88)

            # 备份目录中保存了原始文件
            self.assertTrue(os.path.isfile(os.path.join(res["backup_dir"], "files", "data", "app_settings.json")))
            self.assertTrue(os.path.isfile(os.path.join(res["backup_dir"], "files", "data", "config", "theme.json")))

    def test_second_run_is_idempotent_without_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = os.path.join(tmp, "data", "app_settings.json")
            theme_path = os.path.join(tmp, "data", "config", "theme.json")
            _write_json(settings_path, _factory_settings())
            _write_json(theme_path, _factory_fluent_dark_theme())

            first = self.mig.migrate(tmp)
            self.assertTrue(first["migrated"])
            backups_root = os.path.join(tmp, "data", "migration_backups")
            before_backups = sorted(os.listdir(backups_root))

            second = self.mig.migrate(tmp)
            self.assertEqual(
                second,
                {"migrated": False, "backup_dir": None, "skipped": True, "reason": "already_migrated"},
            )
            after_backups = sorted(os.listdir(backups_root))
            self.assertEqual(before_backups, after_backups)

    def test_custom_theme_is_preserved_while_settings_upgraded(self) -> None:
        custom_cases = [
            {
                "version": 1,
                "preset": "fluent-dark",
                "seed": {"accent": "#ff55aa", "neutral": "#1c1c1e", "mode": "dark"},
                "overrides": {},
                "appBgOpacity": 1.0,
            },
            {
                "version": 1,
                "preset": "fluent-dark",
                "seed": {"accent": "#60cdff", "neutral": "#1c1c1e", "mode": "dark"},
                "overrides": {"--bg-card": "#202024"},
                "appBgOpacity": 1.0,
            },
            {
                "version": 1,
                "preset": "glass",
                "seed": {"accent": "#72d2ff", "neutral": "#16263b", "mode": "dark"},
                "overrides": {},
                "appBgOpacity": 0.78,
            },
        ]
        for custom_theme in custom_cases:
            with tempfile.TemporaryDirectory() as tmp:
                settings_path = os.path.join(tmp, "data", "app_settings.json")
                theme_path = os.path.join(tmp, "data", "config", "theme.json")
                _write_json(settings_path, _factory_settings())
                _write_json(theme_path, custom_theme)

                res = self.mig.migrate(tmp)
                self.assertTrue(res["migrated"])
                self.assertTrue(res["updated_settings"])
                self.assertFalse(res["updated_theme"])
                self.assertEqual(_read_json(theme_path), custom_theme)
                self.assertEqual(_read_json(settings_path)["preferences"]["ui_layout"], "spatial")
                # 仅备份被修改的 app_settings.json
                self.assertTrue(
                    os.path.isfile(os.path.join(res["backup_dir"], "files", "data", "app_settings.json"))
                )
                self.assertFalse(
                    os.path.exists(os.path.join(res["backup_dir"], "files", "data", "config", "theme.json"))
                )

    def test_existing_classic_layout_not_overwritten_and_theme_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = os.path.join(tmp, "data", "app_settings.json")
            theme_path = os.path.join(tmp, "data", "config", "theme.json")
            settings_missing_wallpaper = {
                "preferences": {
                    "theme": "dark",
                    "ui_layout": "classic",
                }
            }
            theme = _factory_fluent_dark_theme()
            _write_json(settings_path, settings_missing_wallpaper)
            _write_json(theme_path, theme)

            res = self.mig.migrate(tmp)
            self.assertTrue(res["migrated"])
            self.assertTrue(res["updated_settings"])
            self.assertFalse(res["updated_theme"])

            after_settings = _read_json(settings_path)
            self.assertEqual(after_settings["preferences"]["ui_layout"], "classic")
            self.assertIn("wallpaper", after_settings["preferences"])
            self.assertEqual(_read_json(theme_path), theme)

        # 若 ui_layout 与 wallpaper 均已存在，完全跳过且不建备份
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = os.path.join(tmp, "data", "app_settings.json")
            theme_path = os.path.join(tmp, "data", "config", "theme.json")
            _write_json(
                settings_path,
                {
                    "preferences": {
                        "ui_layout": "classic",
                        "wallpaper": {"enabled": False, "mode": "none"},
                    }
                },
            )
            _write_json(theme_path, _factory_fluent_dark_theme())

            res = self.mig.migrate(tmp)
            self.assertEqual(
                res,
                {"migrated": False, "backup_dir": None, "skipped": True, "reason": "already_migrated"},
            )
            self.assertFalse(os.path.exists(os.path.join(tmp, "data", "migration_backups")))

    def test_fresh_empty_directory_skips_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = self.mig.migrate(tmp)
            self.assertEqual(
                res,
                {"migrated": False, "backup_dir": None, "skipped": True, "reason": "fresh_install"},
            )
            self.assertFalse(os.path.exists(os.path.join(tmp, "data")))

    def test_corrupt_files_are_not_overwritten_blindly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = os.path.join(tmp, "data", "app_settings.json")
            theme_path = os.path.join(tmp, "data", "config", "theme.json")
            os.makedirs(os.path.dirname(theme_path), exist_ok=True)
            with open(settings_path, "w", encoding="utf-8") as f:
                f.write("{broken json")
            with open(theme_path, "w", encoding="utf-8") as f:
                f.write("not a dict")

            res = self.mig.migrate(tmp)
            self.assertEqual(
                res,
                {"migrated": False, "backup_dir": None, "skipped": True, "reason": "already_migrated"},
            )
            with open(settings_path, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "{broken json")
            with open(theme_path, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "not a dict")


if __name__ == "__main__":
    unittest.main()
