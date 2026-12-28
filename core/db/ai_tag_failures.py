# @role: AI 打标失败原因清洗、批量落库与跨库分页查询原语
"""本地 AI 打标失败记录的持久化、清洗与跨分库索引查询（零全表扫描）。"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from .capabilities import load_manifest_capabilities

if TYPE_CHECKING:
    from .database import MediaDatabase

MAX_ERROR_LENGTH = 300
DEFAULT_FAILED_LIMIT = 60
MAX_FAILED_LIMIT = 200

_ERROR_HINTS: tuple[tuple[str, str], ...] = (
    ("filenotfounderror", "文件缺失或已移动"),
    ("media file not found", "文件缺失或已移动"),
    ("unidentifiedimageerror", "图片文件损坏或格式不支持"),
    ("cannot identify image", "图片文件损坏或格式不支持"),
    ("failed to decode video keyframes", "视频解码失败（可能编码异常或文件损坏）"),
    ("decompressionbomberror", "图片分辨率过大触发安全限制"),
    ("timeout_skipped", "推理或解码超时"),
    ("timed out", "推理或解码超时"),
    ("permissionerror", "无权限读取文件"),
    ("oserror", "磁盘读取失败"),
    ("tagger_missing_result", "推理子进程未返回结果"),
    ("out of memory", "显存或内存不足"),
)


def _iter_hub_databases(hub: Any) -> list[tuple[str, Any]]:
    for name in ("all_dbs", "all_databases"):
        fn = getattr(hub, name, None)
        if callable(fn):
            return list(fn())
    return []


def _resolve_is_gallery(db: Any, source: str) -> bool:
    getter = getattr(db, "get_capabilities", None)
    if callable(getter):
        try:
            caps = getter(source or None)
            if caps is not None and hasattr(caps, "work_as_folder"):
                return bool(caps.work_as_folder)
        except Exception:
            pass
    caps_attr = getattr(db, "capabilities", None)
    if caps_attr is not None and hasattr(caps_attr, "work_as_folder"):
        return bool(caps_attr.work_as_folder)
    if source:
        return bool(load_manifest_capabilities(source).work_as_folder)
    return False


def ensure_media_ai_error_schema(conn: Any, *, create_index: bool = False) -> None:
    """幂等补齐 media_ai_state.wd_error / wd_error_at 列（及可选部分索引）。"""
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
    if "wd_error" not in cols:
        conn.execute("ALTER TABLE media_ai_state ADD COLUMN wd_error TEXT NOT NULL DEFAULT ''")
    if "wd_error_at" not in cols:
        conn.execute("ALTER TABLE media_ai_state ADD COLUMN wd_error_at INTEGER NOT NULL DEFAULT 0")
    if create_index:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_ai_state_wd_error "
            "ON media_ai_state(wd_error_at DESC, work_id) WHERE wd_error != ''"
        )


def format_ai_tag_error(raw_error: str) -> str:
    """将原始异常文本清洗为单行中文摘要 + 简短技术原因（<=300 字符）。"""
    clean = " ".join(str(raw_error or "").replace("\r", " ").replace("\n", " ").split())
    if not clean:
        return "未知打标失败原因"
    low = clean.lower()
    hint = ""
    for token, label in _ERROR_HINTS:
        if token in low:
            hint = label
            break
    formatted = f"{hint}（{clean}）" if (hint and not clean.startswith(hint)) else clean
    if len(formatted) > MAX_ERROR_LENGTH:
        return formatted[: MAX_ERROR_LENGTH - 3] + "..."
    return formatted


def record_media_ai_errors_batch(
    db: MediaDatabase,
    error_items: list[dict[str, Any]],
    *,
    now_ts: int | None = None,
    allow_overwrite_done: bool = False,
) -> int:
    """单事务批量写入 WD14 失败原因，绝不覆盖已成功的 wd_done / 模型 / 标签。"""
    rows: list[tuple[int, int, str, int, int]] = []
    ts = int(now_ts) if now_ts is not None else int(time.time())
    for item in error_items or ():
        if not isinstance(item, dict):
            continue
        mid = int(item.get("media_id") or 0)
        wid = int(item.get("work_id") or 0)
        if mid <= 0 or wid <= 0:
            continue
        err = format_ai_tag_error(str(item.get("error") or ""))
        rows.append((mid, wid, err, ts, ts))
    if not rows:
        return 0

    where_clause = "" if allow_overwrite_done else " WHERE media_ai_state.wd_done = 0"
    with db._write_lock:
        conn = db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            conn.executemany(
                "INSERT INTO media_ai_state (media_id, work_id, wd_error, wd_error_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(media_id) DO UPDATE SET "
                "work_id = excluded.work_id, "
                "wd_error = excluded.wd_error, "
                "wd_error_at = excluded.wd_error_at, "
                "updated_at = excluded.updated_at"
                f"{where_clause}",
                rows,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return len(rows)


def count_failed_ai_works_sync(hub: Any) -> int:
    """走部分索引统计跨分库当前存在 WD14 失败记录且未入回收站的作品数。"""
    total = 0
    for _source, db in _iter_hub_databases(hub):
        conn = db._get_conn()
        row = conn.execute(
            "SELECT COUNT(DISTINCT +mas.work_id) FROM media_ai_state mas "
            "JOIN works w ON w.id = mas.work_id "
            "WHERE mas.wd_error != '' AND w.trashed_at = 0 AND w.cover_rel_path != ''"
        ).fetchone()
        total += int(row[0] or 0) if row else 0
    return total


def query_failed_ai_works_sync(
    hub: Any,
    *,
    limit: int = DEFAULT_FAILED_LIMIT,
    offset: int = 0,
    source: str | None = None,
) -> dict[str, Any]:
    """跨分库按作品聚合失败媒体并返回全局倒序分页列表（支持按 source 精准筛选）。"""
    eff_limit = max(1, min(MAX_FAILED_LIMIT, int(limit or DEFAULT_FAILED_LIMIT)))
    eff_offset = max(0, int(offset or 0))
    source_filter = str(source or "").strip().lower()
    all_items: list[dict[str, Any]] = []
    available_sources: list[str] = []

    for db_source, db in _iter_hub_databases(hub):
        norm_source = str(db_source or "").strip().lower()
        conn = db._get_conn()
        if source_filter and norm_source != source_filter:
            has_row = conn.execute(
                "SELECT 1 FROM media_ai_state mas "
                "JOIN works w ON w.id = mas.work_id "
                "WHERE mas.wd_error != '' AND w.trashed_at = 0 AND w.cover_rel_path != '' LIMIT 1"
            ).fetchone()
            if has_row:
                available_sources.append(db_source)
            continue
        is_gallery = _resolve_is_gallery(db, db_source)
        rows = conn.execute(
            "SELECT mas.work_id, mas.media_id, mas.wd_error, mas.wd_error_at, "
            "w.work_id AS work_external_id, w.creator_id, w.title, "
            "w.cover_type, w.cover_width, w.cover_height, "
            "w.cover_rel_path, w.cover_duration_ms, w.media_count, w.has_video, "
            "w.is_favorite, w.published_at, w.crawled_at, "
            "COALESCE(was.rating_level, '') AS rating_level, "
            "COALESCE(NULLIF(c.display_name, ''), c.handle, '') AS creator_name, "
            "COALESCE(c.handle, '') AS creator_handle, "
            "COALESCE(mf.media_index, 0) AS media_index "
            "FROM media_ai_state mas "
            "JOIN works w ON w.id = mas.work_id "
            "LEFT JOIN work_ai_summary was ON was.work_id = w.id "
            "LEFT JOIN creators c ON c.id = w.creator_id "
            "LEFT JOIN media_files mf ON mf.id = mas.media_id "
            "WHERE mas.wd_error != '' AND w.trashed_at = 0 AND w.cover_rel_path != '' "
            "ORDER BY mas.wd_error_at DESC, mas.work_id DESC, mf.media_index ASC, mas.media_id ASC"
        ).fetchall()

        if rows:
            available_sources.append(db_source)
        grouped: dict[int, dict[str, Any]] = {}
        for r in rows:
            wid = int(r["work_id"])
            existing = grouped.get(wid)
            if existing is None:
                grouped[wid] = {
                    "source": db_source,
                    "work_id": wid,
                    "work_external_id": str(r["work_external_id"] or ""),
                    "creator_id": int(r["creator_id"] or 0),
                    "creator_name": str(r["creator_name"] or ""),
                    "creator_handle": str(r["creator_handle"] or ""),
                    "title": str(r["title"] or ""),
                    "cover_rel_path": str(r["cover_rel_path"] or ""),
                    "cover_type": str(r["cover_type"] or "image").strip().lower() or "image",
                    "cover_width": max(0, int(r["cover_width"] or 0)),
                    "cover_height": max(0, int(r["cover_height"] or 0)),
                    "cover_duration_ms": max(0, int(r["cover_duration_ms"] or 0)),
                    "media_count": max(0, int(r["media_count"] or 0)),
                    "has_video": bool(r["has_video"]),
                    "is_favorite": bool(r["is_favorite"]),
                    "rating_level": str(r["rating_level"] or "").strip().lower(),
                    "published_at": int(r["published_at"] or 0),
                    "crawled_at": int(r["crawled_at"] or 0),
                    "media_index": max(0, int(r["media_index"] or 0)),
                    "is_gallery": is_gallery,
                    "failed_media_count": 1,
                    "error_message": str(r["wd_error"] or ""),
                    "failed_at": int(r["wd_error_at"] or 0),
                }
            else:
                existing["failed_media_count"] += 1
        all_items.extend(grouped.values())

    all_items.sort(key=lambda x: (-int(x["failed_at"]), str(x["source"]), -int(x["work_id"])))
    total = len(all_items)
    sliced = all_items[eff_offset : eff_offset + eff_limit]
    return {
        "items": sliced,
        "total": total,
        "limit": eff_limit,
        "offset": eff_offset,
        "has_more": (eff_offset + len(sliced)) < total,
        "available_sources": available_sources,
    }
