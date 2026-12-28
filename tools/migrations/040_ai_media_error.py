"""迁移040：为 media_ai_state 新增 WD14 失败原因与时间列及部分索引（Schema v15）。"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Callable

MIGRATION_ID = "040_ai_media_error"
TARGET_SCHEMA_VERSION = 15
_INDEX_NAME = "idx_media_ai_state_wd_error"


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
    """只读预检：检查 media_ai_state 是否缺失 wd_error/wd_error_at 列、部分索引或版本落后。"""
    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "works" not in tables or "media_ai_state" not in tables:
            return False
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
        if "wd_error" not in cols or "wd_error_at" not in cols:
            return True
        has_idx = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
            (_INDEX_NAME,),
        ).fetchone()
        if has_idx is None:
            return True
        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        return cur_ver < TARGET_SCHEMA_VERSION
    finally:
        conn.close()


def migrate_db(
    db_path: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """对单个数据库幂等升级至 Schema v15（新增 wd_error / wd_error_at 与部分索引）。"""
    label = os.path.basename(db_path)
    conn = sqlite3.connect(db_path, timeout=30.0)
    added_columns: list[str] = []
    created_index = False
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA foreign_keys = ON;")

        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "works" not in tables or "media_ai_state" not in tables:
            return {"db": label, "skipped": True, "added_columns": [], "created_index": False}

        if progress_cb:
            progress_cb(f"[{label}] 正在升级 media_ai_state.wd_error 至 Schema v{TARGET_SCHEMA_VERSION}...")

        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
        if "wd_error" not in cols:
            conn.execute("ALTER TABLE media_ai_state ADD COLUMN wd_error TEXT NOT NULL DEFAULT ''")
            added_columns.append("wd_error")
        if "wd_error_at" not in cols:
            conn.execute("ALTER TABLE media_ai_state ADD COLUMN wd_error_at INTEGER NOT NULL DEFAULT 0")
            added_columns.append("wd_error_at")

        has_idx = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
            (_INDEX_NAME,),
        ).fetchone()
        if has_idx is None:
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS {_INDEX_NAME} "
                "ON media_ai_state(wd_error_at DESC, work_id) WHERE wd_error != ''"
            )
            created_index = True

        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        version_bumped = False
        if cur_ver < TARGET_SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {TARGET_SCHEMA_VERSION}")
            version_bumped = True

        changed = bool(added_columns) or created_index or version_bumped
        if changed:
            conn.execute("PRAGMA optimize;")
            conn.commit()
        return {
            "db": label,
            "skipped": not changed,
            "added_columns": added_columns,
            "created_index": created_index,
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
            errors.append({"db": os.path.basename(db_path), "path": db_path, "stage": "prescan", "error": str(exc)})
            if progress_cb:
                progress_cb(f"[{os.path.basename(db_path)}] 预检失败，已跳过: {exc}")

    if not target_dbs:
        if progress_cb:
            progress_cb(f"各数据库已符合 Schema v{TARGET_SCHEMA_VERSION} (wd_error)，跳过迁移。")
        return {"databases": [], "backup_dir": None, "skipped": True, "errors": errors}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(root, MIGRATION_ID, list(target_dbs))

    results: list[dict[str, Any]] = []
    for db_path in target_dbs:
        try:
            results.append(migrate_db(db_path, progress_cb=progress_cb))
        except Exception as exc:
            errors.append({"db": os.path.basename(db_path), "path": db_path, "stage": "migrate", "error": str(exc)})
            results.append({"db": os.path.basename(db_path), "path": db_path, "skipped": True, "error": str(exc)})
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
