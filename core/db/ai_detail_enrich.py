# @role: 作品详情 AI 标签与单页标签分类增强注入
"""将作品级与单页级 AI 标签（含词典中英分类与可信度）及评分汇总注入作品详情字典。

严格隔离：绝不修改 `detail_dict["tags"]`，保持原站标签纯净。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..tag_lexicon import default_ai_tag_lexicon
from .ai_tag_ops import build_ai_threshold_sql, resolve_ai_tag_thresholds


def _normalize_namespace(raw: Any) -> str:
    return str(raw or "general").strip().lower() or "general"


def _normalize_tag_source(raw: Any) -> str:
    return str(raw or "wd14").strip().lower() or "wd14"


def _round_score(raw: Any) -> float:
    try:
        return round(float(raw or 0.0), 4)
    except (TypeError, ValueError):
        return 0.0


def attach_work_ai_detail(
    db: Any,
    conn: Any,
    work_id: int,
    detail_dict: dict[str, Any],
    *,
    ai_thresholds: dict[str, float] | None = None,
) -> None:
    """为作品详情字典注入作品级 `ai_tags`、单页级 `media_files[i]["ai_tags"]` 及评分汇总。

    严禁触碰或污染 `detail_dict["tags"]`。
    """
    if not isinstance(detail_dict, dict):
        return

    media_files = detail_dict.get("media_files")
    if isinstance(media_files, list):
        for mf in media_files:
            if isinstance(mf, dict):
                mf["ai_tags"] = []

    detail_dict["ai_tags"] = []
    detail_dict.setdefault("rating_level", "")
    detail_dict.setdefault("rating_locked", False)

    if conn is None:
        return

    thresholds = resolve_ai_tag_thresholds(db, ai_thresholds)
    default_general_th = float(thresholds.get("general", 0.35))
    th_sql, th_params = build_ai_threshold_sql(thresholds)
    lexicon = default_ai_tag_lexicon()

    # 1. 作品级 AI 标签 + 全量元数据映射（单次 SQL 查询，兼顾动态阈值过滤与单页 namespace 还原）
    tag_meta_map: dict[str, tuple[str, str, str]] = {}
    work_ai_tags: list[dict[str, Any]] = []
    seen_work_tags: set[str] = set()
    try:
        wt_rows = conn.execute(
            f"""
            SELECT tag_name, translated_name, namespace, tag_source, score,
                   CASE WHEN ({th_sql}) THEN 1 ELSE 0 END AS pass_th
            FROM ai_work_tags
            WHERE work_id = ?
            ORDER BY score DESC, tag_name ASC
            """,
            [*th_params, work_id],
        ).fetchall()
    except sqlite3.OperationalError:
        wt_rows = []

    for row in wt_rows:
        tag_name = str(row["tag_name"] or "").strip()
        if not tag_name:
            continue
        tkey = tag_name.lower()
        ns = _normalize_namespace(row["namespace"])
        tr = str(row["translated_name"] or "").strip()
        tsrc = _normalize_tag_source(row["tag_source"])

        prev = tag_meta_map.get(tkey)
        if prev is None:
            tag_meta_map[tkey] = (ns, tr, tsrc)
        else:
            prev_ns, prev_tr, prev_src = prev
            merged_ns = prev_ns if prev_ns != "general" else ns
            merged_tr = prev_tr or tr
            merged_src = prev_src or tsrc
            if (merged_ns, merged_tr, merged_src) != prev:
                tag_meta_map[tkey] = (merged_ns, merged_tr, merged_src)

        if int(row["pass_th"] or 0) != 1 or tkey in seen_work_tags:
            continue
        seen_work_tags.add(tkey)
        base_tag = {
            "name": tag_name,
            "translated_name": tr,
            "namespace": ns,
            "tag_source": tsrc,
            "score": _round_score(row["score"]),
        }
        work_ai_tags.append(lexicon.enrich_ai_tag(base_tag))

    work_ai_tags.sort(key=lambda t: (-float(t.get("score") or 0.0), str(t.get("name") or "")))
    detail_dict["ai_tags"] = work_ai_tags

    # 2. 单页级 AI 标签（单次批量 SQL 查询本作品全部 ai_media_tags，按 namespace 精确阈值过滤）
    if isinstance(media_files, list) and media_files:
        by_media_id: dict[int, list[dict[str, Any]]] = {}
        try:
            mt_rows = conn.execute(
                """
                SELECT media_id, tag_name, score
                FROM ai_media_tags
                WHERE work_id = ?
                ORDER BY media_id ASC, score DESC, tag_name ASC
                """,
                (work_id,),
            ).fetchall()
        except sqlite3.OperationalError:
            mt_rows = []

        for row in mt_rows:
            tag_name = str(row["tag_name"] or "").strip()
            if not tag_name:
                continue
            mid = int(row["media_id"])
            tkey = tag_name.lower()
            meta = tag_meta_map.get(tkey)
            if meta is not None:
                ns, tr, tsrc = meta
            else:
                lex_meta = lexicon.lookup_tag(tag_name)
                lex_cat = str(lex_meta.get("category") or "").strip().lower()
                ns = "character" if lex_cat == "character" else "general"
                tr = str(lex_meta.get("zh") or "").strip()
                tsrc = "wd14"
            try:
                raw_score = float(row["score"] or 0.0)
            except (TypeError, ValueError):
                raw_score = 0.0
            th = float(thresholds.get(ns, default_general_th))
            if raw_score < th:
                continue
            base_tag = {
                "name": tag_name,
                "translated_name": tr,
                "namespace": ns,
                "tag_source": tsrc,
                "score": _round_score(raw_score),
            }
            by_media_id.setdefault(mid, []).append(lexicon.enrich_ai_tag(base_tag))

        for items in by_media_id.values():
            items.sort(key=lambda t: (-float(t.get("score") or 0.0), str(t.get("name") or "")))

        for mf in media_files:
            if not isinstance(mf, dict):
                continue
            try:
                mid = int(mf["id"]) if mf.get("id") is not None else None
            except (TypeError, ValueError):
                mid = None
            if mid is not None and mid in by_media_id:
                mf["ai_tags"] = by_media_id[mid]

    # 3. 作品级 AI 评分汇总
    try:
        ai_sum_row = conn.execute(
            "SELECT rating_level, rating_locked FROM work_ai_summary WHERE work_id = ?",
            (work_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        ai_sum_row = None

    detail_dict["rating_level"] = str(ai_sum_row["rating_level"] or "") if ai_sum_row is not None else ""
    detail_dict["rating_locked"] = bool(ai_sum_row["rating_locked"]) if ai_sum_row is not None else False
