"""迁移 036（移除 reasoning_effort='default'）单元测试与故障注入覆盖。"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

_MIG_PATH = os.path.join(PROJECT_ROOT, "tools", "migrations", "036_remove_default_reasoning_effort.py")


def _load_migration():
    spec = importlib.util.spec_from_file_location("mig_036_test", _MIG_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _read_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


class TestMigration036RemoveDefaultReasoningEffort(unittest.TestCase):
    def setUp(self) -> None:
        self.mig = _load_migration()

    def test_migrates_default_creates_backup_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            settings_path = os.path.join(tmpdir, "data", "app_settings.json")
            jm_path = os.path.join(tmpdir, "plugins", "jmcomic", "config.json")
            _write_json(
                settings_path,
                {
                    "plugins_global": {
                        "llm": {"model": "gpt-4o-mini", "reasoning_effort": "default"},
                        "nl_search": {"model": "", "reasoning_effort": " DEFAULT "},
                    }
                },
            )
            _write_json(
                jm_path,
                {
                    "llm": {"model": "", "reasoning_effort": "default"},
                    "crawler": {"author_dedup_enabled": True},
                },
            )

            res1 = self.mig.migrate(tmpdir)
            self.assertTrue(res1["migrated"])
            self.assertFalse(res1["skipped"])
            self.assertIsNotNone(res1["backup_dir"])
            self.assertTrue(os.path.isdir(res1["backup_dir"]))
            self.assertTrue(
                os.path.isfile(os.path.join(res1["backup_dir"], "files", "data", "app_settings.json"))
            )
            self.assertTrue(
                os.path.isfile(os.path.join(res1["backup_dir"], "files", "plugins", "jmcomic", "config.json"))
            )

            after_settings = _read_json(settings_path)
            self.assertEqual(after_settings["plugins_global"]["llm"]["reasoning_effort"], "low")
            self.assertEqual(after_settings["plugins_global"]["nl_search"]["reasoning_effort"], "")
            self.assertEqual(after_settings["plugins_global"]["llm"]["model"], "gpt-4o-mini")

            after_jm = _read_json(jm_path)
            self.assertEqual(after_jm["llm"]["reasoning_effort"], "")
            self.assertTrue(after_jm["crawler"]["author_dedup_enabled"])

            # 备份目录记录原始内容
            backup_settings = _read_json(
                os.path.join(res1["backup_dir"], "files", "data", "app_settings.json")
            )
            self.assertEqual(backup_settings["plugins_global"]["llm"]["reasoning_effort"], "default")

            # 二次执行严格幂等：不创建新备份、不写入文件
            backups_root = os.path.join(tmpdir, "data", "migration_backups")
            before_backups = sorted(os.listdir(backups_root))
            res2 = self.mig.migrate(tmpdir)
            self.assertFalse(res2["migrated"])
            self.assertTrue(res2["skipped"])
            self.assertIsNone(res2["backup_dir"])
            self.assertEqual(sorted(os.listdir(backups_root)), before_backups)

    def test_preserves_explicit_and_empty_values_without_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            settings_path = os.path.join(tmpdir, "data", "app_settings.json")
            jm_path = os.path.join(tmpdir, "plugins", "jmcomic", "config.json")
            _write_json(
                settings_path,
                {
                    "plugins_global": {
                        "llm": {"reasoning_effort": "high"},
                        "nl_search": {"reasoning_effort": ""},
                    }
                },
            )
            _write_json(jm_path, {"llm": {"reasoning_effort": "off"}})

            res = self.mig.migrate(tmpdir)
            self.assertFalse(res["migrated"])
            self.assertTrue(res["skipped"])
            self.assertIsNone(res["backup_dir"])
            self.assertFalse(os.path.exists(os.path.join(tmpdir, "data", "migration_backups")))

            self.assertEqual(_read_json(settings_path)["plugins_global"]["llm"]["reasoning_effort"], "high")
            self.assertEqual(_read_json(settings_path)["plugins_global"]["nl_search"]["reasoning_effort"], "")
            self.assertEqual(_read_json(jm_path)["llm"]["reasoning_effort"], "off")

    def test_fault_injection_missing_and_corrupted_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            # 缺失文件：无异常、不创建备份
            res_missing = self.mig.migrate(tmpdir)
            self.assertTrue(res_missing["skipped"])
            self.assertIsNone(res_missing["backup_dir"])

            # 损坏 JSON + 非 dict JSON：安全跳过不崩溃
            settings_path = os.path.join(tmpdir, "data", "app_settings.json")
            jm_path = os.path.join(tmpdir, "plugins", "jmcomic", "config.json")
            os.makedirs(os.path.dirname(settings_path), exist_ok=True)
            os.makedirs(os.path.dirname(jm_path), exist_ok=True)
            with open(settings_path, "w", encoding="utf-8") as f:
                f.write("{corrupted json!!!")
            with open(jm_path, "w", encoding="utf-8") as f:
                f.write('["not", "a", "dict"]')

            res_bad = self.mig.migrate(tmpdir)
            self.assertTrue(res_bad["skipped"])
            self.assertIsNone(res_bad["backup_dir"])

    def test_partial_migration_when_only_one_file_needs_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            settings_path = os.path.join(tmpdir, "data", "app_settings.json")
            jm_path = os.path.join(tmpdir, "plugins", "jmcomic", "config.json")
            os.makedirs(os.path.dirname(settings_path), exist_ok=True)
            with open(settings_path, "w", encoding="utf-8") as f:
                f.write("{broken")
            _write_json(jm_path, {"llm": {"reasoning_effort": "default"}})

            res = self.mig.migrate(tmpdir)
            self.assertTrue(res["migrated"])
            self.assertEqual(res["updated_files"], ["plugins/jmcomic/config.json"])
            self.assertEqual(_read_json(jm_path)["llm"]["reasoning_effort"], "")
            self.assertFalse(
                os.path.exists(os.path.join(res["backup_dir"], "files", "data", "app_settings.json"))
            )
            self.assertTrue(
                os.path.isfile(os.path.join(res["backup_dir"], "files", "plugins", "jmcomic", "config.json"))
            )


if __name__ == "__main__":
    unittest.main()
