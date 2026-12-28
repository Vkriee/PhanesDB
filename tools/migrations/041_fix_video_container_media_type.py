"""迁移041：幂等修复视频容器扩展名（如 Twitter animated_gif .mp4）被误标为非 video 的历史脏数据。

纯数据修复，不变更 PRAGMA user_version（保持 Schema v15）。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Callable, Iterable

from core.media_probe import _VIDEO_EXTS

MIGRATION_ID = "041_fix_video_container_media_type"
_SORTED_VIDEO_EXTS = tuple(sorted(ext.lower() for ext in _VIDEO_EXTS))
_ID_CHUNK_SIZE = 500


def _video_ext_clause(col: str) -> tuple[str, tuple[str, ...]]:
    """严格从 core.media_probe._VIDEO_EXTS 派生大小写不敏感的视频后缀 SQL 条件。"""
    preds = " OR ".join(f"LOWER({col}) LIKE ?" for _ in _SORTED_VIDEO_EXTS)
    params = tuple(f"%{ext}" for ext in _SORTED_VIDEO_EXTS)
    return f"({preds})", params


def _chunks(items: list[int], size: int = _ID_CHUNK_SIZE) -> Iterable[list[int]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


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
    """只读预检：检查是否存在视频容器 media_type/cover_type 错配或 has_video 漏标。"""
    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "works" not in tables or "media_files" not in tables:
            return False

        mf_ext_sql, mf_ext_params = _video_ext_clause("rel_path")
        if conn.execute(
            f"SELECT 1 FROM media_files WHERE media_type != 'video' AND {mf_ext_sql} LIMIT 1",
            mf_ext_params,
        ).fetchone() is not None:
            return True

        w_ext_sql, w_ext_params = _video_ext_clause("cover_rel_path")
        if conn.execute(
            f"SELECT 1 FROM works WHERE cover_type != 'video' AND {w_ext_sql} LIMIT 1",
            w_ext_params,
        ).fetchone() is not None:
            return True

        has_missing_flag = conn.execute(
            """
            SELECT 1 FROM works w
            WHERE w.has_video = 0
              AND EXISTS (
                  SELECT 1 FROM media_files mf
                  WHERE mf.work_id = w.id AND mf.media_type = 'video'
              )
            LIMIT 1
            """
        ).fetchone()
        return has_missing_flag is not None
    finally:
        conn.close()


def migrate_db(
    db_path: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """在单事务内幂等修复单个数据库的视频容器 media_type 及关联作品/创作者统计。"""
    label = os.path.basename(db_path)
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA foreign_keys = ON;")

        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "works" not in tables or "media_files" not in tables:
            return {
                "db": label,
                "skipped": True,
                "updated_media_files": 0,
                "updated_works": 0,
                "updated_creators": 0,
            }

        mf_ext_sql, mf_ext_params = _video_ext_clause("rel_path")
        w_ext_sql, w_ext_params = _video_ext_clause("cover_rel_path")

        affected_work_ids: set[int] = set()
        affected_creator_ids: set[int] = set()
        updated_media_files = 0
        updated_works = 0
        updated_creators = 0

        try:
            for (wid,) in conn.execute(
                f"SELECT DISTINCT work_id FROM media_files WHERE media_type != 'video' AND {mf_ext_sql}",
                mf_ext_params,
            ).fetchall():
                affected_work_ids.add(int(wid))

            for (wid,) in conn.execute(
                f"SELECT id FROM works WHERE cover_type != 'video' AND {w_ext_sql}",
                w_ext_params,
            ).fetchall():
                affected_work_ids.add(int(wid))

            for (wid,) in conn.execute(
                """
                SELECT w.id FROM works w
                WHERE w.has_video = 0
                  AND EXISTS (
                      SELECT 1 FROM media_files mf
                      WHERE mf.work_id = w.id AND mf.media_type = 'video'
                  )
                """
            ).fetchall():
                affected_work_ids.add(int(wid))

            if not affected_work_ids:
                return {
                    "db": label,
                    "skipped": True,
                    "updated_media_files": 0,
                    "updated_works": 0,
                    "updated_creators": 0,
                }

            if progress_cb:
                progress_cb(
                    f"[{label}] 正在修复 {len(affected_work_ids)} 个作品的视频容器 media_type..."
                )

            sorted_work_ids = sorted(affected_work_ids)
            for chunk in _chunks(sorted_work_ids):
                placeholders = ",".join("?" for _ in chunk)
                for (cid,) in conn.execute(
                    f"SELECT DISTINCT creator_id FROM works WHERE id IN ({placeholders})",
                    chunk,
                ).fetchall():
                    affected_creator_ids.add(int(cid))

            cur = conn.execute(
                f"UPDATE media_files SET media_type = 'video' WHERE media_type != 'video' AND {mf_ext_sql}",
                mf_ext_params,
            )
            updated_media_files = max(0, int(cur.rowcount or 0))

            media_by_work: dict[int, list[tuple[str, int]]] = {}
            for chunk in _chunks(sorted_work_ids):
                placeholders = ",".join("?" for _ in chunk)
                for wid, mtype, dur_ms in conn.execute(
                    f"""
                    SELECT work_id, media_type, duration_ms
                    FROM media_files
                    WHERE work_id IN ({placeholders})
                    ORDER BY work_id ASC, media_index ASC
                    """,
                    chunk,
                ).fetchall():
                    media_by_work.setdefault(int(wid), []).append(
                        (str(mtype or ""), int(dur_ms or 0))
                    )

            work_updates: list[tuple[int, str, int, int]] = []
            orphan_work_ids: list[int] = []
            for wid in sorted_work_ids:
                medias = media_by_work.get(wid)
                if not medias:
                    orphan_work_ids.append(wid)
                    continue
                first_media_type = medias[0][0]
                has_video = 1 if any(m[0] == "video" for m in medias) else 0
                best_video_dur = 0
                for _, dur in medias:
                    if dur > best_video_dur:
                        best_video_dur = dur
                work_updates.append((has_video, first_media_type, best_video_dur, wid))

            if work_updates:
                w_cur = conn.executemany(
                    """
                    UPDATE works
                    SET has_video = ?, cover_type = ?, cover_duration_ms = ?
                    WHERE id = ?
                    """,
                    work_updates,
                )
                updated_works += max(0, int(w_cur.rowcount or 0))

            for wid in orphan_work_ids:
                o_cur = conn.execute(
                    f"""
                    UPDATE works
                    SET cover_type = 'video', has_video = 1
                    WHERE id = ? AND cover_type != 'video' AND {w_ext_sql}
                    """,
                    (wid, *w_ext_params),
                )
                updated_works += max(0, int(o_cur.rowcount or 0))

            if "creators" in tables and affected_creator_ids:
                sorted_creator_ids = sorted(affected_creator_ids)
                creator_stats: dict[int, tuple[int, int]] = {
                    cid: (0, 0) for cid in sorted_creator_ids
                }
                for chunk in _chunks(sorted_creator_ids):
                    placeholders = ",".join("?" for _ in chunk)
                    for cid, photo_cnt, video_cnt in conn.execute(
                        f"""
                        SELECT
                            w.creator_id,
                            COALESCE(SUM(CASE WHEN mf.media_type != 'video' THEN 1 ELSE 0 END), 0) AS photo_cnt,
                            COALESCE(SUM(CASE WHEN mf.media_type = 'video' THEN 1 ELSE 0 END), 0) AS video_cnt
                        FROM works w
                        LEFT JOIN media_files mf ON mf.work_id = w.id
                        WHERE w.creator_id IN ({placeholders}) AND w.trashed_at = 0
                        GROUP BY w.creator_id
                        """,
                        chunk,
                    ).fetchall():
                        creator_stats[int(cid)] = (int(photo_cnt or 0), int(video_cnt or 0))

                c_cur = conn.executemany(
                    "UPDATE creators SET photo_count = ?, video_count = ? WHERE id = ?",
                    [
                        (photo_cnt, video_cnt, cid)
                        for cid, (photo_cnt, video_cnt) in sorted(creator_stats.items())
                    ],
                )
                updated_creators = max(0, int(c_cur.rowcount or 0))

            changed = bool(updated_media_files or updated_works or updated_creators)
            if changed:
                conn.execute("PRAGMA optimize;")
                conn.commit()
            return {
                "db": label,
                "skipped": not changed,
                "updated_media_files": updated_media_files,
                "updated_works": updated_works,
                "updated_creators": updated_creators,
            }
        except Exception:
            conn.rollback()
            raise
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
            progress_cb("各数据库均无视频容器 media_type 错配数据，跳过迁移。")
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
