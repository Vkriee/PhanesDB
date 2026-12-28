# @role: 分库 AI 状态、版本感知标签读写与微批 FTS 刷新
"""分库本地 AI 打标与轻元数据读写层（严禁触碰原站 work_tags / works.tags_json）。"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import TYPE_CHECKING, Any

from ..tag_dict import default_tag_dict
from .fts_batch import sync_works_fts_bulk
from .helpers import VALID_RATING_LEVELS

if TYPE_CHECKING:
    from .database import MediaDatabase

DEFAULT_AI_TAG_THRESHOLDS: dict[str, float] = {"general": 0.45, "character": 0.85}
DEFAULT_STORE_THRESHOLDS: dict[str, float] = {"general": 0.35, "character": 0.70}
_VALID_RATING_SET: frozenset[str] = frozenset(VALID_RATING_LEVELS)
_RATING_SEVERITY: dict[str, int] = {"all_ages": 0, "r15": 1, "r18": 2, "r18g": 3}


def _now_ts(now_ts: int | None = None) -> int:
    return int(now_ts) if now_ts is not None else int(time.time())


def _to_json_str(value: Any, default: str) -> str:
    if value is None:
        return default
    return (value.strip() or default) if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _norm_tag_source(raw: Any) -> str:
    return str(raw or "wd14").strip().lower() or "wd14"


def resolve_ai_tag_thresholds(db: Any | None = None, thresholds: dict[str, float] | None = None) -> dict[str, float]:
    """解析当前活跃 AI 标签过滤阈值（存宽用严，零磁盘 I/O）。"""
    merged = dict(DEFAULT_AI_TAG_THRESHOLDS)
    for src in (getattr(db, "_ai_tag_thresholds", None) if db is not None else None, thresholds):
        if isinstance(src, dict):
            for k, v in src.items():
                if v is not None:
                    merged[str(k).strip().lower()] = float(v)
    return merged


def build_ai_threshold_sql(
    thresholds: dict[str, float] | None = None, *, col_score: str = "score", col_namespace: str = "namespace"
) -> tuple[str, list[Any]]:
    """构造按 namespace 动态过滤 score 的 SQL 表达式与参数列表。"""
    eff = resolve_ai_tag_thresholds(None, thresholds)
    default_th = float(eff.get("general", DEFAULT_AI_TAG_THRESHOLDS["general"]))
    special = [(k, float(v)) for k, v in sorted(eff.items()) if k != "general"]
    if not special:
        return f"{col_score} >= ?", [default_th]
    when_parts = ["WHEN ? THEN ?" for _ in special]
    params: list[Any] = [x for pair in special for x in pair] + [default_th]
    return f"{col_score} >= CASE LOWER({col_namespace}) {' '.join(when_parts)} ELSE ? END", params


def has_any_ai_summary(db: MediaDatabase) -> bool:
    return db._get_conn().execute("SELECT 1 FROM work_ai_summary LIMIT 1").fetchone() is not None


def has_any_ai_data(db: MediaDatabase) -> bool:
    conn = db._get_conn()
    return any(conn.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone() is not None for t in ("work_ai_summary", "ai_work_tags", "media_ai_state"))


def _pick_work_rating(ratings: list[str]) -> str:
    best, best_sev = "", -1
    for r in ratings:
        lv = str(r or "").strip().lower()
        sev = _RATING_SEVERITY.get(lv, -1)
        if sev > best_sev:
            best, best_sev = lv, sev
    return best or ("unrated" if any(str(r or "").strip().lower() == "unrated" for r in ratings) else "")


def _upsert_media_state_row(conn: sqlite3.Connection, item: dict[str, Any], ex: sqlite3.Row | None, ts: int) -> None:
    def _int_f(k: str) -> int:
        return (1 if bool(item[k]) else 0) if (k in item and item[k] is not None) else (int(ex[k]) if ex is not None else 0)

    def _str_f(k: str) -> str:
        return str(item[k]).strip() if (k in item and item[k] is not None) else (str(ex[k] or "") if ex is not None else "")

    def _json_f(kj: str, ko: str) -> str:
        if kj in item or ko in item:
            return _to_json_str(item[kj] if kj in item else item.get(ko), "{}")
        return str(ex[kj] or "{}") if ex is not None else "{}"

    wd_updating = "wd_done" in item and item["wd_done"] is not None and bool(item["wd_done"])
    if wd_updating:
        wd_prec = "fp16" if str(item.get("wd_precision") or "").strip().lower() == "fp16" else "fp32"
        wd_err, wd_err_at = "", 0
    else:
        wd_prec = str(ex["wd_precision"] or "") if ex is not None else ""
        wd_err = str(ex["wd_error"] or "") if (ex is not None and "wd_error" in ex.keys()) else ""
        wd_err_at = int(ex["wd_error_at"] or 0) if (ex is not None and "wd_error_at" in ex.keys()) else 0

    conn.execute(
        "INSERT INTO media_ai_state "
        "(media_id, work_id, wd_done, wd_model, wd_precision, wd14_rating_json, "
        "face_done, face_model, rating_level, rating_scores_json, wd_error, wd_error_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(media_id) DO UPDATE SET "
        "work_id=excluded.work_id, wd_done=excluded.wd_done, wd_model=excluded.wd_model, "
        "wd_precision=excluded.wd_precision, wd14_rating_json=excluded.wd14_rating_json, "
        "face_done=excluded.face_done, face_model=excluded.face_model, "
        "rating_level=excluded.rating_level, rating_scores_json=excluded.rating_scores_json, "
        "wd_error=excluded.wd_error, wd_error_at=excluded.wd_error_at, updated_at=excluded.updated_at",
        (
            int(item["media_id"]), int(item["work_id"]), _int_f("wd_done"), _str_f("wd_model"), wd_prec,
            _json_f("wd14_rating_json", "wd14_rating"),
            _int_f("face_done"), _str_f("face_model"), _str_f("rating_level").lower(),
            _json_f("rating_scores_json", "rating_scores"), wd_err, wd_err_at, ts,
        ),
    )


def _upsert_media_children(conn: sqlite3.Connection, item: dict[str, Any], ts: int) -> None:
    mid, wid = int(item["media_id"]), int(item["work_id"])
    if item.get("media_tags") is not None:
        conn.execute("DELETE FROM ai_media_tags WHERE media_id = ?", (mid,))
        dedup: dict[str, tuple[str, float]] = {}
        for mt in item["media_tags"]:
            if not isinstance(mt, dict):
                continue
            tname = str(mt.get("tag_name") or mt.get("name") or "").strip()
            sc = float(mt.get("score") or 0.0)
            if tname and (tname.lower() not in dedup or sc > dedup[tname.lower()][1]):
                dedup[tname.lower()] = (tname, sc)
        if dedup:
            conn.executemany(
                "INSERT INTO ai_media_tags (media_id, work_id, tag_name, score) VALUES (?, ?, ?, ?)",
                [(mid, wid, tn, sc) for tn, sc in dedup.values()],
            )

    if item.get("faces") is not None:
        conn.execute("DELETE FROM media_faces WHERE media_id = ?", (mid,))
        face_rows = [
            (
                mid, wid, int(fc.get("face_index", idx)),
                _to_json_str(fc["bbox_json"] if "bbox_json" in fc else fc.get("bbox"), "[]"),
                float(fc.get("score") or 0.0), str(fc.get("model_name") or item.get("face_model") or "").strip(),
                int(fc["person_id"]) if fc.get("person_id") is not None else None, ts,
            )
            for idx, fc in enumerate(item["faces"]) if isinstance(fc, dict)
        ]
        if face_rows:
            conn.executemany(
                "INSERT INTO media_faces (media_id, work_id, face_index, bbox_json, score, model_name, person_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                face_rows,
            )


def _apply_rating_floor_local(current: str, floor: str | None) -> str:
    cur = str(current or "").strip().lower()
    flr = str(floor or "").strip().lower()
    if _RATING_SEVERITY.get(flr, -1) > _RATING_SEVERITY.get(cur, -1):
        return flr
    return cur


def _refresh_work_summaries(
    conn: sqlite3.Connection,
    sorted_wids: list[int],
    w_sums: dict[int, dict[str, Any]],
    ts: int,
    rating_floors: dict[int, str] | None = None,
) -> None:
    floors = rating_floors or {}
    existing_sums = {
        int(r["work_id"]): r
        for r in conn.execute(
            "SELECT * FROM work_ai_summary WHERE work_id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted_wids),),
        ).fetchall()
    }
    for wid in sorted_wids:
        ex = existing_sums.get(wid)
        ex_locked = int(ex["rating_locked"] or 0) if ex is not None else 0
        ex_rating = str(ex["rating_level"] or "") if ex is not None else ""
        ws_ov = w_sums.get(wid)

        st_rows = conn.execute(
            "SELECT wd_done, face_done, rating_level FROM media_ai_state WHERE work_id = ?", (wid,)
        ).fetchall()
        d_tagged = sum(1 for r in st_rows if int(r["wd_done"] or 0) or int(r["face_done"] or 0))
        d_rating = _pick_work_rating([str(r["rating_level"] or "") for r in st_rows])
        d_faces = int(conn.execute("SELECT COUNT(*) FROM media_faces WHERE work_id = ?", (wid,)).fetchone()[0] or 0)

        if ws_ov is not None:
            f_faces = int(ws_ov["face_count"]) if ws_ov.get("face_count") is not None else d_faces
            f_tagged = int(ws_ov["tagged_media_count"]) if ws_ov.get("tagged_media_count") is not None else d_tagged
            cand_rating = str(ws_ov["rating_level"]).strip().lower() if ws_ov.get("rating_level") is not None else d_rating
        else:
            f_faces, f_tagged, cand_rating = d_faces, d_tagged, d_rating or ex_rating

        if ex_locked == 1:
            f_rating, f_locked = ex_rating, 1
        else:
            f_rating = _apply_rating_floor_local(cand_rating, floors.get(wid))
            f_locked = 0
        conn.execute(
            "INSERT INTO work_ai_summary (work_id, rating_level, rating_locked, face_count, tagged_media_count, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(work_id) DO UPDATE SET "
            "rating_level=excluded.rating_level, rating_locked=excluded.rating_locked, "
            "face_count=excluded.face_count, tagged_media_count=excluded.tagged_media_count, updated_at=excluded.updated_at",
            (wid, f_rating, f_locked, f_faces, f_tagged, ts),
        )


def _collect_auto_meta(
    m_items: list[dict[str, Any]], w_tags: list[dict[str, Any]] | None
) -> tuple[dict[int, str], dict[tuple[int, str], dict[str, tuple[str, str]]]]:
    auto_sources: dict[int, str] = {}
    auto_meta: dict[tuple[int, str], dict[str, tuple[str, str]]] = {}
    if w_tags is not None:
        return auto_sources, auto_meta
    for it in m_items:
        if it.get("media_tags") is None:
            continue
        wid, tsrc = int(it["work_id"]), _norm_tag_source(it.get("tag_source"))
        auto_sources[wid] = tsrc
        mmap = auto_meta.setdefault((wid, tsrc), {})
        for mt in it["media_tags"]:
            if not isinstance(mt, dict):
                continue
            tname = str(mt.get("tag_name") or mt.get("name") or "").strip()
            if tname:
                ns, tr = (str(mt.get("namespace") or "general").strip().lower() or "general"), str(mt.get("translated_name") or "").strip()
                prev = mmap.get(tname.lower())
                if prev is None or (not prev[1] and tr):
                    mmap[tname.lower()] = (ns, tr)
    return auto_sources, auto_meta


def upsert_media_ai_batch(
    db: MediaDatabase,
    media_items: list[dict[str, Any]],
    *,
    work_tags: list[dict[str, Any]] | None = None,
    work_summaries: list[dict[str, Any]] | None = None,
    replace_tag_sources: dict[int, list[str]] | list[str] | tuple[str, ...] | None = None,
    prune_stale_media_tags: tuple[list[int], str] | None = None,
    rating_floors: dict[int, str] | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """单事务 < 30ms 微批写入 AI 状态、标签、人脸与汇总；重跑原子替换旧 tag_source，保护 rating_locked=1。"""
    t0, ts = time.perf_counter(), _now_ts(now_ts)
    m_items = [it for it in (media_items or []) if isinstance(it, dict)]
    w_tags = [wt for wt in (work_tags or []) if isinstance(wt, dict)] if work_tags is not None else None
    w_sums = {int(ws["work_id"]): ws for ws in (work_summaries or []) if isinstance(ws, dict) and ws.get("work_id")}

    affected_wids: set[int] = set(w_sums.keys())
    media_ids = [int(it["media_id"]) for it in m_items]
    affected_wids.update(int(it["work_id"]) for it in m_items)
    affected_wids.update(int(wt["work_id"]) for wt in (w_tags or ()) if wt.get("work_id"))
    if not affected_wids:
        return {"affected_work_ids": [], "updated_media_count": 0, "upserted_work_tags": 0, "elapsed_ms": 0.0}

    auto_sources, auto_meta = _collect_auto_meta(m_items, w_tags)
    to_clear: set[tuple[int, str]] = set()
    if isinstance(replace_tag_sources, dict):
        for wid_k, srcs in replace_tag_sources.items():
            to_clear.update((int(wid_k), _norm_tag_source(s)) for s in (srcs or ()))
    elif replace_tag_sources is not None:
        to_clear.update((wid, _norm_tag_source(s)) for wid in affected_wids for s in replace_tag_sources)
    if w_tags is not None:
        to_clear.update((int(wt["work_id"]), _norm_tag_source(wt.get("tag_source"))) for wt in w_tags if wt.get("work_id"))
    else:
        to_clear.update(auto_sources.items())

    tdict, sorted_wids, upserted_wt = default_tag_dict(), sorted(affected_wids), 0
    with db._write_lock:
        conn = db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            ex_media = {
                int(r["media_id"]): r
                for r in conn.execute(
                    "SELECT * FROM media_ai_state WHERE media_id IN (SELECT value FROM json_each(?))",
                    (json.dumps(sorted(set(media_ids))),),
                ).fetchall()
            } if media_ids else {}
            for it in m_items:
                _upsert_media_state_row(conn, it, ex_media.get(int(it["media_id"])), ts)
                _upsert_media_children(conn, it, ts)
            if prune_stale_media_tags is not None:
                prune_wids, active_wd_model = prune_stale_media_tags
                clean_prune_wids = sorted({int(w) for w in (prune_wids or []) if int(w) > 0})
                if clean_prune_wids and active_wd_model:
                    wids_json = json.dumps(clean_prune_wids)
                    conn.execute(
                        "DELETE FROM ai_media_tags WHERE work_id IN (SELECT value FROM json_each(?)) "
                        "AND media_id NOT IN ("
                        "  SELECT media_id FROM media_ai_state "
                        "  WHERE work_id IN (SELECT value FROM json_each(?)) AND wd_model = ?"
                        ")",
                        (wids_json, wids_json, str(active_wd_model)),
                    )

            # 在删旧 ai_work_tags 之前回读历史 namespace/translated_name，防止跨批聚合 ai_media_tags 丢失 character 命名空间
            prev_work_meta: dict[tuple[int, str], dict[str, tuple[str, str]]] = {}
            if auto_sources:
                for wid, tsrc in sorted(auto_sources.items()):
                    pmap: dict[str, tuple[str, str]] = {}
                    for pr in conn.execute(
                        "SELECT tag_name, namespace, translated_name FROM ai_work_tags "
                        "WHERE work_id = ? AND tag_source = ?",
                        (wid, tsrc),
                    ).fetchall():
                        tk = str(pr["tag_name"] or "").strip().lower()
                        if tk:
                            pmap[tk] = (
                                str(pr["namespace"] or "general").strip().lower() or "general",
                                str(pr["translated_name"] or "").strip(),
                            )
                    prev_work_meta[(wid, tsrc)] = pmap

            for wid, tsrc in sorted(to_clear):
                conn.execute("DELETE FROM ai_work_tags WHERE work_id = ? AND tag_source = ?", (wid, tsrc))

            wt_rows: list[tuple[Any, ...]] = []
            if w_tags is not None:
                dedup_wt: dict[tuple[int, str, str], tuple[Any, ...]] = {}
                for wt in w_tags:
                    tname = str(wt.get("tag_name") or wt.get("name") or "").strip()
                    if not wt.get("work_id") or not tname:
                        continue
                    wid, tsrc = int(wt["work_id"]), _norm_tag_source(wt.get("tag_source"))
                    ns = str(wt.get("namespace") or "general").strip().lower() or "general"
                    tr = str(wt.get("translated_name") or "").strip() or tdict.format_translated_name(tname)
                    sc, hp = float(wt.get("score") or 0.0), max(1, int(wt.get("hit_pages") or 1))
                    key = (wid, tname.lower(), tsrc)
                    if key not in dedup_wt or sc > float(dedup_wt[key][5]):
                        dedup_wt[key] = (wid, tname, tr, ns, tsrc, sc, hp, ts)
                wt_rows = list(dedup_wt.values())
            elif auto_sources:
                for wid, tsrc in sorted(auto_sources.items()):
                    mmap = auto_meta.get((wid, tsrc), {})
                    pmap = prev_work_meta.get((wid, tsrc), {})
                    for ar in conn.execute(
                        "SELECT tag_name, MAX(score) AS max_score, COUNT(DISTINCT media_id) AS hit_pages "
                        "FROM ai_media_tags WHERE work_id = ? GROUP BY LOWER(tag_name)", (wid,)
                    ).fetchall():
                        tname = str(ar["tag_name"] or "").strip()
                        if tname:
                            tkey = tname.lower()
                            ns, tr = mmap.get(tkey) or pmap.get(tkey) or ("general", "")
                            wt_rows.append((
                                wid, tname, tr or tdict.format_translated_name(tname),
                                ns, tsrc, float(ar["max_score"] or 0.0), int(ar["hit_pages"] or 1), ts,
                            ))
            if wt_rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO ai_work_tags "
                    "(work_id, tag_name, translated_name, namespace, tag_source, score, hit_pages, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    wt_rows,
                )
                upserted_wt = len(wt_rows)
            _refresh_work_summaries(conn, sorted_wids, w_sums, ts, rating_floors=rating_floors)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {
        "affected_work_ids": sorted_wids, "updated_media_count": len(m_items),
        "upserted_work_tags": upserted_wt, "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


def sync_works_fts_batch(
    db: MediaDatabase, work_ids: list[int], thresholds: dict[str, float] | None = None, *, chunk_size: int = 64
) -> dict[str, Any]:
    """按微批刷新受影响作品的 works_fts 与 works_fts_short，避免长事务阻塞前台。"""
    t0 = time.perf_counter()
    ids = sorted({int(w) for w in (work_ids or []) if int(w) > 0})
    if not ids:
        return {"synced_count": 0, "work_ids": [], "elapsed_ms": 0.0}
    synced = sync_works_fts_bulk(
        db, ids, chunk_size=max(1, int(chunk_size or 64)), ai_thresholds=resolve_ai_tag_thresholds(db, thresholds)
    )
    return {"synced_count": synced, "work_ids": ids, "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2)}


def clear_folder_ai_data(
    db: MediaDatabase,
    creator_id: int,
    work_ids: list[int] | None = None,
    *,
    thresholds: dict[str, float] | None = None,
    chunk_size: int = 200,
) -> dict[str, Any]:
    """按文件夹分批短事务清空 AI 表并重刷受影响作品 FTS（无痕还原，不碰原站标签）。"""
    cid = int(creator_id)
    with db._write_lock:
        conn = db._get_conn()
        if work_ids is not None:
            req_ids = sorted({int(w) for w in work_ids if int(w) > 0})
            if not req_ids:
                return {"creator_id": cid, "cleared_work_ids": [], "cleared_work_count": 0}
            rows = conn.execute(
                "SELECT id FROM works WHERE creator_id = ? AND id IN (SELECT value FROM json_each(?))",
                (cid, json.dumps(req_ids)),
            ).fetchall()
        else:
            rows = conn.execute("SELECT id FROM works WHERE creator_id = ?", (cid,)).fetchall()
        target_ids = sorted(int(r[0]) for r in rows)
    if not target_ids:
        return {"creator_id": cid, "cleared_work_ids": [], "cleared_work_count": 0}

    step = max(1, int(chunk_size or 200))
    for i in range(0, len(target_ids), step):
        chunk = target_ids[i : i + step]
        ids_json = json.dumps(chunk)
        with db._write_lock:
            conn = db._get_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for tbl in ("media_faces", "ai_media_tags", "ai_work_tags", "media_ai_state", "work_ai_summary"):
                    conn.execute(f"DELETE FROM {tbl} WHERE work_id IN (SELECT value FROM json_each(?))", (ids_json,))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
    sync_works_fts_batch(db, target_ids, thresholds=thresholds)
    return {"creator_id": cid, "cleared_work_ids": target_ids, "cleared_work_count": len(target_ids)}


def set_work_rating_locked(
    db: MediaDatabase, work_id: int, rating_level: str, *, locked: bool = True, now_ts: int | None = None
) -> dict[str, Any] | None:
    """人工修改作品分级并置 rating_locked = 1（自动重跑时不可覆盖）。"""
    wid, lv = int(work_id), str(rating_level or "").strip().lower()
    if lv not in _VALID_RATING_SET:
        raise ValueError(f"无效的 rating_level: {rating_level!r}，允许值: {', '.join(VALID_RATING_LEVELS)}")
    ts, lock_int = _now_ts(now_ts), (1 if locked else 0)
    with db._write_lock:
        conn = db._get_conn()
        if conn.execute("SELECT 1 FROM works WHERE id = ?", (wid,)).fetchone() is None:
            return None
        conn.execute("BEGIN IMMEDIATE;")
        try:
            conn.execute(
                "INSERT INTO work_ai_summary (work_id, rating_level, rating_locked, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(work_id) DO UPDATE SET "
                "rating_level=excluded.rating_level, rating_locked=excluded.rating_locked, updated_at=excluded.updated_at",
                (wid, lv, lock_int, ts),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"work_id": wid, "rating_level": lv, "rating_locked": bool(locked), "updated_at": ts}


def get_model_coverage_stats(db: MediaDatabase) -> dict[str, Any]:
    """统计当前分库各 wd_model / face_model 覆盖的作品数与媒体数。"""
    conn = db._get_conn()
    total_works = int(conn.execute("SELECT COUNT(*) FROM works WHERE trashed_at = 0").fetchone()[0] or 0)
    total_media = int(
        conn.execute("SELECT COUNT(*) FROM media_files mf JOIN works w ON w.id = mf.work_id WHERE w.trashed_at = 0").fetchone()[0] or 0
    )

    cov_row = conn.execute(
        "SELECT COUNT(DISTINCT CASE WHEN mas.wd_done = 1 THEN mas.work_id END), "
        "COUNT(DISTINCT CASE WHEN mas.face_done = 1 THEN mas.work_id END) "
        "FROM media_ai_state mas JOIN works w ON w.id = mas.work_id WHERE w.trashed_at = 0"
    ).fetchone()
    tagged_works, faced_works = int(cov_row[0] or 0), int(cov_row[1] or 0)

    def _agg_models(done_col: str, model_col: str) -> dict[str, dict[str, int]]:
        rows = conn.execute(
            f"SELECT mas.{model_col} AS model, COUNT(DISTINCT mas.work_id) AS works, COUNT(DISTINCT mas.media_id) AS media "
            f"FROM media_ai_state mas JOIN works w ON w.id = mas.work_id "
            f"WHERE w.trashed_at = 0 AND mas.{done_col} = 1 AND mas.{model_col} != '' "
            f"GROUP BY mas.{model_col} ORDER BY works DESC, model ASC"
        ).fetchall()
        return {str(r["model"]): {"works": int(r["works"] or 0), "media": int(r["media"] or 0)} for r in rows}

    wd_models = _agg_models("wd_done", "wd_model") if tagged_works > 0 else {}
    wd_model_precisions: list[dict[str, Any]] = []
    if tagged_works > 0:
        prec_rows = conn.execute(
            "SELECT mas.wd_model AS model_id, "
            "CASE WHEN mas.wd_precision = 'fp16' THEN 'fp16' ELSE 'fp32' END AS precision, "
            "COUNT(DISTINCT mas.work_id) AS works, COUNT(*) AS media "
            "FROM media_ai_state mas JOIN works w ON w.id = mas.work_id "
            "WHERE w.trashed_at = 0 AND mas.wd_done = 1 AND mas.wd_model != '' "
            "GROUP BY mas.wd_model, CASE WHEN mas.wd_precision = 'fp16' THEN 'fp16' ELSE 'fp32' END "
            "ORDER BY model_id ASC, precision ASC"
        ).fetchall()
        wd_model_precisions = [
            {"model_id": str(r["model_id"]), "precision": str(r["precision"]), "works": int(r["works"] or 0), "media": int(r["media"] or 0)}
            for r in prec_rows
        ]
    face_models = _agg_models("face_done", "face_model") if faced_works > 0 else {}
    return {
        "total_works": total_works, "total_media": total_media,
        "tagged_works": tagged_works, "faced_works": faced_works,
        "wd_models": wd_models, "face_models": face_models,
        "wd_model_precisions": wd_model_precisions,
    }
