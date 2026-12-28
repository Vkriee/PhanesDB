# @role: 分库多话系列写入 CRUD、负样本记忆与生命周期自洽维护模块
"""跨图集多话系列写入层（严格按单插件分库隔离，所有写操作均在事务内自洽维护）。"""

from __future__ import annotations

import itertools
import sqlite3
from typing import TYPE_CHECKING, Any

from .series_queries import (
    _CHAPTER_PREFIX_RE,
    _chapter_natural_order,
    _clean_title,
    _expand_work_chapters,
    _extract_sub_chapter_dir,
    _insert_exclusions,
    _norm_pair,
    _normalize_rel,
    _now_ts,
    _parse_chapter_dir_title,
    get_series_detail,
    get_series_work_ids,
    get_work_series_info,
    has_any_series,
    list_folder_exclusions,
    list_folder_series_summary,
)

if TYPE_CHECKING:
    from .database import MediaDatabase


def prune_works_from_series(
    conn: sqlite3.Connection,
    work_row_ids: list[int],
    *,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """
    事务内生命周期清理钩子：将指定图集从所属系列中剥离；
    若某系列剩余成员不足 2 本，则自动解散该系列。
    不写入 work_series_exclusions，避免污染用户主动拆分的负样本记录。
    """
    ids = sorted({int(w) for w in work_row_ids if int(w) > 0})
    if not ids:
        return {"affected_series_ids": [], "dissolved_series_ids": [], "updated_series_ids": []}

    ph = ",".join("?" for _ in ids)
    affected_rows = conn.execute(
        f"SELECT DISTINCT series_id FROM work_series_items WHERE work_id IN ({ph})",
        ids,
    ).fetchall()
    if not affected_rows:
        return {"affected_series_ids": [], "dissolved_series_ids": [], "updated_series_ids": []}

    affected_series_ids = [int(r[0]) for r in affected_rows]
    conn.execute(f"DELETE FROM work_series_items WHERE work_id IN ({ph})", ids)

    ts = int(now_ts) if now_ts is not None else _now_ts()
    dissolved: list[int] = []
    updated: list[int] = []
    for sid in affected_series_ids:
        rem_rows = conn.execute(
            """
            SELECT wsi.work_id
            FROM work_series_items wsi
            JOIN works w ON w.id = wsi.work_id
            WHERE wsi.series_id = ? AND w.trashed_at = 0
            ORDER BY wsi.sort_order ASC, wsi.work_id ASC
            """,
            (sid,),
        ).fetchall()
        rem_ids = [int(r[0]) for r in rem_rows]
        if len(rem_ids) < 2:
            conn.execute("DELETE FROM work_series_items WHERE series_id = ?", (sid,))
            conn.execute("DELETE FROM work_series WHERE id = ?", (sid,))
            dissolved.append(sid)
        else:
            conn.executemany(
                "UPDATE work_series_items SET sort_order = ? WHERE series_id = ? AND work_id = ?",
                [(idx, sid, wid) for idx, wid in enumerate(rem_ids)],
            )
            conn.execute("UPDATE work_series SET updated_at = ? WHERE id = ?", (ts, sid))
            updated.append(sid)

    return {
        "affected_series_ids": affected_series_ids,
        "dissolved_series_ids": dissolved,
        "updated_series_ids": updated,
    }


def create_series(
    db: MediaDatabase,
    *,
    source: str,
    creator_id: int,
    work_ids: list[int],
    title: str = "",
    origin: str = "manual",
    is_locked: bool | None = None,
    chapter_labels: dict[int, str] | None = None,
) -> dict[str, Any]:
    dedup_ids: list[int] = []
    seen: set[int] = set()
    for raw in work_ids:
        wid = int(raw)
        if wid > 0 and wid not in seen:
            seen.add(wid)
            dedup_ids.append(wid)
    if len(dedup_ids) < 2:
        raise ValueError("创建系列至少需要 2 本有效图集")

    norm_origin = "llm" if origin == "llm" else "manual"
    locked_val = (1 if norm_origin == "manual" else 0) if is_locked is None else (1 if is_locked else 0)
    labels = chapter_labels or {}
    now = _now_ts()

    with db._write_lock:
        conn = db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            ph = ",".join("?" for _ in dedup_ids)
            w_rows = conn.execute(
                f"SELECT id, source, creator_id, title, trashed_at FROM works WHERE id IN ({ph})",
                dedup_ids,
            ).fetchall()
            w_map = {int(r["id"]): dict(r) for r in w_rows}

            used_rows = conn.execute(
                f"SELECT work_id FROM work_series_items WHERE work_id IN ({ph})",
                dedup_ids,
            ).fetchall()
            used_set = {int(r[0]) for r in used_rows}

            valid_ids: list[int] = []
            for wid in dedup_ids:
                row = w_map.get(wid)
                if not row:
                    continue
                if int(row["creator_id"]) != int(creator_id):
                    continue
                if int(row["trashed_at"] or 0) != 0:
                    continue
                if wid in used_set:
                    continue
                valid_ids.append(wid)

            if len(valid_ids) < 2:
                raise ValueError("符合条件的同文件夹未分组有效图集不足 2 本")

            final_title = _clean_title(title) or _clean_title(w_map[valid_ids[0]].get("title")) or "未命名系列"
            cur = conn.execute(
                """
                INSERT INTO work_series (source, creator_id, title, origin, is_locked, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (str(source), int(creator_id), final_title, norm_origin, locked_val, now, now),
            )
            series_id = int(cur.lastrowid)
            conn.executemany(
                """
                INSERT INTO work_series_items (series_id, work_id, sort_order, chapter_label, added_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (series_id, wid, idx, str(labels.get(wid) or "")[:120], now)
                    for idx, wid in enumerate(valid_ids)
                ],
            )
            conn.commit()
            return {
                "id": series_id,
                "source": str(source),
                "creator_id": int(creator_id),
                "title": final_title,
                "origin": norm_origin,
                "is_locked": locked_val,
                "work_ids": valid_ids,
                "work_count": len(valid_ids),
                "created_at": now,
                "updated_at": now,
            }
        except Exception:
            conn.rollback()
            raise


def rename_series(
    db: MediaDatabase,
    series_id: int,
    title: str,
    *,
    lock: bool = True,
) -> dict[str, Any] | None:
    clean = _clean_title(title)
    if not clean:
        raise ValueError("系列标题不能为空")
    now = _now_ts()
    with db._write_lock:
        conn = db._get_conn()
        row = conn.execute("SELECT id, is_locked FROM work_series WHERE id = ?", (int(series_id),)).fetchone()
        if row is None:
            return None
        new_locked = 1 if lock else int(row["is_locked"] or 0)
        conn.execute(
            "UPDATE work_series SET title = ?, is_locked = ?, updated_at = ? WHERE id = ?",
            (clean, new_locked, now, int(series_id)),
        )
        conn.commit()
    return {"id": int(series_id), "title": clean, "is_locked": new_locked, "updated_at": now}


def reorder_series_items(
    db: MediaDatabase,
    series_id: int,
    ordered_work_ids: list[int],
    *,
    lock: bool = True,
) -> dict[str, Any] | None:
    now = _now_ts()
    with db._write_lock:
        conn = db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            s_row = conn.execute("SELECT id, is_locked FROM work_series WHERE id = ?", (int(series_id),)).fetchone()
            if s_row is None:
                conn.rollback()
                return None
            cur_rows = conn.execute(
                "SELECT work_id FROM work_series_items WHERE series_id = ? ORDER BY sort_order ASC, work_id ASC",
                (int(series_id),),
            ).fetchall()
            cur_ids = [int(r[0]) for r in cur_rows]
            cur_set = set(cur_ids)

            new_order: list[int] = []
            seen: set[int] = set()
            for raw in ordered_work_ids:
                wid = int(raw)
                if wid in cur_set and wid not in seen:
                    seen.add(wid)
                    new_order.append(wid)
            for wid in cur_ids:
                if wid not in seen:
                    new_order.append(wid)

            conn.executemany(
                "UPDATE work_series_items SET sort_order = ? WHERE series_id = ? AND work_id = ?",
                [(idx, int(series_id), wid) for idx, wid in enumerate(new_order)],
            )
            new_locked = 1 if lock else int(s_row["is_locked"] or 0)
            conn.execute(
                "UPDATE work_series SET is_locked = ?, updated_at = ? WHERE id = ?",
                (new_locked, now, int(series_id)),
            )
            conn.commit()
            return {
                "id": int(series_id),
                "work_ids": new_order,
                "is_locked": new_locked,
                "updated_at": now,
            }
        except Exception:
            conn.rollback()
            raise


def add_works_to_series(
    db: MediaDatabase,
    series_id: int,
    work_ids: list[int],
    *,
    ordered_work_ids: list[int] | None = None,
    lock: bool = True,
    chapter_labels: dict[int, str] | None = None,
) -> dict[str, Any] | None:
    labels = chapter_labels or {}
    now = _now_ts()
    with db._write_lock:
        conn = db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            s_row = conn.execute(
                "SELECT id, creator_id, is_locked FROM work_series WHERE id = ?",
                (int(series_id),),
            ).fetchone()
            if s_row is None:
                conn.rollback()
                return None
            creator_id = int(s_row["creator_id"])
            cur_rows = conn.execute(
                "SELECT work_id FROM work_series_items WHERE series_id = ? ORDER BY sort_order ASC, work_id ASC",
                (int(series_id),),
            ).fetchall()
            cur_ids = [int(r[0]) for r in cur_rows]
            cur_set = set(cur_ids)

            cand_ids: list[int] = []
            seen: set[int] = set(cur_set)
            for raw in work_ids:
                wid = int(raw)
                if wid > 0 and wid not in seen:
                    seen.add(wid)
                    cand_ids.append(wid)

            added_ids: list[int] = []
            if cand_ids:
                ph = ",".join("?" for _ in cand_ids)
                w_rows = conn.execute(
                    f"SELECT id, creator_id, trashed_at FROM works WHERE id IN ({ph})",
                    cand_ids,
                ).fetchall()
                valid_works = {
                    int(r["id"])
                    for r in w_rows
                    if int(r["creator_id"]) == creator_id and int(r["trashed_at"] or 0) == 0
                }
                used_rows = conn.execute(
                    f"SELECT work_id FROM work_series_items WHERE work_id IN ({ph})",
                    cand_ids,
                ).fetchall()
                used_set = {int(r[0]) for r in used_rows}
                added_ids = [wid for wid in cand_ids if wid in valid_works and wid not in used_set]

            final_ids = list(cur_ids) + added_ids
            if ordered_work_ids:
                all_set = set(final_ids)
                reordered: list[int] = []
                rseen: set[int] = set()
                for raw in ordered_work_ids:
                    wid = int(raw)
                    if wid in all_set and wid not in rseen:
                        rseen.add(wid)
                        reordered.append(wid)
                for wid in final_ids:
                    if wid not in rseen:
                        reordered.append(wid)
                final_ids = reordered

            if added_ids:
                conn.executemany(
                    """
                    INSERT INTO work_series_items (series_id, work_id, sort_order, chapter_label, added_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    [(int(series_id), wid, 0, str(labels.get(wid) or "")[:120], now) for wid in added_ids],
                )

            conn.executemany(
                "UPDATE work_series_items SET sort_order = ? WHERE series_id = ? AND work_id = ?",
                [(idx, int(series_id), wid) for idx, wid in enumerate(final_ids)],
            )
            new_locked = 1 if lock else int(s_row["is_locked"] or 0)
            conn.execute(
                "UPDATE work_series SET is_locked = ?, updated_at = ? WHERE id = ?",
                (new_locked, now, int(series_id)),
            )
            conn.commit()
            return {
                "id": int(series_id),
                "added_work_ids": added_ids,
                "work_ids": final_ids,
                "is_locked": new_locked,
                "updated_at": now,
            }
        except Exception:
            conn.rollback()
            raise


def remove_work_from_series(
    db: MediaDatabase,
    series_id: int,
    work_row_id: int,
    *,
    record_exclusions: bool = True,
) -> dict[str, Any] | None:
    wid = int(work_row_id)
    now = _now_ts()
    with db._write_lock:
        conn = db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            s_row = conn.execute(
                "SELECT id, creator_id FROM work_series WHERE id = ?",
                (int(series_id),),
            ).fetchone()
            if s_row is None:
                conn.rollback()
                return None
            creator_id = int(s_row["creator_id"])
            cur_rows = conn.execute(
                "SELECT work_id FROM work_series_items WHERE series_id = ? ORDER BY sort_order ASC, work_id ASC",
                (int(series_id),),
            ).fetchall()
            member_ids = [int(r[0]) for r in cur_rows]
            if wid not in member_ids:
                conn.rollback()
                return None

            remaining = [m for m in member_ids if m != wid]
            if record_exclusions and remaining:
                _insert_exclusions(
                    conn,
                    creator_id,
                    [(wid, other) for other in remaining],
                    "manual_remove",
                    now,
                )

            conn.execute(
                "DELETE FROM work_series_items WHERE series_id = ? AND work_id = ?",
                (int(series_id), wid),
            )
            dissolved = len(remaining) < 2
            if dissolved:
                conn.execute("DELETE FROM work_series_items WHERE series_id = ?", (int(series_id),))
                conn.execute("DELETE FROM work_series WHERE id = ?", (int(series_id),))
            else:
                conn.executemany(
                    "UPDATE work_series_items SET sort_order = ? WHERE series_id = ? AND work_id = ?",
                    [(idx, int(series_id), m) for idx, m in enumerate(remaining)],
                )
                conn.execute(
                    "UPDATE work_series SET is_locked = 1, updated_at = ? WHERE id = ?",
                    (now, int(series_id)),
                )
            conn.commit()
            return {
                "series_id": int(series_id),
                "creator_id": creator_id,
                "removed_work_id": wid,
                "dissolved": dissolved,
                "remaining_work_ids": remaining,
            }
        except Exception:
            conn.rollback()
            raise


def dissolve_series(
    db: MediaDatabase,
    series_id: int,
    *,
    record_exclusions: bool = True,
) -> dict[str, Any] | None:
    now = _now_ts()
    with db._write_lock:
        conn = db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            s_row = conn.execute(
                "SELECT id, creator_id FROM work_series WHERE id = ?",
                (int(series_id),),
            ).fetchone()
            if s_row is None:
                conn.rollback()
                return None
            creator_id = int(s_row["creator_id"])
            cur_rows = conn.execute(
                "SELECT work_id FROM work_series_items WHERE series_id = ? ORDER BY sort_order ASC, work_id ASC",
                (int(series_id),),
            ).fetchall()
            member_ids = [int(r[0]) for r in cur_rows]
            if record_exclusions and len(member_ids) >= 2:
                pairs = list(itertools.combinations(member_ids, 2))
                _insert_exclusions(conn, creator_id, pairs, "manual_dissolve", now)

            conn.execute("DELETE FROM work_series_items WHERE series_id = ?", (int(series_id),))
            conn.execute("DELETE FROM work_series WHERE id = ?", (int(series_id),))
            conn.commit()
            return {
                "series_id": int(series_id),
                "creator_id": creator_id,
                "dissolved": True,
                "member_work_ids": member_ids,
            }
        except Exception:
            conn.rollback()
            raise


def toggle_series_favorite(
    db: MediaDatabase,
    series_id: int,
    desired: bool | None = None,
) -> dict[str, Any] | None:
    conn = db._get_conn()
    rows = conn.execute(
        """
        SELECT wsi.work_id, w.work_id AS external_work_id, w.is_favorite
        FROM work_series_items wsi
        JOIN works w ON w.id = wsi.work_id
        WHERE wsi.series_id = ? AND w.trashed_at = 0
        ORDER BY wsi.sort_order ASC, wsi.work_id ASC
        """,
        (int(series_id),),
    ).fetchall()
    if not rows:
        return None
    work_ids = [int(r["work_id"]) for r in rows]
    external_work_ids = [str(r["external_work_id"] or "") for r in rows]
    if desired is None:
        all_fav = all(int(r["is_favorite"] or 0) == 1 for r in rows)
        target_fav = not all_fav
    else:
        target_fav = bool(desired)

    last_fav_count: int | None = None
    for wid in work_ids:
        toggled = db.toggle_work_favorite(wid, desired=target_fav)
        if isinstance(toggled, dict) and "favorite_count" in toggled:
            last_fav_count = int(toggled["favorite_count"])

    return {
        "series_id": int(series_id),
        "is_favorite": 1 if target_fav else 0,
        "work_ids": work_ids,
        "external_work_ids": external_work_ids,
        "favorite_count": last_fav_count if last_fav_count is not None else db.get_favorite_works_count(),
        "updated": len(work_ids),
    }
