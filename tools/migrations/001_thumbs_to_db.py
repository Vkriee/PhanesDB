"""
迁移 001：将旧版散落文件缓存 (data/thumbs/ 与 data/avatars/) 一次性安全打包导入
SQLite 单文件缓存容器 (data/thumbs_cache.db)，校验无误后清理旧散文件目录。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import time
from typing import Any, Callable

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cache_entries (
    cache_key  TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    data       BLOB NOT NULL,
    size_bytes INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cache_entries_kind ON cache_entries(kind);
"""


def _open_cache_db(db_path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.executescript(SCHEMA_SQL)
    return conn


def _collect_webp_files(root_dir: str, kind: str) -> list[tuple[str, str, str]]:
    """收集 (cache_key, kind, abs_file_path)。"""
    if not os.path.isdir(root_dir):
        return []
    items: list[tuple[str, str, str]] = []
    for dirpath, _, filenames in os.walk(root_dir):
        for fn in filenames:
            if not fn.lower().endswith(".webp"):
                continue
            fp = os.path.join(dirpath, fn)
            stem = os.path.splitext(fn)[0]
            if stem:
                items.append((stem, kind, fp))
    return items


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    data_dir = os.path.join(root, "data")
    thumbs_dir = os.path.join(data_dir, "thumbs")
    avatars_dir = os.path.join(data_dir, "avatars")
    db_path = os.path.join(data_dir, "thumbs_cache.db")

    thumb_items = _collect_webp_files(thumbs_dir, "thumb")
    avatar_items = _collect_webp_files(avatars_dir, "avatar")
    all_items = thumb_items + avatar_items

    if not all_items:
        # 即使没有 .webp 文件，也顺手清理空的旧目录
        for legacy_dir in (thumbs_dir, avatars_dir):
            if os.path.isdir(legacy_dir):
                try:
                    shutil.rmtree(legacy_dir, ignore_errors=True)
                except OSError:
                    pass
        if progress_cb:
            progress_cb("未检测到旧版散文件缩略图，跳过打包。")
        return {"migrated_thumbs": 0, "migrated_avatars": 0, "skipped": True}

    total = len(all_items)
    if progress_cb:
        progress_cb(
            f"发现 {len(thumb_items)} 张缩略图与 {len(avatar_items)} 张头像，开始导入 data/thumbs_cache.db ..."
        )

    conn = _open_cache_db(db_path)
    migrated_thumbs = 0
    migrated_avatars = 0
    migrated_bytes = 0
    batch: list[tuple[str, str, bytes, int, int]] = []
    batch_size = 200
    now_ts = int(time.time())

    try:
        for idx, (cache_key, kind, fp) in enumerate(all_items, start=1):
            try:
                with open(fp, "rb") as f:
                    raw = f.read()
                if not raw:
                    continue
                size = len(raw)
                batch.append((cache_key, kind, raw, size, now_ts))
                migrated_bytes += size
                if kind == "thumb":
                    migrated_thumbs += 1
                else:
                    migrated_avatars += 1
            except OSError:
                continue

            if len(batch) >= batch_size:
                with conn:
                    conn.executemany(
                        "INSERT OR REPLACE INTO cache_entries(cache_key, kind, data, size_bytes, updated_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        batch,
                    )
                batch.clear()
                if progress_cb and (idx % 1000 == 0 or idx == total):
                    pct = int(round(idx * 100 / total))
                    progress_cb(f"缩略图打包进度: {idx}/{total} ({pct}%)")

        if batch:
            with conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO cache_entries(cache_key, kind, data, size_bytes, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    batch,
                )
            batch.clear()

        # 校验写入总数
        row = conn.execute("SELECT COUNT(*) FROM cache_entries").fetchone()
        db_count = int(row[0] if row else 0)
        if db_count < (migrated_thumbs + migrated_avatars) and (migrated_thumbs + migrated_avatars) > 0:
            raise RuntimeError("缩略图数据库校验记录数异常，已中止清理旧目录以保护数据。")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    # 导入并校验通过后，统一清理旧散文件目录
    if progress_cb:
        progress_cb("导入校验通过，正在清理旧版 data/thumbs 与 data/avatars 目录...")
    for legacy_dir in (thumbs_dir, avatars_dir):
        if os.path.isdir(legacy_dir):
            shutil.rmtree(legacy_dir, ignore_errors=True)

    return {
        "migrated_thumbs": migrated_thumbs,
        "migrated_avatars": migrated_avatars,
        "migrated_mb": round(migrated_bytes / (1024 * 1024), 2),
        "skipped": False,
    }
