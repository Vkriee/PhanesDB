"""
@role: 迁移038，为全部站点库及local.db幂等补建ai_work_tags词库覆盖索引

迁移 038：为各插件独立媒体库（plugins/<name>/data/*.db，排除 hunter_sessions.db）
以及 data/local.db（存在时）幂等补建覆盖索引 idx_ai_work_tags_vocab_cover：
    (tag_name COLLATE NOCASE, score DESC, work_id, namespace)

特性：
1. 保持 Schema user_version = 13 不变；
2. 预扫所有目标 DB，仅筛选存在 ai_work_tags 表且缺失该索引的目标；
   若无待迁移目标，直接返回 skipped=True，不创建空备份；
3. 修改前先调用 tools.migrations.runner.create_migration_backup() 备份目标库；
4. 单库损坏或执行失败不中断其他库迁移，错误汇总在返回的 errors 列表中。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Callable

MIGRATION_ID = "038_ai_work_tags_vocab_index"
INDEX_NAME = "idx_ai_work_tags_vocab_cover"
INDEX_DDL = (
    f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} "
    "ON ai_work_tags(tag_name COLLATE NOCASE, score DESC, work_id, namespace)"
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


def _db_needs_index(db_path: str) -> bool:
    """只读预检：仅当存在 ai_work_tags 表且缺失目标覆盖索引时返回 True。"""
    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_work_tags'"
        ).fetchone()
        if has_table is None:
            return False
        has_idx = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
            (INDEX_NAME,),
        ).fetchone()
        return has_idx is None
    finally:
        conn.close()


def _migrate_single_db(
    db_path: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """对单个数据库幂等补建 idx_ai_work_tags_vocab_cover。"""
    label = os.path.basename(db_path)
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")

        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_work_tags'"
        ).fetchone()
        if has_table is None:
            return {"db": label, "path": db_path, "skipped": True, "created_index": False}

        has_idx = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
            (INDEX_NAME,),
        ).fetchone()
        if has_idx is not None:
            return {"db": label, "path": db_path, "skipped": True, "created_index": False}

        if progress_cb:
            progress_cb(f"[{label}] 正在建立 AI 标签词库覆盖索引 {INDEX_NAME}...")

        conn.execute(INDEX_DDL)
        conn.commit()
        return {"db": label, "path": db_path, "skipped": False, "created_index": True}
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
            if _db_needs_index(db_path):
                target_dbs.append(db_path)
        except Exception as exc:
            errors.append({"db": os.path.basename(db_path), "path": db_path, "stage": "prescan", "error": str(exc)})
            if progress_cb:
                progress_cb(f"[{os.path.basename(db_path)}] 预检失败，已跳过: {exc}")

    if not target_dbs:
        if progress_cb:
            progress_cb(f"未检测到缺失 {INDEX_NAME} 的数据库，跳过迁移。")
        return {"databases": [], "backup_dir": None, "skipped": True, "errors": errors}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(root, MIGRATION_ID, list(target_dbs))

    results: list[dict[str, Any]] = []
    for db_path in target_dbs:
        try:
            results.append(_migrate_single_db(db_path, progress_cb=progress_cb))
        except Exception as exc:
            errors.append({"db": os.path.basename(db_path), "path": db_path, "stage": "migrate", "error": str(exc)})
            results.append({"db": os.path.basename(db_path), "path": db_path, "skipped": True, "created_index": False, "error": str(exc)})
            if progress_cb:
                progress_cb(f"[{os.path.basename(db_path)}] 建索引失败，已继续其他库: {exc}")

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
