"""迁移039：新增文件夹回收站表与创作者软删列。"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Callable

MIGRATION_ID = "039_trash_folders"
TARGET_SCHEMA_VERSION = 14

TRASH_FOLDERS_DDL = """
CREATE TABLE IF NOT EXISTS trash_folders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    creator_id INTEGER NOT NULL UNIQUE REFERENCES creators(id) ON DELETE CASCADE,
    handle TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    folder_rel_path TEXT NOT NULL DEFAULT '',
    trashed_rel_path TEXT NOT NULL DEFAULT '',
    group_type TEXT NOT NULL DEFAULT '',
    favcat INTEGER NOT NULL DEFAULT -1,
    is_likes_folder INTEGER NOT NULL DEFAULT 0,
    online_unfavorite INTEGER NOT NULL DEFAULT 0,
    config_restore_json TEXT NOT NULL DEFAULT '',
    work_count INTEGER NOT NULL DEFAULT 0,
    media_count INTEGER NOT NULL DEFAULT 0,
    photo_count INTEGER NOT NULL DEFAULT 0,
    video_count INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    cover_work_row_id INTEGER NOT NULL DEFAULT 0,
    cover_rel_path TEXT NOT NULL DEFAULT '',
    trashed_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trash_folders_expires
    ON trash_folders(expires_at ASC);
CREATE INDEX IF NOT EXISTS idx_trash_folders_trashed
    ON trash_folders(trashed_at DESC, id DESC);
"""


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
    """只读预检：检查是否缺失 trashed_at 列、索引、trash_folders 表或版本落后。"""
    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        has_creators = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='creators'"
        ).fetchone()
        if has_creators is None:
            return False
        c_cols = {r[1] for r in conn.execute("PRAGMA table_info(creators)").fetchall()}
        if "trashed_at" not in c_cols:
            return True
        has_idx = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_creators_trashed'"
        ).fetchone()
        if has_idx is None:
            return True
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trash_folders'"
        ).fetchone()
        if has_table is None:
            return True
        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        return cur_ver < TARGET_SCHEMA_VERSION
    finally:
        conn.close()


def _migrate_single_db(
    db_path: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """对单个数据库幂等升级至 Schema v14（新增文件夹回收站结构）。"""
    label = os.path.basename(db_path)
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")

        has_creators = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='creators'"
        ).fetchone()
        if has_creators is None:
            return {"db": label, "path": db_path, "skipped": True, "upgraded": False}

        if progress_cb:
            progress_cb(f"[{label}] 正在升级文件夹回收站结构 (v{TARGET_SCHEMA_VERSION})...")

        c_cols = {r[1] for r in conn.execute("PRAGMA table_info(creators)").fetchall()}
        changed = False
        if "trashed_at" not in c_cols:
            conn.execute("ALTER TABLE creators ADD COLUMN trashed_at INTEGER NOT NULL DEFAULT 0")
            changed = True

        has_idx = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_creators_trashed'"
        ).fetchone()
        if has_idx is None:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_creators_trashed "
                "ON creators(trashed_at) WHERE trashed_at > 0"
            )
            changed = True

        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trash_folders'"
        ).fetchone()
        if has_table is None:
            conn.executescript(TRASH_FOLDERS_DDL)
            changed = True
        else:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_trash_folders_expires ON trash_folders(expires_at ASC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_trash_folders_trashed ON trash_folders(trashed_at DESC, id DESC)"
            )

        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        if cur_ver < TARGET_SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {TARGET_SCHEMA_VERSION}")
            changed = True

        conn.commit()
        return {"db": label, "path": db_path, "skipped": not changed, "upgraded": changed}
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
            progress_cb("未检测到需要升级文件夹回收站结构的数据库，跳过迁移。")
        return {"databases": [], "backup_dir": None, "skipped": True, "errors": errors}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(root, MIGRATION_ID, list(target_dbs))

    results: list[dict[str, Any]] = []
    for db_path in target_dbs:
        try:
            results.append(_migrate_single_db(db_path, progress_cb=progress_cb))
        except Exception as exc:
            errors.append({"db": os.path.basename(db_path), "path": db_path, "stage": "migrate", "error": str(exc)})
            results.append({"db": os.path.basename(db_path), "path": db_path, "skipped": True, "upgraded": False, "error": str(exc)})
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
