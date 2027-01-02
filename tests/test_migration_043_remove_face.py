# @role: 迁移 043 移除人脸检测表/列/索引、清理旧配置与模型目录及故障注入单测
"""迁移 043（Schema v17）幂等性、自动备份、数据保留与故障容错测试。"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest


def _load_migration_043():
  path = os.path.join(os.path.dirname(__file__), "..", "tools", "migrations", "043_remove_face_detection.py")
  spec = importlib.util.spec_from_file_location("mig_043_remove_face_detection", path)
  assert spec is not None and spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


def _build_legacy_v16_db(db_path: str) -> None:
  os.makedirs(os.path.dirname(db_path), exist_ok=True)
  conn = sqlite3.connect(db_path)
  try:
    conn.executescript(
      """
      CREATE TABLE works (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL DEFAULT '');
      CREATE TABLE media_files (id INTEGER PRIMARY KEY AUTOINCREMENT, work_id INTEGER NOT NULL);
      CREATE TABLE media_ai_state (
        media_id INTEGER PRIMARY KEY,
        work_id INTEGER NOT NULL,
        wd_done INTEGER NOT NULL DEFAULT 0,
        wd_model TEXT NOT NULL DEFAULT '',
        wd_precision TEXT NOT NULL DEFAULT '',
        face_done INTEGER NOT NULL DEFAULT 0,
        face_model TEXT NOT NULL DEFAULT '',
        rating_level TEXT NOT NULL DEFAULT '',
        wd_error TEXT NOT NULL DEFAULT '',
        wd_error_at INTEGER NOT NULL DEFAULT 0
      );
      CREATE INDEX idx_media_ai_state_models ON media_ai_state(wd_model, face_model);
      CREATE TABLE work_ai_summary (
        work_id INTEGER PRIMARY KEY,
        rating_level TEXT NOT NULL DEFAULT '',
        rating_locked INTEGER NOT NULL DEFAULT 0,
        face_count INTEGER NOT NULL DEFAULT 0,
        tagged_media_count INTEGER NOT NULL DEFAULT 0
      );
      CREATE TABLE media_faces (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        media_id INTEGER NOT NULL,
        work_id INTEGER NOT NULL,
        model_name TEXT NOT NULL DEFAULT ''
      );
      CREATE INDEX idx_media_faces_work ON media_faces(work_id);
      CREATE INDEX idx_media_faces_media ON media_faces(media_id);

      INSERT INTO works (id, title) VALUES (1, 'wd_and_face'), (2, 'face_only'), (3, 'face_only_locked');
      INSERT INTO media_files (id, work_id) VALUES (10, 1), (11, 2), (12, 3), (13, 2);
      INSERT INTO media_ai_state VALUES
        (10, 1, 1, 'wd-eva02-large-v3', 'fp16', 1, 'buffalo_l', 'r15', '', 0),
        (11, 2, 0, '', '', 1, 'buffalo_l', '', '', 0),
        (12, 3, 0, '', '', 1, 'buffalo_l', '', '', 0),
        (13, 2, 0, '', '', 0, '', '', 'decode failed', 123);
      INSERT INTO work_ai_summary VALUES
        (1, 'r15', 0, 2, 1),
        (2, '', 0, 1, 1),
        (3, 'r18', 1, 1, 1);
      INSERT INTO media_faces VALUES (1, 10, 1, 'buffalo_l'), (2, 11, 2, 'buffalo_l');
      PRAGMA user_version = 16;
      """
    )
    conn.commit()
  finally:
    conn.close()


class TestMigration043RemoveFaceDetection(unittest.TestCase):
  def test_migrates_dbs_cleans_settings_and_custom_model_dir_idempotently(self) -> None:
    mig = _load_migration_043()
    with tempfile.TemporaryDirectory() as root:
      plugin_db = os.path.join(root, "plugins", "demo", "data", "demo.db")
      local_db = os.path.join(root, "data", "local.db")
      hunter_db = os.path.join(root, "plugins", "demo", "data", "hunter_sessions.db")
      _build_legacy_v16_db(plugin_db)
      _build_legacy_v16_db(local_db)
      sqlite3.connect(hunter_db).close()

      # 故障注入：自定义模型目录下存在 buffalo_l，同级 wd 模型必须保留
      custom_models = os.path.join(root, "custom_models")
      face_dir = os.path.join(custom_models, "buffalo_l")
      wd_dir = os.path.join(custom_models, "wd-eva02-large-v3")
      default_face_dir = os.path.join(root, "data", "ai_models", "buffalo_l")
      for d in (face_dir, wd_dir, default_face_dir):
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "dummy.bin"), "wb") as f:
          f.write(b"ok")

      settings_path = os.path.join(root, "data", "app_settings.json")
      with open(settings_path, "w", encoding="utf-8") as f:
        json.dump(
          {"ai_tagging": {"models_dir": custom_models, "active_wd_model": "wd-eva02-large-v3",
            "active_face_model": "buffalo_l", "enable_face_extract": True}},
          f,
        )

      res1 = mig.migrate(root)
      self.assertFalse(res1["skipped"])
      self.assertEqual(len(res1["databases"]), 2)
      self.assertIsNotNone(res1["backup_dir"])
      self.assertTrue(res1["settings_cleaned"])
      self.assertEqual(res1["errors"], [])
      self.assertFalse(os.path.exists(face_dir))
      self.assertFalse(os.path.exists(default_face_dir))
      self.assertTrue(os.path.isdir(wd_dir))

      with open(settings_path, "r", encoding="utf-8") as f:
        ai_cfg = json.load(f)["ai_tagging"]
      self.assertEqual(ai_cfg["active_wd_model"], "wd-eva02-large-v3")
      self.assertNotIn("active_face_model", ai_cfg)
      self.assertNotIn("enable_face_extract", ai_cfg)

      for p in (plugin_db, local_db):
        conn = sqlite3.connect(p)
        try:
          self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), 17)
          tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
          self.assertNotIn("media_faces", tables)
          indexes = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
          for idx_name in ("idx_media_ai_state_models", "idx_media_faces_work", "idx_media_faces_media"):
            self.assertNotIn(idx_name, indexes)
          m_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
          self.assertNotIn("face_done", m_cols)
          self.assertNotIn("face_model", m_cols)
          s_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(work_ai_summary)").fetchall()}
          self.assertNotIn("face_count", s_cols)

          # 纯人脸行(11, 12)被清理；WD 行(10)与失败行(13)完整保留
          rem_mids = {int(r[0]) for r in conn.execute("SELECT media_id FROM media_ai_state").fetchall()}
          self.assertEqual(rem_mids, {10, 13})
          # 汇总：work 1 保留(tagged=1)；work 2 清空；work 3 因 rating_locked=1 保留(tagged=0, rating='r18')
          sum_rows = {
            int(r[0]): (str(r[1]), int(r[2]), int(r[3]))
            for r in conn.execute("SELECT work_id, rating_level, rating_locked, tagged_media_count FROM work_ai_summary").fetchall()
          }
          self.assertEqual(sum_rows, {1: ("r15", 0, 1), 3: ("r18", 1, 0)})
        finally:
          conn.close()

      # 二次执行严格幂等，不重复建备份
      res2 = mig.migrate(root)
      self.assertTrue(res2["skipped"])
      self.assertEqual(res2["databases"], [])
      self.assertIsNone(res2["backup_dir"])
      backups_root = os.path.join(root, "data", "migration_backups")
      bdirs = [d for d in os.listdir(backups_root) if d.endswith("_043_remove_face_detection")]
      self.assertEqual(len(bdirs), 1)

  def test_corrupt_db_isolated_does_not_abort_valid_db(self) -> None:
    mig = _load_migration_043()
    with tempfile.TemporaryDirectory() as root:
      good_db = os.path.join(root, "plugins", "good", "data", "good.db")
      bad_db = os.path.join(root, "plugins", "bad", "data", "bad.db")
      _build_legacy_v16_db(good_db)
      os.makedirs(os.path.dirname(bad_db), exist_ok=True)
      with open(bad_db, "wb") as f:
        f.write(b"not a sqlite db")

      res = mig.migrate(root)
      self.assertFalse(res["skipped"])
      self.assertEqual(len(res["errors"]), 1)
      self.assertEqual(res["errors"][0]["db"], "bad.db")
      conn = sqlite3.connect(good_db)
      try:
        self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), 17)
      finally:
        conn.close()


if __name__ == "__main__":
  unittest.main()
