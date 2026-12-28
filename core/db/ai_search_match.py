# @role: 搜索结果多图命中分页封面投影与最优页择优
"""当搜索表达式含正向标签条件时，为非图集多图作品批量投影最优命中分页封面。"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..tag_dict import default_tag_dict
from .ai_tag_ops import resolve_ai_tag_thresholds
from .capabilities import load_manifest_capabilities
from .helpers import BUILTIN_TAG_TRANSLATIONS


def _clean_tag_token(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return raw.strip().lstrip("#").strip()


def _collect_positive_tokens(node: Any, *, negated: bool = False) -> list[str]:
    if not isinstance(node, dict):
        return []
    op = node.get("op")
    if op == "not":
        return _collect_positive_tokens(node.get("child"), negated=not negated)
    if negated:
        return []
    if op == "atom":
        if node.get("kind") == "tag":
            tok = _clean_tag_token(node.get("value"))
            return [tok] if tok else []
        return []
    if op in ("and", "or"):
        out: list[str] = []
        for ch in node.get("children") or []:
            out.extend(_collect_positive_tokens(ch, negated=False))
        return out
    return []


def _extract_groups_from_ast(node: Any, *, negated: bool = False) -> list[list[str]]:
    if not isinstance(node, dict):
        return []
    op = node.get("op")
    if op == "not":
        return _extract_groups_from_ast(node.get("child"), negated=not negated)
    if negated:
        return []
    if op == "atom":
        if node.get("kind") == "tag":
            tok = _clean_tag_token(node.get("value"))
            return [[tok]] if tok else []
        return []
    if op == "and":
        groups: list[list[str]] = []
        for ch in node.get("children") or []:
            groups.extend(_extract_groups_from_ast(ch, negated=False))
        return groups
    if op == "or":
        merged: list[str] = []
        seen: set[str] = set()
        for ch in node.get("children") or []:
            for tok in _collect_positive_tokens(ch, negated=False):
                tl = tok.lower()
                if tl not in seen:
                    seen.add(tl)
                    merged.append(tok)
        return [merged] if merged else []
    return []


def _extract_positive_tag_groups(parsed_q: dict[str, Any] | None) -> list[list[str]]:
    """提取正向标签条件组（忽略否定项）；优先遍历 AST，无 AST 时回退读取 tags 与 or_groups。"""
    if not isinstance(parsed_q, dict):
        return []
    ast = parsed_q.get("ast")
    if isinstance(ast, dict):
        return _extract_groups_from_ast(ast, negated=False)

    groups: list[list[str]] = []
    for raw_tag in parsed_q.get("tags") or []:
        tok = _clean_tag_token(raw_tag)
        if tok:
            groups.append([tok])
    for raw_grp in parsed_q.get("or_groups") or []:
        if not isinstance(raw_grp, (list, tuple, set)):
            continue
        toks: list[str] = []
        seen: set[str] = set()
        for raw_tok in raw_grp:
            tok = _clean_tag_token(raw_tok)
            if tok and tok.lower() not in seen:
                seen.add(tok.lower())
                toks.append(tok)
        if toks:
            groups.append(toks)
    return groups


def _expand_group_terms(raw_groups: list[list[str]]) -> tuple[dict[str, set[int]], list[str]]:
    """将正向标签条件组展开为小写检索词 -> 条件组索引集合，兼容中文与内置译名。"""
    tdict = default_tag_dict()
    term_to_groups: dict[str, set[int]] = {}
    expand_cache: dict[str, set[str]] = {}

    def _expand_token(tok: str) -> set[str]:
        tl = tok.lower()
        cached = expand_cache.get(tl)
        if cached is not None:
            return cached
        terms: set[str] = {tl}
        for k_raw, v_trans in BUILTIN_TAG_TRANSLATIONS.items():
            if tl == k_raw.lower() or tl == v_trans.lower():
                terms.add(k_raw.lower())
                terms.add(v_trans.lower())
        for exp in tdict.expand_search_terms(tok, max_terms=40, exact_only=True):
            ex_clean = str(exp or "").strip().lower()
            if ex_clean:
                terms.add(ex_clean)
        expand_cache[tl] = terms
        return terms

    for grp_idx, grp_tokens in enumerate(raw_groups):
        for tok in grp_tokens:
            for term in _expand_token(tok):
                term_to_groups.setdefault(term, set()).add(grp_idx)

    return term_to_groups, sorted(term_to_groups)


def _is_gallery_source(db: Any, source: str, cache: dict[str, bool]) -> bool:
    """基于 SourceCapabilities 判定是否图集（work_as_folder），严禁硬编码站点名。"""
    src = str(source or "").strip().lower()
    if src in cache:
        return cache[src]
    caps = None
    get_caps = getattr(db, "get_capabilities", None)
    if callable(get_caps):
        try:
            caps = get_caps(src or None)
        except Exception:
            caps = None
    if caps is None:
        direct_caps = getattr(db, "capabilities", None)
        if direct_caps is not None:
            caps = direct_caps
        elif src:
            caps = load_manifest_capabilities(src)
    is_gallery = bool(getattr(caps, "work_as_folder", False))
    cache[src] = is_gallery
    return is_gallery


def _fetch_work_tag_thresholds(
    conn: Any,
    work_ids: list[int],
    tag_names: list[str],
    thresholds: dict[str, float],
    default_th: float,
) -> dict[tuple[int, str], float]:
    """批量查询 ai_work_tags 的 namespace 对应精确阈值；若同词多来源取最宽松阈值以对齐 EXISTS 语义。"""
    out: dict[tuple[int, str], float] = {}
    if not work_ids or not tag_names:
        return out
    try:
        rows = conn.execute(
            """
            SELECT work_id, LOWER(tag_name), LOWER(namespace)
            FROM ai_work_tags
            WHERE work_id IN (SELECT value FROM json_each(?))
              AND tag_name IN (SELECT value FROM json_each(?))
            """,
            (json.dumps(work_ids), json.dumps(tag_names, ensure_ascii=False)),
        ).fetchall()
    except sqlite3.OperationalError:
        return out

    for r in rows:
        wid = int(r[0])
        tname = str(r[1] or "").strip().lower()
        ns = str(r[2] or "general").strip().lower()
        th = float(thresholds.get(ns, default_th))
        key = (wid, tname)
        prev = out.get(key)
        if prev is None or th < prev:
            out[key] = th
    return out


def apply_matched_media_covers(
    db: Any,
    conn: Any,
    items: list[dict[str, Any]],
    parsed_q: dict[str, Any],
    *,
    ai_thresholds: dict[str, float] | None = None,
) -> None:
    """
    当搜索表达式含正向标签条件时，对当前单库内的非图集多图作品批量查询 ai_media_tags
    最优命中分页，将封面投影覆写为该命中分页缩略图与 media_index。
    """
    if not items or not parsed_q:
        return

    raw_groups = _extract_positive_tag_groups(parsed_q)
    if not raw_groups:
        return

    gallery_cache: dict[str, bool] = {}
    candidates: dict[int, list[dict[str, Any]]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        if raw_id is None or isinstance(raw_id, bool):
            continue
        try:
            wid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if wid <= 0:
            continue
        if int(item.get("media_count") or 0) <= 1:
            continue
        if _is_gallery_source(db, str(item.get("source") or ""), gallery_cache):
            continue
        candidates.setdefault(wid, []).append(item)

    if not candidates:
        return

    try:
        has_media_tags = conn.execute("SELECT 1 FROM ai_media_tags LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError:
        return
    if not has_media_tags:
        return

    term_to_groups, all_terms = _expand_group_terms(raw_groups)
    if not all_terms:
        return

    thresholds = resolve_ai_tag_thresholds(db, ai_thresholds)
    default_th = float(thresholds.get("general", 0.35))
    min_th = min((float(v) for v in thresholds.values()), default=0.0)

    try:
        rows = conn.execute(
            """
            SELECT amt.work_id, amt.media_id, amt.tag_name, amt.score,
                   mf.media_index, mf.rel_path, mf.media_type,
                   mf.width, mf.height, mf.duration_ms
            FROM ai_media_tags amt
            JOIN media_files mf ON mf.id = amt.media_id
            WHERE amt.work_id IN (SELECT value FROM json_each(?))
              AND amt.tag_name IN (SELECT value FROM json_each(?))
              AND amt.score >= ?
            """,
            (
                json.dumps(sorted(candidates)),
                json.dumps(all_terms, ensure_ascii=False),
                min_th,
            ),
        ).fetchall()
    except sqlite3.OperationalError:
        return

    if not rows:
        return

    hit_wids = sorted({int(r[0]) for r in rows})
    hit_tags = sorted({str(r[2] or "").strip().lower() for r in rows if str(r[2] or "").strip()})
    exact_th_map = _fetch_work_tag_thresholds(conn, hit_wids, hit_tags, thresholds, default_th)

    # work_id -> media_id -> 聚合统计字典
    per_work_media: dict[int, dict[int, dict[str, Any]]] = {}
    for r in rows:
        wid = int(r[0])
        if wid not in candidates:
            continue
        mid = int(r[1])
        tag_low = str(r[2] or "").strip().lower()
        groups_for_tag = term_to_groups.get(tag_low)
        if not groups_for_tag:
            continue
        score = float(r[3] or 0.0)
        exact_th = exact_th_map.get((wid, tag_low), default_th)
        if score < exact_th:
            continue

        media_map = per_work_media.setdefault(wid, {})
        entry = media_map.get(mid)
        if entry is None:
            entry = {
                "media_index": int(r[4] or 0),
                "rel_path": str(r[5] or ""),
                "media_type": str(r[6] or ""),
                "width": int(r[7] or 0),
                "height": int(r[8] or 0),
                "duration_ms": int(r[9] or 0),
                "hit_groups": set(groups_for_tag),
                "score_sum": score,
            }
            media_map[mid] = entry
        else:
            entry["hit_groups"].update(groups_for_tag)
            entry["score_sum"] += score

    for wid, media_map in per_work_media.items():
        if not media_map:
            continue
        best = min(
            media_map.values(),
            key=lambda e: (-len(e["hit_groups"]), -float(e["score_sum"]), int(e["media_index"])),
        )
        best_idx = int(best["media_index"])
        best_rel = best["rel_path"]
        best_type = best["media_type"]
        best_w = int(best["width"] or 0)
        best_h = int(best["height"] or 0)
        best_dur = int(best["duration_ms"] or 0)

        for item in candidates[wid]:
            item["media_index"] = best_idx
            if best_rel:
                item["cover_rel_path"] = best_rel
                item["cover_type"] = best_type or item.get("cover_type") or "image"
                if best_w > 0 and best_h > 0:
                    item["cover_width"] = best_w
                    item["cover_height"] = best_h
                item["cover_duration_ms"] = best_dur
