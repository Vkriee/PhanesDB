"""
迁移 007：为各插件独立媒体数据库补建画师文件夹排序联合索引
（idx_works_creator_workid 与 idx_works_creator_likes），
将 Schema 版本升级至 5 并执行 PRAGMA optimize，消除打开大画师/图集文件夹或切换排序时的临时排序卡顿。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Callable

TARGET_SCHEMA_VERSION = 5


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

        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
        }
        if "works" not in tables:
            return {"db": label, "skipped": True}

        if progress_cb:
            progress_cb(f"[{label}] 正在建立画师文件夹排序联合索引...")

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_works_creator_workid ON works(creator_id, work_id ASC, id ASC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_works_creator_likes ON works(creator_id, like_count DESC, published_at DESC)"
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
    dbs = _discover_media_dbs(project_root)
    if not dbs:
        if progress_cb:
            progress_cb("未检测到插件媒体数据库，跳过文件夹排序索引升级。")
        return {"databases": []}

    results: list[dict[str, Any]] = []
    for db_path in dbs:
        results.append(_migrate_single_db(db_path, progress_cb=progress_cb))
    return {"databases": results}
