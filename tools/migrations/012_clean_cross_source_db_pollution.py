"""
迁移 012：清理各插件独立 SQLite 数据库中残留的跨源脏数据（例如 plugins/ehentai/data/ehentai.db 中
混入的旧版 source='twitter' 画师与作品记录），避免跨库聚合检索时返回错位主键与冗余体积。

修复内容：
1. 扫描 plugins/<source>/data/<source>.db，检测 creators / works 中 LOWER(source) != <source> 的跨源脏记录；
2. 修改前通过 create_migration_backup() 自动备份涉及的数据库文件，严格幂等；
3. 事务内删除跨源作品对应的 works_fts / works_fts_short / work_tags / media_files / works 与跨源 creators，
   清理孤立 tags，并执行 FTS optimize 与 VACUUM 回收磁盘空间。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Callable


def _discover_plugin_dbs(project_root: str) -> list[tuple[str, str]]:
    plugins_dir = os.path.join(project_root, "plugins")
    if not os.path.isdir(plugins_dir):
        return []
    found: list[tuple[str, str]] = []
    for name in sorted(os.listdir(plugins_dir)):
        src = name.strip().lower()
        if not src:
            continue
        db_path = os.path.join(plugins_dir, name, "data", f"{src}.db")
        if os.path.isfile(db_path):
            found.append((src, db_path))
    return found


def _get_existing_tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(r[0])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
        ).fetchall()
    }


def _count_polluted_rows(conn: sqlite3.Connection, expected_source: str) -> tuple[int, int]:
    tables = _get_existing_tables(conn)
    if "creators" not in tables or "works" not in tables:
        return 0, 0
    bad_creators = int(
        conn.execute(
            "SELECT COUNT(*) FROM creators WHERE LOWER(source) != ?",
            (expected_source,),
        ).fetchone()[0]
    )
    bad_works = int(
        conn.execute(
            """
            SELECT COUNT(*) FROM works
            WHERE LOWER(source) != ?
               OR creator_id IN (SELECT id FROM creators WHERE LOWER(source) != ?)
            """,
            (expected_source, expected_source),
        ).fetchone()[0]
    )
    return bad_creators, bad_works


def _clean_single_db(db_path: str, expected_source: str) -> dict[str, int]:
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        tables = _get_existing_tables(conn)
        has_fts = "works_fts" in tables
        has_fts_short = "works_fts_short" in tables
        has_work_tags = "work_tags" in tables
        has_media_files = "media_files" in tables
        has_tags = "tags" in tables

        conn.execute("BEGIN IMMEDIATE;")
        try:
            bad_work_ids = [
                int(r[0])
                for r in conn.execute(
                    """
                    SELECT id FROM works
                    WHERE LOWER(source) != ?
                       OR creator_id IN (SELECT id FROM creators WHERE LOWER(source) != ?)
                    """,
                    (expected_source, expected_source),
                ).fetchall()
            ]
            removed_works = len(bad_work_ids)

            if bad_work_ids:
                batch_size = 500
                for idx in range(0, len(bad_work_ids), batch_size):
                    chunk = bad_work_ids[idx : idx + batch_size]
                    placeholders = ",".join("?" for _ in chunk)
                    if has_fts:
                        conn.execute(
                            f"DELETE FROM works_fts WHERE rowid IN ({placeholders})",
                            chunk,
                        )
                    if has_fts_short:
                        conn.execute(
                            f"DELETE FROM works_fts_short WHERE rowid IN ({placeholders})",
                            chunk,
                        )
                    if has_work_tags:
                        conn.execute(
                            f"DELETE FROM work_tags WHERE work_id IN ({placeholders})",
                            chunk,
                        )
                    if has_media_files:
                        conn.execute(
                            f"DELETE FROM media_files WHERE work_id IN ({placeholders})",
                            chunk,
                        )
                    conn.execute(
                        f"DELETE FROM works WHERE id IN ({placeholders})",
                        chunk,
                    )

            cur = conn.execute(
                "DELETE FROM creators WHERE LOWER(source) != ?",
                (expected_source,),
            )
            removed_creators = int(cur.rowcount or 0)

            removed_tags = 0
            if has_tags and has_work_tags:
                tcur = conn.execute(
                    "DELETE FROM tags WHERE id NOT IN (SELECT DISTINCT tag_id FROM work_tags)"
                )
                removed_tags = int(tcur.rowcount or 0)

            conn.commit()
        except Exception:
            conn.rollback()
            raise

        if has_fts:
            try:
                conn.execute("INSERT INTO works_fts(works_fts) VALUES('optimize');")
            except sqlite3.OperationalError:
                pass
        if has_fts_short:
            try:
                conn.execute("INSERT INTO works_fts_short(works_fts_short) VALUES('optimize');")
            except sqlite3.OperationalError:
                pass
        conn.commit()

        conn.execute("VACUUM;")
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except sqlite3.OperationalError:
            pass
    finally:
        conn.close()

    return {
        "removed_creators": removed_creators,
        "removed_works": removed_works,
        "removed_orphan_tags": removed_tags,
    }


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    candidates = _discover_plugin_dbs(root)
    dirty_targets: list[tuple[str, str, int, int]] = []

    for src, db_path in candidates:
        conn = sqlite3.connect(db_path, timeout=15.0)
        try:
            bad_creators, bad_works = _count_polluted_rows(conn, src)
        finally:
            conn.close()
        if bad_creators > 0 or bad_works > 0:
            dirty_targets.append((src, db_path, bad_creators, bad_works))

    if not dirty_targets:
        return {
            "cleaned_databases": {},
            "removed_creators": 0,
            "removed_works": 0,
            "skipped": True,
        }

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(
        root,
        "012_clean_cross_source_db_pollution",
        [db_path for _, db_path, _, _ in dirty_targets],
    )
    if progress_cb:
        progress_cb(
            f"已备份 {len(dirty_targets)} 个插件数据库至 {backup_dir}，开始清理跨源脏数据..."
        )

    cleaned: dict[str, dict[str, int]] = {}
    total_creators = 0
    total_works = 0
    for src, db_path, bad_creators, bad_works in dirty_targets:
        if progress_cb:
            progress_cb(
                f"正在清理 {src}.db 中的 {bad_creators} 位跨源画师与 {bad_works} 条跨源作品..."
            )
        res = _clean_single_db(db_path, src)
        cleaned[src] = res
        total_creators += res["removed_creators"]
        total_works += res["removed_works"]

    return {
        "cleaned_databases": cleaned,
        "removed_creators": total_creators,
        "removed_works": total_works,
        "backup_dir": backup_dir,
        "skipped": False,
    }
