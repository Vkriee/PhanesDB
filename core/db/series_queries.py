# @role: 跨图集多话系列只读查询、展平章节投影与基础公共辅助
"""跨图集多话系列只读查询与章节展平辅助模块（由 core/db/series_ops.py 复导出）。"""

from __future__ import annotations

import itertools
import re
import sqlite3
import time
from typing import TYPE_CHECKING, Any

from .rating_filter import rating_filter_exists_clause

if TYPE_CHECKING:
    from .database import MediaDatabase

_CHAPTER_PREFIX_RE = re.compile(r"^(\d+)(?:[_\-\s]+(.*))?$")


def _now_ts() -> int:
    return int(time.time())


def _norm_pair(a: int, b: int) -> tuple[int, int]:
    ia, ib = int(a), int(b)
    return (ia, ib) if ia < ib else (ib, ia)


def _clean_title(title: str | None) -> str:
    return str(title or "").strip()[:120]


def _normalize_rel(raw: str | None) -> str:
    return str(raw or "").replace("\\", "/").strip("/")


def _parse_chapter_dir_title(dir_name: str) -> str:
    clean = dir_name.strip()
    m = _CHAPTER_PREFIX_RE.match(clean)
    if m:
        rest = (m.group(2) or "").strip()
        if rest:
            return rest
    return clean or "未命名章节"


def _chapter_natural_order(dir_name: str) -> tuple[int, int, str]:
    clean = dir_name.strip()
    m = _CHAPTER_PREFIX_RE.match(clean)
    if m:
        return (0, int(m.group(1)), clean.lower())
    return (1, 0, clean.lower())


def _insert_exclusions(
    conn: sqlite3.Connection,
    creator_id: int,
    pairs: list[tuple[int, int]],
    reason: str,
    now_ts: int,
) -> int:
    rows = []
    seen: set[tuple[int, int]] = set()
    for a, b in pairs:
        if a == b:
            continue
        pa, pb = _norm_pair(a, b)
        if (pa, pb) in seen:
            continue
        seen.add((pa, pb))
        rows.append((int(creator_id), pa, pb, reason, now_ts))
    if not rows:
        return 0
    conn.executemany(
        """
        INSERT OR IGNORE INTO work_series_exclusions
            (creator_id, work_id_a, work_id_b, reason, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        rows,
    )
    return len(rows)


def _extract_sub_chapter_dir(rel_path: str, creator_prefix_lower: str, creator_prefix_len: int) -> str:
    norm = _normalize_rel(rel_path)
    if not norm:
        return ""
    if creator_prefix_lower:
        if norm.lower().startswith(f"{creator_prefix_lower}/"):
            rest = [p for p in norm[creator_prefix_len + 1 :].split("/") if p]
            return "/".join(rest[1:-1]) if len(rest) >= 3 else ""
    parts = [p for p in norm.split("/") if p]
    return "/".join(parts[1:-1]) if len(parts) >= 3 else ""


def _expand_work_chapters(
    work_detail: dict[str, Any],
    member_index: int,
    chapter_label: str,
) -> list[dict[str, Any]]:
    """将单个成员图集展平为一级章节列表（单话图集=1章，内部多子目录图集按序展开）。"""
    work_row_id = int(work_detail["id"])
    work_title = str(work_detail.get("title") or "").strip() or f"第 {member_index + 1} 话"
    source_url = str(work_detail.get("source_url") or "")
    full_folder_path = str(work_detail.get("full_folder_path") or "")
    medias = list(work_detail.get("media_files") or [])
    extra = work_detail.get("extra_metadata") if isinstance(work_detail.get("extra_metadata"), dict) else {}
    raw_chapters = extra.get("chapters") if isinstance(extra.get("chapters"), list) else []

    creator_prefix = _normalize_rel(work_detail.get("creator_folder_rel_path"))
    creator_prefix_lower = creator_prefix.lower()
    creator_prefix_len = len(creator_prefix)

    grouped: dict[str, list[dict[str, Any]]] = {}
    for mf in medias:
        sub_dir = _extract_sub_chapter_dir(
            str(mf.get("rel_path") or ""),
            creator_prefix_lower,
            creator_prefix_len,
        )
        if sub_dir:
            grouped.setdefault(sub_dir, []).append(mf)

    # 仅当识别到内部子目录章节（或 extra_metadata.chapters 显式声明多章）时展开子章
    if len(grouped) >= 2 or (len(grouped) == 1 and len(raw_chapters) >= 1):
        meta_by_dir: dict[str, dict[str, Any]] = {}
        for rc in raw_chapters:
            if isinstance(rc, dict) and rc.get("dir_name"):
                meta_by_dir[str(rc["dir_name"]).strip().lower()] = rc

        entries: list[tuple[tuple[int, int, int, str, int], dict[str, Any]]] = []
        for sub_dir, sub_medias in grouped.items():
            meta = meta_by_dir.get(sub_dir.lower()) or {}
            meta_idx = meta.get("index")
            has_meta_idx = isinstance(meta_idx, int)
            nat = _chapter_natural_order(sub_dir)
            first_idx = int(sub_medias[0].get("media_index") or 0) if sub_medias else 0
            sort_key = (
                0 if has_meta_idx else 1,
                int(meta_idx) if has_meta_idx else 0,
                nat[0],
                f"{nat[1]:08d}:{nat[2]}",
                first_idx,
            )
            sub_title = str(meta.get("title") or "").strip() or _parse_chapter_dir_title(sub_dir)
            total_bytes = sum(int(m.get("file_size") or 0) for m in sub_medias)
            entries.append(
                (
                    sort_key,
                    {
                        "key": f"w{work_row_id}::{sub_dir}",
                        "work_row_id": work_row_id,
                        "work_id": str(work_detail.get("work_id") or ""),
                        "member_index": member_index,
                        "work_title": work_title,
                        "title": sub_title,
                        "dir_name": sub_dir,
                        "photo_id": str(meta.get("photo_id") or "") or None,
                        "completed": meta.get("completed"),
                        "page_count": len(sub_medias),
                        "total_bytes": total_bytes,
                        "cover_media": sub_medias[0] if sub_medias else None,
                        "media_files": sub_medias,
                        "source_url": source_url,
                        "full_folder_path": full_folder_path,
                    },
                )
            )
        entries.sort(key=lambda item: item[0])
        return [item[1] for item in entries]

    total_bytes = sum(int(m.get("file_size") or 0) for m in medias)
    return [
        {
            "key": f"w{work_row_id}::single",
            "work_row_id": work_row_id,
            "work_id": str(work_detail.get("work_id") or ""),
            "member_index": member_index,
            "work_title": work_title,
            "title": chapter_label.strip() or work_title,
            "dir_name": "",
            "photo_id": None,
            "completed": True,
            "page_count": len(medias),
            "total_bytes": total_bytes,
            "cover_media": medias[0] if medias else None,
            "media_files": medias,
            "source_url": source_url,
            "full_folder_path": full_folder_path,
        }
    ]


def has_any_series(db: MediaDatabase) -> bool:
    conn = db._get_conn()
    return conn.execute("SELECT 1 FROM work_series LIMIT 1").fetchone() is not None


def get_series_work_ids(db: MediaDatabase, series_id: int) -> list[int]:
    conn = db._get_conn()
    rf_clause = rating_filter_exists_clause(getattr(db, "_allowed_ratings", None), "w.id")
    rf_sql = f" AND {rf_clause}" if rf_clause else ""
    rows = conn.execute(
        f"""
        SELECT wsi.work_id
        FROM work_series_items wsi
        JOIN works w ON w.id = wsi.work_id
        WHERE wsi.series_id = ? AND w.trashed_at = 0{rf_sql}
        ORDER BY wsi.sort_order ASC, wsi.work_id ASC
        """,
        (int(series_id),),
    ).fetchall()
    return [int(r[0]) for r in rows]


def get_work_series_info(db: MediaDatabase, work_row_id: int) -> dict[str, Any] | None:
    conn = db._get_conn()
    rf_clause = rating_filter_exists_clause(getattr(db, "_allowed_ratings", None), "w2.id")
    rf_sql = f" AND {rf_clause}" if rf_clause else ""
    row = conn.execute(
        f"""
        SELECT ws.id, ws.source, ws.creator_id, ws.title, ws.origin, ws.is_locked,
               wsi.sort_order, wsi.chapter_label,
               (SELECT COUNT(*) FROM work_series_items x
                JOIN works w2 ON w2.id = x.work_id
                WHERE x.series_id = ws.id AND w2.trashed_at = 0{rf_sql}) AS work_count
        FROM work_series_items wsi
        JOIN work_series ws ON ws.id = wsi.series_id
        WHERE wsi.work_id = ?
        """,
        (int(work_row_id),),
    ).fetchone()
    if row is None:
        return None
    return {
        "series_id": int(row["id"]),
        "source": str(row["source"]),
        "creator_id": int(row["creator_id"]),
        "title": str(row["title"] or ""),
        "origin": str(row["origin"] or "llm"),
        "is_locked": int(row["is_locked"] or 0),
        "sort_order": int(row["sort_order"] or 0),
        "chapter_label": str(row["chapter_label"] or ""),
        "work_count": int(row["work_count"] or 0),
    }


def list_folder_series_summary(db: MediaDatabase, creator_id: int) -> list[dict[str, Any]]:
    conn = db._get_conn()
    s_rows = conn.execute(
        """
        SELECT id, source, creator_id, title, origin, is_locked, created_at, updated_at
        FROM work_series
        WHERE creator_id = ?
        ORDER BY updated_at DESC, id DESC
        """,
        (int(creator_id),),
    ).fetchall()
    if not s_rows:
        return []
    s_ids = [int(r["id"]) for r in s_rows]
    ph = ",".join("?" for _ in s_ids)
    allowed = getattr(db, "_allowed_ratings", None)
    rf_clause = rating_filter_exists_clause(allowed, "w.id")
    rf_sql = f" AND {rf_clause}" if rf_clause else ""
    i_rows = conn.execute(
        f"""
        SELECT wsi.series_id, wsi.work_id, wsi.sort_order, wsi.chapter_label, w.title AS work_title
        FROM work_series_items wsi
        JOIN works w ON w.id = wsi.work_id
        WHERE wsi.series_id IN ({ph}) AND w.trashed_at = 0{rf_sql}
        ORDER BY wsi.series_id ASC, wsi.sort_order ASC, wsi.work_id ASC
        """,
        s_ids,
    ).fetchall()
    items_map: dict[int, list[dict[str, Any]]] = {}
    for ir in i_rows:
        items_map.setdefault(int(ir["series_id"]), []).append(
            {
                "work_id": int(ir["work_id"]),
                "sort_order": int(ir["sort_order"]),
                "chapter_label": str(ir["chapter_label"] or ""),
                "title": str(ir["work_title"] or ""),
            }
        )
    out: list[dict[str, Any]] = []
    for sr in s_rows:
        sid = int(sr["id"])
        members = items_map.get(sid) or []
        if allowed is not None and not members:
            continue
        out.append(
            {
                "id": sid,
                "source": str(sr["source"]),
                "creator_id": int(sr["creator_id"]),
                "title": str(sr["title"] or ""),
                "origin": str(sr["origin"] or "llm"),
                "is_locked": int(sr["is_locked"] or 0),
                "created_at": int(sr["created_at"] or 0),
                "updated_at": int(sr["updated_at"] or 0),
                "work_count": len(members),
                "work_ids": [m["work_id"] for m in members],
                "members": members,
            }
        )
    return out


def list_folder_exclusions(db: MediaDatabase, creator_id: int) -> set[tuple[int, int]]:
    conn = db._get_conn()
    rows = conn.execute(
        "SELECT work_id_a, work_id_b FROM work_series_exclusions WHERE creator_id = ?",
        (int(creator_id),),
    ).fetchall()
    return {(int(r[0]), int(r[1])) for r in rows}


def get_series_detail(db: MediaDatabase, series_id: int) -> dict[str, Any] | None:
    conn = db._get_conn()
    s_row = conn.execute(
        """
        SELECT ws.*, c.handle AS creator_handle, c.display_name AS creator_name,
               c.folder_rel_path AS creator_folder_rel_path
        FROM work_series ws
        JOIN creators c ON c.id = ws.creator_id
        WHERE ws.id = ?
        """,
        (int(series_id),),
    ).fetchone()
    if s_row is None:
        return None

    allowed = getattr(db, "_allowed_ratings", None)
    rf_clause = rating_filter_exists_clause(allowed, "w.id")
    rf_sql = f" AND {rf_clause}" if rf_clause else ""
    item_rows = conn.execute(
        f"""
        SELECT wsi.work_id, wsi.sort_order, wsi.chapter_label
        FROM work_series_items wsi
        JOIN works w ON w.id = wsi.work_id
        WHERE wsi.series_id = ? AND w.trashed_at = 0{rf_sql}
        ORDER BY wsi.sort_order ASC, wsi.work_id ASC
        """,
        (int(series_id),),
    ).fetchall()

    members: list[dict[str, Any]] = []
    chapters: list[dict[str, Any]] = []
    total_pages = 0
    any_favorite = False

    for member_idx, ir in enumerate(item_rows):
        wid = int(ir["work_id"])
        detail = db.get_work_detail(wid)
        if not detail:
            continue
        ch_label = str(ir["chapter_label"] or "")
        is_fav = bool(detail.get("is_favorite"))
        any_favorite = any_favorite or is_fav
        expanded = _expand_work_chapters(detail, member_idx, ch_label)
        for ch in expanded:
            ch["index"] = len(chapters)
            total_pages += int(ch.get("page_count") or 0)
            chapters.append(ch)

        members.append(
            {
                "work_row_id": wid,
                "work_id": str(detail.get("work_id") or ""),
                "title": str(detail.get("title") or ""),
                "sort_order": int(ir["sort_order"]),
                "chapter_label": ch_label,
                "media_count": int(detail.get("media_count") or len(detail.get("media_files") or [])),
                "chapter_count": len(expanded),
                "published_at": int(detail.get("published_at") or 0),
                "is_favorite": 1 if is_fav else 0,
                "cover_rel_path": str(detail.get("cover_rel_path") or ""),
                "source_url": str(detail.get("source_url") or ""),
                "full_folder_path": str(detail.get("full_folder_path") or ""),
            }
        )

    if allowed is not None and not members:
        return None

    return {
        "id": int(s_row["id"]),
        "source": str(s_row["source"]),
        "creator_id": int(s_row["creator_id"]),
        "creator_handle": str(s_row["creator_handle"] or ""),
        "creator_name": str(s_row["creator_name"] or ""),
        "creator_folder_rel_path": str(s_row["creator_folder_rel_path"] or ""),
        "title": str(s_row["title"] or ""),
        "origin": str(s_row["origin"] or "llm"),
        "is_locked": int(s_row["is_locked"] or 0),
        "is_favorite": 1 if any_favorite else 0,
        "created_at": int(s_row["created_at"] or 0),
        "updated_at": int(s_row["updated_at"] or 0),
        "work_count": len(members),
        "chapter_count": len(chapters),
        "total_pages": total_pages,
        "members": members,
        "chapters": chapters,
    }
