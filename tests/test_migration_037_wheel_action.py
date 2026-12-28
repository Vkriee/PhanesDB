"""迁移 037 离线单元测试：验证 wheel_action_in_detail 清理、备份、幂等与损坏容错。

@role: 迁移 037 清理 wheel_action_in_detail 键的离线单测
"""

from __future__ import annotations

import importlib
import json
import os
import tempfile
import unittest

mig_037 = importlib.import_module("tools.migrations.037_cleanup_wheel_action_in_detail")


class Migration037WheelActionTests(unittest.TestCase):
    def test_missing_settings_skips_without_backup(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            res = mig_037.migrate(root)
            self.assertEqual(res, {"cleaned": False, "backup_dir": None, "skipped": True})
            self.assertFalse(os.path.exists(os.path.join(root, "data", "migration_backups")))

    def test_already_clean_skips_without_backup(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            data_dir = os.path.join(root, "data")
            os.makedirs(data_dir, exist_ok=True)
            settings_path = os.path.join(data_dir, "app_settings.json")
            payload = {"preferences": {"theme": "dark", "detail_strip_mode": False}}
            with open(settings_path, "w", encoding="utf-8") as f:
                json.dump(payload, f)

            res = mig_037.migrate(root)
            self.assertEqual(res, {"cleaned": False, "backup_dir": None, "skipped": True})
            self.assertFalse(os.path.exists(os.path.join(data_dir, "migration_backups")))
            with open(settings_path, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f), payload)

    def test_cleans_legacy_key_with_backup_and_idempotent_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            data_dir = os.path.join(root, "data")
            os.makedirs(data_dir, exist_ok=True)
            settings_path = os.path.join(data_dir, "app_settings.json")
            original = {
                "preferences": {
                    "theme": "dark",
                    "wheel_action_in_detail": "switch",
                    "detail_strip_mode": True,
                },
                "ui_state": {"active_view": "gallery"},
            }
            with open(settings_path, "w", encoding="utf-8") as f:
                json.dump(original, f)

            messages: list[str] = []
            res1 = mig_037.migrate(root, progress_cb=messages.append)
            self.assertTrue(res1["cleaned"])
            self.assertFalse(res1["skipped"])
            self.assertIsNotNone(res1["backup_dir"])
            self.assertTrue(os.path.isdir(res1["backup_dir"]))
            self.assertEqual(len(messages), 1)

            backup_file = os.path.join(res1["backup_dir"], "files", "data", "app_settings.json")
            self.assertTrue(os.path.isfile(backup_file))
            with open(backup_file, "r", encoding="utf-8") as f:
                backed_up = json.load(f)
            self.assertEqual(backed_up["preferences"]["wheel_action_in_detail"], "switch")

            with open(settings_path, "r", encoding="utf-8") as f:
                updated = json.load(f)
            self.assertNotIn("wheel_action_in_detail", updated["preferences"])
            self.assertEqual(updated["preferences"]["theme"], "dark")
            self.assertIs(updated["preferences"]["detail_strip_mode"], True)
            self.assertEqual(updated["ui_state"], {"active_view": "gallery"})
            leftover_tmps = [fn for fn in os.listdir(data_dir) if fn.endswith(".tmp")]
            self.assertEqual(leftover_tmps, [])

            backups_root = os.path.join(data_dir, "migration_backups")
            backup_dirs_after_first = os.listdir(backups_root)
            self.assertEqual(len(backup_dirs_after_first), 1)

            res2 = mig_037.migrate(root)
            self.assertEqual(res2, {"cleaned": False, "backup_dir": None, "skipped": True})
            self.assertEqual(os.listdir(backups_root), backup_dirs_after_first)

    def test_corrupted_json_and_non_dict_safe_skip(self) -> None:
        cases = (b"{broken json!!!", b'["not", "a", "dict"]')
        for raw in cases:
            with self.subTest(raw=raw):
                with tempfile.TemporaryDirectory() as root:
                    data_dir = os.path.join(root, "data")
                    os.makedirs(data_dir, exist_ok=True)
                    settings_path = os.path.join(data_dir, "app_settings.json")
                    with open(settings_path, "wb") as f:
                        f.write(raw)

                    res = mig_037.migrate(root)
                    self.assertEqual(res, {"cleaned": False, "backup_dir": None, "skipped": True})
                    self.assertFalse(os.path.exists(os.path.join(data_dir, "migration_backups")))
                    with open(settings_path, "rb") as f:
                        self.assertEqual(f.read(), raw)


if __name__ == "__main__":
    unittest.main()
