"""
迁移 029：升级各插件独立媒体库至 Schema v10（新增跨图集多话系列表
work_series、work_series_items、work_series_exclusions 及相关索引）。

特性：
1. 修改前严格调用 create_migration_backup() 备份待升级的数据库文件（满 7 天健康运行后自动清理）；
2. 严格幂等：已处于 v10 且三张系列表均存在时直接跳过。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Callable

TARGET_SCHEMA_VERSION = 10
_REQUIRED_TABLES = ("work_series", "work_series_items", "work_series_exclusions")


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
        missing_table = any(tbl not in tables for tbl in _REQUIRED_TABLES)
        return missing_table or cur_ver < TARGET_SCHEMA_VERSION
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
            progress_cb(f"[{label}] 正在升级多话系列 Schema v10...")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS work_series (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                creator_id INTEGER NOT NULL REFERENCES creators(id) ON DELETE CASCADE,
                title TEXT NOT NULL DEFAULT '',
                origin TEXT NOT NULL DEFAULT 'llm',
                is_locked INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_work_series_creator ON work_series(creator_id, updated_at DESC)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS work_series_items (
                series_id INTEGER NOT NULL REFERENCES work_series(id) ON DELETE CASCADE,
                work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                sort_order INTEGER NOT NULL DEFAULT 0,
                chapter_label TEXT NOT NULL DEFAULT '',
                added_at INTEGER NOT NULL,
                PRIMARY KEY (series_id, work_id),
                UNIQUE (work_id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_work_series_items_series_order ON work_series_items(series_id, sort_order ASC, work_id ASC)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS work_series_exclusions (
                creator_id INTEGER NOT NULL REFERENCES creators(id) ON DELETE CASCADE,
                work_id_a INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                work_id_b INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                reason TEXT NOT NULL DEFAULT 'manual_split',
                created_at INTEGER NOT NULL,
                PRIMARY KEY (creator_id, work_id_a, work_id_b),
                CHECK (work_id_a < work_id_b)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_work_series_exclusions_creator ON work_series_exclusions(creator_id)"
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
    pending_dbs = [p for p in dbs if _db_needs_migration(p)]

    if not pending_dbs:
        if progress_cb:
            progress_cb("各插件数据库已符合多话系列 Schema v10，跳过迁移。")
        return {"databases": [], "skipped": True}

    from tools.migrations.runner import create_migration_backup

    create_migration_backup(root, "029_work_series", list(pending_dbs))

    results: list[dict[str, Any]] = []
    for db_path in pending_dbs:
        results.append(_migrate_single_db(db_path, progress_cb=progress_cb))

    return {
        "databases": results,
        "skipped": False,
    }
