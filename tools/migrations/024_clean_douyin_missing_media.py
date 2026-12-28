"""
迁移 024：清理抖音分库 (`plugins/douyin/data/douyin.db`) 中的假入库记录。

背景：
旧版抖音爬虫在解析接口响应后立即发射 `works_batch`，导致视频/图片尚未落盘或下载失败时
数据库内已残留大量磁盘不存在（或大小为 0）的 `media_files` 与空 `works`。

处理范围：
1. 依据抖音插件当前生效媒体库根目录，检查 `douyin.db` 中全部 `media_files` 的真实落盘状态；
2. 存在待清理项时，先调用 `create_migration_backup()` 备份至 `data/migration_backups/`（7 天健康运行后自动清理）；
3. 单事务内：
   - 删除磁盘不存在或大小为 0 的 `media_files` 记录；
   - 修正磁盘实际存在但 `file_size` 过期的 `media_files` 字节数；
   - 删除已无任何有效 `media_files` 的空 `works` 及对应 `works_fts` / `works_fts_short` / `work_tags`；
   - 清理 `works.extra_metadata_json.audio` 中指向不存在磁盘文件的无效伴随音频引用；
   - 重算受影响 `works` 的封面与统计字段，以及全部 `creators` 的汇总统计；
4. 若产生变更，删除过期的 `data/bootstrap_snapshot.json` 以便下次启动重建准确快照；
5. 严格幂等：无待清理记录时直接跳过，不产生多余备份。
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any, Callable


def _resolve_douyin_library_root(project_root: str) -> str:
    from core.plugin_sdk import load_plugin_config, resolve_plugin_library_path

    plugin_dir = os.path.join(project_root, "plugins", "douyin")
    cfg = load_plugin_config(plugin_dir) if os.path.isdir(plugin_dir) else {}
    return resolve_plugin_library_path(
        plugin_dir,
        cfg,
        default_rel="PhanesDBDB/douyin",
        project_root=project_root,
    )


def _disk_file_size(library_root: str, rel_path: str) -> int:
    rel = str(rel_path or "").replace("\\", "/").strip("/")
    if not library_root or not rel:
        return 0
    full_path = os.path.join(library_root, rel.replace("/", os.sep))
    try:
        if os.path.isfile(full_path):
            sz = int(os.path.getsize(full_path))
            return sz if sz > 0 else 0
    except OSError:
        return 0
    return 0


def _refresh_work_cover(conn: sqlite3.Connection, work_row_id: int) -> None:
    medias = conn.execute(
        """
        SELECT rel_path, media_type, width, height, duration_ms, file_size
        FROM media_files
        WHERE work_id = ?
        ORDER BY media_index ASC
        """,
        (work_row_id,),
    ).fetchall()
    if not medias:
        return
    first = medias[0]
    has_video = 1 if any(m["media_type"] == "video" for m in medias) else 0
    best_video_dur = 0
    for m in medias:
        if int(m["duration_ms"] or 0) > best_video_dur:
            best_video_dur = int(m["duration_ms"] or 0)
    conn.execute(
        """
        UPDATE works
        SET media_count = ?,
            has_video = ?,
            cover_rel_path = ?,
            cover_type = ?,
            cover_width = ?,
            cover_height = ?,
            cover_duration_ms = ?,
            cover_file_size = ?
        WHERE id = ?
        """,
        (
            len(medias),
            has_video,
            first["rel_path"],
            first["media_type"],
            first["width"] if int(first["width"] or 0) > 0 else 1000,
            first["height"] if int(first["height"] or 0) > 0 else 1000,
            best_video_dur,
            int(first["file_size"] or 0),
            work_row_id,
        ),
    )


def _compute_creator_stats(conn: sqlite3.Connection, creator_id: int) -> tuple[int, int, int, int, int]:
    row = conn.execute(
        """
        SELECT
            COUNT(DISTINCT w.id) AS work_cnt,
            COUNT(mf.id) AS media_cnt,
            COALESCE(SUM(CASE WHEN mf.id IS NOT NULL AND mf.media_type != 'video' THEN 1 ELSE 0 END), 0) AS photo_cnt,
            COALESCE(SUM(CASE WHEN mf.id IS NOT NULL AND mf.media_type = 'video' THEN 1 ELSE 0 END), 0) AS video_cnt,
            COALESCE(SUM(mf.file_size), 0) AS total_bytes
        FROM works w
        LEFT JOIN media_files mf ON mf.work_id = w.id
        WHERE w.creator_id = ?
        """,
        (creator_id,),
    ).fetchone()
    return (
        int(row["work_cnt"] or 0),
        int(row["media_cnt"] or 0),
        int(row["photo_cnt"] or 0),
        int(row["video_cnt"] or 0),
        int(row["total_bytes"] or 0),
    )


def _inspect_douyin_db(
    db_path: str,
    library_root: str,
) -> dict[str, Any]:
    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        if not {"creators", "works", "media_files"}.issubset(tables):
            return {"needs_work": False}

        media_rows = conn.execute(
            """
            SELECT mf.id, mf.work_id, mf.rel_path, mf.file_size
            FROM media_files mf
            JOIN works w ON w.id = mf.work_id
            WHERE w.source = 'douyin'
            """
        ).fetchall()

        missing_media_ids: list[int] = []
        size_fixes: list[tuple[int, int, int]] = []  # (actual_size, media_id, work_id)
        remaining_media_counts: dict[int, int] = {}
        touched_work_ids: set[int] = set()

        for mr in media_rows:
            mid = int(mr["id"])
            wid = int(mr["work_id"])
            actual_sz = _disk_file_size(library_root, str(mr["rel_path"] or ""))
            if actual_sz <= 0:
                missing_media_ids.append(mid)
                touched_work_ids.add(wid)
            else:
                remaining_media_counts[wid] = remaining_media_counts.get(wid, 0) + 1
                if int(mr["file_size"] or 0) != actual_sz:
                    size_fixes.append((actual_sz, mid, wid))
                    touched_work_ids.add(wid)

        work_rows = conn.execute(
            "SELECT id, extra_metadata_json FROM works WHERE source = 'douyin'"
        ).fetchall()
        empty_work_ids: list[int] = []
        stale_audio_updates: list[tuple[str, int]] = []

        for wr in work_rows:
            wid = int(wr["id"])
            if remaining_media_counts.get(wid, 0) <= 0:
                empty_work_ids.append(wid)
                continue
            raw_extra = str(wr["extra_metadata_json"] or "").strip()
            if not raw_extra or raw_extra == "{}":
                continue
            try:
                extra = json.loads(raw_extra)
            except Exception:
                continue
            if not isinstance(extra, dict):
                continue
            audio = extra.get("audio")
            if isinstance(audio, dict):
                a_rel = str(audio.get("rel_path") or "").strip()
                if a_rel and _disk_file_size(library_root, a_rel) <= 0:
                    extra.pop("audio", None)
                    stale_audio_updates.append((json.dumps(extra, ensure_ascii=False), wid))

        creator_drift = False
        if not missing_media_ids and not empty_work_ids and not size_fixes and not stale_audio_updates:
            c_rows = conn.execute(
                """
                SELECT id, work_count, media_count, photo_count, video_count, total_bytes
                FROM creators
                WHERE source = 'douyin'
                """
            ).fetchall()
            for cr in c_rows:
                actual_stats = _compute_creator_stats(conn, int(cr["id"]))
                cached_stats = (
                    int(cr["work_count"] or 0),
                    int(cr["media_count"] or 0),
                    int(cr["photo_count"] or 0),
                    int(cr["video_count"] or 0),
                    int(cr["total_bytes"] or 0),
                )
                if actual_stats != cached_stats:
                    creator_drift = True
                    break

        needs_work = bool(
            missing_media_ids or empty_work_ids or size_fixes or stale_audio_updates or creator_drift
        )
        return {
            "needs_work": needs_work,
            "tables": tables,
            "missing_media_ids": missing_media_ids,
            "size_fixes": size_fixes,
            "empty_work_ids": empty_work_ids,
            "stale_audio_updates": stale_audio_updates,
            "touched_work_ids": touched_work_ids - set(empty_work_ids),
        }
    finally:
        conn.close()


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    db_path = os.path.join(root, "plugins", "douyin", "data", "douyin.db")
    if not os.path.isfile(db_path):
        return {
            "removed_media_files": 0,
            "removed_works": 0,
            "cleared_audios": 0,
            "fixed_sizes": 0,
            "refreshed_creators": 0,
            "backup_dir": None,
            "skipped": True,
        }

    library_root = _resolve_douyin_library_root(root)
    plan = _inspect_douyin_db(db_path, library_root)
    if not plan.get("needs_work"):
        return {
            "removed_media_files": 0,
            "removed_works": 0,
            "cleared_audios": 0,
            "fixed_sizes": 0,
            "refreshed_creators": 0,
            "backup_dir": None,
            "skipped": True,
        }

    from tools.migrations.runner import create_migration_backup

    backup_targets = [
        p for p in (db_path, f"{db_path}-wal", f"{db_path}-shm") if os.path.isfile(p)
    ]
    backup_dir = create_migration_backup(
        root,
        "024_clean_douyin_missing_media",
        backup_targets,
    )

    tables: set[str] = plan["tables"]
    missing_media_ids: list[int] = plan["missing_media_ids"]
    size_fixes: list[tuple[int, int, int]] = plan["size_fixes"]
    empty_work_ids: list[int] = plan["empty_work_ids"]
    stale_audio_updates: list[tuple[str, int]] = plan["stale_audio_updates"]
    touched_work_ids: set[int] = plan["touched_work_ids"]

    refreshed_creators = 0
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("BEGIN IMMEDIATE;")
        try:
            if missing_media_ids:
                conn.executemany(
                    "DELETE FROM media_files WHERE id = ?",
                    [(mid,) for mid in missing_media_ids],
                )
            if size_fixes:
                conn.executemany(
                    "UPDATE media_files SET file_size = ? WHERE id = ?",
                    [(sz, mid) for sz, mid, _ in size_fixes],
                )
            if empty_work_ids:
                if "works_fts" in tables:
                    conn.executemany(
                        "DELETE FROM works_fts WHERE rowid = ?",
                        [(wid,) for wid in empty_work_ids],
                    )
                if "works_fts_short" in tables:
                    conn.executemany(
                        "DELETE FROM works_fts_short WHERE rowid = ?",
                        [(wid,) for wid in empty_work_ids],
                    )
                if "work_tags" in tables:
                    conn.executemany(
                        "DELETE FROM work_tags WHERE work_id = ?",
                        [(wid,) for wid in empty_work_ids],
                    )
                conn.executemany(
                    "DELETE FROM works WHERE id = ?",
                    [(wid,) for wid in empty_work_ids],
                )
            if stale_audio_updates:
                conn.executemany(
                    "UPDATE works SET extra_metadata_json = ? WHERE id = ?",
                    stale_audio_updates,
                )
            for wid in touched_work_ids:
                _refresh_work_cover(conn, wid)

            creator_rows = conn.execute(
                "SELECT id FROM creators WHERE source = 'douyin'"
            ).fetchall()
            for cr in creator_rows:
                cid = int(cr["id"])
                work_cnt, media_cnt, photo_cnt, video_cnt, total_bytes = _compute_creator_stats(
                    conn, cid
                )
                conn.execute(
                    """
                    UPDATE creators
                    SET work_count = ?,
                        media_count = ?,
                        photo_count = ?,
                        video_count = ?,
                        total_bytes = ?
                    WHERE id = ?
                    """,
                    (work_cnt, media_cnt, photo_cnt, video_cnt, total_bytes, cid),
                )
                refreshed_creators += 1

            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()

    snapshot_path = os.path.join(root, "data", "bootstrap_snapshot.json")
    if os.path.isfile(snapshot_path):
        try:
            os.remove(snapshot_path)
        except OSError:
            pass

    if progress_cb:
        progress_cb(
            f"已清理抖音分库假入库记录：删除缺失媒体 {len(missing_media_ids)} 条、"
            f"空作品 {len(empty_work_ids)} 条、无效伴随音频 {len(stale_audio_updates)} 条，"
            f"修正字节数 {len(size_fixes)} 条，重算 {refreshed_creators} 个创作者/收藏夹统计。"
        )

    return {
        "removed_media_files": len(missing_media_ids),
        "removed_works": len(empty_work_ids),
        "cleared_audios": len(stale_audio_updates),
        "fixed_sizes": len(size_fixes),
        "refreshed_creators": refreshed_creators,
        "backup_dir": backup_dir,
        "skipped": False,
    }
