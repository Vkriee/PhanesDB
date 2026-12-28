"""共享画师聚合统计刷新、v16 预存时间列升级与批量回填工具。"""

from __future__ import annotations

import sqlite3
from typing import Any

CREATOR_LATEST_TS_COLUMNS: tuple[tuple[str, str], ...] = (
    ("latest_published_at", "INTEGER NOT NULL DEFAULT 0"),
    ("latest_crawled_at", "INTEGER NOT NULL DEFAULT 0"),
)

_REFRESH_CREATOR_STATS_SQL = """
SELECT
    COUNT(DISTINCT w.id),
    COUNT(mf.id),
    COALESCE(SUM(CASE WHEN mf.id IS NOT NULL AND mf.media_type != 'video' THEN 1 ELSE 0 END), 0),
    COALESCE(SUM(CASE WHEN mf.media_type = 'video' THEN 1 ELSE 0 END), 0),
    COALESCE(SUM(mf.file_size), 0),
    COALESCE(MAX(w.published_at), 0),
    COALESCE(MAX(w.crawled_at), 0)
FROM works w
LEFT JOIN media_files mf ON mf.work_id = w.id
WHERE w.creator_id = ? AND w.trashed_at = 0
"""

_UPDATE_CREATOR_STATS_SQL = """
UPDATE creators
SET work_count = ?,
    media_count = ?,
    photo_count = ?,
    video_count = ?,
    total_bytes = ?,
    latest_published_at = ?,
    latest_crawled_at = ?
WHERE id = ?
"""

_BACKFILL_LATEST_TIMESTAMPS_SQL = """
UPDATE creators
SET latest_published_at = COALESCE(
        (SELECT MAX(w.published_at) FROM works w WHERE w.creator_id = creators.id AND w.trashed_at = 0),
        0
    ),
    latest_crawled_at = COALESCE(
        (SELECT MAX(w.crawled_at) FROM works w WHERE w.creator_id = creators.id AND w.trashed_at = 0),
        0
    )
"""


def refresh_creator_stats(conn: sqlite3.Connection | Any, creator_id: int) -> None:
    """按活跃作品（trashed_at = 0）重算单个画师的作品/媒体/字节数及最新时间预存列。"""
    stats = conn.execute(_REFRESH_CREATOR_STATS_SQL, (creator_id,)).fetchone()
    if stats is None:
        return
    conn.execute(
        _UPDATE_CREATOR_STATS_SQL,
        (
            int(stats[0] or 0),
            int(stats[1] or 0),
            int(stats[2] or 0),
            int(stats[3] or 0),
            int(stats[4] or 0),
            int(stats[5] or 0),
            int(stats[6] or 0),
            creator_id,
        ),
    )


def ensure_creator_latest_ts_columns(conn: sqlite3.Connection | Any) -> bool:
    """确保 creators 表存在 latest_published_at / latest_crawled_at 列，有新增返回 True。"""
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(creators)").fetchall()}
    added = False
    for col_name, col_ddl in CREATOR_LATEST_TS_COLUMNS:
        if col_name not in cols:
            conn.execute(f"ALTER TABLE creators ADD COLUMN {col_name} {col_ddl}")
            added = True
    return added


def backfill_creators_latest_timestamps(conn: sqlite3.Connection | Any) -> None:
    """批量从活跃作品回填全部画师的 latest_published_at / latest_crawled_at。"""
    conn.execute(_BACKFILL_LATEST_TIMESTAMPS_SQL)
