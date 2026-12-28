"""
迁移 003：为单文件缩略图缓存容器 (data/thumbs_cache.db) 补建 LRU 访问时间戳列 `last_accessed_at`
与复合索引 `idx_cache_kind_accessed`，支持按最久未访问自动淘汰超限缩略图缓存。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Callable


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    db_path = os.path.join(root, "data", "thumbs_cache.db")
    if not os.path.isfile(db_path):
        if progress_cb:
            progress_cb("未检测到 thumbs_cache.db，跳过缩略图 LRU 索引升级。")
        return {"skipped": True, "added_column": False, "backfilled": 0}

    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "cache_entries" not in tables:
            return {"skipped": True, "added_column": False, "backfilled": 0}

        cols = {r[1] for r in conn.execute("PRAGMA table_info(cache_entries)").fetchall()}
        added_col = False
        backfilled = 0
        if "last_accessed_at" not in cols:
            if progress_cb:
                progress_cb("正在为 thumbs_cache.db 添加 last_accessed_at 列并回填时间戳 ...")
            conn.execute(
                "ALTER TABLE cache_entries ADD COLUMN last_accessed_at INTEGER NOT NULL DEFAULT 0"
            )
            cur = conn.execute(
                "UPDATE cache_entries SET last_accessed_at = updated_at WHERE last_accessed_at = 0"
            )
            backfilled = max(0, int(cur.rowcount or 0))
            added_col = True

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cache_kind_accessed ON cache_entries(kind, last_accessed_at ASC)"
        )
        conn.commit()
        if progress_cb:
            progress_cb(f"thumbs_cache.db LRU 索引升级完成 (回填 {backfilled} 条)。")
        return {"skipped": False, "added_column": added_col, "backfilled": backfilled}
    finally:
        conn.close()
