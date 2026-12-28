"""分库按模型与精度安全删标外挂引擎（微批事务 + 混页重聚合 + 锁定保护 + FTS 同步）。"""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING, Any

from ..tag_dict import default_tag_dict
from .ai_tag_ops import _now_ts, _pick_work_rating
from .capabilities import load_manifest_capabilities
from .fts_batch import resolve_fts_ai_thresholds, sync_works_fts_in_conn

if TYPE_CHECKING:
    from .database import MediaDatabase

_VALID_FAMILIES: frozenset[str] = frozenset({"wd", "face"})
_VALID_PRECISIONS: frozenset[str | None] = frozenset({None, "fp32", "fp16"})
_MAX_WORK_TAGS_STORED = 60


def _resolve_is_gallery(db: Any) -> bool:
    getter = getattr(db, "get_capabilities", None)
    if callable(getter):
        try:
            caps = getter(getattr(db, "source", None) or None)
            if caps is not None and hasattr(caps, "work_as_folder"):
                return bool(caps.work_as_folder)
        except Exception:
            pass
    caps_attr = getattr(db, "capabilities", None)
    if caps_attr is not None and hasattr(caps_attr, "work_as_folder"):
        return bool(caps_attr.work_as_folder)
    src = str(getattr(db, "source", "") or "").strip().lower()
    if src:
        return bool(load_manifest_capabilities(src).work_as_folder)
    return False


def _reaggregate_remaining_wd_work(
    conn: sqlite3.Connection,
    wid: int,
    tdict: Any,
    ts: int,
    *,
    is_gallery: bool = False,
) -> None:
    """当作品仍有剩余 wd_done=1 页时，重聚合 ai_work_tags(wd14) 并刷新汇总（保护 rating_locked=1）。"""
    prev_meta: dict[str, tuple[str, str]] = {}
    for pr in conn.execute(
        "SELECT tag_name, namespace, translated_name FROM ai_work_tags "
        "WHERE work_id = ? AND tag_source = 'wd14'",
        (wid,),
    ).fetchall():
        tk = str(pr["tag_name"] or "").strip().lower()
        if tk:
            prev_meta[tk] = (
                str(pr["namespace"] or "general").strip().lower() or "general",
                str(pr["translated_name"] or "").strip(),
            )

    conn.execute("DELETE FROM ai_work_tags WHERE work_id = ? AND tag_source = 'wd14'", (wid,))
    agg_sql = (
        "SELECT t.tag_name, MAX(t.score) AS max_score, COUNT(DISTINCT t.media_id) AS hit_pages "
        "FROM ai_media_tags t "
        "JOIN media_ai_state s ON s.media_id = t.media_id "
        "WHERE t.work_id = ? AND s.wd_done = 1 "
        "GROUP BY LOWER(t.tag_name) "
        "ORDER BY max_score DESC, LOWER(t.tag_name) ASC"
    )
    agg_params: tuple[Any, ...] = (wid,) if is_gallery else (wid, _MAX_WORK_TAGS_STORED)
    if not is_gallery:
        agg_sql += " LIMIT ?"
    agg_rows = conn.execute(agg_sql, agg_params).fetchall()
    wt_rows: list[tuple[Any, ...]] = []
    for ar in agg_rows:
        tname = str(ar["tag_name"] or "").strip()
        if not tname:
            continue
        ns, tr = prev_meta.get(tname.lower(), ("general", ""))
        wt_rows.append((
            wid,
            tname,
            tr or tdict.format_translated_name(tname),
            ns,
            "wd14",
            round(float(ar["max_score"] or 0.0), 6),
            max(1, int(ar["hit_pages"] or 1)),
            ts,
        ))
    if wt_rows:
        conn.executemany(
            "INSERT OR REPLACE INTO ai_work_tags "
            "(work_id, tag_name, translated_name, namespace, tag_source, score, hit_pages, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            wt_rows,
        )

    rem_states = conn.execute(
        "SELECT rating_level FROM media_ai_state WHERE work_id = ? AND wd_done = 1",
        (wid,),
    ).fetchall()
    rem_wd_count = len(rem_states)
    new_rating = _pick_work_rating([str(r["rating_level"] or "") for r in rem_states])

    ex = conn.execute(
        "SELECT rating_level, rating_locked, face_count FROM work_ai_summary WHERE work_id = ?",
        (wid,),
    ).fetchone()
    if ex is None:
        face_cnt = int(conn.execute("SELECT COUNT(*) FROM media_faces WHERE work_id = ?", (wid,)).fetchone()[0] or 0)
        conn.execute(
            "INSERT INTO work_ai_summary "
            "(work_id, rating_level, rating_locked, face_count, tagged_media_count, updated_at) "
            "VALUES (?, ?, 0, ?, ?, ?)",
            (wid, new_rating, face_cnt, rem_wd_count, ts),
        )
    elif int(ex["rating_locked"] or 0) == 1:
        conn.execute(
            "UPDATE work_ai_summary SET tagged_media_count = ?, updated_at = ? WHERE work_id = ?",
            (rem_wd_count, ts, wid),
        )
    else:
        conn.execute(
            "UPDATE work_ai_summary SET rating_level = ?, tagged_media_count = ?, updated_at = ? WHERE work_id = ?",
            (new_rating, rem_wd_count, ts, wid),
        )


def _clear_empty_wd_works_batch(
    conn: sqlite3.Connection,
    empty_wids: list[int],
    ts: int,
) -> list[int]:
    """集合化清理无剩余 wd_done=1 页的作品，返回实际丢掉 wd14 标签需重算 FTS 的 work_id 列表。"""
    empty_json = json.dumps(empty_wids)
    cur = conn.execute(
        "DELETE FROM ai_work_tags "
        "WHERE work_id IN (SELECT value FROM json_each(?)) AND tag_source = 'wd14' "
        "RETURNING work_id",
        (empty_json,),
    )
    dirty_wids = sorted({int(r[0]) for r in cur.fetchall()})
    conn.execute(
        "DELETE FROM work_ai_summary "
        "WHERE work_id IN (SELECT value FROM json_each(?)) "
        "AND COALESCE(rating_locked, 0) = 0 AND COALESCE(face_count, 0) <= 0",
        (empty_json,),
    )
    conn.execute(
        "UPDATE work_ai_summary SET tagged_media_count = 0, rating_level = '', updated_at = ? "
        "WHERE work_id IN (SELECT value FROM json_each(?)) "
        "AND COALESCE(rating_locked, 0) = 0 AND COALESCE(face_count, 0) > 0",
        (ts, empty_json),
    )
    conn.execute(
        "UPDATE work_ai_summary SET tagged_media_count = 0, updated_at = ? "
        "WHERE work_id IN (SELECT value FROM json_each(?)) "
        "AND COALESCE(rating_locked, 0) = 1",
        (ts, empty_json),
    )
    return dirty_wids


def _refresh_face_summaries_batch(
    conn: sqlite3.Connection,
    wids_json: str,
    ts: int,
) -> None:
    """集合化刷新受影响作品的 work_ai_summary（保护 rating_locked=1 与 WD 数据）。"""
    summary_rows = conn.execute(
        "SELECT work_id, rating_locked FROM work_ai_summary "
        "WHERE work_id IN (SELECT value FROM json_each(?))",
        (wids_json,),
    ).fetchall()
    if not summary_rows:
        return
    face_counts = {
        int(r[0]): int(r[1] or 0)
        for r in conn.execute(
            "SELECT work_id, COUNT(*) FROM media_faces "
            "WHERE work_id IN (SELECT value FROM json_each(?)) GROUP BY work_id",
            (wids_json,),
        ).fetchall()
    }
    tagged_counts = {
        int(r[0]): int(r[1] or 0)
        for r in conn.execute(
            "SELECT work_id, COUNT(*) FROM media_ai_state "
            "WHERE work_id IN (SELECT value FROM json_each(?)) AND (wd_done = 1 OR face_done = 1) "
            "GROUP BY work_id",
            (wids_json,),
        ).fetchall()
    }

    delete_wids: list[int] = []
    update_rows: list[tuple[int, int, int, int]] = []
    for sr in summary_rows:
        wid = int(sr["work_id"])
        locked = int(sr["rating_locked"] or 0) == 1
        new_face_cnt = face_counts.get(wid, 0)
        rem_tagged = tagged_counts.get(wid, 0)
        if rem_tagged == 0 and new_face_cnt == 0 and not locked:
            delete_wids.append(wid)
        else:
            update_rows.append((new_face_cnt, rem_tagged, ts, wid))

    if delete_wids:
        conn.execute(
            "DELETE FROM work_ai_summary WHERE work_id IN (SELECT value FROM json_each(?))",
            (json.dumps(delete_wids),),
        )
    if update_rows:
        conn.executemany(
            "UPDATE work_ai_summary SET face_count = ?, tagged_media_count = ?, updated_at = ? "
            "WHERE work_id = ?",
            update_rows,
        )


def _purge_wd_by_model(
    db: MediaDatabase,
    model_id: str,
    precision: str | None,
    batch_works: int,
    ts: int,
) -> dict[str, int]:
    where_sql = "wd_done = 1 AND wd_model = ?"
    params: list[Any] = [model_id]
    if precision == "fp16":
        where_sql += " AND wd_precision = 'fp16'"
    elif precision == "fp32":
        where_sql += " AND wd_precision != 'fp16'"

    with db._write_lock:
        rows = db._get_conn().execute(
            f"SELECT work_id, media_id FROM media_ai_state WHERE {where_sql} ORDER BY work_id ASC, media_id ASC",
            params,
        ).fetchall()
    if not rows:
        return {"deleted_media": 0, "affected_works": 0, "deleted_faces": 0}

    by_work: dict[int, list[int]] = {}
    for r in rows:
        by_work.setdefault(int(r["work_id"]), []).append(int(r["media_id"]))

    work_ids = sorted(by_work.keys())
    tdict = default_tag_dict()
    resolved_thresholds = resolve_fts_ai_thresholds(db)
    is_gallery = _resolve_is_gallery(db)
    deleted_media = 0

    for i in range(0, len(work_ids), batch_works):
        chunk_wids = work_ids[i : i + batch_works]
        chunk_mids = sorted({mid for wid in chunk_wids for mid in by_work[wid]})
        wids_json = json.dumps(chunk_wids)
        mids_json = json.dumps(chunk_mids)
        with db._write_lock:
            conn = db._get_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    "DELETE FROM ai_media_tags WHERE media_id IN (SELECT value FROM json_each(?))",
                    (mids_json,),
                )
                conn.execute(
                    "DELETE FROM media_ai_state "
                    "WHERE media_id IN (SELECT value FROM json_each(?)) AND COALESCE(face_done, 0) = 0",
                    (mids_json,),
                )
                conn.execute(
                    "UPDATE media_ai_state "
                    "SET wd_done = 0, wd_model = '', wd_precision = '', wd14_rating_json = '{}', "
                    "rating_level = '', rating_scores_json = '{}', wd_error = '', wd_error_at = 0, updated_at = ? "
                    "WHERE media_id IN (SELECT value FROM json_each(?)) AND COALESCE(face_done, 0) != 0",
                    (ts, mids_json),
                )
                rem_rows = conn.execute(
                    "SELECT DISTINCT work_id FROM media_ai_state "
                    "WHERE work_id IN (SELECT value FROM json_each(?)) AND wd_done = 1",
                    (wids_json,),
                ).fetchall()
                remaining_wids = {int(r[0]) for r in rem_rows}
                empty_wids = [wid for wid in chunk_wids if wid not in remaining_wids]
                mixed_wids = [wid for wid in chunk_wids if wid in remaining_wids]

                fts_dirty_wids: list[int] = []
                if empty_wids:
                    fts_dirty_wids.extend(_clear_empty_wd_works_batch(conn, empty_wids, ts))
                for wid in mixed_wids:
                    _reaggregate_remaining_wd_work(conn, wid, tdict, ts, is_gallery=is_gallery)
                    fts_dirty_wids.append(wid)
                if fts_dirty_wids:
                    sync_works_fts_in_conn(conn, fts_dirty_wids, ai_thresholds=resolved_thresholds)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        deleted_media += len(chunk_mids)

    return {"deleted_media": deleted_media, "affected_works": len(work_ids), "deleted_faces": 0}


def _purge_face_by_model(
    db: MediaDatabase,
    model_id: str,
    batch_works: int,
    ts: int,
) -> dict[str, int]:
    with db._write_lock:
        conn = db._get_conn()
        st_rows = conn.execute(
            "SELECT work_id, media_id FROM media_ai_state WHERE face_done = 1 AND face_model = ?",
            (model_id,),
        ).fetchall()
        fc_rows = conn.execute(
            "SELECT DISTINCT work_id, media_id FROM media_faces WHERE model_name = ?",
            (model_id,),
        ).fetchall()

    state_mids_by_work: dict[int, set[int]] = {}
    affected_mids_by_work: dict[int, set[int]] = {}
    for r in st_rows:
        wid, mid = int(r["work_id"]), int(r["media_id"])
        state_mids_by_work.setdefault(wid, set()).add(mid)
        affected_mids_by_work.setdefault(wid, set()).add(mid)
    for r in fc_rows:
        wid, mid = int(r["work_id"]), int(r["media_id"])
        affected_mids_by_work.setdefault(wid, set()).add(mid)

    work_ids = sorted(affected_mids_by_work.keys())
    if not work_ids:
        return {"deleted_media": 0, "affected_works": 0, "deleted_faces": 0}

    deleted_faces = 0
    deleted_media = 0

    for i in range(0, len(work_ids), batch_works):
        chunk_wids = work_ids[i : i + batch_works]
        wids_json = json.dumps(chunk_wids)
        state_mids = sorted({mid for wid in chunk_wids for mid in state_mids_by_work.get(wid, ())})
        affected_mids = sorted({mid for wid in chunk_wids for mid in affected_mids_by_work[wid]})
        with db._write_lock:
            conn = db._get_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if state_mids:
                    sm_json = json.dumps(state_mids)
                    cur = conn.execute(
                        "DELETE FROM media_faces WHERE "
                        "(work_id IN (SELECT value FROM json_each(?)) AND model_name = ?) "
                        "OR (media_id IN (SELECT value FROM json_each(?)) AND model_name = '')",
                        (wids_json, model_id, sm_json),
                    )
                    batch_deleted_faces = max(0, int(cur.rowcount or 0))
                    conn.execute(
                        "DELETE FROM media_ai_state "
                        "WHERE media_id IN (SELECT value FROM json_each(?)) AND COALESCE(wd_done, 0) = 0",
                        (sm_json,),
                    )
                    conn.execute(
                        "UPDATE media_ai_state SET face_done = 0, face_model = '', updated_at = ? "
                        "WHERE media_id IN (SELECT value FROM json_each(?)) AND COALESCE(wd_done, 0) != 0",
                        (ts, sm_json),
                    )
                else:
                    cur = conn.execute(
                        "DELETE FROM media_faces WHERE work_id IN (SELECT value FROM json_each(?)) AND model_name = ?",
                        (wids_json, model_id),
                    )
                    batch_deleted_faces = max(0, int(cur.rowcount or 0))

                _refresh_face_summaries_batch(conn, wids_json, ts)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        deleted_faces += batch_deleted_faces
        deleted_media += len(affected_mids)

    return {"deleted_media": deleted_media, "affected_works": len(work_ids), "deleted_faces": deleted_faces}


def purge_ai_tags_by_model(
    db: MediaDatabase,
    *,
    family: str,
    model_id: str,
    precision: str | None = None,
    batch_works: int = 800,
) -> dict[str, int]:
    """按模型家族/模型 ID/精度安全删除分库 AI 打标结果（微批事务 + 保留另一模型与锁定分级）。"""
    fam = str(family or "").strip().lower()
    mid = str(model_id or "").strip() if isinstance(model_id, str) else ""
    prec = None if precision is None else str(precision).strip().lower()
    if fam not in _VALID_FAMILIES:
        raise ValueError(f"无效的 family: {family!r}，允许值: wd, face")
    if not mid:
        raise ValueError("model_id 不能为空")
    if prec not in _VALID_PRECISIONS:
        raise ValueError(f"无效的 precision: {precision!r}，允许值: None, fp32, fp16")

    step = max(1, int(batch_works or 800))
    ts = _now_ts()
    if fam == "wd":
        return _purge_wd_by_model(db, mid, prec, step, ts)
    return _purge_face_by_model(db, mid, step, ts)
