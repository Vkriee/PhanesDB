"""FTS5 自由词检索与即时联想建议查询 (core/db/queries_search.py)。"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any

from ..tag_dict import default_tag_dict
from .ai_tag_ops import build_ai_threshold_sql, resolve_ai_tag_thresholds
from .helpers import _AUTHOR_TAG_NAMESPACES, BUILTIN_TAG_TRANSLATIONS, _SHORT_RUN_RE
from .rating_filter import rating_filter_exists_clause, rating_filter_join_and_where

class _SearchQueryMixin:
  def _match_single_free_token(self, conn: sqlite3.Connection, tok: str, *,
    ai_thresholds: dict[str, float] | None = None, exclude_author: bool = False) -> set[int]:
    """
        通过任意不完整关键词（1 字、2 字、3+ 字）联合检索：
        - 推文正文、标题、图片 alt_text、推文 ID（可选排除作者/画师昵称与 handle）(FTS5 trigram / short / LIKE)
        - 标签原始名与中文译名（含内置译名词典双向模糊反查；排除作者模式下跳过 artist/cosplayer/group 标签）
        """
    matched: set[int] = set()
    pat = f"%{tok}%"
    tok_low = tok.lower()

    if len(tok) >= 3:
      escaped_tok = tok.replace('"', '""')
      fts_q = (f'{{work_id_str title content_text tags_text alt_text}} : "{escaped_tok}"'
        if exclude_author else f'"{escaped_tok}"')
      rows = conn.execute("SELECT rowid FROM works_fts WHERE works_fts MATCH ?", (fts_q,)).fetchall()
      matched.update(int(r[0]) for r in rows)
    else:
      if _SHORT_RUN_RE.fullmatch(tok):
        short_q = '"' + tok_low.replace('"', '""') + '"'
        rows = conn.execute("SELECT rowid FROM works_fts_short WHERE works_fts_short MATCH ?", (short_q,)).fetchall()
        cand_ids = [int(r[0]) for r in rows]
        if exclude_author:
          if cand_ids:
            # 经 short 索引收窄候选集后，按 rowid 回表剔除仅命中 author_text / creator_text 的记录
            kept_rows = conn.execute(
              """
              SELECT rowid FROM works_fts
              WHERE rowid IN (SELECT value FROM json_each(?))
                AND (title LIKE ? OR content_text LIKE ? OR tags_text LIKE ?
                     OR alt_text LIKE ? OR work_id_str LIKE ?)
              """,
              (json.dumps(cand_ids), pat, pat, pat, pat, pat),
            ).fetchall()
            matched.update(int(r[0]) for r in kept_rows)
        else:
          matched.update(cand_ids)
      else:
        if exclude_author:
          rows = conn.execute(
            """
            SELECT rowid FROM works_fts
            WHERE title LIKE ? OR content_text LIKE ? OR tags_text LIKE ?
               OR alt_text LIKE ? OR work_id_str LIKE ?
            """,
            (pat, pat, pat, pat, pat),
          ).fetchall()
        else:
          rows = conn.execute(
            """
                    SELECT rowid FROM works_fts
                    WHERE title LIKE ? OR content_text LIKE ? OR tags_text LIKE ?
                       OR author_text LIKE ? OR creator_text LIKE ?
                       OR alt_text LIKE ? OR work_id_str LIKE ?
                    """,
            (pat, pat, pat, pat, pat, pat, pat),
          ).fetchall()
        matched.update(int(r[0]) for r in rows)
        alt_rows = conn.execute("SELECT DISTINCT work_id FROM media_files WHERE alt_text != '' AND alt_text LIKE ?",
          (pat,)).fetchall()
        matched.update(int(r[0]) for r in alt_rows)

      if not exclude_author:
        # 1~2 字短词补充作者匹配：先查小表 creators 走 creator_id 索引，并配合 works 原作者兜底未重建索引的存量库
        creator_rows = conn.execute("SELECT id FROM creators WHERE display_name LIKE ? OR handle LIKE ?",
          (pat, pat)).fetchall()
        if creator_rows:
          creator_ids = [int(r[0]) for r in creator_rows]
          c_wrows = conn.execute("SELECT id FROM works WHERE creator_id IN (SELECT value FROM json_each(?))",
            (json.dumps(creator_ids),)).fetchall()
          matched.update(int(r[0]) for r in c_wrows)
        a_wrows = conn.execute(
          """
                SELECT id FROM works
                WHERE (author_handle != '' AND LOWER(author_handle) LIKE ?)
                   OR (author_name != '' AND author_name LIKE ?)
                """,
          (f"%{tok_low}%", pat),
        ).fetchall()
        matched.update(int(r[0]) for r in a_wrows)

    if exclude_author and matched:
      # works_fts.tags_text 包含 artist/cosplayer/group 标签；若词元命中作者命名空间标签，
      # 仅对交集作品校验其是否仍在标题/正文/ID/图片说明或非作者标签中命中，避免误混入作品页。
      auth_tids = [
        int(r[0]) for r in conn.execute(
          f"""
          SELECT id FROM tags
          WHERE LOWER(COALESCE(namespace, '')) IN ({','.join('?' * len(_AUTHOR_TAG_NAMESPACES))})
            AND (name LIKE ? OR translated_name LIKE ?)
          """,
          (*_AUTHOR_TAG_NAMESPACES, pat, pat),
        ).fetchall()
      ]
      if auth_tids:
        auth_tag_wids = {
          int(r[0]) for r in conn.execute(
            "SELECT DISTINCT work_id FROM work_tags WHERE tag_id IN (SELECT value FROM json_each(?))",
            (json.dumps(auth_tids),),
          ).fetchall()
        } & matched
        if auth_tag_wids:
          w_json = json.dumps(sorted(auth_tag_wids))
          still_valid = {
            int(r[0]) for r in conn.execute(
              """
              SELECT rowid FROM works_fts
              WHERE rowid IN (SELECT value FROM json_each(?))
                AND (title LIKE ? OR content_text LIKE ? OR alt_text LIKE ? OR work_id_str LIKE ?)
              """,
              (w_json, pat, pat, pat, pat),
            ).fetchall()
          }
          non_auth_valid = {
            int(r[0]) for r in conn.execute(
              f"""
              SELECT DISTINCT wt.work_id
              FROM work_tags wt
              JOIN tags tg ON tg.id = wt.tag_id
              WHERE wt.work_id IN (SELECT value FROM json_each(?))
                AND LOWER(COALESCE(tg.namespace, '')) NOT IN ({','.join('?' * len(_AUTHOR_TAG_NAMESPACES))})
                AND (tg.name LIKE ? OR tg.translated_name LIKE ?)
              """,
              (w_json, *_AUTHOR_TAG_NAMESPACES, pat, pat),
            ).fetchall()
          }
          matched -= (auth_tag_wids - still_valid - non_auth_valid)

    # 直接关联查询标签原名/译名 + BUILTIN_TAG_TRANSLATIONS + 本地多语词典双向不完整反查（排除作者模式跳过作者命名空间）
    alias_terms: set[str] = {tok}
    for k_raw, v_trans in BUILTIN_TAG_TRANSLATIONS.items():
      if tok_low in k_raw.lower() or tok_low in v_trans.lower():
        alias_terms.add(k_raw)
        alias_terms.add(v_trans)

    ns_filter_sql = (
      f" AND LOWER(COALESCE(namespace, '')) NOT IN ({','.join('?' * len(_AUTHOR_TAG_NAMESPACES))})"
      if exclude_author else ""
    )
    ns_filter_params = tuple(_AUTHOR_TAG_NAMESPACES) if exclude_author else ()

    dict_terms = default_tag_dict().expand_search_terms(tok)
    matched_tag_ids: set[int] = set()
    if dict_terms:
      lower_terms = sorted({t.lower() for t in dict_terms if t})
      for tid_row in conn.execute(
        f"""
                SELECT id FROM tags
                WHERE LOWER(name) IN (SELECT value FROM json_each(?)){ns_filter_sql}
                """,
        (json.dumps(lower_terms, ensure_ascii=False), *ns_filter_params),
      ).fetchall():
        matched_tag_ids.add(int(tid_row[0]))

    for term in alias_terms:
      tpat = f"%{term}%"
      for tid_row in conn.execute(
        f"""
                SELECT id FROM tags
                WHERE (name LIKE ? OR translated_name LIKE ?){ns_filter_sql}
                """,
        (tpat, tpat, *ns_filter_params),
      ).fetchall():
        matched_tag_ids.add(int(tid_row[0]))

    if matched_tag_ids:
      t_wrows = conn.execute("SELECT DISTINCT work_id FROM work_tags WHERE tag_id IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(matched_tag_ids)),)).fetchall()
      matched.update(int(r[0]) for r in t_wrows)

    if conn.execute("SELECT 1 FROM ai_work_tags LIMIT 1").fetchone() is not None:
      eff_th = resolve_ai_tag_thresholds(self, ai_thresholds)
      th_sql, th_params = build_ai_threshold_sql(eff_th)
      min_th = min((float(v) for v in eff_th.values()), default=0.0)
      # 严格走 COLLATE NOCASE 索引（词典展开精确 + 前缀范围），中文/中缀子串由 works_fts / works_fts_short 承担，
      # 严禁回退全表 LIKE 扫描百万级 ai_work_tags
      indexed_branches: list[str] = []
      indexed_params: list[Any] = []
      if dict_terms:
        indexed_branches.append(
          f"SELECT work_id FROM ai_work_tags"
          f" WHERE tag_name IN (SELECT value FROM json_each(?))"
          f"   AND score >= ?"
          f"   AND ({th_sql})"
        )
        indexed_params.append(json.dumps(sorted({t.lower() for t in dict_terms if t}), ensure_ascii=False))
        indexed_params.append(min_th)
        indexed_params.extend(th_params)
      for term in sorted(alias_terms):
        lo = term.lower()
        if not lo:
          continue
        indexed_branches.append(
          f"SELECT work_id FROM ai_work_tags"
          f" WHERE tag_name >= ? AND tag_name < ?"
          f"   AND score >= ?"
          f"   AND ({th_sql})"
        )
        indexed_params.extend([lo, f"{lo}\uffff", min_th, *th_params])
      ai_wrows = (conn.execute(" UNION ".join(indexed_branches), indexed_params).fetchall() if indexed_branches else [])
      matched.update(int(r[0]) for r in ai_wrows)

    return matched

  def _build_fts_matching_ids(self, conn: sqlite3.Connection, or_groups: list[list[str]], *,
    ai_thresholds: dict[str, float] | None = None, exclude_author: bool = False) -> set[int] | None:
    """
        对自由文本 OR/AND 布尔组执行毫秒级全维度不完整信息检索。
        """
    if not or_groups:
      return None

    union_ids: set[int] = set()
    for and_group in or_groups:
      group_ids: set[int] | None = None
      for tok in and_group:
        if not tok:
          continue
        if group_ids is not None and len(group_ids) == 0:
          break
        t_ids = self._match_single_free_token(conn, tok, ai_thresholds=ai_thresholds, exclude_author=exclude_author)
        group_ids = t_ids if group_ids is None else (group_ids & t_ids)

      if group_ids:
        union_ids |= group_ids

    return union_ids

  def query_search_suggestions(self, raw_query: str, limit: int = 10, *, source: str | None = None,
    ai_thresholds: dict[str, float] | None = None) -> dict[str, Any]:
    """
        实时返回不完整输入匹配的画师（区分本地是否有独立文件夹）与标签候选，无需输入 # / @ 符号。
        """
    q = (raw_query or "").strip()
    if not q:
      return {"creators": [], "tags": [], "work_matches": 0}
    conn = self._get_conn()
    clean_full = q.lstrip("(-#@").strip()
    last_tok = q.split()[-1].lstrip("(-#@").strip() or clean_full
    pat = f"%{last_tok}%"
    full_pat = f"%{clean_full}%"
    max_creators = max(3, limit // 2 + 2)
    max_tags = max(3, limit // 2 + 1)
    src_filter = (source or "").strip().lower() or None
    allowed = getattr(self, "_allowed_ratings", None)
    filtered = allowed is not None
    rf_exists = rating_filter_exists_clause(allowed, "w.id")
    rf_exists_sql = f" AND {rf_exists}" if rf_exists else ""

    # 1. 查询 creators 表中的画师（含本地有文件夹与无文件夹）
    if filtered:
      c_where = [
        """(
                      c.handle LIKE ? OR c.display_name LIKE ? OR c.bio LIKE ? OR c.external_id LIKE ?
                      OR c.handle LIKE ? OR c.display_name LIKE ?
                  )""",
      ]
      c_params: list[Any] = [pat, pat, pat, pat, full_pat, full_pat]
      if src_filter:
        c_where.append("LOWER(c.source) = ?")
        c_params.append(src_filter)
      c_params.append(max_creators)
      rf_join, rf_where = rating_filter_join_and_where(allowed, "w.id")
      rf_and = f" AND {rf_where}" if rf_where else ""
      c_rows = conn.execute(
        f"""
                SELECT c.id, c.source, c.handle, c.display_name,
                       ts.work_count, ts.photo_count, ts.video_count,
                       c.folder_rel_path
                FROM creators c
                JOIN (
                    SELECT w.creator_id,
                           COUNT(*) AS work_count,
                           SUM(CASE WHEN w.has_video = 0 THEN 1 ELSE 0 END) AS photo_count,
                           SUM(CASE WHEN w.has_video = 1 THEN 1 ELSE 0 END) AS video_count
                    FROM works w
                    {rf_join}
                    WHERE w.trashed_at = 0{rf_and}
                    GROUP BY w.creator_id
                ) ts ON ts.creator_id = c.id
                WHERE {' AND '.join(c_where)}
                ORDER BY (c.folder_rel_path != '') DESC, ts.work_count DESC
                LIMIT ?
                """,
        c_params,
      ).fetchall()
    else:
      c_where = [
        "(work_count > 0 OR folder_rel_path != '')",
        """(
                      handle LIKE ? OR display_name LIKE ? OR bio LIKE ? OR external_id LIKE ?
                      OR handle LIKE ? OR display_name LIKE ?
                  )""",
      ]
      c_params = [pat, pat, pat, pat, full_pat, full_pat]
      if src_filter:
        c_where.append("LOWER(source) = ?")
        c_params.append(src_filter)
      c_params.append(max_creators)
      c_rows = conn.execute(
        f"""
                SELECT id, source, handle, display_name, work_count, photo_count, video_count,
                       folder_rel_path
                FROM creators
                WHERE {' AND '.join(c_where)}
                ORDER BY (folder_rel_path != '') DESC, work_count DESC
                LIMIT ?
                """,
        c_params,
      ).fetchall()

    creators_out: list[dict[str, Any]] = []
    seen_handles: set[str] = set()
    lib_root = self.get_library_root()
    for r in c_rows:
      d = dict(r)
      folder_rel = str(d.pop("folder_rel_path", "") or "").strip()
      has_folder = bool(folder_rel) and (not lib_root or os.path.isdir(os.path.join(lib_root, folder_rel)))
      d["has_folder"] = has_folder
      h_key = str(d.get("handle") or "").lower()
      if h_key:
        seen_handles.add(h_key)
      creators_out.append(d)

    # 2. 补充查询仅存在于 works.author_handle / author_name 中（无本地独立文件夹）的原作者
    #    避免输入联想时触发全表 LIKE '%...%' 扫描抢占冷盘 I/O：>=3 字符走 works_fts author_text，短词走 idx_works_author 前缀索引
    if len(creators_out) < max_creators:
      a_rows = []
      if len(last_tok) >= 3:
        fts_aq = '{author_text} : "' + last_tok.replace('"', '""') + '"'
        cand_rows = conn.execute("SELECT rowid FROM works_fts WHERE works_fts MATCH ? LIMIT 2000", (fts_aq,)).fetchall()
        if cand_rows:
          cand_ids = [int(r[0]) for r in cand_rows]
          a_where = ["w.id IN (SELECT value FROM json_each(?))", "w.cover_rel_path != ''", "w.trashed_at = 0",
            "w.author_handle != ''"]
          if rf_exists:
            a_where.append(rf_exists)
          a_params: list[Any] = [json.dumps(cand_ids)]
          if src_filter:
            a_where.append("LOWER(w.source) = ?")
            a_params.append(src_filter)
          a_params.append(max_creators * 2)
          a_rows = conn.execute(
            f"""
                        SELECT
                            w.source AS source,
                            w.author_handle AS handle,
                            MAX(CASE WHEN w.author_name != '' THEN w.author_name ELSE w.author_handle END) AS display_name,
                            COUNT(DISTINCT w.work_id) AS work_count,
                            SUM(CASE WHEN w.has_video = 0 THEN 1 ELSE 0 END) AS photo_count,
                            SUM(CASE WHEN w.has_video = 1 THEN 1 ELSE 0 END) AS video_count
                        FROM works w
                        WHERE {' AND '.join(a_where)}
                        GROUP BY w.source, LOWER(w.author_handle)
                        ORDER BY work_count DESC
                        LIMIT ?
                        """,
            a_params,
          ).fetchall()
      elif last_tok:
        prefix_pat = f"{last_tok}%"
        a_where = ["w.author_handle LIKE ?", "w.cover_rel_path != ''", "w.trashed_at = 0"]
        if rf_exists:
          a_where.append(rf_exists)
        a_params = [prefix_pat]
        if src_filter:
          a_where.append("LOWER(w.source) = ?")
          a_params.append(src_filter)
        a_params.append(max_creators * 2)
        a_rows = conn.execute(
          f"""
                    SELECT
                        w.source AS source,
                        w.author_handle AS handle,
                        MAX(CASE WHEN w.author_name != '' THEN w.author_name ELSE w.author_handle END) AS display_name,
                        COUNT(DISTINCT w.work_id) AS work_count,
                        SUM(CASE WHEN w.has_video = 0 THEN 1 ELSE 0 END) AS photo_count,
                        SUM(CASE WHEN w.has_video = 1 THEN 1 ELSE 0 END) AS video_count
                    FROM works w
                    WHERE {' AND '.join(a_where)}
                    GROUP BY w.source, LOWER(w.author_handle)
                    ORDER BY work_count DESC
                    LIMIT ?
                    """,
          a_params,
        ).fetchall()
      for ar in a_rows:
        h_key = str(ar["handle"] or "").lower()
        if not h_key or h_key in seen_handles:
          continue
        seen_handles.add(h_key)
        creators_out.append(
          {"id": 0, "source": ar["source"], "handle": ar["handle"], "display_name": ar["display_name"] or ar["handle"],
            "work_count": int(ar["work_count"] or 0), "photo_count": int(ar["photo_count"] or 0),
            "video_count": int(ar["video_count"] or 0), "has_folder": False}
        )
        if len(creators_out) >= max_creators:
          break

    # 3. 标签联想（同步支持内置多语译名词典 + 本地词典 + 哈基米多语转换表双向不完整匹配）
    tag_terms: list[str] = [last_tok]
    low_tok = last_tok.lower()
    for k_raw, v_trans in BUILTIN_TAG_TRANSLATIONS.items():
      if low_tok in k_raw.lower() or low_tok in v_trans.lower():
        if k_raw not in tag_terms:
          tag_terms.append(k_raw)
        if v_trans not in tag_terms:
          tag_terms.append(v_trans)
    tag_terms = tag_terms[:8]
    dict_terms = default_tag_dict().expand_search_terms(last_tok, max_terms=24)
    lower_dict_terms = sorted({t.lower() for t in dict_terms if t})
    tag_cond_parts = ["(tg.name LIKE ? OR tg.translated_name LIKE ?)" for _ in tag_terms]
    tag_params: list[Any] = []
    for term in tag_terms:
      tp = f"%{term}%"
      tag_params.extend([tp, tp])
    if lower_dict_terms:
      tag_cond_parts.append("LOWER(tg.name) IN (SELECT value FROM json_each(?))")
      tag_params.append(json.dumps(lower_dict_terms, ensure_ascii=False))
    tag_conds = " OR ".join(tag_cond_parts)
    has_ai_tags = conn.execute("SELECT 1 FROM ai_work_tags LIMIT 1").fetchone() is not None
    tags_out: list[dict[str, Any]] = []

    if has_ai_tags:
      eff_th = resolve_ai_tag_thresholds(self, ai_thresholds)
      th_sql, th_params = build_ai_threshold_sql(eff_th, col_score="awt.score", col_namespace="awt.namespace")
      src_clause = (" AND LOWER(w.source) = ?" if src_filter else "") + rf_exists_sql

      def _run_suggest_combined(ai_branches: list[str], ai_branch_params: list[Any]) -> list[Any]:
        orig_branch = (
          "SELECT tg.name AS name, tg.translated_name AS translated_name, wt.work_id AS work_id, 0 AS is_ai"
          " FROM tags tg"
          " JOIN work_tags wt ON wt.tag_id = tg.id"
          " JOIN works w ON w.id = wt.work_id"
          f" WHERE ({tag_conds}) AND w.trashed_at = 0{src_clause}"
        )
        comb_params: list[Any] = [*tag_params]
        if src_filter:
          comb_params.append(src_filter)
        all_branches = [orig_branch, *ai_branches]
        comb_params.extend(ai_branch_params)
        comb_params.append(max_tags)
        return conn.execute(
          f"""
                    WITH combined AS (
                        {' UNION ALL '.join(all_branches)}
                    )
                    SELECT
                        COALESCE(MIN(CASE WHEN is_ai = 0 THEN name END), MIN(name)) AS name,
                        COALESCE(
                            NULLIF(MAX(CASE WHEN is_ai = 0 THEN translated_name ELSE '' END), ''),
                            MAX(translated_name)
                        ) AS translated_name,
                        COUNT(DISTINCT work_id) AS work_count
                    FROM combined
                    GROUP BY LOWER(name)
                    ORDER BY work_count DESC, name ASC
                    LIMIT ?
                    """,
          comb_params,
        ).fetchall()

      # 优先纯索引查询（COLLATE NOCASE 精确 + 前缀范围），避免每次按键全表扫描 ai_work_tags
      ai_idx_branches: list[str] = []
      ai_idx_params: list[Any] = []
      if lower_dict_terms:
        ai_idx_branches.append(
          "SELECT awt.tag_name AS name, awt.translated_name AS translated_name, awt.work_id AS work_id, 1 AS is_ai"
          " FROM ai_work_tags awt"
          " JOIN works w ON w.id = awt.work_id"
          f" WHERE awt.tag_name IN (SELECT value FROM json_each(?)) AND ({th_sql}) AND w.trashed_at = 0{src_clause}"
        )
        ai_idx_params.append(json.dumps(lower_dict_terms, ensure_ascii=False))
        ai_idx_params.extend(th_params)
        if src_filter:
          ai_idx_params.append(src_filter)
      for term in tag_terms:
        lo = term.lower()
        if not lo:
          continue
        ai_idx_branches.append(
          "SELECT awt.tag_name AS name, awt.translated_name AS translated_name, awt.work_id AS work_id, 1 AS is_ai"
          " FROM ai_work_tags awt"
          " JOIN works w ON w.id = awt.work_id"
          f" WHERE awt.tag_name >= ? AND awt.tag_name < ? AND ({th_sql}) AND w.trashed_at = 0{src_clause}"
        )
        ai_idx_params.extend([lo, f"{lo}\uffff", *th_params])
        if src_filter:
          ai_idx_params.append(src_filter)

      t_rows = _run_suggest_combined(ai_idx_branches, ai_idx_params)
      # 仅当索引查询结果为空且输入较长时，才回退中文译名/中缀模糊匹配
      if not t_rows and len(last_tok) >= 2:
        ai_fb_conds = ["(awt.tag_name LIKE ? OR awt.translated_name LIKE ?)" for _ in tag_terms]
        ai_fb_params: list[Any] = []
        for term in tag_terms:
          tp = f"%{term}%"
          ai_fb_params.extend([tp, tp])
        ai_fb_params.extend(th_params)
        if src_filter:
          ai_fb_params.append(src_filter)
        fb_branch = (
          "SELECT awt.tag_name AS name, awt.translated_name AS translated_name, awt.work_id AS work_id, 1 AS is_ai"
          " FROM ai_work_tags awt"
          " JOIN works w ON w.id = awt.work_id"
          f" WHERE ({' OR '.join(ai_fb_conds)}) AND ({th_sql}) AND w.trashed_at = 0{src_clause}"
        )
        t_rows = _run_suggest_combined([fb_branch], ai_fb_params)
      tdict = default_tag_dict()
      for r in t_rows:
        td = dict(r)
        if not str(td.get("translated_name") or "").strip():
          td["translated_name"] = tdict.format_translated_name(str(td.get("name") or ""))
        tags_out.append(td)
    else:
      if src_filter:
        t_rows = conn.execute(
          f"""
                    SELECT tg.name, tg.translated_name, COUNT(DISTINCT wt.work_id) AS work_count
                    FROM tags tg
                    JOIN work_tags wt ON wt.tag_id = tg.id
                    JOIN works w ON w.id = wt.work_id
                    WHERE ({tag_conds}) AND w.trashed_at = 0 AND LOWER(w.source) = ?{rf_exists_sql}
                    GROUP BY tg.id
                    ORDER BY work_count DESC, tg.name ASC
                    LIMIT ?
                    """,
          [*tag_params, src_filter, max_tags],
        ).fetchall()
      else:
        t_rows = conn.execute(
          f"""
                    SELECT tg.name, tg.translated_name, COUNT(DISTINCT wt.work_id) AS work_count
                    FROM tags tg
                    JOIN work_tags wt ON wt.tag_id = tg.id
                    JOIN works w ON w.id = wt.work_id
                    WHERE ({tag_conds}) AND w.trashed_at = 0{rf_exists_sql}
                    GROUP BY tg.id
                    ORDER BY work_count DESC, tg.name ASC
                    LIMIT ?
                    """,
          [*tag_params, max_tags],
        ).fetchall()
      tags_out = [dict(r) for r in t_rows]

    return {"creators": creators_out[:max_creators], "tags": tags_out}
