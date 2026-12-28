"""作品瀑布流分页查询（组合搜索与详情 Mixin）(core/db/queries_works.py)。"""

from __future__ import annotations

from datetime import datetime
import json
import time
from typing import Any

from ..tag_dict import default_tag_dict
from .ai_search_match import apply_matched_media_covers
from .ai_tag_ops import build_ai_threshold_sql, resolve_ai_tag_thresholds
from .capabilities import resolve_work_kind_sql_filter
from .helpers import BUILTIN_TAG_TRANSLATIONS, VALID_RATING_LEVELS, build_media_type_sql, parse_search_query
from .queries_detail import _WorkDetailMixin
from .queries_search import _SearchQueryMixin
from .rating_filter import rating_filter_exists_clause, rating_filter_rating_expr_clause


_LIKES_TIERS: tuple[tuple[int, str], ...] = (
    (1_000_000, "1M+"),
    (500_000, "500K"),
    (200_000, "200K"),
    (100_000, "100K"),
    (50_000, "50K"),
    (20_000, "20K"),
    (10_000, "10K"),
    (5_000, "5K"),
    (2_000, "2K"),
    (1_000, "1K"),
    (500, "500"),
    (200, "200"),
    (100, "100"),
    (50, "50"),
    (10, "10"),
    (1, "1+"),
)


def _likes_tier_label(likes: int) -> str:
    val = max(0, int(likes or 0))
    for threshold, text in _LIKES_TIERS:
        if val >= threshold:
            return text
    return "0"


def _resolve_timeline_mode(sort_by: str) -> str:
    if sort_by == "likes_desc":
        return "likes"
    if sort_by == "crawled_desc":
        return "crawled"
    if sort_by == "favorited_desc":
        return "favorited"
    if sort_by == "page_asc":
        return "page"
    return "published"


def build_timeline_buckets(
    items: list[dict[str, Any]],
    sort_by: str = "published_desc",
) -> tuple[list[dict[str, Any]], str]:
    """按当前排序方式动态构建右侧滚动条比例尺分桶，并计算发布日期区间。"""
    mode = _resolve_timeline_mode(sort_by)
    min_ts: int | None = None
    max_ts: int | None = None
    bucket_seen: dict[str, dict[str, Any]] = {}
    page_step = 20 if len(items) >= 100 else 10

    for idx, d in enumerate(items):
        pub = int(d.get("published_at") or 0)
        if pub > 0:
            if min_ts is None or pub < min_ts:
                min_ts = pub
            if max_ts is None or pub > max_ts:
                max_ts = pub

        if mode == "likes":
            tier = _likes_tier_label(int(d.get("like_count") or 0))
            b_key = f"likes:{tier}"
            if b_key not in bucket_seen:
                bucket_seen[b_key] = {
                    "key": b_key,
                    "label": f"点赞 {tier}",
                    "major_label": tier,
                    "mode": "likes",
                    "year": 0,
                    "month": 0,
                    "first_index": idx,
                    "count": 1,
                }
            else:
                bucket_seen[b_key]["count"] += 1
        elif mode == "crawled":
            ts = int(d.get("crawled_at") or 0)
            if ts > 0:
                dt = datetime.fromtimestamp(ts)
                b_key = f"crawled:{dt.year}-{dt.month:02d}-{dt.day:02d}"
                if b_key not in bucket_seen:
                    bucket_seen[b_key] = {
                        "key": b_key,
                        "label": f"入库 {dt.year}年{dt.month}月{dt.day}日",
                        "major_label": str(dt.year),
                        "mode": "crawled",
                        "year": dt.year,
                        "month": dt.month,
                        "day": dt.day,
                        "first_index": idx,
                        "count": 1,
                    }
                else:
                    bucket_seen[b_key]["count"] += 1
        elif mode == "favorited":
            ts = int(d.get("favorited_at") or d.get("published_at") or 0)
            if ts > 0:
                dt = datetime.fromtimestamp(ts)
                b_key = f"fav:{dt.year}-{dt.month:02d}"
                if b_key not in bucket_seen:
                    bucket_seen[b_key] = {
                        "key": b_key,
                        "label": f"收藏 {dt.year}年{dt.month}月",
                        "major_label": str(dt.year),
                        "mode": "favorited",
                        "year": dt.year,
                        "month": dt.month,
                        "first_index": idx,
                        "count": 1,
                    }
                else:
                    bucket_seen[b_key]["count"] += 1
        elif mode == "page":
            p_start = (idx // page_step) * page_step + 1
            b_key = f"page:{p_start}"
            if b_key not in bucket_seen:
                bucket_seen[b_key] = {
                    "key": b_key,
                    "label": f"第 {p_start} 页",
                    "major_label": f"P{p_start}",
                    "mode": "page",
                    "year": 0,
                    "month": 0,
                    "first_index": idx,
                    "count": 1,
                }
            else:
                bucket_seen[b_key]["count"] += 1
        else:
            if pub > 0:
                dt = datetime.fromtimestamp(pub)
                b_key = dt.strftime("%Y-%m")
                if b_key not in bucket_seen:
                    bucket_seen[b_key] = {
                        "key": b_key,
                        "label": f"发布 {dt.year}年{dt.month}月",
                        "major_label": str(dt.year),
                        "mode": "published",
                        "year": dt.year,
                        "month": dt.month,
                        "first_index": idx,
                        "count": 1,
                    }
                else:
                    bucket_seen[b_key]["count"] += 1

    date_range = ""
    if min_ts and max_ts:
        d1 = datetime.fromtimestamp(min_ts).strftime("%Y年%m月%d日")
        d2 = datetime.fromtimestamp(max_ts).strftime("%Y年%m月%d日")
        date_range = d1 if d1 == d2 else f"{d1} - {d2}"

    return list(bucket_seen.values()), date_range


class _WorksQueryMixin(_SearchQueryMixin, _WorkDetailMixin):
    def query_works_stream(
        self,
        *,
        creator_id: int | None = None,
        favorites_only: bool = False,
        source: str | None = None,
        media_type: str = "all",
        query: str = "",
        author_handle: str | None = None,
        sort_by: str = "published_desc",
        offset: int = 0,
        limit: int = 3000,
        rating_level: str | None = None,
        has_faces: bool | None = None,
        ai_thresholds: dict[str, float] | None = None,
        work_kind: str = "all",
    ) -> dict[str, Any]:
        """
        Screen 2『收藏夹』、Screen 3『具体画师文件夹』与顶栏『搜索结果』统一高性能不规则流查询。
        同时返回右侧年份/月份时间轴锚点 (timeline_buckets) 与检索耗时。
        """
        t0 = time.perf_counter()
        conn = self._get_conn()
        parsed_q = parse_search_query(query)

        where: list[str] = ["w.cover_rel_path != ''", "w.trashed_at = 0"]
        params: list[Any] = []
        allowed = getattr(self, "_allowed_ratings", None)
        rf_sql = rating_filter_exists_clause(allowed, "w.id")
        if rf_sql:
            where.append(rf_sql)

        if creator_id is not None:
            where.append("w.creator_id = ?")
            params.append(int(creator_id))

        if author_handle:
            ah = author_handle.lstrip("@").strip()
            if ah:
                where.append("(w.author_handle = ? COLLATE NOCASE OR c.handle = ? COLLATE NOCASE)")
                params.extend([ah, ah])

        if source:
            where.append("LOWER(w.source) = ?")
            params.append(source.strip().lower())

        def _empty_stream_result() -> dict[str, Any]:
            return {
                "total": 0,
                "offset": offset,
                "limit": limit,
                "items": [],
                "timeline": [],
                "date_range": "",
                "query_parsed": parsed_q,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
            }

        # 严格零降级：语法错误直接返回空结果
        if parsed_q.get("errors"):
            return _empty_stream_result()

        if favorites_only:
            where.append("w.is_favorite = 1")

        caps = self.get_capabilities(source)
        wk_sql, wk_params = resolve_work_kind_sql_filter(
            conn, work_kind, self.get_capabilities, source=source, caps=caps
        )
        if wk_sql == "1=0":
            return _empty_stream_result()
        if wk_sql:
            where.append(wk_sql)
            params.extend(wk_params)
        if media_type and media_type != "all":
            mtype_sql = build_media_type_sql(
                media_type,
                supports_post_type_filter=caps.supports_sidecar_audio,
            )
            if mtype_sql:
                where.append(mtype_sql)

        has_ai_tags: bool | None = None
        has_ai_sum: bool | None = None
        has_faces_tbl: bool | None = None

        def _ensure_has_ai_tags() -> bool:
            nonlocal has_ai_tags
            if has_ai_tags is None:
                has_ai_tags = conn.execute("SELECT 1 FROM ai_work_tags LIMIT 1").fetchone() is not None
            return has_ai_tags

        def _ensure_has_ai_sum() -> bool:
            nonlocal has_ai_sum
            if has_ai_sum is None:
                has_ai_sum = conn.execute("SELECT 1 FROM work_ai_summary LIMIT 1").fetchone() is not None
            return has_ai_sum

        def _ensure_has_faces_tbl() -> bool:
            nonlocal has_faces_tbl
            if has_faces_tbl is None:
                has_faces_tbl = (
                    _ensure_has_ai_sum()
                    or conn.execute("SELECT 1 FROM media_faces LIMIT 1").fetchone() is not None
                )
            return has_faces_tbl

        def _compile_rating_atom(level: str) -> tuple[str, list[Any]]:
            if level == "unrated":
                if _ensure_has_ai_sum():
                    return (
                        "NOT EXISTS (SELECT 1 FROM work_ai_summary was WHERE was.work_id = w.id AND was.rating_level NOT IN ('', 'unrated'))",
                        [],
                    )
                return ("TRUE", [])
            if not _ensure_has_ai_sum():
                return ("FALSE", [])
            return (
                "EXISTS (SELECT 1 FROM work_ai_summary was WHERE was.work_id = w.id AND was.rating_level = ?)",
                [level],
            )

        def _compile_has_face_atom() -> tuple[str, list[Any]]:
            if not _ensure_has_faces_tbl():
                return ("FALSE", [])
            return (
                "(EXISTS (SELECT 1 FROM work_ai_summary was WHERE was.work_id = w.id AND was.face_count > 0)"
                " OR EXISTS (SELECT 1 FROM media_faces mf WHERE mf.work_id = w.id))",
                [],
            )

        # 显式外部参数 rating_level / has_faces 过滤
        ext_rating = (rating_level or "").strip().lower() or None
        if ext_rating in VALID_RATING_LEVELS:
            rsql, rparams = _compile_rating_atom(ext_rating)
            if rsql == "FALSE":
                return _empty_stream_result()
            if rsql != "TRUE":
                where.append(rsql)
                params.extend(rparams)
        if has_faces:
            fsql, fparams = _compile_has_face_atom()
            if fsql == "FALSE":
                return _empty_stream_result()
            if fsql != "TRUE":
                where.append(fsql)
                params.extend(fparams)

        use_series_folding = self.has_any_series()
        if use_series_folding and creator_id is not None:
            use_series_folding = (
                conn.execute(
                    "SELECT 1 FROM work_series WHERE creator_id = ? LIMIT 1",
                    (int(creator_id),),
                ).fetchone()
                is not None
            )

        ast = parsed_q.get("ast")
        if ast:
            tdict = default_tag_dict()
            eff_ai_th = resolve_ai_tag_thresholds(self, ai_thresholds)
            ai_th_sql, ai_th_params = build_ai_threshold_sql(eff_ai_th)
            ai_min_th = min((float(v) for v in eff_ai_th.values()), default=0.0)
            src_lower = (source or "").strip().lower() or None

            def _expand_exact_tag_terms(tag_tok: str) -> set[str]:
                exp_terms = {tag_tok}
                tl = tag_tok.lower()
                for k_raw, v_trans in BUILTIN_TAG_TRANSLATIONS.items():
                    if tl == k_raw.lower() or tl == v_trans.lower():
                        exp_terms.add(k_raw)
                        exp_terms.add(v_trans)
                exp_terms.update(tdict.expand_search_terms(tag_tok, max_terms=40, exact_only=True))
                return {t.lower() for t in exp_terms if t}

            def _resolve_tag_work_ids(lower_exp: list[str]) -> set[int]:
                # 走 work_tags(idx_work_tags_tag) 与 ai_work_tags(idx_ai_work_tags_tag_score) 倒排索引直接拿 work_id，
                # 避免在主查询上全表扫描 works 并逐行执行相关 EXISTS 子查询
                if not lower_exp:
                    return set()
                lower_exp_json = json.dumps(lower_exp, ensure_ascii=False)
                tag_wids: set[int] = set()

                tag_id_rows = conn.execute(
                    """
                    SELECT id FROM tags
                    WHERE LOWER(name) IN (SELECT value FROM json_each(?))
                       OR LOWER(translated_name) IN (SELECT value FROM json_each(?))
                    """,
                    (lower_exp_json, lower_exp_json),
                ).fetchall()
                if tag_id_rows:
                    matched_tag_ids = [int(r[0]) for r in tag_id_rows]
                    wt_rows = conn.execute(
                        "SELECT DISTINCT work_id FROM work_tags WHERE tag_id IN (SELECT value FROM json_each(?))",
                        (json.dumps(matched_tag_ids),),
                    ).fetchall()
                    tag_wids.update(int(r[0]) for r in wt_rows)

                if _ensure_has_ai_tags():
                    ai_rows = conn.execute(
                        f"""
                        SELECT work_id FROM ai_work_tags
                        WHERE tag_name IN (SELECT value FROM json_each(?))
                          AND score >= ?
                          AND ({ai_th_sql})
                        """,
                        [lower_exp_json, ai_min_th, *ai_th_params],
                    ).fetchall()
                    tag_wids.update(int(r[0]) for r in ai_rows)

                return tag_wids

            def _compile_tag_terms_exists_sql(lower_exp: list[str]) -> tuple[str, list[Any]]:
                # 仅用于 NOT #tag 等取反路径，避免为高频否定标签拉取海量 work_id 列表
                if not lower_exp:
                    return ("FALSE", [])
                lower_exp_json = json.dumps(lower_exp, ensure_ascii=False)

                sub_clauses: list[str] = []
                sub_params: list[Any] = []

                tag_id_rows = conn.execute(
                    """
                    SELECT id FROM tags
                    WHERE LOWER(name) IN (SELECT value FROM json_each(?))
                       OR LOWER(translated_name) IN (SELECT value FROM json_each(?))
                    """,
                    (lower_exp_json, lower_exp_json),
                ).fetchall()
                if tag_id_rows:
                    matched_tag_ids = [int(r[0]) for r in tag_id_rows]
                    sub_clauses.append(
                        "EXISTS (SELECT 1 FROM work_tags wt WHERE wt.work_id = w.id AND wt.tag_id IN (SELECT value FROM json_each(?)))"
                    )
                    sub_params.append(json.dumps(matched_tag_ids))

                if _ensure_has_ai_tags():
                    sub_clauses.append(
                        f"EXISTS (SELECT 1 FROM ai_work_tags awt WHERE awt.work_id = w.id AND awt.tag_name IN (SELECT value FROM json_each(?)) AND awt.score >= ? AND ({ai_th_sql}))"
                    )
                    sub_params.append(lower_exp_json)
                    sub_params.append(ai_min_th)
                    sub_params.extend(ai_th_params)

                if not sub_clauses:
                    return ("FALSE", [])
                if len(sub_clauses) == 1:
                    return (sub_clauses[0], sub_params)
                return ("(" + " OR ".join(sub_clauses) + ")", sub_params)

            def _id_set_to_sql(wids: set[int]) -> tuple[str, list[Any]]:
                if not wids:
                    return ("FALSE", [])
                return ("w.id IN (SELECT value FROM json_each(?))", [json.dumps(sorted(wids))])

            def _materialize(sql: str, cparams: list[Any], id_set: set[int] | None) -> tuple[str, list[Any]]:
                if id_set is not None:
                    return _id_set_to_sql(id_set)
                return (sql, cparams)

            def _resolve_author_work_ids(auth_tok: str) -> set[int]:
                pat = f"%{auth_tok}%"
                auth_wids: set[int] = set()
                c_rows = conn.execute(
                    "SELECT id FROM creators WHERE handle LIKE ? OR display_name LIKE ?",
                    (pat, pat),
                ).fetchall()
                if c_rows:
                    c_ids = [int(r[0]) for r in c_rows]
                    for r in conn.execute(
                        "SELECT id FROM works WHERE creator_id IN (SELECT value FROM json_each(?))",
                        (json.dumps(c_ids),),
                    ).fetchall():
                        auth_wids.add(int(r[0]))
                if len(auth_tok) >= 3:
                    fts_aq = '{author_text} : "' + auth_tok.replace('"', '""') + '"'
                    for r in conn.execute(
                        "SELECT rowid FROM works_fts WHERE works_fts MATCH ?",
                        (fts_aq,),
                    ).fetchall():
                        auth_wids.add(int(r[0]))
                else:
                    for r in conn.execute(
                        "SELECT id FROM works WHERE author_handle LIKE ?",
                        (f"{auth_tok}%",),
                    ).fetchall():
                        auth_wids.add(int(r[0]))
                    for r in conn.execute(
                        "SELECT rowid FROM works_fts WHERE author_text LIKE ?",
                        (pat,),
                    ).fetchall():
                        auth_wids.add(int(r[0]))
                return auth_wids

            def _resolve_text_work_ids(tok: str) -> set[int]:
                wids = self._match_single_free_token(conn, tok, ai_thresholds=eff_ai_th)
                if use_series_folding:
                    series_title_wids = self._match_series_title_work_ids(conn, [[tok]])
                    if series_title_wids:
                        wids = wids | series_title_wids
                return wids

            def _compile_ast(
                node: dict[str, Any], *, negated: bool = False
            ) -> tuple[str, list[Any], set[int] | None]:
                op = node.get("op")
                if op == "atom":
                    kind = node.get("kind")
                    if kind == "tag":
                        terms = sorted(_expand_exact_tag_terms(str(node["value"])))
                        if negated:
                            sql, cparams = _compile_tag_terms_exists_sql(terms)
                            return (sql, cparams, None)
                        return ("", [], _resolve_tag_work_ids(terms))
                    if kind == "author":
                        return ("", [], _resolve_author_work_ids(str(node["value"])))
                    if kind == "text":
                        return ("", [], _resolve_text_work_ids(str(node["value"])))
                    if kind == "source":
                        val = str(node["value"]).strip().lower()
                        if src_lower and src_lower != val:
                            return ("FALSE", [], None)
                        return ("LOWER(w.source) = ?", [val], None)
                    if kind == "date":
                        dparts = ["w.published_at > 0"]
                        dparams: list[Any] = []
                        if node.get("gte") is not None:
                            dparts.append("w.published_at >= ?")
                            dparams.append(int(node["gte"]))
                        if node.get("lt") is not None:
                            dparts.append("w.published_at < ?")
                            dparams.append(int(node["lt"]))
                        return ("(" + " AND ".join(dparts) + ")", dparams, None)
                    if kind == "media_type":
                        msql = build_media_type_sql(
                            str(node["value"]),
                            supports_post_type_filter=caps.supports_sidecar_audio,
                        )
                        return (f"({msql})", [], None) if msql else ("TRUE", [], None)
                    if kind == "is_fav":
                        return ("w.is_favorite = 1", [], None)
                    if kind == "rating":
                        sql, cparams = _compile_rating_atom(str(node["value"]))
                        return (sql, cparams, None)
                    if kind == "has_face":
                        sql, cparams = _compile_has_face_atom()
                        return (sql, cparams, None)
                    return ("FALSE", [], None)

                if op == "not":
                    csql, cparams, cids = _compile_ast(node["child"], negated=not negated)
                    msql, mparams = _materialize(csql, cparams, cids)
                    if msql == "TRUE":
                        return ("FALSE", [], None)
                    if msql == "FALSE":
                        return ("TRUE", [], None)
                    return (f"(NOT ({msql}))", mparams, None)

                if op == "and":
                    parts: list[str] = []
                    pparams: list[Any] = []
                    merged_ids: set[int] | None = None
                    for ch in node.get("children") or []:
                        csql, cparams, cids = _compile_ast(ch, negated=negated)
                        if not negated and cids is not None:
                            merged_ids = set(cids) if merged_ids is None else (merged_ids & cids)
                            if not merged_ids:
                                return ("FALSE", [], set())
                            continue
                        msql, mparams = _materialize(csql, cparams, cids)
                        if msql == "FALSE":
                            return ("FALSE", [], None)
                        if msql == "TRUE":
                            continue
                        parts.append(msql)
                        pparams.extend(mparams)
                    if not negated and merged_ids is not None:
                        if not parts:
                            return ("", [], merged_ids)
                        id_sql, id_params = _id_set_to_sql(merged_ids)
                        parts = [id_sql, *parts]
                        pparams = [*id_params, *pparams]
                    if not parts:
                        return ("TRUE", [], None)
                    if len(parts) == 1:
                        return (parts[0], pparams, None)
                    return ("(" + " AND ".join(parts) + ")", pparams, None)

                if op == "or":
                    children = node.get("children") or []
                    if len(children) >= 2 and all(
                        isinstance(ch, dict) and ch.get("op") == "atom" and ch.get("kind") == "tag"
                        for ch in children
                    ):
                        merged_terms: set[str] = set()
                        for ch in children:
                            merged_terms.update(_expand_exact_tag_terms(str(ch["value"])))
                        sorted_terms = sorted(merged_terms)
                        if negated:
                            sql, cparams = _compile_tag_terms_exists_sql(sorted_terms)
                            return (sql, cparams, None)
                        return ("", [], _resolve_tag_work_ids(sorted_terms))

                    compiled_children = [_compile_ast(ch, negated=negated) for ch in children]
                    if not negated and compiled_children and all(cids is not None for _, _, cids in compiled_children):
                        union_ids: set[int] = set()
                        for _, _, cids in compiled_children:
                            if cids:
                                union_ids.update(cids)
                        return ("", [], union_ids)

                    parts = []
                    pparams = []
                    for csql, cparams, cids in compiled_children:
                        msql, mparams = _materialize(csql, cparams, cids)
                        if msql == "TRUE":
                            return ("TRUE", [], None)
                        if msql == "FALSE":
                            continue
                        parts.append(msql)
                        pparams.extend(mparams)
                    if not parts:
                        return ("FALSE", [], None)
                    if len(parts) == 1:
                        return (parts[0], pparams, None)
                    return ("(" + " OR ".join(parts) + ")", pparams, None)

                return ("FALSE", [], None)

            raw_sql, raw_params, raw_ids = _compile_ast(ast)
            ast_sql, ast_params = _materialize(raw_sql, raw_params, raw_ids)
            if ast_sql == "FALSE":
                return _empty_stream_result()
            if ast_sql != "TRUE":
                where.append(ast_sql)
                params.extend(ast_params)

        order_sql = {
            "published_desc": "w.published_at DESC, w.id DESC",
            "published_asc": "w.published_at ASC, w.id ASC",
            "page_asc": "w.work_id ASC, w.id ASC",
            "likes_desc": "w.like_count DESC, w.published_at DESC",
            "crawled_desc": "w.crawled_at DESC, w.id DESC",
            "favorited_desc": "w.favorited_at DESC, w.published_at DESC",
        }.get(sort_by, "w.published_at DESC, w.id DESC")

        where_sql = " AND ".join(where)

        if use_series_folding:
            total, rows = self._query_works_stream_folded(
                conn,
                where_sql=where_sql,
                params=params,
                order_sql=order_sql,
                dedup_global=(creator_id is None),
                limit=limit,
                offset=offset,
                allowed_ratings=allowed,
            )
        elif creator_id is not None:
            total_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt
                FROM works w
                JOIN creators c ON c.id = w.creator_id
                WHERE {where_sql}
                """,
                params,
            ).fetchone()
            total = int(total_row["cnt"] or 0)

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
                    c.handle AS creator_handle, c.display_name AS creator_name,
                    COALESCE(was.rating_level, '') AS rating_level
                FROM works w
                JOIN creators c ON c.id = w.creator_id
                LEFT JOIN work_ai_summary was ON was.work_id = w.id
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
        else:
            # 在全局收藏夹或全局搜索中，在命中过滤条件的结果集内部按 (source, work_id) 去重
            inner_order = order_sql.replace("w.", "").replace("c.", "creator_")
            total_row = conn.execute(
                f"""
                SELECT COUNT(DISTINCT w.source || ':' || w.work_id) AS cnt
                FROM works w
                JOIN creators c ON c.id = w.creator_id
                WHERE {where_sql}
                """,
                params,
            ).fetchone()
            total = int(total_row["cnt"] or 0)

            rows = conn.execute(
                f"""
                WITH matched AS (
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
                        c.handle AS creator_handle, c.display_name AS creator_name,
                        COALESCE(was.rating_level, '') AS rating_level,
                        ROW_NUMBER() OVER (PARTITION BY w.source, w.work_id ORDER BY w.media_count DESC, w.id ASC) AS rn
                    FROM works w
                    JOIN creators c ON c.id = w.creator_id
                    LEFT JOIN work_ai_summary was ON was.work_id = w.id
                    WHERE {where_sql}
                )
                SELECT * FROM matched
                WHERE rn = 1
                ORDER BY {inner_order}
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()

        # 按需即时探测当前视口首屏前 18 项真实宽高与视频时长（带 100ms 预算，切换排序零卡顿）
        probed_covers = (
            self._ensure_works_covers_probed([int(r["id"]) for r in rows[:18]], max_probe=18, time_budget_sec=0.10)
            if offset == 0
            else {}
        )

        items: list[dict[str, Any]] = []

        for r in rows:
            d = dict(r)
            if d["id"] in probed_covers:
                d.update(probed_covers[d["id"]])
            d["is_favorite"] = bool(d["is_favorite"])
            d["has_audio"] = bool(d.get("has_audio"))
            raw_tj = d.pop("tags_json", "[]")
            if raw_tj and raw_tj != "[]":
                try:
                    d["tags"] = json.loads(raw_tj)
                except Exception:
                    d["tags"] = []
            else:
                d["tags"] = []

            if d.get("series_id") is not None:
                d["series_id"] = int(d["series_id"])
                d["series_title"] = str(d.get("series_title") or d.get("title") or "")
                d["series_work_count"] = int(d.get("series_work_count") or 0)
                d["series_chapter_count"] = int(d.get("series_chapter_count") or d["series_work_count"])
                d["series_origin"] = str(d.get("series_origin") or "llm")
                d["series_is_locked"] = bool(d.get("series_is_locked"))
            else:
                for sk in ("series_id", "series_title", "series_work_count", "series_chapter_count", "series_origin", "series_is_locked"):
                    d.pop(sk, None)

            items.append(d)

        if query and items:
            apply_matched_media_covers(self, conn, items, parsed_q, ai_thresholds=ai_thresholds)

        timeline, date_range = build_timeline_buckets(items, sort_by)

        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "items": items,
            "timeline": timeline,
            "date_range": date_range,
            "query_parsed": parsed_q,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    def hydrate_works_by_ids(self, work_ids: list[int]) -> dict[int, dict[str, Any]]:
        """批量按 work_id 回表补全单页 WorkItem 卡片字典（<5ms，供自然语言分页检索引擎使用）。"""
        clean_ids = sorted({int(w) for w in (work_ids or []) if int(w) > 0})
        if not clean_ids:
            return {}
        conn = self._get_conn()
        rf_expr = rating_filter_rating_expr_clause(getattr(self, "_allowed_ratings", None), "was.rating_level")
        rf_sql = f"\n              AND {rf_expr}" if rf_expr else ""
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
                c.handle AS creator_handle, c.display_name AS creator_name,
                COALESCE(was.rating_level, '') AS rating_level
            FROM works w
            JOIN creators c ON c.id = w.creator_id
            LEFT JOIN work_ai_summary was ON was.work_id = w.id
            WHERE w.id IN (SELECT value FROM json_each(?))
              AND w.trashed_at = 0
              AND w.cover_rel_path != ''{rf_sql}
            """,
            (json.dumps(clean_ids),),
        ).fetchall()

        out: dict[int, dict[str, Any]] = {}
        for r in rows:
            d = dict(r)
            d["is_favorite"] = bool(d["is_favorite"])
            d["has_audio"] = bool(d.get("has_audio"))
            raw_tj = d.pop("tags_json", "[]")
            if raw_tj and raw_tj != "[]":
                try:
                    d["tags"] = json.loads(raw_tj)
                except Exception:
                    d["tags"] = []
            else:
                d["tags"] = []
            out[int(d["id"])] = d
        return out

    @staticmethod
    def _match_series_title_work_ids(conn: Any, or_groups: list[list[str]]) -> set[int]:
        """当用户搜索自定义系列标题时，将命中的系列成员 work_id 纳入候选集。"""
        groups: list[list[str]] = []
        for grp in or_groups or []:
            toks = [str(t).strip().lower() for t in grp if isinstance(t, str) and str(t).strip()]
            if toks:
                groups.append(toks)
        if not groups:
            return set()
        s_rows = conn.execute("SELECT id, title FROM work_series WHERE title != ''").fetchall()
        matched_sids: list[int] = []
        for sr in s_rows:
            tl = str(sr["title"] or "").lower()
            if any(all(tok in tl for tok in grp) for grp in groups):
                matched_sids.append(int(sr["id"]))
        if not matched_sids:
            return set()
        w_rows = conn.execute(
            "SELECT work_id FROM work_series_items WHERE series_id IN (SELECT value FROM json_each(?))",
            (json.dumps(matched_sids),),
        ).fetchall()
        return {int(r[0]) for r in w_rows}

    @staticmethod
    def _query_works_stream_folded(
        conn: Any,
        *,
        where_sql: str,
        params: list[Any],
        order_sql: str,
        dedup_global: bool,
        limit: int,
        offset: int,
        allowed_ratings: frozenset[str] | None = None,
    ) -> tuple[int, list[Any]]:
        """在包含多话系列的分库上执行折叠投影：封面/ID 取第 1 话，时间轴取最新一话，页数求和。"""
        inner_order = order_sql.replace("w.", "").replace("c.", "creator_")
        rf_member = rating_filter_rating_expr_clause(allowed_ratings, "was.rating_level")
        rf_member_sql = f" AND {rf_member}" if rf_member else ""
        cte_sql = f"""
        WITH matched AS (
            SELECT w.id, wsi.series_id
            FROM works w
            JOIN creators c ON c.id = w.creator_id
            LEFT JOIN work_series_items wsi ON wsi.work_id = w.id
            WHERE {where_sql}
        ),
        matched_series_ids AS (
            SELECT DISTINCT series_id
            FROM matched
            WHERE series_id IS NOT NULL
        ),
        series_members AS (
            SELECT
                wsi.series_id,
                wsi.sort_order,
                w.id, w.source, w.work_id, w.creator_id,
                w.title, w.content_text,
                w.is_favorite, w.favorited_at, w.published_at, w.crawled_at,
                w.media_count, w.has_video,
                CASE
                    WHEN w.extra_metadata_json != '{{}}'
                     AND COALESCE(json_extract(w.extra_metadata_json, '$.audio.rel_path'), '') != ''
                    THEN 1 ELSE 0
                END AS has_audio,
                CASE
                    WHEN w.extra_metadata_json != '{{}}'
                     AND json_type(w.extra_metadata_json, '$.chapters') = 'array'
                     AND json_array_length(w.extra_metadata_json, '$.chapters') > 0
                    THEN json_array_length(w.extra_metadata_json, '$.chapters')
                    ELSE 1
                END AS internal_chapter_count,
                w.cover_rel_path, w.cover_type,
                w.cover_width, w.cover_height, w.cover_duration_ms,
                w.tags_json,
                w.author_handle, w.author_name,
                w.like_count, w.retweet_count, w.view_count,
                c.handle AS creator_handle, c.display_name AS creator_name,
                COALESCE(was.rating_level, '') AS rating_level,
                ROW_NUMBER() OVER (
                    PARTITION BY wsi.series_id
                    ORDER BY wsi.sort_order ASC, wsi.work_id ASC
                ) AS member_rn
            FROM matched_series_ids ms
            JOIN work_series_items wsi ON wsi.series_id = ms.series_id
            JOIN works w ON w.id = wsi.work_id
            JOIN creators c ON c.id = w.creator_id
            LEFT JOIN work_ai_summary was ON was.work_id = w.id
            WHERE w.trashed_at = 0 AND w.cover_rel_path != ''{rf_member_sql}
        ),
        series_agg AS (
            SELECT
                sm.series_id,
                COUNT(*) AS series_work_count,
                SUM(sm.internal_chapter_count) AS series_chapter_count,
                MAX(sm.published_at) AS max_published_at,
                MAX(sm.crawled_at) AS max_crawled_at,
                MAX(sm.favorited_at) AS max_favorited_at,
                MAX(sm.is_favorite) AS any_favorite,
                SUM(sm.media_count) AS sum_media_count,
                MAX(sm.has_video) AS any_video,
                MAX(sm.has_audio) AS any_audio,
                MAX(sm.like_count) AS max_like_count,
                MAX(sm.retweet_count) AS max_retweet_count,
                MAX(sm.view_count) AS max_view_count
            FROM series_members sm
            GROUP BY sm.series_id
        ),
        folded_series AS (
            SELECT
                sm.id, sm.source, sm.work_id, sm.creator_id,
                CASE WHEN ws.title != '' THEN ws.title ELSE sm.title END AS title,
                sm.content_text,
                sa.any_favorite AS is_favorite,
                sa.max_favorited_at AS favorited_at,
                sa.max_published_at AS published_at,
                sa.max_crawled_at AS crawled_at,
                sa.sum_media_count AS media_count,
                sa.any_video AS has_video,
                sa.any_audio AS has_audio,
                sm.cover_rel_path, sm.cover_type,
                sm.cover_width, sm.cover_height, sm.cover_duration_ms,
                sm.tags_json,
                sm.author_handle, sm.author_name,
                sa.max_like_count AS like_count,
                sa.max_retweet_count AS retweet_count,
                sa.max_view_count AS view_count,
                sm.creator_handle, sm.creator_name,
                sm.rating_level,
                ws.id AS series_id,
                ws.title AS series_title,
                sa.series_work_count AS series_work_count,
                sa.series_chapter_count AS series_chapter_count,
                ws.origin AS series_origin,
                ws.is_locked AS series_is_locked
            FROM series_members sm
            JOIN series_agg sa ON sa.series_id = sm.series_id
            JOIN work_series ws ON ws.id = sm.series_id
            WHERE sm.member_rn = 1 AND sa.series_work_count >= 2
        ),
        standalone_works AS (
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
                c.handle AS creator_handle, c.display_name AS creator_name,
                COALESCE(was.rating_level, '') AS rating_level,
                NULL AS series_id,
                NULL AS series_title,
                NULL AS series_work_count,
                NULL AS series_chapter_count,
                NULL AS series_origin,
                NULL AS series_is_locked
            FROM matched m
            JOIN works w ON w.id = m.id
            JOIN creators c ON c.id = w.creator_id
            LEFT JOIN work_ai_summary was ON was.work_id = w.id
            WHERE m.series_id IS NULL
               OR m.series_id NOT IN (SELECT series_id FROM series_agg WHERE series_work_count >= 2)
        ),
        combined AS (
            SELECT * FROM folded_series
            UNION ALL
            SELECT * FROM standalone_works
        )
        """
        if dedup_global:
            dedup_cte = cte_sql + """,
            deduped AS (
                SELECT
                    *,
                    ROW_NUMBER() OVER (
                        PARTITION BY CASE
                            WHEN series_id IS NOT NULL THEN 's:' || series_id
                            ELSE source || ':' || work_id
                        END
                        ORDER BY media_count DESC, id ASC
                    ) AS dedup_rn
                FROM combined
            )
            """
            rows = conn.execute(
                dedup_cte
                + f" SELECT *, COUNT(*) OVER() AS _folded_total FROM deduped WHERE dedup_rn = 1 ORDER BY {inner_order} LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            if rows:
                total = int(rows[0]["_folded_total"] or 0)
            elif offset <= 0:
                total = 0
            else:
                total_row = conn.execute(
                    dedup_cte + " SELECT COUNT(*) AS cnt FROM deduped WHERE dedup_rn = 1",
                    params,
                ).fetchone()
                total = int(total_row["cnt"] or 0)
            return total, rows

        rows = conn.execute(
            cte_sql
            + f" SELECT *, COUNT(*) OVER() AS _folded_total FROM combined ORDER BY {inner_order} LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        if rows:
            total = int(rows[0]["_folded_total"] or 0)
        elif offset <= 0:
            total = 0
        else:
            total_row = conn.execute(
                cte_sql + " SELECT COUNT(*) AS cnt FROM combined",
                params,
            ).fetchone()
            total = int(total_row["cnt"] or 0)
        return total, rows
