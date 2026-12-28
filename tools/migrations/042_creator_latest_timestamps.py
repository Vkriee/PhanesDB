"""迁移042：为 creators 新增最新作品发布/入库时间预存列、索引及活跃作品部分索引（Schema v16）。"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Callable

MIGRATION_ID = "042_creator_latest_timestamps"
TARGET_SCHEMA_VERSION = 16

_INDEX_DDLS: tuple[tuple[str, str], ...] = (
    (
        "idx_creators_source_pub",
        "CREATE INDEX IF NOT EXISTS idx_creators_source_pub "
        "ON creators(source, latest_published_at DESC, work_count DESC)",
    ),
    (
        "idx_creators_source_crawled",
        "CREATE INDEX IF NOT EXISTS idx_creators_source_crawled "
        "ON creators(source, latest_crawled_at DESC, work_count DESC)",
    ),
    (
        "idx_works_creator_pub_active",
        "CREATE INDEX IF NOT EXISTS idx_works_creator_pub_active "
        "ON works(creator_id, published_at DESC, id DESC) WHERE trashed_at = 0",
    ),
    (
        "idx_works_creator_crawled_active",
        "CREATE INDEX IF NOT EXISTS idx_works_creator_crawled_active "
        "ON works(creator_id, crawled_at DESC) WHERE trashed_at = 0",
    ),
)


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
                if (
                    os.path.isfile(full_path)
                    and fn.lower().endswith(".db")
                    and fn.lower() != "hunter_sessions.db"
                ):
                    dbs.append(full_path)
    return dbs


def _db_needs_migration(db_path: str) -> bool:
    """只读预检：检查 creators 时间预存列、4 条索引或 Schema 版本是否落后于 v16。"""
    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "creators" not in tables or "works" not in tables:
            return False
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(creators)").fetchall()}
        if "latest_published_at" not in cols or "latest_crawled_at" not in cols:
            return True
        existing_idx = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        if any(idx_name not in existing_idx for idx_name, _ in _INDEX_DDLS):
            return True
        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        return cur_ver < TARGET_SCHEMA_VERSION
    finally:
        conn.close()


def migrate_db(
    db_path: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """对单个数据库幂等升级至 Schema v16（补列、补索引、批量回填时间戳）。"""
    from core.db.creator_stats import (
        backfill_creators_latest_timestamps,
        ensure_creator_latest_ts_columns,
    )

    label = os.path.basename(db_path)
    conn = sqlite3.connect(db_path, timeout=30.0)
    added_columns = False
    created_indexes: list[str] = []
    backfilled = False
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA foreign_keys = ON;")

        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "creators" not in tables or "works" not in tables:
            return {
                "db": label,
                "skipped": True,
                "added_columns": False,
                "created_indexes": [],
                "backfilled": False,
            }

        if progress_cb:
            progress_cb(
                f"[{label}] 正在升级 creators 最新时间戳预存列与索引至 Schema v{TARGET_SCHEMA_VERSION}..."
            )

        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        added_columns = ensure_creator_latest_ts_columns(conn)

        existing_idx = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        for idx_name, ddl in _INDEX_DDLS:
            if idx_name not in existing_idx:
                conn.execute(ddl)
                created_indexes.append(idx_name)

        if added_columns or cur_ver < TARGET_SCHEMA_VERSION:
            backfill_creators_latest_timestamps(conn)
            backfilled = True

        version_bumped = False
        if cur_ver < TARGET_SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {TARGET_SCHEMA_VERSION}")
            version_bumped = True

        changed = added_columns or bool(created_indexes) or backfilled or version_bumped
        if changed:
            conn.execute("PRAGMA optimize;")
            conn.commit()
        return {
            "db": label,
            "skipped": not changed,
            "added_columns": added_columns,
            "created_indexes": created_indexes,
            "backfilled": backfilled,
        }
    finally:
        conn.close()


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    candidate_dbs = _discover_target_dbs(root)
    target_dbs: list[str] = []
    errors: list[dict[str, str]] = []

    for db_path in candidate_dbs:
        try:
            if _db_needs_migration(db_path):
                target_dbs.append(db_path)
        except Exception as exc:
            errors.append(
                {
                    "db": os.path.basename(db_path),
                    "path": db_path,
                    "stage": "prescan",
                    "error": str(exc),
                }
            )
            if progress_cb:
                progress_cb(f"[{os.path.basename(db_path)}] 预检失败，已跳过: {exc}")

    if not target_dbs:
        if progress_cb:
            progress_cb(
                f"各数据库已符合 Schema v{TARGET_SCHEMA_VERSION} (creator_latest_timestamps)，跳过迁移。"
            )
        return {"databases": [], "backup_dir": None, "skipped": True, "errors": errors}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(root, MIGRATION_ID, list(target_dbs))

    results: list[dict[str, Any]] = []
    for db_path in target_dbs:
        try:
            results.append(migrate_db(db_path, progress_cb=progress_cb))
        except Exception as exc:
            errors.append(
                {
                    "db": os.path.basename(db_path),
                    "path": db_path,
                    "stage": "migrate",
                    "error": str(exc),
                }
            )
            results.append(
                {
                    "db": os.path.basename(db_path),
                    "path": db_path,
                    "skipped": True,
                    "error": str(exc),
                }
            )
            if progress_cb:
                progress_cb(f"[{os.path.basename(db_path)}] 迁移失败，已继续其他库: {exc}")

    return {"databases": results, "backup_dir": backup_dir, "skipped": False, "errors": errors}


def main(argv: list[str] | None = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    root = args[0] if args else os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    result = migrate(root, progress_cb=print)
    print(
        f"{MIGRATION_ID} done: skipped={result['skipped']}, "
        f"count={len(result['databases'])}, errors={len(result['errors'])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
