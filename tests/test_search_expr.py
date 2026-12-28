"""
@role: 搜索表达式词法/AST解析、精确标签匹配、布尔组合、时间范围、多库剪枝与严格零降级单测
"""
from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import unittest

from core.db import MediaDatabase, MultiSourceDatabaseHub, parse_search_query
from core.db.search_expr import can_match_source


def _ts(year: int, month: int, day: int, hour: int = 12) -> int:
    return int(dt.datetime(year, month, day, hour, 0, 0).timestamp())


def _seed(
    db: MediaDatabase,
    *,
    source: str,
    work_id: str,
    author: str = "artist_a",
    title: str = "",
    tags: list[str] | None = None,
    ai_tags: list[tuple[str, float]] | None = None,
    published_at: int = 0,
    is_favorite: bool = False,
    has_video: bool = False,
) -> int:
    tag_names = list(tags or [])
    tag_objs = [{"name": t, "translated_name": "", "namespace": "general"} for t in tag_names]
    with db._write_lock:
        conn = db._get_conn()
        c_row = conn.execute(
            "SELECT id FROM creators WHERE source = ? AND handle = ?",
            (source, author),
        ).fetchone()
        if c_row is not None:
            cid = int(c_row["id"])
        else:
            cid = int(
                conn.execute(
                    """
                    INSERT INTO creators (source, handle, display_name, folder_rel_path, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (source, author, author, author, published_at or 1),
                ).lastrowid
            )
        wid = int(
            conn.execute(
                """
                INSERT INTO works (
                    source, creator_id, work_id, author_handle, title, content_text,
                    published_at, crawled_at, media_count, cover_rel_path,
                    has_video, is_favorite, tags_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    source,
                    cid,
                    work_id,
                    author,
                    title or f"work {work_id}",
                    title or f"work {work_id}",
                    published_at,
                    published_at or 1,
                    f"{source}/{work_id}.jpg",
                    1 if has_video else 0,
                    1 if is_favorite else 0,
                    json.dumps(tag_objs, ensure_ascii=False),
                ),
            ).lastrowid
        )
        mid = int(
            conn.execute(
                """
                INSERT INTO media_files (
                    work_id, media_index, rel_path, media_type, width, height, file_size
                ) VALUES (?, 0, ?, ?, 100, 100, 1024)
                """,
                (wid, f"{source}/{work_id}.jpg", "video" if has_video else "image"),
            ).lastrowid
        )
        for tn in tag_names:
            conn.execute(
                "INSERT OR IGNORE INTO tags (name, translated_name, namespace) VALUES (?, '', 'general')",
                (tn,),
            )
            tid = int(conn.execute("SELECT id FROM tags WHERE name = ?", (tn,)).fetchone()["id"])
            conn.execute("INSERT OR IGNORE INTO work_tags (work_id, tag_id) VALUES (?, ?)", (wid, tid))
        conn.commit()

    if ai_tags:
        db.upsert_media_ai_batch(
            [
                {
                    "media_id": mid,
                    "work_id": wid,
                    "wd_done": 1,
                    "wd_model": "wd-v3",
                    "rating_level": "all_ages",
                }
            ],
            work_tags=[
                {"work_id": wid, "tag_name": tn, "namespace": "general", "score": sc}
                for tn, sc in ai_tags
            ],
        )
    return wid


class SearchExprTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_exact_tag_matching_no_substring_or_prefix_fallback(self) -> None:
        db = MediaDatabase(os.path.join(self.root, "exact.db"))
        try:
            w_cat = _seed(db, source="alpha", work_id="w_cat", tags=["cat"], published_at=_ts(2025, 1, 1))
            w_cat_ears = _seed(
                db,
                source="alpha",
                work_id="w_cat_ears",
                tags=["cat_ears", "caterpillar"],
                ai_tags=[("cat_tail", 0.9)],
                published_at=_ts(2025, 1, 2),
            )
            w_ai_cat = _seed(
                db,
                source="alpha",
                work_id="w_ai_cat",
                tags=["other"],
                ai_tags=[("cat", 0.92)],
                published_at=_ts(2025, 1, 3),
            )
            # 内置译名双向扩展测试：オリジナル <-> 原创
            w_orig = _seed(
                db,
                source="alpha",
                work_id="w_orig",
                tags=["オリジナル"],
                published_at=_ts(2025, 1, 4),
            )

            # #cat 严格精确匹配，只命中 w_cat 和 w_ai_cat，绝不命中 cat_ears / caterpillar / cat_tail
            res = db.query_works_stream(query="#cat")
            ids = {it["id"] for it in res["items"]}
            self.assertEqual(ids, {w_cat, w_ai_cat})
            self.assertNotIn(w_cat_ears, ids)

            # #cat_ta 既不存在原站标签也不存在完整 AI 标签，绝不前缀回退到 cat_tail
            self.assertEqual(db.query_works_stream(query="#cat_ta")["total"], 0)
            self.assertEqual(db.query_works_stream(query="#cat_tail")["total"], 1)

            # 精确多语词典扩展仍生效：#原创 -> オリジナル
            res_orig = db.query_works_stream(query="#原创")
            self.assertEqual({it["id"] for it in res_orig["items"]}, {w_orig})

            # 词典前缀/子串隔离回归：#blu / #pin 绝不能通过多语词典模糊扩展误命中 blue_archive / pink_hair
            from unittest.mock import patch
            from core.tag_dict import TagTranslationDictionary

            td_path = os.path.join(self.root, "tag_dict.json")
            with open(td_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "entries": {
                            "blue_archive": {"zh": "碧蓝档案", "en": "blue archive"},
                            "pink_hair": {"zh": "粉发", "en": "pink hair"},
                        }
                    },
                    f,
                    ensure_ascii=False,
                )
            td = TagTranslationDictionary(td_path, hunter_lexicon_path=None)
            w_ba = _seed(db, source="alpha", work_id="w_ba", tags=["blue_archive"], published_at=_ts(2025, 1, 5))
            w_pk = _seed(db, source="alpha", work_id="w_pk", tags=["pink_hair"], published_at=_ts(2025, 1, 6))
            with patch("core.db.queries_works.default_tag_dict", return_value=td):
                self.assertEqual(db.query_works_stream(query="(#blu OR #pin)")["total"], 0)
                self.assertEqual(
                    {it["id"] for it in db.query_works_stream(query="#碧蓝档案")["items"]},
                    {w_ba},
                )
                self.assertEqual(
                    {it["id"] for it in db.query_works_stream(query="(#碧蓝档案 OR #粉发)")["items"]},
                    {w_ba, w_pk},
                )
        finally:
            db.close_all()

    def test_boolean_ast_and_or_parens_and_negation(self) -> None:
        db = MediaDatabase(os.path.join(self.root, "bool.db"))
        try:
            w_ac = _seed(db, source="alpha", work_id="w_ac", tags=["a", "c"], published_at=_ts(2025, 3, 1))
            w_bc = _seed(db, source="alpha", work_id="w_bc", tags=["b", "c"], published_at=_ts(2025, 3, 2))
            w_ab = _seed(db, source="alpha", work_id="w_ab", tags=["a", "b"], published_at=_ts(2025, 3, 3))
            w_c_vid = _seed(
                db,
                source="alpha",
                work_id="w_c_vid",
                tags=["a", "c", "r18"],
                has_video=True,
                published_at=_ts(2025, 3, 4),
            )

            # (#a OR #b) AND #c -> w_ac, w_bc, w_c_vid
            res1 = db.query_works_stream(query="(#a OR #b) AND #c")
            self.assertEqual({it["id"] for it in res1["items"]}, {w_ac, w_bc, w_c_vid})

            # 隐式空格 AND: (#a OR #b) #c
            res2 = db.query_works_stream(query="(#a OR #b) #c")
            self.assertEqual({it["id"] for it in res2["items"]}, {w_ac, w_bc, w_c_vid})

            # 优先级：AND 高于 OR -> #a OR #b #c == #a OR (#b AND #c) -> w_ac, w_ab, w_c_vid, w_bc
            res3 = db.query_works_stream(query="#a OR #b #c")
            self.assertEqual({it["id"] for it in res3["items"]}, {w_ac, w_ab, w_c_vid, w_bc})

            # 否定排除：(#a OR #b) #c -#r18 -> 排除 w_c_vid
            res4 = db.query_works_stream(query="(#a OR #b) #c -#r18")
            self.assertEqual({it["id"] for it in res4["items"]}, {w_ac, w_bc})

            # NOT 关键字与否定属性：#c NOT type:video
            res5 = db.query_works_stream(query="#c NOT type:video")
            self.assertEqual({it["id"] for it in res5["items"]}, {w_ac, w_bc})

            # 否定括号分组：-(#b OR #r18) -> 仅剩 w_ac
            res6 = db.query_works_stream(query="-(#b OR #r18)")
            self.assertEqual({it["id"] for it in res6["items"]}, {w_ac})
        finally:
            db.close_all()

    def test_date_range_filtering(self) -> None:
        db = MediaDatabase(os.path.join(self.root, "dates.db"))
        try:
            w_2024 = _seed(db, source="alpha", work_id="w_2024", published_at=_ts(2024, 12, 31))
            w_2501 = _seed(db, source="alpha", work_id="w_2501", published_at=_ts(2025, 1, 15))
            w_2506 = _seed(db, source="alpha", work_id="w_2506", published_at=_ts(2025, 6, 15))
            w_2602 = _seed(db, source="alpha", work_id="w_2602", published_at=_ts(2026, 2, 1))
            w_zero = _seed(db, source="alpha", work_id="w_zero", published_at=0)

            self.assertEqual({it["id"] for it in db.query_works_stream(query="date:2025")["items"]}, {w_2501, w_2506})
            self.assertEqual({it["id"] for it in db.query_works_stream(query="date:2025-06")["items"]}, {w_2506})
            self.assertEqual({it["id"] for it in db.query_works_stream(query="date:2025-01-15")["items"]}, {w_2501})
            self.assertEqual(
                {it["id"] for it in db.query_works_stream(query="date:2025-01..2025-06")["items"]},
                {w_2501, w_2506},
            )
            self.assertEqual(
                {it["id"] for it in db.query_works_stream(query="after:2025-06-01")["items"]},
                {w_2506, w_2602},
            )
            # before 不应误命中 published_at == 0 的未知时间作品
            res_before = db.query_works_stream(query="before:2025-02-01")
            self.assertEqual({it["id"] for it in res_before["items"]}, {w_2024, w_2501})
            self.assertNotIn(w_zero, {it["id"] for it in res_before["items"]})

            self.assertEqual(
                {it["id"] for it in db.query_works_stream(query="date:>2025-06-15")["items"]},
                {w_2602},
            )
            self.assertEqual(
                {it["id"] for it in db.query_works_stream(query="date:<=2025-01-15")["items"]},
                {w_2024, w_2501},
            )
        finally:
            db.close_all()

    def test_multi_source_hub_pruning_and_conflict(self) -> None:
        db_a = MediaDatabase(os.path.join(self.root, "alpha.db"))
        db_b = MediaDatabase(os.path.join(self.root, "beta.db"))
        hub = MultiSourceDatabaseHub({"alpha": db_a, "beta": db_b})
        try:
            _seed(db_a, source="alpha", work_id="a1", tags=["sky"], published_at=_ts(2025, 5, 1))
            _seed(db_b, source="beta", work_id="b1", tags=["sky"], published_at=_ts(2025, 5, 2))

            # 三值逻辑剪枝验证
            p_only_a = parse_search_query("source:alpha #sky")
            self.assertTrue(can_match_source(p_only_a, "alpha"))
            self.assertFalse(can_match_source(p_only_a, "beta"))

            p_not_a = parse_search_query("-source:alpha #sky")
            self.assertFalse(can_match_source(p_not_a, "alpha"))
            self.assertTrue(can_match_source(p_not_a, "beta"))

            p_or = parse_search_query("source:alpha OR source:beta")
            self.assertTrue(can_match_source(p_or, "alpha"))
            self.assertTrue(can_match_source(p_or, "beta"))
            self.assertFalse(can_match_source(p_or, "gamma"))

            # 实际跨库查询验证
            r_a = hub.query_works_stream(query="source:alpha #sky")
            self.assertEqual([it["work_id"] for it in r_a["items"]], ["a1"])

            r_not_a = hub.query_works_stream(query="-source:alpha #sky")
            self.assertEqual([it["work_id"] for it in r_not_a["items"]], ["b1"])

            r_both = hub.query_works_stream(query="(source:alpha OR source:beta) #sky")
            self.assertEqual({it["work_id"] for it in r_both["items"]}, {"a1", "b1"})

            # 矛盾站点条件直接返回空
            self.assertEqual(hub.query_works_stream(query="source:alpha AND source:beta")["total"], 0)
            self.assertEqual(hub.query_works_stream(query="source:ghost")["total"], 0)

            # 显式上下文 source 与表达式 source: 冲突 -> 取交集返回空
            self.assertEqual(hub.query_works_stream(source="alpha", query="source:beta")["total"], 0)
        finally:
            hub.close_all()

    def test_strict_no_fallback_fault_injection(self) -> None:
        """故障注入：各类非法语法、畸形日期、超深嵌套、SQL 注入字符均严格返回空且不抛异常。"""
        db = MediaDatabase(os.path.join(self.root, "faults.db"))
        try:
            _seed(db, source="alpha", work_id="w1", tags=["cat"], published_at=_ts(2025, 5, 1))

            invalid_queries = [
                "(#cat OR #dog",            # 未闭合括号
                "#cat)",                    # 多余右括号
                "()",                       # 空括号
                "OR #cat",                  # 悬空 OR
                "#cat OR",                  # 尾部悬空 OR
                "#cat AND",                 # 尾部悬空 AND
                "-",                        # 悬空否定符
                "NOT",                      # 悬空 NOT
                '#"unclosed',               # 未闭合引号
                "date:2025-13-40",          # 非法日历日期
                "date:2025-02-29",          # 非闰年 2 月 29 日
                "date:2026..2025",          # 起止倒置
                "date:..",                  # 空区间
                "date:abc",                 # 非法日期文本
                "type:unknown_kind",        # 非法媒体类型
                "rating:super_secret",      # 非法分级
                "source:",                  # 空站点
                "#" ,                       # 空标签
                "(" * 20 + "#cat" + ")" * 20,  # 超最大嵌套深度
            ]
            for q in invalid_queries:
                with self.subTest(query=q):
                    parsed = parse_search_query(q)
                    self.assertTrue(parsed["errors"], f"expected parse error for {q!r}")
                    res = db.query_works_stream(query=q)
                    self.assertEqual(res["total"], 0)
                    self.assertEqual(res["items"], [])

            # SQL 特殊字符注入安全测试（走参数绑定，不报错且返回空）
            for sqli in ["#'; DROP TABLE works; --", "source:alpha' OR '1'='1", '"\' OR 1=1 --"']:
                res = db.query_works_stream(query=sqli)
                self.assertEqual(res["total"], 0)
            # 确认 works 表完好无损
            self.assertEqual(db.query_works_stream(query="")["total"], 1)
        finally:
            db.close_all()

    def test_tag_and_free_text_avoid_full_table_scans(self) -> None:
        """性能回归：正向 #tag 布尔组合走倒排索引 work_id 交并集，中文自由词绝不回退 ai_work_tags 全表 LIKE。"""
        db = MediaDatabase(os.path.join(self.root, "perf_plan.db"))
        try:
            _seed(db, source="alpha", work_id="w1", title="海边日落", tags=["beach", "sunset"], published_at=_ts(2025, 6, 1))
            _seed(db, source="alpha", work_id="w2", title="夜景雨天", tags=["night", "rain"], published_at=_ts(2025, 6, 2))
            _seed(db, source="alpha", work_id="w3", title="海边夜景", tags=["beach", "night"], published_at=_ts(2025, 6, 3))
            # 写入一条 AI 标签确保 has_ai_tags 为 True
            conn = db._get_conn()
            w1_id = int(conn.execute("SELECT id FROM works WHERE work_id = 'w1'").fetchone()[0])
            w2_id = int(conn.execute("SELECT id FROM works WHERE work_id = 'w2'").fetchone()[0])
            conn.execute(
                "INSERT INTO ai_work_tags (work_id, tag_name, translated_name, namespace, tag_source, score) VALUES (?, ?, ?, ?, ?, ?)",
                (w1_id, "black_pantyhose", "黑丝", "general", "wd14", 0.92),
            )
            conn.execute(
                "INSERT INTO ai_work_tags (work_id, tag_name, translated_name, namespace, tag_source, score) VALUES (?, ?, ?, ?, ?, ?)",
                (w2_id, "white_pantyhose", "白丝", "general", "wd14", 0.91),
            )
            conn.commit()
            db.sync_works_fts_batch([w1_id, w2_id])

            traced_sql: list[str] = []
            conn.set_trace_callback(traced_sql.append)
            try:
                # 1) AI 搜图典型多组 OR+AND 标签查询：不得对 works 使用相关 EXISTS 扫描
                res = db.query_works_stream(query="(#beach OR #night) (#black_pantyhose OR #sunset)")
                self.assertEqual([it["work_id"] for it in res["items"]], ["w1"])
                works_sqls = [s for s in traced_sql if "FROM works w" in s]
                self.assertTrue(works_sqls)
                for s in works_sqls:
                    self.assertNotIn("EXISTS (SELECT 1 FROM work_tags", s)
                    self.assertNotIn("EXISTS (SELECT 1 FROM ai_work_tags", s)

                # 2) 双重否定与 NOT (A AND B) 布尔语义保持一致
                res_not_and = db.query_works_stream(query="NOT (#beach AND #sunset)")
                self.assertEqual({it["work_id"] for it in res_not_and["items"]}, {"w2", "w3"})
                res_double_not = db.query_works_stream(query="NOT (NOT #black_pantyhose)")
                self.assertEqual([it["work_id"] for it in res_double_not["items"]], ["w1"])

                # 3) 中文普通自由词检索：依赖 FTS5 命中，绝不触发 ai_work_tags LIKE 全表扫
                traced_sql.clear()
                res_zh = db.query_works_stream(query="黑丝")
                self.assertEqual([it["work_id"] for it in res_zh["items"]], ["w1"])
                for s in traced_sql:
                    if "ai_work_tags" in s:
                        self.assertNotIn("LIKE", s.upper())
            finally:
                conn.set_trace_callback(None)
        finally:
            db.close_all()

    def test_free_text_matches_authors_and_author_namespaces(self) -> None:
        """自由词应同时命中 >=3 字作者名、1~2 字短作者名（含未重建短词索引兜底）、artist/cosplayer/group 标签，并支持 -作者名 否定排除。"""
        db = MediaDatabase(os.path.join(self.root, "author_free.db"))
        try:
            conn = db._get_conn()
            c_long = int(
                conn.execute(
                    "INSERT INTO creators (source, handle, display_name) VALUES ('alpha', 'mokomoko_id', '天三月')"
                ).lastrowid
            )
            c_short = int(
                conn.execute(
                    "INSERT INTO creators (source, handle, display_name) VALUES ('alpha', '2t_art', '阿月')"
                ).lastrowid
            )
            c_other = int(
                conn.execute(
                    "INSERT INTO creators (source, handle, display_name) VALUES ('alpha', 'other_user', '路人甲')"
                ).lastrowid
            )
            w_long = int(
                conn.execute(
                    """
                    INSERT INTO works (
                        source, creator_id, work_id, author_handle, author_name, title, content_text,
                        published_at, crawled_at, media_count, cover_rel_path, tags_json
                    ) VALUES ('alpha', ?, 'w_long', 'guest_moko', '雪村千鹤', '海边风景', '晴天', ?, ?, 1, 'alpha/w_long.jpg', '[]')
                    """,
                    (c_long, _ts(2025, 7, 1), _ts(2025, 7, 1)),
                ).lastrowid
            )
            w_short = int(
                conn.execute(
                    """
                    INSERT INTO works (
                        source, creator_id, work_id, author_handle, author_name, title, content_text,
                        published_at, crawled_at, media_count, cover_rel_path, tags_json
                    ) VALUES ('alpha', ?, 'w_short', 'zx_guest', '星野', '夜景速写', '雨夜', ?, ?, 1, 'alpha/w_short.jpg', '[]')
                    """,
                    (c_short, _ts(2025, 7, 2), _ts(2025, 7, 2)),
                ).lastrowid
            )
            w_ns = int(
                conn.execute(
                    """
                    INSERT INTO works (
                        source, creator_id, work_id, author_handle, author_name, title, content_text,
                        published_at, crawled_at, media_count, cover_rel_path, tags_json
                    ) VALUES ('alpha', ?, 'w_ns', 'other_user', '路人甲', '普通作品', '无特别正文', ?, ?, 1, 'alpha/w_ns.jpg', '[]')
                    """,
                    (c_other, _ts(2025, 7, 3), _ts(2025, 7, 3)),
                ).lastrowid
            )
            for wid in (w_long, w_short, w_ns):
                conn.execute(
                    "INSERT INTO media_files (work_id, media_index, rel_path, media_type, width, height, file_size) VALUES (?, 0, ?, 'image', 100, 100, 1024)",
                    (wid, f"alpha/{wid}.jpg"),
                )
            for name, ns in (
                ("some_artist", "artist"),
                ("some_coser", "cosplayer"),
                ("some_circle", "group"),
            ):
                tid = int(
                    conn.execute(
                        "INSERT INTO tags (name, translated_name, namespace) VALUES (?, '', ?)",
                        (name, ns),
                    ).lastrowid
                )
                conn.execute("INSERT INTO work_tags (work_id, tag_id) VALUES (?, ?)", (w_ns, tid))
            conn.execute(
                "INSERT INTO ai_work_tags (work_id, tag_name, translated_name, namespace, tag_source, score) VALUES (?, 'ai_artist_hit', '', 'artist', 'wd14', 0.95)",
                (w_ns,),
            )
            conn.commit()
            db.sync_works_fts_batch([w_long, w_short, w_ns])

            # >=3 字作者名/handle 自由词命中（含 creator 与 guest author）
            self.assertEqual([it["work_id"] for it in db.query_works_stream(query="mokomoko")["items"]], ["w_long"])
            self.assertEqual([it["work_id"] for it in db.query_works_stream(query="天三月")["items"]], ["w_long"])
            self.assertEqual([it["work_id"] for it in db.query_works_stream(query="雪村千鹤")["items"]], ["w_long"])

            # 1~2 字短作者名自由词命中（短词倒排索引路径）
            self.assertEqual([it["work_id"] for it in db.query_works_stream(query="阿月")["items"]], ["w_short"])
            self.assertEqual([it["work_id"] for it in db.query_works_stream(query="2t")["items"]], ["w_short"])
            self.assertEqual([it["work_id"] for it in db.query_works_stream(query="星野")["items"]], ["w_short"])
            self.assertEqual([it["work_id"] for it in db.query_works_stream(query="zx")["items"]], ["w_short"])

            # 模拟存量库未重建 works_fts_short：删除短词索引后仍通过 creators + works.author_* 兜底命中
            conn.execute("DELETE FROM works_fts_short")
            conn.commit()
            self.assertEqual([it["work_id"] for it in db.query_works_stream(query="阿月")["items"]], ["w_short"])
            self.assertEqual([it["work_id"] for it in db.query_works_stream(query="2t")["items"]], ["w_short"])
            self.assertEqual([it["work_id"] for it in db.query_works_stream(query="星野")["items"]], ["w_short"])
            self.assertEqual([it["work_id"] for it in db.query_works_stream(query="zx")["items"]], ["w_short"])

            # 恢复短词索引后验证 artist/cosplayer/group 标签（含 AI 标签）自由词命中
            db.sync_works_fts_batch([w_long, w_short, w_ns])
            self.assertEqual([it["work_id"] for it in db.query_works_stream(query="some_artist")["items"]], ["w_ns"])
            self.assertEqual([it["work_id"] for it in db.query_works_stream(query="some_coser")["items"]], ["w_ns"])
            self.assertEqual([it["work_id"] for it in db.query_works_stream(query="some_circle")["items"]], ["w_ns"])
            self.assertEqual([it["work_id"] for it in db.query_works_stream(query="ai_artist_hit")["items"]], ["w_ns"])

            # 否定 -作者名 / -短作者名 / -社团 正确排除
            self.assertEqual(
                {it["work_id"] for it in db.query_works_stream(query="-天三月")["items"]},
                {"w_short", "w_ns"},
            )
            self.assertEqual(
                {it["work_id"] for it in db.query_works_stream(query="-mokomoko")["items"]},
                {"w_short", "w_ns"},
            )
            self.assertEqual(
                {it["work_id"] for it in db.query_works_stream(query="-阿月")["items"]},
                {"w_long", "w_ns"},
            )
            self.assertEqual(
                {it["work_id"] for it in db.query_works_stream(query="-星野")["items"]},
                {"w_long", "w_ns"},
            )
            self.assertEqual(
                {it["work_id"] for it in db.query_works_stream(query="-some_circle")["items"]},
                {"w_long", "w_short"},
            )
        finally:
            db.close_all()


if __name__ == "__main__":
    unittest.main()
