"""迁移 043：彻底移除人脸检测模型、数据表、列、索引及旧配置键，升级至 Schema v17。

职责：
1. 修改数据库前严格调用 create_migration_backup() 备份待迁移数据库；
2. 清理纯人脸状态行并物理删除 media_faces 表与索引、idx_media_ai_state_models、
   media_ai_state.{face_done, face_model}、work_ai_summary.face_count，更新 user_version=17；
3. 重算 work_ai_summary.tagged_media_count（仅统计 wd_done=1）并清理无锁定且无有效标注记录的空汇总行；
4. 清理 data/app_settings.json 中废弃的 active_face_model / enable_face_extract 键，
   并移除当前模型目录及默认目录下残留的 buffalo_l 模型文件夹；
5. 严格幂等：重复执行零副作用。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from typing import Any, Callable

MIGRATION_ID = "043_remove_face_detection"
TARGET_SCHEMA_VERSION = 17
_DROP_MEDIA_AI_COLS = ("face_done", "face_model")
_DROP_SUMMARY_COLS = ("face_count",)
_DEPRECATED_AI_CONFIG_KEYS = ("active_face_model", "enable_face_extract")
_DEPRECATED_MODEL_DIR_NAME = "buffalo_l"


def _discover_target_dbs(project_root: str) -> list[str]:
  """发现插件媒体库（排除 hunter_sessions.db）及 data/local.db。"""
  root = os.path.abspath(project_root)
  dbs: list[str] = []

  local_db = os.path.join(root, "data", "local.db")
  if os.path.isfile(local_db):
    dbs.append(local_db)

  plugins_dir = os.path.join(root, "plugins")
  if os.path.isdir(plugins_dir):
    for name in sorted(os.listdir(plugins_dir)):
      data_dir = os.path.join(plugins_dir, name, "data")
      if not os.path.isdir(data_dir):
        continue
      for fn in sorted(os.listdir(data_dir)):
        full_path = os.path.join(data_dir, fn)
        if os.path.isfile(full_path) and fn.lower().endswith(".db") and fn.lower() != "hunter_sessions.db":
          dbs.append(full_path)
  return dbs


def _load_settings_dict(project_root: str) -> dict[str, Any] | None:
  settings_path = os.path.join(os.path.abspath(project_root), "data", "app_settings.json")
  if not os.path.isfile(settings_path):
    return None
  try:
    with open(settings_path, "r", encoding="utf-8") as f:
      data = json.load(f)
    return data if isinstance(data, dict) else None
  except Exception:
    return None


def _discover_face_model_dirs(project_root: str) -> list[str]:
  root = os.path.abspath(project_root)
  roots: list[str] = [os.path.join(root, "data", "ai_models")]
  data = _load_settings_dict(root)
  ai_cfg = data.get("ai_tagging") if isinstance(data, dict) else None
  raw_models_dir = str((ai_cfg or {}).get("models_dir") or "").strip() if isinstance(ai_cfg, dict) else ""
  if raw_models_dir:
    resolved = raw_models_dir if os.path.isabs(raw_models_dir) else os.path.join(root, raw_models_dir)
    roots.append(resolved)

  seen: set[str] = set()
  targets: list[str] = []
  for base in roots:
    candidate = os.path.normpath(os.path.abspath(os.path.join(base, _DEPRECATED_MODEL_DIR_NAME)))
    norm_key = os.path.normcase(candidate)
    if norm_key in seen:
      continue
    seen.add(norm_key)
    if os.path.basename(candidate) == _DEPRECATED_MODEL_DIR_NAME and os.path.isdir(candidate):
      targets.append(candidate)
  return targets


def _db_needs_migration(db_path: str) -> bool:
  conn = sqlite3.connect(db_path, timeout=15.0)
  try:
    tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "works" not in tables:
      return False
    cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
    if cur_ver < TARGET_SCHEMA_VERSION:
      return True
    if "media_faces" in tables:
      return True
    indexes = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    if any(i in indexes for i in ("idx_media_ai_state_models", "idx_media_faces_work", "idx_media_faces_media")):
      return True
    if "media_ai_state" in tables:
      cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
      if any(c in cols for c in _DROP_MEDIA_AI_COLS):
        return True
    if "work_ai_summary" in tables:
      cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(work_ai_summary)").fetchall()}
      if any(c in cols for c in _DROP_SUMMARY_COLS):
        return True
    return False
  finally:
    conn.close()


def _migrate_single_db(db_path: str, progress_cb: Callable[[str], None] | None = None) -> dict[str, Any]:
  label = os.path.basename(db_path)
  conn = sqlite3.connect(db_path, timeout=30.0)
  dropped_cols: list[str] = []
  dropped_tables: list[str] = []
  pruned_state_rows = 0
  pruned_summary_rows = 0
  try:
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    conn.execute("PRAGMA foreign_keys = ON;")

    tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "works" not in tables:
      return {"db": label, "skipped": True, "dropped_columns": [], "dropped_tables": [],
        "pruned_state_rows": 0, "pruned_summary_rows": 0}

    if progress_cb:
      progress_cb(f"[{label}] 正在清理人脸检测表、字段与索引并升级至 Schema v{TARGET_SCHEMA_VERSION}...")

    had_face_done = False
    has_media_ai_state = "media_ai_state" in tables
    if has_media_ai_state:
      m_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
      if "face_done" in m_cols:
        had_face_done = True
        if "wd_error" in m_cols:
          cur = conn.execute(
            "DELETE FROM media_ai_state WHERE COALESCE(wd_done, 0) = 0 AND COALESCE(wd_error, '') = ''")
        else:
          cur = conn.execute("DELETE FROM media_ai_state WHERE COALESCE(wd_done, 0) = 0")
        pruned_state_rows = max(0, int(cur.rowcount or 0))
      conn.execute("DROP INDEX IF EXISTS idx_media_ai_state_models")
      for col in _DROP_MEDIA_AI_COLS:
        if col in m_cols:
          conn.execute(f"ALTER TABLE media_ai_state DROP COLUMN {col}")
          dropped_cols.append(f"media_ai_state.{col}")

    if "work_ai_summary" in tables:
      s_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(work_ai_summary)").fetchall()}
      for col in _DROP_SUMMARY_COLS:
        if col in s_cols:
          conn.execute(f"ALTER TABLE work_ai_summary DROP COLUMN {col}")
          dropped_cols.append(f"work_ai_summary.{col}")
      if had_face_done and has_media_ai_state:
        conn.execute(
          "UPDATE work_ai_summary SET tagged_media_count = ("
          "SELECT COUNT(*) FROM media_ai_state mas "
          "WHERE mas.work_id = work_ai_summary.work_id AND COALESCE(mas.wd_done, 0) = 1"
          ")")
        cur = conn.execute(
          "DELETE FROM work_ai_summary WHERE COALESCE(rating_locked, 0) = 0 AND COALESCE(tagged_media_count, 0) <= 0")
        pruned_summary_rows = max(0, int(cur.rowcount or 0))

    conn.execute("DROP INDEX IF EXISTS idx_media_faces_work")
    conn.execute("DROP INDEX IF EXISTS idx_media_faces_media")
    if "media_faces" in tables:
      conn.execute("DROP TABLE IF EXISTS media_faces")
      dropped_tables.append("media_faces")

    cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
    if cur_ver < TARGET_SCHEMA_VERSION:
      conn.execute(f"PRAGMA user_version = {TARGET_SCHEMA_VERSION}")
    conn.execute("PRAGMA optimize;")
    conn.commit()
    return {"db": label, "skipped": False, "dropped_columns": dropped_cols, "dropped_tables": dropped_tables,
      "pruned_state_rows": pruned_state_rows, "pruned_summary_rows": pruned_summary_rows}
  finally:
    conn.close()


def _settings_needs_cleanup(project_root: str) -> bool:
  data = _load_settings_dict(project_root)
  ai_cfg = data.get("ai_tagging") if isinstance(data, dict) else None
  return isinstance(ai_cfg, dict) and any(k in ai_cfg for k in _DEPRECATED_AI_CONFIG_KEYS)


def _cleanup_settings_file(project_root: str) -> bool:
  settings_path = os.path.join(os.path.abspath(project_root), "data", "app_settings.json")
  data = _load_settings_dict(project_root)
  if not isinstance(data, dict) or not isinstance(data.get("ai_tagging"), dict):
    return False
  ai_cfg = data["ai_tagging"]
  changed = False
  for k in _DEPRECATED_AI_CONFIG_KEYS:
    if k in ai_cfg:
      ai_cfg.pop(k, None)
      changed = True
  if not changed:
    return False
  tmp_path = f"{settings_path}.tmp"
  with open(tmp_path, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
    f.write("\n")
  os.replace(tmp_path, settings_path)
  return True


def migrate(project_root: str, progress_cb: Callable[[str], None] | None = None) -> dict[str, Any]:
  root = os.path.abspath(project_root)
  dbs = _discover_target_dbs(root)
  pending_dbs: list[str] = []
  errors: list[dict[str, str]] = []
  for db_path in dbs:
    try:
      if _db_needs_migration(db_path):
        pending_dbs.append(db_path)
    except Exception as exc:
      errors.append({"db": os.path.basename(db_path), "path": db_path, "stage": "prescan", "error": str(exc)})
      if progress_cb:
        progress_cb(f"[{os.path.basename(db_path)}] 预检失败，已跳过: {exc}")

  model_dirs = _discover_face_model_dirs(root)
  settings_dirty = _settings_needs_cleanup(root)

  if not pending_dbs and not model_dirs and not settings_dirty:
    if progress_cb:
      progress_cb(f"各数据库与本地配置已符合 Schema v{TARGET_SCHEMA_VERSION}，跳过迁移。")
    return {"databases": [], "removed_model_dirs": [], "failed_model_dirs": [],
      "settings_cleaned": False, "backup_dir": None, "skipped": True, "errors": errors}

  backup_dir = None
  if pending_dbs:
    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(root, MIGRATION_ID, list(pending_dbs))

  results: list[dict[str, Any]] = []
  for db_path in pending_dbs:
    try:
      results.append(_migrate_single_db(db_path, progress_cb=progress_cb))
    except Exception as exc:
      errors.append({"db": os.path.basename(db_path), "path": db_path, "stage": "migrate", "error": str(exc)})
      results.append({"db": os.path.basename(db_path), "path": db_path, "skipped": True, "error": str(exc)})
      if progress_cb:
        progress_cb(f"[{os.path.basename(db_path)}] 迁移失败，已继续其他库: {exc}")

  removed_dirs: list[str] = []
  failed_dirs: list[str] = []
  for mdir in model_dirs:
    label = os.path.basename(mdir)
    if progress_cb:
      progress_cb(f"正在清理废弃人脸模型目录: {label}")
    try:
      shutil.rmtree(mdir)
      removed_dirs.append(label)
    except OSError:
      failed_dirs.append(label)

  settings_cleaned = _cleanup_settings_file(root) if settings_dirty else False
  return {"databases": results, "removed_model_dirs": removed_dirs, "failed_model_dirs": failed_dirs,
    "settings_cleaned": settings_cleaned, "backup_dir": backup_dir, "skipped": False, "errors": errors}


def main(argv: list[str] | None = None) -> int:
  import sys

  args = list(sys.argv[1:] if argv is None else argv)
  root = args[0] if args else os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
  result = migrate(root, progress_cb=print)
  print(
    f"{MIGRATION_ID} done: skipped={result['skipped']}, "
    f"dbs={len(result['databases'])}, removed_dirs={len(result['removed_model_dirs'])}, "
    f"settings_cleaned={result['settings_cleaned']}, errors={len(result['errors'])}"
  )
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
