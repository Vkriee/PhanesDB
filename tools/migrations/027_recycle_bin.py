"""
迁移 027：升级各插件独立媒体库至 Schema v9（新增回收站软删除列 works.trashed_at、
trash_items 表与相关索引），并清理 data/app_settings.json 中已废弃的
preferences.confirm_before_delete 配置键。

特性：
1. 修改前严格调用 create_migration_backup() 备份待升级的数据库与设置文件（满 7 天健康运行后自动清理）；
2. 严格幂等：已处于 v9 且配置无残留键时直接跳过。
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any, Callable

TARGET_SCHEMA_VERSION = 9


def _discover_media_dbs(project_root: str) -> list[str]:
    root = os.path.abspath(project_root)
    dbs: list[str] = []
    plugins_dir = os.path.join(root, "plugins")
    if os.path.isdir(plugins_dir):
        for name in sorted(os.listdir(plugins_dir)):
            data_dir = os.path.join(plugins_dir, name, "data")
            if not os.path.isdir(data_dir):
                continue
            for fn in sorted(os.listdir(data_dir)):
                if fn.lower().endswith(".db") and fn.lower() != "hunter_sessions.db":
                    dbs.append(os.path.join(data_dir, fn))
    return dbs


def _db_needs_migration(db_path: str) -> bool:
    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
        }
        if "works" not in tables:
            return False
        w_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(works)").fetchall()}
        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        return (
            "trashed_at" not in w_cols
            or "trash_items" not in tables
            or cur_ver < TARGET_SCHEMA_VERSION
        )
    finally:
        conn.close()


def _settings_needs_cleanup(settings_path: str) -> bool:
    if not os.path.isfile(settings_path):
        return False
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        prefs = data.get("preferences") if isinstance(data, dict) else None
        return isinstance(prefs, dict) and "confirm_before_delete" in prefs
    except Exception:
        return False


def _migrate_single_db(
    db_path: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    label = os.path.basename(db_path)
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")

        if progress_cb:
            progress_cb(f"[{label}] 正在升级回收站 Schema v9...")

        w_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(works)").fetchall()}
        if "trashed_at" not in w_cols:
            conn.execute("ALTER TABLE works ADD COLUMN trashed_at INTEGER NOT NULL DEFAULT 0")

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_works_trashed ON works(trashed_at DESC, id DESC) WHERE trashed_at > 0"
        )
        conn.execute("DROP INDEX IF EXISTS idx_works_source_fav")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_works_source_fav ON works(source, work_id) WHERE is_favorite = 1 AND trashed_at = 0"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trash_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                work_row_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                work_id TEXT NOT NULL,
                action_type TEXT NOT NULL,
                group_key TEXT NOT NULL DEFAULT '',
                action_payload_json TEXT NOT NULL DEFAULT '{}',
                trashed_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                UNIQUE(work_row_id)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_trash_items_expires ON trash_items(expires_at ASC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_trash_items_trashed ON trash_items(trashed_at DESC, id DESC)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trash_items_group ON trash_items(group_key) WHERE group_key != ''"
        )

        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        if cur_ver < TARGET_SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {TARGET_SCHEMA_VERSION}")
        conn.execute("PRAGMA optimize;")
        conn.commit()
        return {"db": label, "skipped": False}
    finally:
        conn.close()


def _cleanup_settings_file(settings_path: str) -> bool:
    if not _settings_needs_cleanup(settings_path):
        return False
    with open(settings_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict) and isinstance(data.get("preferences"), dict):
        data["preferences"].pop("confirm_before_delete", None)
    tmp_path = f"{settings_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, settings_path)
    return True


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    dbs = _discover_media_dbs(root)
    pending_dbs = [p for p in dbs if _db_needs_migration(p)]
    settings_path = os.path.join(root, "data", "app_settings.json")
    need_settings = _settings_needs_cleanup(settings_path)

    if not pending_dbs and not need_settings:
        if progress_cb:
            progress_cb("各插件数据库与设置已符合回收站 Schema v9，跳过迁移。")
        return {"databases": [], "settings_cleaned": False, "skipped": True}

    from tools.migrations.runner import create_migration_backup

    backup_targets = list(pending_dbs)
    if need_settings:
        backup_targets.append(settings_path)
    create_migration_backup(root, "027_recycle_bin", backup_targets)

    results: list[dict[str, Any]] = []
    for db_path in pending_dbs:
        results.append(_migrate_single_db(db_path, progress_cb=progress_cb))

    settings_cleaned = _cleanup_settings_file(settings_path) if need_settings else False
    return {
        "databases": results,
        "settings_cleaned": settings_cleaned,
        "skipped": False,
    }
