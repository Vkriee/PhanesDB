"""
迁移 014：为各插件独立媒体数据库幂等补建作品黑名单表 work_blacklist
与索引 idx_work_blacklist_source_workid，并将 Schema 版本升级至 6。

特性：
1. 修改前严格调用 create_migration_backup() 备份待升级的插件数据库（由后端健康运行满 7 天自动清理）；
2. 严格幂等：若目标库已具备 work_blacklist 表且 user_version >= 6，则跳过备份与修改。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Callable

TARGET_SCHEMA_VERSION = 6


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
        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        return "work_blacklist" not in tables or cur_ver < TARGET_SCHEMA_VERSION
    finally:
        conn.close()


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
            progress_cb(f"[{label}] 正在补建 work_blacklist 表与索引...")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS work_blacklist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                work_id TEXT NOT NULL,
                creator_handle TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                UNIQUE(source, work_id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_work_blacklist_source_workid ON work_blacklist(source, work_id)"
        )
        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        if cur_ver < TARGET_SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {TARGET_SCHEMA_VERSION}")
        conn.execute("PRAGMA optimize;")
        conn.commit()
        return {"db": label, "skipped": False}
    finally:
        conn.close()


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    dbs = _discover_media_dbs(root)
    if not dbs:
        if progress_cb:
            progress_cb("未检测到插件媒体数据库，跳过 work_blacklist 表迁移。")
        return {"databases": [], "skipped": True}

    pending = [p for p in dbs if _db_needs_migration(p)]
    if not pending:
        if progress_cb:
            progress_cb("所有插件媒体数据库均已包含 work_blacklist 表，跳过迁移。")
        return {
            "databases": [{"db": os.path.basename(p), "skipped": True} for p in dbs],
            "skipped": True,
        }

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(root, "014_work_blacklist", pending)
    if progress_cb:
        progress_cb(f"已备份 {len(pending)} 个插件库至 {backup_dir}，开始升级 Schema v6...")

    results: list[dict[str, Any]] = []
    pending_set = set(pending)
    for db_path in dbs:
        if db_path not in pending_set:
            results.append({"db": os.path.basename(db_path), "skipped": True})
        else:
            results.append(_migrate_single_db(db_path, progress_cb=progress_cb))

    return {
        "databases": results,
        "backup_dir": backup_dir,
        "skipped": False,
    }
