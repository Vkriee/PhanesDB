"""
迁移 023：移除冗余字段 `works.searchable` 及无用索引
`idx_works_searchable`、`idx_works_enriched`、`idx_works_source_enriched`，
并将分库 Schema 版本升级至 `PRAGMA user_version = 8`。

处理范围：
1. 扫描所有插件业务 SQLite 分库（含 `creators` / `works` / `media_files` 表）：
   - 备份受影响分库至 `data/migration_backups/`（7 天健康运行后自动清理）；
   - 若存在历史 `searchable = 0` 的存量记录，先为其补建 `works_fts` 与 `works_fts_short` 索引；
   - 按序删除 `idx_works_searchable`、`idx_works_enriched`、`idx_works_source_enriched`；
   - 通过 `ALTER TABLE works DROP COLUMN searchable` 移除字段，并升级 `PRAGMA user_version = 8`；
2. 严格幂等：无待迁移分库时直接跳过，不产生多余备份。
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any, Callable

TARGET_SCHEMA_VERSION = 8
_OBSOLETE_INDEXES = (
    "idx_works_searchable",
    "idx_works_enriched",
    "idx_works_source_enriched",
)


def _inspect_db_pending(db_path: str) -> tuple[bool, bool, list[str], int]:
    """检查分库是否仍包含 searchable 列、废弃索引或版本低于 8。"""
    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if not {"creators", "works", "media_files"}.issubset(tables):
            return False, False, [], 0

        w_cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(works)").fetchall()
        }
        has_searchable = "searchable" in w_cols

        existing_indexes = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        obsolete = [idx for idx in _OBSOLETE_INDEXES if idx in existing_indexes]
        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        needs = has_searchable or bool(obsolete) or cur_ver < TARGET_SCHEMA_VERSION
        return needs, has_searchable, obsolete, cur_ver
    finally:
        conn.close()


def _sync_unindexed_work_fts(conn: sqlite3.Connection, work_row_id: int) -> bool:
    """为历史 searchable=0 的作品补齐 FTS5 倒排索引。"""
    from core.db.helpers import _AUTHOR_TAG_NAMESPACES, build_short_fts_grams
    from core.tag_dict import default_tag_dict

    row = conn.execute(
        """
        SELECT w.id, w.work_id, w.title, w.content_text, w.tags_json,
               w.author_handle, w.author_name,
               c.handle AS creator_handle, c.display_name AS creator_name
        FROM works w
        JOIN creators c ON c.id = w.creator_id
        WHERE w.id = ?
        """,
        (work_row_id,),
    ).fetchone()
    if row is None:
        return False

    tables = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    has_fts = "works_fts" in tables
    has_short = "works_fts_short" in tables
    if not has_fts and not has_short:
        return False

    if has_fts:
        conn.execute("DELETE FROM works_fts WHERE rowid = ?", (work_row_id,))
    if has_short:
        conn.execute("DELETE FROM works_fts_short WHERE rowid = ?", (work_row_id,))

    tags_parts: list[str] = []
    seen_terms: set[str] = set()
    tdict = default_tag_dict()

    def _push_tag(name: str, tr: str) -> None:
        n = str(name or "").strip()
        if n:
            for cand in (f"#{n}", n):
                if cand.lower() not in seen_terms:
                    tags_parts.append(cand)
                    seen_terms.add(cand.lower())
            for term in tdict.get_all_terms(n):
                if term.lower() not in seen_terms:
                    tags_parts.append(term)
                    seen_terms.add(term.lower())
        for seg in str(tr or "").split("/"):
            s = seg.strip()
            if s and s.lower() not in seen_terms:
                tags_parts.append(s)
                seen_terms.add(s.lower())

    if {"work_tags", "tags"}.issubset(tables):
        wt_rows = conn.execute(
            """
            SELECT tg.name, tg.translated_name, tg.namespace
            FROM work_tags wt
            JOIN tags tg ON tg.id = wt.tag_id
            WHERE wt.work_id = ?
            """,
            (work_row_id,),
        ).fetchall()
        for wtr in wt_rows:
            if str(wtr["namespace"] or "").strip().lower() in _AUTHOR_TAG_NAMESPACES:
                continue
            _push_tag(wtr["name"], wtr["translated_name"])

    try:
        tlist = json.loads(row["tags_json"] or "[]")
        for t in tlist:
            if isinstance(t, dict):
                if str(t.get("namespace") or "").strip().lower() in _AUTHOR_TAG_NAMESPACES:
                    continue
                _push_tag(t.get("name", ""), t.get("translated_name", ""))
    except Exception:
        pass

    alt_rows = conn.execute(
        "SELECT alt_text FROM media_files WHERE work_id = ? AND alt_text != '' ORDER BY media_index",
        (work_row_id,),
    ).fetchall()
    alt_text = " ".join(str(r["alt_text"]) for r in alt_rows)
    author_text = f"@{row['author_handle']} {row['author_name']}".strip()
    creator_text = f"@{row['creator_handle']} {row['creator_name']}".strip()
    tags_text = " ".join(tags_parts)

    if has_fts:
        conn.execute(
            """
            INSERT INTO works_fts(rowid, work_id_str, title, content_text, tags_text, author_text, creator_text, alt_text)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                work_row_id,
                row["work_id"],
                row["title"],
                row["content_text"],
                tags_text,
                author_text,
                creator_text,
                alt_text,
            ),
        )
    if has_short:
        short_grams = build_short_fts_grams(
            row["work_id"],
            row["title"],
            row["content_text"],
            tags_text,
            alt_text,
        )
        if short_grams:
            conn.execute(
                "INSERT INTO works_fts_short(rowid, grams) VALUES (?, ?)",
                (work_row_id, short_grams),
            )
    return True


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    plugins_dir = os.path.join(root, "plugins")

    pending_dbs: list[tuple[str, bool, list[str], int]] = []
    if os.path.isdir(plugins_dir):
        for entry in sorted(os.listdir(plugins_dir)):
            data_dir = os.path.join(plugins_dir, entry, "data")
            if not os.path.isdir(data_dir):
                continue
            for fname in sorted(os.listdir(data_dir)):
                if not fname.lower().endswith(".db"):
                    continue
                db_path = os.path.join(data_dir, fname)
                if not os.path.isfile(db_path):
                    continue
                try:
                    needs, has_searchable, obsolete, cur_ver = _inspect_db_pending(db_path)
                except sqlite3.Error:
                    continue
                if needs:
                    pending_dbs.append((db_path, has_searchable, obsolete, cur_ver))

    if not pending_dbs:
        return {
            "migrated_dbs": [],
            "reindexed_works": 0,
            "backup_dir": None,
            "skipped": True,
        }

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(
        root,
        "023_drop_searchable_and_enriched_indexes",
        [p for p, _, _, _ in pending_dbs],
    )

    migrated_rel: list[str] = []
    reindexed_total = 0
    for db_path, has_searchable, _, cur_ver in pending_dbs:
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if has_searchable:
                    unindexed = conn.execute(
                        "SELECT id FROM works WHERE searchable = 0"
                    ).fetchall()
                    for ur in unindexed:
                        if _sync_unindexed_work_fts(conn, int(ur["id"])):
                            reindexed_total += 1
                for idx_name in _OBSOLETE_INDEXES:
                    conn.execute(f"DROP INDEX IF EXISTS {idx_name}")
                if has_searchable:
                    conn.execute("ALTER TABLE works DROP COLUMN searchable")
                if cur_ver < TARGET_SCHEMA_VERSION:
                    conn.execute(f"PRAGMA user_version = {TARGET_SCHEMA_VERSION}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()
        migrated_rel.append(os.path.relpath(db_path, root).replace("\\", "/"))

    if progress_cb and migrated_rel:
        msg = f"已升级 {len(migrated_rel)} 份分库并清理 searchable 列与冗余 enriched 索引 (v{TARGET_SCHEMA_VERSION})"
        if reindexed_total > 0:
            msg += f"，同时为 {reindexed_total} 条存量作品补齐 FTS 索引"
        progress_cb(msg + "。")

    return {
        "migrated_dbs": migrated_rel,
        "reindexed_works": reindexed_total,
        "backup_dir": backup_dir,
        "skipped": False,
    }
