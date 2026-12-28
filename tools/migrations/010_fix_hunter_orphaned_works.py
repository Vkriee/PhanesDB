"""
迁移 010：修复捕猎图集 (plugins/hunter/data/hunter.db) 因历史全库扫描 work_id 前缀不一致
导致的「原作品空壳 (danbooru_<id> 缺失 media_files) + 重复无前缀作品 (<id>)」数据错位。

修复内容：
1. 查找同一 hunter_<site> 画师下，已存在带前缀原作品 (<site>_<id>) 且同时存在无前缀重复作品 (<id>) 的配对；
2. 将无前缀重复作品名下的 media_files 归还至带前缀原作品，并保留 is_favorite 收藏状态；
3. 清理归还后不再持有媒体文件的空壳重复作品及其 FTS 索引，刷新作品封面与画师统计。

安全原则：
- 修改 hunter.db 前通过 create_migration_backup() 自动备份；
- 严格幂等，若库中无错位记录则零改动、不生成冗余备份。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Callable


def _find_misaligned_pairs(conn: sqlite3.Connection) -> list[tuple[int, int, int]]:
    """返回 [(creator_id, canonical_work_row_id, dup_work_row_id), ...]。"""
    pairs: list[tuple[int, int, int]] = []
    creators = conn.execute(
        "SELECT id, handle FROM creators WHERE source = 'hunter'"
    ).fetchall()
    for crow in creators:
        cid = int(crow["id"])
        handle = str(crow["handle"] or "").strip().lower()
        if not handle.startswith("hunter_"):
            continue
        site = handle[len("hunter_") :].strip()
        if not site:
            continue
        prefix = f"{site}_"
        rows = conn.execute(
            "SELECT id, work_id FROM works WHERE source = 'hunter' AND creator_id = ?",
            (cid,),
        ).fetchall()
        by_wid = {str(r["work_id"]): int(r["id"]) for r in rows}
        for wid_str, dup_id in by_wid.items():
            if wid_str.lower().startswith(prefix):
                continue
            canonical_id = by_wid.get(f"{prefix}{wid_str}")
            if canonical_id is not None and canonical_id != dup_id:
                pairs.append((cid, canonical_id, dup_id))
    return pairs


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    db_path = os.path.join(root, "plugins", "hunter", "data", "hunter.db")
    if not os.path.isfile(db_path):
        return {"repaired_works": 0, "removed_duplicates": 0, "skipped": True}

    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        pairs = _find_misaligned_pairs(conn)
    finally:
        conn.close()

    if not pairs:
        return {"repaired_works": 0, "removed_duplicates": 0, "skipped": True}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(root, "010_fix_hunter_orphaned_works", [db_path])
    if progress_cb:
        progress_cb(f"已备份 hunter.db 至 {backup_dir}，开始归并 {len(pairs)} 条错位捕猎作品...")

    from core.db import MediaDatabase

    db = MediaDatabase(db_path)
    repaired = 0
    removed = 0
    touched_creators: set[int] = set()
    try:
        with db._write_lock:
            wconn = db._get_conn()
            wconn.execute("BEGIN IMMEDIATE;")
            try:
                for cid, canonical_id, dup_id in pairs:
                    dup_row = wconn.execute(
                        "SELECT is_favorite FROM works WHERE id = ?",
                        (dup_id,),
                    ).fetchone()
                    if dup_row is None:
                        continue
                    if int(dup_row["is_favorite"] or 0):
                        wconn.execute(
                            "UPDATE works SET is_favorite = 1 WHERE id = ?",
                            (canonical_id,),
                        )

                    dup_medias = wconn.execute(
                        "SELECT id, media_index, rel_path FROM media_files WHERE work_id = ? ORDER BY media_index ASC",
                        (dup_id,),
                    ).fetchall()
                    for mf in dup_medias:
                        mid = int(mf["id"])
                        midx = int(mf["media_index"])
                        exists_on_canon = wconn.execute(
                            "SELECT id FROM media_files WHERE work_id = ? AND media_index = ?",
                            (canonical_id, midx),
                        ).fetchone()
                        if exists_on_canon is None:
                            wconn.execute(
                                "UPDATE media_files SET work_id = ? WHERE id = ?",
                                (canonical_id, mid),
                            )
                        else:
                            wconn.execute("DELETE FROM media_files WHERE id = ?", (mid,))

                    wconn.execute("DELETE FROM works_fts WHERE rowid = ?", (dup_id,))
                    wconn.execute("DELETE FROM works_fts_short WHERE rowid = ?", (dup_id,))
                    wconn.execute("DELETE FROM works WHERE id = ?", (dup_id,))
                    db._refresh_work_cover_and_counts(wconn, canonical_id)
                    repaired += 1
                    removed += 1
                    touched_creators.add(cid)

                for cid in touched_creators:
                    db._refresh_creator_stats(wconn, cid)
                wconn.commit()
            except Exception:
                wconn.rollback()
                raise
    finally:
        db.close_all()

    return {
        "repaired_works": repaired,
        "removed_duplicates": removed,
        "backup_dir": backup_dir,
        "skipped": False,
    }
