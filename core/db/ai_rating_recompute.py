# @role: 分库 0-GPU 内容分级重算批量读取与 diff-only 事务写入原语（纯 DB 层）
"""分库 0-GPU 内容分级重算批量读取与事务写入原语。

职责与不变量：
- 纯 DB 层模块，严禁反向导入 core/tagger/、core/routes/、core/server/。
- 读查询（COUNT / Q1~Q5）不持有 db._write_lock，依赖 SQLite WAL 与线程本地连接并发读。
- Q1 通过 idx_media_ai_state_work 做 keyset 游标分页；Q2~Q5 批量拉取作品的全部页面与标签（零 N+1）。
- apply_rating_recompute_updates 在变更列表全空时直接返回 (0, 0)，绝不获取 db._write_lock。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import sqlite3
from typing import TYPE_CHECKING, Any, Sequence

from .ai_tag_ops import _now_ts

if TYPE_CHECKING:
    from .database import MediaDatabase


@dataclass
class RatingRecomputeBatch:
    """单批待重算作品的结构化只读快照。"""

    work_ids: list[int] = field(default_factory=list)
    last_work_id: int = 0
    media_states: list[dict[str, Any]] = field(default_factory=list)
    work_summaries: dict[int, dict[str, Any]] = field(default_factory=dict)
    work_tags_by_work: dict[int, dict[str, tuple[str, str]]] = field(default_factory=dict)
    media_tags_by_media: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    origin_tags_by_work: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    extra_meta_by_work: dict[int, dict[str, Any]] = field(default_factory=dict)


def _safe_json_obj(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return json.loads(raw)
        except Exception:
            return None
    return None


def count_recomputable_works(db: MediaDatabase) -> int:
    """统计分库中至少含一页 wd_done=1 的作品总数（无写锁）。"""
    row = db._get_conn().execute(
        "SELECT COUNT(DISTINCT work_id) FROM media_ai_state WHERE wd_done = 1"
    ).fetchone()
    return int(row[0] or 0) if row is not None else 0


def fetch_rating_recompute_batch(
    db: MediaDatabase,
    after_work_id: int,
    limit_works: int = 200,
) -> RatingRecomputeBatch:
    """按 work_id keyset 游标批量拉取待重算作品的全页状态、汇总与标签（零 N+1，无写锁）。"""
    step = max(1, int(limit_works or 200))
    cursor_wid = max(0, int(after_work_id or 0))
    conn = db._get_conn()

    # Q1: keyset 游标走 idx_media_ai_state_work
    wid_rows = conn.execute(
        "SELECT DISTINCT work_id FROM media_ai_state "
        "WHERE wd_done = 1 AND work_id > ? "
        "ORDER BY work_id ASC LIMIT ?",
        (cursor_wid, step),
    ).fetchall()
    if not wid_rows:
        return RatingRecomputeBatch(last_work_id=cursor_wid)

    work_ids = [int(r[0]) for r in wid_rows]
    placeholders = ",".join("?" for _ in work_ids)
    wid_params = tuple(work_ids)

    # Q2: 拉取这些作品的全部页面（含非 wd_done=1 页），供多页作品原子级最大值聚合
    ms_rows = conn.execute(
        f"SELECT media_id, work_id, wd_done, wd14_rating_json, rating_scores_json, rating_level "
        f"FROM media_ai_state WHERE work_id IN ({placeholders})",
        wid_params,
    ).fetchall()
    media_states = [
        {
            "media_id": int(r["media_id"]),
            "work_id": int(r["work_id"]),
            "wd_done": int(r["wd_done"] or 0),
            "wd14_rating_json": r["wd14_rating_json"],
            "rating_scores_json": r["rating_scores_json"],
            "rating_level": str(r["rating_level"] or ""),
        }
        for r in ms_rows
    ]

    # Q3: 作品级汇总与人工锁定标志
    ws_rows = conn.execute(
        f"SELECT work_id, rating_level, rating_locked "
        f"FROM work_ai_summary WHERE work_id IN ({placeholders})",
        wid_params,
    ).fetchall()
    work_summaries = {
        int(r["work_id"]): {
            "work_id": int(r["work_id"]),
            "rating_level": str(r["rating_level"] or ""),
            "rating_locked": int(r["rating_locked"] or 0),
        }
        for r in ws_rows
    }

    # Q4: 作品级标签元数据（namespace / translated_name）
    wt_rows = conn.execute(
        f"SELECT work_id, tag_name, namespace, translated_name "
        f"FROM ai_work_tags WHERE work_id IN ({placeholders})",
        wid_params,
    ).fetchall()
    work_tags_by_work: dict[int, dict[str, tuple[str, str]]] = {}
    for r in wt_rows:
        tname = str(r["tag_name"] or "").strip()
        if not tname:
            continue
        wid = int(r["work_id"])
        ns = str(r["namespace"] or "general").strip().lower() or "general"
        tr = str(r["translated_name"] or "").strip()
        tmap = work_tags_by_work.setdefault(wid, {})
        key = tname.lower()
        prev = tmap.get(key)
        if prev is None:
            tmap[key] = (ns, tr)
        else:
            prev_ns, prev_tr = prev
            merged_ns = ns if (prev_ns == "general" and ns != "general") else prev_ns
            merged_tr = prev_tr or tr
            tmap[key] = (merged_ns, merged_tr)

    # Q5: 单页级标签及置信度
    mt_rows = conn.execute(
        f"SELECT media_id, work_id, tag_name, score "
        f"FROM ai_media_tags WHERE work_id IN ({placeholders})",
        wid_params,
    ).fetchall()
    media_tags_by_media: dict[int, list[dict[str, Any]]] = {}
    for r in mt_rows:
        tname = str(r["tag_name"] or "").strip()
        if not tname:
            continue
        mid = int(r["media_id"])
        media_tags_by_media.setdefault(mid, []).append(
            {
                "tag_name": tname,
                "score": r["score"],
            }
        )

    # Q6: 批量读取原站 works.tags_json 与 extra_metadata_json（零 N+1）
    origin_tags_by_work: dict[int, list[dict[str, Any]]] = {}
    origin_seen: dict[int, set[str]] = {}
    extra_meta_by_work: dict[int, dict[str, Any]] = {}
    try:
        wm_rows = conn.execute(
            f"SELECT id, tags_json, extra_metadata_json FROM works WHERE id IN ({placeholders})",
            wid_params,
        ).fetchall()
    except sqlite3.OperationalError:
        wm_rows = []
    for r in wm_rows:
        wid = int(r["id"])
        meta = _safe_json_obj(r["extra_metadata_json"])
        if isinstance(meta, dict):
            extra_meta_by_work[wid] = meta
        tlist = _safe_json_obj(r["tags_json"])
        if isinstance(tlist, list):
            bucket = origin_tags_by_work.setdefault(wid, [])
            seen = origin_seen.setdefault(wid, set())
            for item in tlist:
                if isinstance(item, dict):
                    name = str(item.get("name") or item.get("tag_name") or "").strip()
                    if name and name.lower() not in seen:
                        seen.add(name.lower())
                        bucket.append(item)
                elif isinstance(item, str) and item.strip():
                    name = item.strip()
                    if name.lower() not in seen:
                        seen.add(name.lower())
                        bucket.append({"name": name, "namespace": "general"})

    # Q7: 批量合并 work_tags/tags 关系表中的原站标签
    try:
        rel_rows = conn.execute(
            f"SELECT wt.work_id, t.name, t.translated_name, t.namespace "
            f"FROM work_tags wt JOIN tags t ON t.id = wt.tag_id "
            f"WHERE wt.work_id IN ({placeholders})",
            wid_params,
        ).fetchall()
    except sqlite3.OperationalError:
        rel_rows = []
    for r in rel_rows:
        wid = int(r["work_id"])
        name = str(r["name"] or "").strip()
        if not name:
            continue
        seen = origin_seen.setdefault(wid, set())
        if name.lower() not in seen:
            seen.add(name.lower())
            origin_tags_by_work.setdefault(wid, []).append({
                "name": name,
                "translated_name": str(r["translated_name"] or "").strip(),
                "namespace": str(r["namespace"] or "general").strip().lower() or "general",
            })

    return RatingRecomputeBatch(
        work_ids=work_ids,
        last_work_id=work_ids[-1],
        media_states=media_states,
        work_summaries=work_summaries,
        work_tags_by_work=work_tags_by_work,
        media_tags_by_media=media_tags_by_media,
        origin_tags_by_work=origin_tags_by_work,
        extra_meta_by_work=extra_meta_by_work,
    )


def apply_rating_recompute_updates(
    db: MediaDatabase,
    media_updates: Sequence[tuple[str, int]],
    work_updates: Sequence[tuple[str, int]],
    *,
    now_ts: int | None = None,
) -> tuple[int, int]:
    """在单事务 BEGIN IMMEDIATE 中仅写入发生变化的媒体与作品分级；全空时零写锁快退。

    参数格式：
    - media_updates: [(new_rating_level, media_id), ...]
    - work_updates: [(new_rating_level, work_id), ...]
    """
    m_list = list(media_updates)
    w_list = list(work_updates)
    if not m_list and not w_list:
        return 0, 0

    ts = _now_ts(now_ts)
    updated_media = 0
    updated_works = 0
    with db._write_lock:
        conn = db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            for new_lv, mid in m_list:
                cur = conn.execute(
                    "UPDATE media_ai_state SET rating_level = ?, updated_at = ? WHERE media_id = ?",
                    (str(new_lv), ts, int(mid)),
                )
                updated_media += max(0, int(cur.rowcount or 0))
            for new_lv, wid in w_list:
                cur = conn.execute(
                    "UPDATE work_ai_summary SET rating_level = ?, updated_at = ? "
                    "WHERE work_id = ? AND rating_locked = 0",
                    (str(new_lv), ts, int(wid)),
                )
                updated_works += max(0, int(cur.rowcount or 0))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return updated_media, updated_works
