"""
迁移 035：升级各插件独立媒体库至 Schema v13（为 media_ai_state 新增 wd_precision 列、
回填历史已打标行为 'fp32'，并创建 idx_media_ai_state_wd_model_precision 联合索引）。

特性：
1. 修改数据库前严格调用 create_migration_backup() 备份待迁移数据库（排除 hunter_sessions.db）；
2. 仅当 wd_precision 列缺失时执行 ALTER TABLE 与历史回填（wd_done = 1 -> 'fp32'，wd_done = 0 保持 ''）；
3. 严格幂等：重复运行无副作用，不覆盖已写入的非空 wd_precision 值，也不重复创建备份。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Callable

TARGET_SCHEMA_VERSION = 13
_INDEX_NAME = "idx_media_ai_state_wd_model_precision"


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
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "works" not in tables or "media_ai_state" not in tables:
            return False
        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        if cur_ver < TARGET_SCHEMA_VERSION:
            return True
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
        if "wd_precision" not in cols:
            return True
        has_idx = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
            (_INDEX_NAME,),
        ).fetchone()
        return has_idx is None
    finally:
        conn.close()


def migrate_db(
    db_path: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """对单个站点媒体库幂等执行 v13 迁移（新增 wd_precision 列、回填并建索引）。"""
    label = os.path.basename(db_path)
    conn = sqlite3.connect(db_path, timeout=30.0)
    added_column = False
    backfilled_rows = 0
    created_index = False
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA foreign_keys = ON;")

        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "works" not in tables or "media_ai_state" not in tables:
            return {"db": label, "skipped": True, "added_column": False, "backfilled_rows": 0}

        if progress_cb:
            progress_cb(f"[{label}] 正在升级 media_ai_state.wd_precision 至 Schema v13...")

        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
        if "wd_precision" not in cols:
            conn.execute("ALTER TABLE media_ai_state ADD COLUMN wd_precision TEXT NOT NULL DEFAULT ''")
            added_column = True
            cur = conn.execute(
                "UPDATE media_ai_state SET wd_precision = 'fp32' "
                "WHERE wd_done = 1 AND (wd_precision IS NULL OR wd_precision = '')"
            )
            backfilled_rows = int(cur.rowcount or 0)

        has_idx = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
            (_INDEX_NAME,),
        ).fetchone()
        if has_idx is None:
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS {_INDEX_NAME} "
                "ON media_ai_state(wd_model, wd_precision)"
            )
            created_index = True

        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        version_bumped = False
        if cur_ver < TARGET_SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {TARGET_SCHEMA_VERSION}")
            version_bumped = True

        changed = added_column or created_index or version_bumped
        if changed:
            conn.execute("PRAGMA optimize;")
            conn.commit()
        return {
            "db": label,
            "skipped": not changed,
            "added_column": added_column,
            "backfilled_rows": backfilled_rows,
            "created_index": created_index,
        }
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
            progress_cb("各插件数据库已符合 Schema v13 (wd_precision)，跳过迁移。")
        return {"databases": [], "backup_dir": None, "skipped": True}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(root, "035_ai_wd_precision", list(pending_dbs))

    results: list[dict[str, Any]] = []
    for db_path in pending_dbs:
        results.append(migrate_db(db_path, progress_cb=progress_cb))

    return {"databases": results, "backup_dir": backup_dir, "skipped": False}


def main(argv: list[str] | None = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    root = args[0] if args else os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    result = migrate(root, progress_cb=print)
    print(f"035_ai_wd_precision done: skipped={result['skipped']}, count={len(result['databases'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
