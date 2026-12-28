"""
迁移 030：升级各插件独立媒体库至 Schema v11（新增本地 AI 自动打标与轻元数据表
media_ai_state、ai_work_tags、ai_media_tags、work_ai_summary、media_faces 及相关索引）。

特性：
1. 修改前严格调用 create_migration_backup() 备份待升级的数据库文件（满 7 天健康运行后自动清理）；
2. 严格幂等：已处于 v11 且五张 AI 表均存在时直接跳过；
3. 仅扫描 plugins/<id>/data/ 第一层 *.db，绝不递归扫描 ai_index/ 等子目录。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Callable

TARGET_SCHEMA_VERSION = 11
_REQUIRED_TABLES = (
    "media_ai_state",
    "ai_work_tags",
    "ai_media_tags",
    "work_ai_summary",
    "media_faces",
)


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
                full_path = os.path.join(data_dir, fn)
                if (
                    os.path.isfile(full_path)
                    and fn.lower().endswith(".db")
                    and fn.lower() != "hunter_sessions.db"
                ):
                    dbs.append(full_path)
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
        conn.execute("PRAGMA foreign_keys = ON;")

        if progress_cb:
            progress_cb(f"[{label}] 正在升级本地 AI 打标 Schema v11...")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS media_ai_state (
                media_id INTEGER PRIMARY KEY REFERENCES media_files(id) ON DELETE CASCADE,
                work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                wd_done INTEGER NOT NULL DEFAULT 0,
                wd_model TEXT NOT NULL DEFAULT '',
                wd14_rating_json TEXT NOT NULL DEFAULT '{}',
                embed_done INTEGER NOT NULL DEFAULT 0,
                embed_model TEXT NOT NULL DEFAULT '',
                domain_type TEXT DEFAULT NULL,
                face_done INTEGER NOT NULL DEFAULT 0,
                face_model TEXT NOT NULL DEFAULT '',
                rating_level TEXT NOT NULL DEFAULT '',
                rating_scores_json TEXT NOT NULL DEFAULT '{}',
                updated_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_media_ai_state_work ON media_ai_state(work_id)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_ai_state_models ON media_ai_state(wd_model, embed_model)"
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_work_tags (
                work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                tag_name TEXT NOT NULL COLLATE NOCASE,
                translated_name TEXT NOT NULL DEFAULT '',
                namespace TEXT NOT NULL DEFAULT 'general',
                tag_source TEXT NOT NULL DEFAULT 'wd14',
                score REAL NOT NULL DEFAULT 0.0,
                hit_pages INTEGER NOT NULL DEFAULT 1,
                updated_at INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (work_id, tag_name, tag_source)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ai_work_tags_tag_score ON ai_work_tags(tag_name COLLATE NOCASE, score DESC, work_id)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_work_tags_work ON ai_work_tags(work_id, score DESC)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_media_tags (
                media_id INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
                work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                tag_name TEXT NOT NULL COLLATE NOCASE,
                score REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (media_id, tag_name)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ai_media_tags_work_tag ON ai_media_tags(work_id, tag_name COLLATE NOCASE, score DESC)"
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS work_ai_summary (
                work_id INTEGER PRIMARY KEY REFERENCES works(id) ON DELETE CASCADE,
                rating_level TEXT NOT NULL DEFAULT '',
                rating_locked INTEGER NOT NULL DEFAULT 0,
                domain_type TEXT DEFAULT NULL,
                face_count INTEGER NOT NULL DEFAULT 0,
                tagged_media_count INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_work_ai_summary_rating ON work_ai_summary(rating_level, work_id)"
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS media_faces (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                media_id INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
                work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                face_index INTEGER NOT NULL DEFAULT 0,
                bbox_json TEXT NOT NULL DEFAULT '[]',
                score REAL NOT NULL DEFAULT 0.0,
                model_name TEXT NOT NULL DEFAULT '',
                person_id INTEGER DEFAULT NULL,
                created_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_media_faces_work ON media_faces(work_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_media_faces_media ON media_faces(media_id)")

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
            progress_cb("各插件数据库已符合本地 AI 打标 Schema v11，跳过迁移。")
        return {"databases": [], "skipped": True}

    from tools.migrations.runner import create_migration_backup

    create_migration_backup(root, "030_local_ai_tagging", list(pending_dbs))

    results: list[dict[str, Any]] = []
    for db_path in pending_dbs:
        results.append(_migrate_single_db(db_path, progress_cb=progress_cb))

    return {
        "databases": results,
        "skipped": False,
    }
