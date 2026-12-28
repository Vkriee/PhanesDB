"""
迁移 008：为单文件缩略图缓存容器 (data/thumbs_cache.db) 补建覆盖索引 `idx_cache_kind_size`，
让缓存总体积统计 (`stats`) 与 LRU 上限检查 (`enforce_max_size`) 走纯索引扫描，
彻底消除冷启动与淘汰检查时对主表图片 BLOB 页的全表扫描。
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
            progress_cb("未检测到 thumbs_cache.db，跳过缩略图体积覆盖索引升级。")
        return {"skipped": True, "created_index": False}

    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "cache_entries" not in tables:
            return {"skipped": True, "created_index": False}

        existing = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_cache_kind_size'"
        ).fetchone()
        if existing is not None:
            if progress_cb:
                progress_cb("thumbs_cache.db 已存在 idx_cache_kind_size 索引，无需重复创建。")
            return {"skipped": False, "created_index": False}

        if progress_cb:
            progress_cb("正在为 thumbs_cache.db 创建覆盖索引 idx_cache_kind_size ...")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cache_kind_size ON cache_entries(kind, size_bytes)"
        )
        conn.commit()
        if progress_cb:
            progress_cb("thumbs_cache.db 覆盖索引 idx_cache_kind_size 创建完成。")
        return {"skipped": False, "created_index": True}
    finally:
        conn.close()
