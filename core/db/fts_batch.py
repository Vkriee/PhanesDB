# @role: db
"""批量 FTS5 同步引擎：基于 json_each 集合读取与 executemany 写回，消除 N+1 查询。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from typing import Any

from ..tag_dict import default_tag_dict
from .helpers import build_short_fts_grams

DEFAULT_AI_TAG_THRESHOLDS: dict[str, float] = {"general": 0.45, "character": 0.85}


def _merge_thresholds(target: dict[str, float], source: Any) -> None:
    if not isinstance(source, dict):
        return
    for k, v in source.items():
        if v is not None:
            target[str(k).strip().lower()] = float(v)


def resolve_fts_ai_thresholds(db_or_thresholds: Any | None = None) -> dict[str, float]:
    """解析 FTS 同步使用的 AI 标签过滤阈值（零跨模块导入，与 ai_tag_ops 默认值一致）。"""
    merged = dict(DEFAULT_AI_TAG_THRESHOLDS)
    if isinstance(db_or_thresholds, dict):
        _merge_thresholds(merged, db_or_thresholds)
    elif db_or_thresholds is not None:
        _merge_thresholds(merged, getattr(db_or_thresholds, "_ai_tag_thresholds", None))
    return merged


def _build_ai_threshold_sql(
    thresholds: dict[str, float] | None = None,
    *,
    col_score: str = "score",
    col_namespace: str = "namespace",
) -> tuple[str, list[Any]]:
    """构造按 namespace 动态过滤 score 的 SQL 表达式与参数列表。"""
    eff = resolve_fts_ai_thresholds(thresholds)
    default_th = float(eff.get("general", DEFAULT_AI_TAG_THRESHOLDS["general"]))
    special = [(k, float(v)) for k, v in sorted(eff.items()) if k != "general"]
    if not special:
        return f"{col_score} >= ?", [default_th]
    when_parts = ["WHEN ? THEN ?" for _ in special]
    params: list[Any] = [item for pair in special for item in pair] + [default_th]
    return f"{col_score} >= CASE LOWER({col_namespace}) {' '.join(when_parts)} ELSE ? END", params


def _normalize_work_ids(work_row_ids: Iterable[int]) -> list[int]:
    """去重保序并转为正整数 work rowid，跳过无效值。"""
    seen: set[int] = set()
    out: list[int] = []
    for raw in work_row_ids or ():
        if isinstance(raw, bool):
            continue
        try:
            wid = int(raw)
        except (TypeError, ValueError):
            continue
        if wid > 0 and wid not in seen:
            seen.add(wid)
            out.append(wid)
    return out


def _push_fts_tag(
    name: Any,
    translated_name: Any,
    *,
    tags_parts: list[str],
    seen_terms: set[str],
    tdict: Any,
    term_cache: dict[str, list[str]],
) -> None:
    """将单个标签及其词典扩展词、译名分段按小写去重追加到 tags_parts。"""
    n = str(name or "").strip()
    if n:
        for cand in (f"#{n}", n):
            cl = cand.lower()
            if cl not in seen_terms:
                tags_parts.append(cand)
                seen_terms.add(cl)
        cached = term_cache.get(n)
        if cached is None:
            cached = tdict.get_all_terms(n)
            term_cache[n] = cached
        for term in cached:
            tl = term.lower()
            if tl not in seen_terms:
                tags_parts.append(term)
                seen_terms.add(tl)
    for seg in str(translated_name or "").split("/"):
        s = seg.strip()
        if s:
            sl = s.lower()
            if sl not in seen_terms:
                tags_parts.append(s)
                seen_terms.add(sl)


def sync_works_fts_in_conn(
    conn: sqlite3.Connection,
    work_row_ids: Iterable[int],
    *,
    ai_thresholds: dict[str, float] | None = None,
    skip_ai_tags: bool = False,
) -> int:
    """在调用方现有连接与事务内批量重建指定作品的 works_fts 与 works_fts_short。

    返回值与 `ai_tag_ops.sync_works_fts_batch` 的 `synced_count` 语义保持一致：
    返回本次去重后实际处理的正整数 work_row_id 数量（包含仅清理残留 FTS 的已删/不存在作品）。
    """
    ids = _normalize_work_ids(work_row_ids)
    if not ids:
        return 0

    ids_json = json.dumps(ids)
    work_rows = conn.execute(
        """
        SELECT w.id, w.work_id, w.title, w.content_text, w.tags_json,
               w.author_handle, w.author_name,
               c.handle, c.display_name
        FROM works w
        JOIN creators c ON c.id = w.creator_id
        WHERE w.id IN (SELECT value FROM json_each(?))
        """,
        (ids_json,),
    ).fetchall()

    # FTS5 虚表禁用 rowid IN (SELECT ...) 删除，统一使用 executemany 按 rowid 精确清理。
    id_params = [(wid,) for wid in ids]
    conn.executemany("DELETE FROM works_fts WHERE rowid = ?", id_params)
    conn.executemany("DELETE FROM works_fts_short WHERE rowid = ?", id_params)

    if not work_rows:
        return len(ids)

    works_by_id: dict[int, tuple[Any, ...]] = {int(r[0]): r for r in work_rows}
    existing_ids = [wid for wid in ids if wid in works_by_id]
    existing_json = json.dumps(existing_ids)

    wt_by_work: dict[int, list[tuple[Any, Any, Any]]] = {}
    for row in conn.execute(
        """
        SELECT wt.work_id, tg.name, tg.translated_name, tg.namespace
        FROM work_tags wt
        JOIN tags tg ON tg.id = wt.tag_id
        WHERE wt.work_id IN (SELECT value FROM json_each(?))
        ORDER BY wt.work_id, wt.tag_id
        """,
        (existing_json,),
    ).fetchall():
        wt_by_work.setdefault(int(row[0]), []).append((row[1], row[2], row[3]))

    ai_by_work: dict[int, list[tuple[Any, Any, Any]]] = {}
    if not skip_ai_tags:
        th_sql, th_params = _build_ai_threshold_sql(ai_thresholds)
        for row in conn.execute(
            f"""
            SELECT work_id, tag_name, translated_name, namespace
            FROM ai_work_tags
            WHERE work_id IN (SELECT value FROM json_each(?)) AND ({th_sql})
            ORDER BY work_id, score DESC
            """,
            [existing_json, *th_params],
        ).fetchall():
            ai_by_work.setdefault(int(row[0]), []).append((row[1], row[2], row[3]))

    alt_by_work: dict[int, list[str]] = {}
    for row in conn.execute(
        """
        SELECT work_id, alt_text
        FROM media_files
        WHERE work_id IN (SELECT value FROM json_each(?)) AND alt_text != ''
        ORDER BY work_id, media_index
        """,
        (existing_json,),
    ).fetchall():
        alt_by_work.setdefault(int(row[0]), []).append(row[1])

    tdict = default_tag_dict()
    term_cache: dict[str, list[str]] = {}
    fts_rows: list[tuple[Any, ...]] = []
    short_rows: list[tuple[int, str]] = []

    for wid in existing_ids:
        w = works_by_id[wid]
        work_id_str, title, content_text, tags_json = w[1], w[2], w[3], w[4]
        author_handle, author_name, creator_handle, creator_name = w[5], w[6], w[7], w[8]

        tags_parts: list[str] = []
        seen_terms: set[str] = set()

        for name, tr, _ns in wt_by_work.get(wid, ()):
            _push_fts_tag(name, tr, tags_parts=tags_parts, seen_terms=seen_terms, tdict=tdict, term_cache=term_cache)

        try:
            tlist = json.loads(tags_json or "[]")
            for item in tlist:
                if isinstance(item, dict):
                    _push_fts_tag(
                        item.get("name", ""),
                        item.get("translated_name", ""),
                        tags_parts=tags_parts,
                        seen_terms=seen_terms,
                        tdict=tdict,
                        term_cache=term_cache,
                    )
        except Exception:
            pass

        if not skip_ai_tags:
            for name, tr, _ns in ai_by_work.get(wid, ()):
                _push_fts_tag(name, tr, tags_parts=tags_parts, seen_terms=seen_terms, tdict=tdict, term_cache=term_cache)

        alt_text = " ".join(alt_by_work.get(wid, ()))
        author_text = f"@{author_handle} {author_name}".strip()
        creator_text = f"@{creator_handle} {creator_name}".strip()
        tags_text = " ".join(tags_parts)

        fts_rows.append((wid, work_id_str, title, content_text, tags_text, author_text, creator_text, alt_text))
        short_grams = build_short_fts_grams(
            work_id_str, title, content_text, tags_text, author_text, creator_text, alt_text
        )
        if short_grams:
            short_rows.append((wid, short_grams))

    if fts_rows:
        conn.executemany(
            """
            INSERT INTO works_fts(rowid, work_id_str, title, content_text, tags_text, author_text, creator_text, alt_text)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            fts_rows,
        )
    if short_rows:
        conn.executemany(
            "INSERT INTO works_fts_short(rowid, grams) VALUES (?, ?)",
            short_rows,
        )
    return len(ids)


def sync_works_fts_bulk(
    db: Any,
    work_ids: Iterable[int],
    *,
    chunk_size: int = 500,
    ai_thresholds: dict[str, float] | None = None,
) -> int:
    """按 chunk_size 分批在写锁与 BEGIN IMMEDIATE 单事务内调用 sync_works_fts_in_conn。"""
    ids = _normalize_work_ids(work_ids)
    if not ids:
        return 0

    eff_th = resolve_fts_ai_thresholds(db)
    if isinstance(ai_thresholds, dict):
        _merge_thresholds(eff_th, ai_thresholds)

    step = max(1, int(chunk_size or 500))
    synced = 0
    for i in range(0, len(ids), step):
        chunk = ids[i : i + step]
        with db._write_lock:
            conn = db._get_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                synced += sync_works_fts_in_conn(conn, chunk, ai_thresholds=eff_th)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
    return synced
