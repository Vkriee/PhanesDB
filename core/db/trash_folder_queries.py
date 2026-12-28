# @role: 回收站文件夹批量预览、分页作品与详情重映射查询模块
"""回收站文件夹批量多图预览、分页作品列表与详情路径重映射查询。"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from typing import TYPE_CHECKING, Any, Callable

from .rating_filter import rating_filter_exists_clause
from .trash_folder_fs import _validate_rel_inside_root

if TYPE_CHECKING:
    from .database import MediaDatabase

PREVIEW_WORKS_LIMIT = 6


def compute_remaining_days(expires_at: int, *, now_ts: int | None = None) -> int:
    ts_now = int(now_ts if now_ts is not None else time.time())
    remaining_sec = max(0, int(expires_at or 0) - ts_now)
    return max(0, int(math.ceil(remaining_sec / 86400.0))) if remaining_sec > 0 else 0


def remap_rel_path_to_trash_folder(
    rel_path: str,
    orig_prefix: str,
    trashed_prefix: str,
) -> str | None:
    """将原文件夹相对路径前缀替换为回收站隔离目录前缀；不匹配返回 None。"""
    rel_norm = str(rel_path or "").replace("\\", "/").lstrip("/")
    orig_norm = str(orig_prefix or "").replace("\\", "/").strip("/")
    trashed_norm = str(trashed_prefix or "").replace("\\", "/").strip("/")
    if not rel_norm or not orig_norm or not trashed_norm:
        return None
    if rel_norm == orig_norm:
        return trashed_norm
    if rel_norm.startswith(orig_norm + "/"):
        return trashed_norm + rel_norm[len(orig_norm) :]
    return None


def remap_path_if_exists(
    rel_path: str,
    orig_prefix: str,
    trashed_prefix: str,
    *,
    library_root: str,
    check_fn: Callable[[str], bool] = os.path.isfile,
) -> str | None:
    """校验并重映射路径至回收站隔离目录，仅当重映射目标实际存在时返回绝对路径。"""
    mapped_rel = remap_rel_path_to_trash_folder(rel_path, orig_prefix, trashed_prefix)
    if not mapped_rel or not library_root:
        return None
    try:
        _, full_path = _validate_rel_inside_root(library_root, mapped_rel, reject_trash_dir=False)
    except ValueError:
        return None
    return full_path if check_fn(full_path) else None


def get_trashed_folder_record_for_work(
    conn: sqlite3.Connection,
    work_row_id: int,
    *,
    now_ts: int | None = None,
) -> dict[str, Any] | None:
    """查询随文件夹整体软删（非单删）的作品所属 trash_folders 记录。"""
    row = conn.execute(
        """
        SELECT tf.id AS folder_id,
               tf.display_name,
               tf.folder_rel_path,
               tf.trashed_rel_path,
               tf.trashed_at,
               tf.expires_at
        FROM works w
        JOIN creators c ON c.id = w.creator_id
        JOIN trash_folders tf ON tf.creator_id = c.id
        WHERE w.id = ?
          AND w.trashed_at > 0
          AND c.trashed_at > 0
          AND w.trashed_at = tf.trashed_at
          AND NOT EXISTS (SELECT 1 FROM trash_items ti WHERE ti.work_row_id = w.id)
        LIMIT 1
        """,
        (int(work_row_id),),
    ).fetchone()
    if row is None:
        return None
    expires_at = int(row["expires_at"] or 0)
    return {
        "folder_id": int(row["folder_id"]),
        "display_name": str(row["display_name"] or ""),
        "folder_rel_path": str(row["folder_rel_path"] or ""),
        "trashed_rel_path": str(row["trashed_rel_path"] or ""),
        "trashed_at": int(row["trashed_at"] or 0),
        "expires_at": expires_at,
        "remaining_days": compute_remaining_days(expires_at, now_ts=now_ts),
    }


def attach_folder_previews(
    conn: sqlite3.Connection,
    db: "MediaDatabase",
    folder_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """单库 1 条窗口函数 SQL 批量挂载 <=6 张真实比例 preview_works，并防护青少年模式封面泄露。"""
    if not folder_items:
        return folder_items

    folder_ids = [int(it["id"]) for it in folder_items if int(it.get("id") or 0) > 0]
    if not folder_ids:
        for it in folder_items:
            it["preview_works"] = []
        return folder_items

    folder_src_map = {
        int(it["id"]): str(it.get("source") or "").strip().lower()
        for it in folder_items
        if int(it.get("id") or 0) > 0
    }
    allowed = getattr(db, "_allowed_ratings", None)
    rf_sql = rating_filter_exists_clause(allowed, "w.id")
    rf_and = f"AND {rf_sql}" if rf_sql else ""

    preview_map: dict[int, list[dict[str, Any]]] = {}
    if rf_sql != "1 = 0":
        rows = conn.execute(
            f"""
            SELECT folder_id, id, source, cover_width, cover_height, cover_type, media_count, has_video
            FROM (
                SELECT tf.id AS folder_id,
                       w.id,
                       w.source,
                       w.cover_width,
                       w.cover_height,
                       w.cover_type,
                       w.media_count,
                       w.has_video,
                       ROW_NUMBER() OVER (
                           PARTITION BY tf.id
                           ORDER BY w.published_at DESC, w.id DESC
                       ) AS rn
                FROM trash_folders tf
                JOIN works w
                  ON w.creator_id = tf.creator_id
                 AND w.trashed_at = tf.trashed_at
                 AND NOT EXISTS (SELECT 1 FROM trash_items ti WHERE ti.work_row_id = w.id)
                WHERE tf.id IN (SELECT value FROM json_each(?))
                  {rf_and}
            )
            WHERE rn <= ?
            ORDER BY folder_id ASC, rn ASC
            """,
            (json.dumps(folder_ids), PREVIEW_WORKS_LIMIT),
        ).fetchall()
        for r in rows:
            fid = int(r["folder_id"])
            cw = int(r["cover_width"] or 0)
            ch = int(r["cover_height"] or 0)
            ctype = str(r["cover_type"] or "image")
            has_vid = bool(r["has_video"])
            preview_map.setdefault(fid, []).append(
                {
                    "id": int(r["id"]),
                    "source": str(r["source"] or folder_src_map.get(fid, "")).strip().lower(),
                    "width": cw,
                    "height": ch,
                    "cover_width": cw,
                    "cover_height": ch,
                    "media_type": ctype,
                    "cover_type": ctype,
                    "page_count": int(r["media_count"] or 0),
                    "has_video": has_vid,
                    "is_video": bool(has_vid or ctype == "video"),
                }
            )

    allowed_cover_ids: set[int] = set()
    if allowed is not None and rf_sql != "1 = 0":
        cover_ids = sorted({int(it.get("cover_work_row_id") or 0) for it in folder_items if int(it.get("cover_work_row_id") or 0) > 0})
        if cover_ids:
            c_rows = conn.execute(
                f"""
                SELECT w.id
                FROM works w
                WHERE w.id IN (SELECT value FROM json_each(?))
                  AND {rf_sql}
                """,
                (json.dumps(cover_ids),),
            ).fetchall()
            allowed_cover_ids = {int(r["id"]) for r in c_rows}

    for it in folder_items:
        fid = int(it["id"])
        previews = preview_map.get(fid, [])
        it["preview_works"] = previews
        if allowed is not None:
            orig_cover_id = int(it.get("cover_work_row_id") or 0)
            if orig_cover_id <= 0 or orig_cover_id not in allowed_cover_ids:
                it["cover_work_row_id"] = previews[0]["id"] if previews else None
                it["cover_rel_path"] = ""

    return folder_items


def get_trash_folder_works(
    db: "MediaDatabase",
    folder_id: int,
    *,
    serialize_folder_fn: Callable[..., dict[str, Any]],
    offset: int = 0,
    limit: int = 60,
    now_ts: int | None = None,
) -> dict[str, Any] | None:
    """分页查询单个回收站文件夹内的作品（排除单删作品，严格执行分级过滤）。"""
    conn = db._get_conn()
    frow = conn.execute(
        "SELECT * FROM trash_folders WHERE id = ?",
        (int(folder_id),),
    ).fetchone()
    if frow is None:
        return None

    folder_dict = serialize_folder_fn(frow, now_ts=now_ts)
    attach_folder_previews(conn, db, [folder_dict])

    safe_offset = max(0, int(offset or 0))
    safe_limit = min(200, max(1, int(limit or 60)))

    allowed = getattr(db, "_allowed_ratings", None)
    rf_sql = rating_filter_exists_clause(allowed, "w.id")

    where_clauses = [
        "w.creator_id = ?",
        "w.trashed_at = ?",
        "NOT EXISTS (SELECT 1 FROM trash_items ti WHERE ti.work_row_id = w.id)",
    ]
    params: list[Any] = [int(frow["creator_id"]), int(frow["trashed_at"] or 0)]
    if rf_sql:
        where_clauses.append(rf_sql)
    where_sql = " AND ".join(where_clauses)

    if rf_sql == "1 = 0":
        return {
            "folder": folder_dict,
            "total": 0,
            "offset": safe_offset,
            "limit": safe_limit,
            "has_more": False,
            "items": [],
        }

    total_row = conn.execute(
        f"SELECT COUNT(*) AS cnt FROM works w WHERE {where_sql}",
        params,
    ).fetchone()
    total = int(total_row["cnt"] or 0) if total_row else 0

    rows = conn.execute(
        f"""
        SELECT
            w.id, w.source, w.work_id, w.creator_id,
            w.title, w.content_text,
            w.is_favorite, w.favorited_at, w.published_at, w.crawled_at,
            w.media_count, w.has_video,
            CASE
                WHEN w.extra_metadata_json != '{{}}'
                 AND COALESCE(json_extract(w.extra_metadata_json, '$.audio.rel_path'), '') != ''
                THEN 1 ELSE 0
            END AS has_audio,
            w.cover_rel_path, w.cover_type,
            w.cover_width, w.cover_height, w.cover_duration_ms,
            w.tags_json,
            w.author_handle, w.author_name,
            w.like_count, w.retweet_count, w.view_count,
            w.trashed_at,
            c.handle AS creator_handle, c.display_name AS creator_name,
            COALESCE(was.rating_level, '') AS rating_level
        FROM works w
        JOIN creators c ON c.id = w.creator_id
        LEFT JOIN work_ai_summary was ON was.work_id = w.id
        WHERE {where_sql}
        ORDER BY w.published_at DESC, w.id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, safe_limit, safe_offset],
    ).fetchall()

    items: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        is_fav = bool(d.get("is_favorite"))
        content_text = str(d.get("content_text") or "")
        d["source"] = str(d.get("source") or folder_dict["source"]).strip().lower()
        d["is_favorite"] = is_fav
        d["is_favorited"] = is_fav
        d["caption"] = content_text
        d["has_audio"] = bool(d.get("has_audio"))
        d["has_video"] = bool(d.get("has_video"))
        d["media_count"] = int(d.get("media_count") or 0)
        d["cover_width"] = int(d.get("cover_width") or 0)
        d["cover_height"] = int(d.get("cover_height") or 0)
        d["cover_duration_ms"] = int(d.get("cover_duration_ms") or 0)
        d["like_count"] = int(d.get("like_count") or 0)
        d["retweet_count"] = int(d.get("retweet_count") or 0)
        d["view_count"] = int(d.get("view_count") or 0)
        d["published_at"] = int(d.get("published_at") or 0)
        d["favorited_at"] = int(d.get("favorited_at") or 0)
        d["crawled_at"] = int(d.get("crawled_at") or 0)
        d["trashed_at"] = int(d.get("trashed_at") or 0)
        raw_tj = d.pop("tags_json", "[]")
        if raw_tj and raw_tj != "[]":
            try:
                d["tags"] = json.loads(raw_tj)
            except Exception:
                d["tags"] = []
        else:
            d["tags"] = []
        items.append(d)

    return {
        "folder": folder_dict,
        "total": total,
        "offset": safe_offset,
        "limit": safe_limit,
        "has_more": safe_offset + len(items) < total,
        "items": items,
    }
