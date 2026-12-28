# @role: 搜索结果多图命中分页封面投影、阈值校验、条件组择优与双库隔离单测
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest

from core.db import MediaDatabase, parse_search_query
from core.db.ai_search_match import apply_matched_media_covers
from core.db.capabilities import SourceCapabilities
from core.tag_dict import TagTranslationDictionary, set_default_tag_dict_for_test


def _seed_work(
    db: MediaDatabase,
    *,
    source: str,
    work_id: str,
    author: str = "artist_a",
    pages: list[dict] | None = None,
    work_tags: list[str] | None = None,
    ai_work_tags: list[dict] | None = None,
    ai_media_tags: dict[int, list[tuple[str, float]]] | None = None,
    published_at: int = 1700000000,
) -> tuple[int, list[int]]:
    """插入测试作品、多页媒体文件以及可选的原站标签/AI 作品标签/AI 分页标签。"""
    page_specs = pages or [
        {"rel_path": f"{source}/{work_id}_p0.jpg", "media_type": "image", "width": 800, "height": 1000, "duration_ms": 0}
    ]
    tag_objs = [{"name": t, "translated_name": "", "namespace": "general"} for t in (work_tags or [])]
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
                    (source, author, author, author, published_at),
                ).lastrowid
            )
        p0 = page_specs[0]
        wid = int(
            conn.execute(
                """
                INSERT INTO works (
                    source, creator_id, work_id, author_handle, title, content_text,
                    published_at, crawled_at, media_count, cover_rel_path, cover_type,
                    cover_width, cover_height, cover_duration_ms, tags_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source,
                    cid,
                    work_id,
                    author,
                    f"title {work_id}",
                    f"content {work_id}",
                    published_at,
                    published_at,
                    len(page_specs),
                    p0["rel_path"],
                    p0.get("media_type", "image"),
                    int(p0.get("width", 800)),
                    int(p0.get("height", 1000)),
                    int(p0.get("duration_ms", 0)),
                    json.dumps(tag_objs, ensure_ascii=False),
                ),
            ).lastrowid
        )
        mids: list[int] = []
        for idx, p in enumerate(page_specs):
            mid = int(
                conn.execute(
                    """
                    INSERT INTO media_files (
                        work_id, media_index, rel_path, media_type, width, height, duration_ms, file_size
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1024)
                    """,
                    (
                        wid,
                        idx,
                        p["rel_path"],
                        p.get("media_type", "image"),
                        int(p.get("width", 800)),
                        int(p.get("height", 1000)),
                        int(p.get("duration_ms", 0)),
                    ),
                ).lastrowid
            )
            mids.append(mid)
        for tn in work_tags or []:
            conn.execute(
                "INSERT OR IGNORE INTO tags (name, translated_name, namespace) VALUES (?, '', 'general')",
                (tn,),
            )
            tid = int(conn.execute("SELECT id FROM tags WHERE name = ?", (tn,)).fetchone()["id"])
            conn.execute("INSERT OR IGNORE INTO work_tags (work_id, tag_id) VALUES (?, ?)", (wid, tid))
        db._sync_work_fts(conn, wid)
        conn.commit()

    if ai_work_tags or ai_media_tags:
        media_items = []
        for idx, mid in enumerate(mids):
            mt_list = (ai_media_tags or {}).get(idx)
            if mt_list is None:
                continue
            media_items.append(
                {
                    "media_id": mid,
                    "work_id": wid,
                    "wd_done": 1,
                    "wd_model": "wd-v3",
                    "rating_level": "all_ages",
                    "media_tags": [{"tag_name": tn, "score": sc} for tn, sc in mt_list],
                }
            )
        wt_payload = None
        if ai_work_tags is not None:
            wt_payload = [{"work_id": wid, **wt} for wt in ai_work_tags]
        db.upsert_media_ai_batch(media_items, work_tags=wt_payload)

    return wid, mids


class AiSearchPageMatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

        # 注入临时多语言词典，保证中文标签测试完全确定且不依赖 data/
        dict_path = os.path.join(self.root, "tag_translations.json")
        with open(dict_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "version": 1,
                    "updated_at": 1,
                    "entries": {
                        "hatsune_miku": {"zh": "初音未来", "en": "hatsune_miku"},
                    },
                },
                f,
                ensure_ascii=False,
            )
        self._prev_tdict = set_default_tag_dict_for_test(
            TagTranslationDictionary(file_path=dict_path, hunter_lexicon_path=None)
        )

        self.db_stream = MediaDatabase(
            os.path.join(self.root, "stream.db"),
            capabilities=SourceCapabilities(work_as_folder=False),
        )
        self.db_gallery = MediaDatabase(
            os.path.join(self.root, "gallery.db"),
            capabilities=SourceCapabilities(work_as_folder=True),
        )

    def tearDown(self) -> None:
        self.db_stream.close_all()
        self.db_gallery.close_all()
        set_default_tag_dict_for_test(self._prev_tdict)
        self.tmp.cleanup()

    def test_multi_page_hits_third_page_and_overrides_cover(self) -> None:
        _seed_work(
            self.db_stream,
            source="site_a",
            work_id="w1",
            pages=[
                {"rel_path": "site_a/w1_p0.jpg", "media_type": "image", "width": 800, "height": 1000, "duration_ms": 0},
                {"rel_path": "site_a/w1_p1.jpg", "media_type": "image", "width": 900, "height": 900, "duration_ms": 0},
                {"rel_path": "site_a/w1_p2.mp4", "media_type": "video", "width": 1280, "height": 720, "duration_ms": 4500},
            ],
            ai_work_tags=[{"tag_name": "hatsune_miku", "namespace": "character", "score": 0.93}],
            ai_media_tags={
                0: [("1girl", 0.90)],
                1: [("1girl", 0.88)],
                2: [("hatsune_miku", 0.93)],
            },
        )
        res = self.db_stream.query_works_stream(query="#hatsune_miku")
        self.assertEqual(res["total"], 1)
        item = res["items"][0]
        self.assertEqual(item["media_index"], 2)
        self.assertEqual(item["cover_rel_path"], "site_a/w1_p2.mp4")
        self.assertEqual(item["cover_type"], "video")
        self.assertEqual(item["cover_width"], 1280)
        self.assertEqual(item["cover_height"], 720)
        self.assertEqual(item["cover_duration_ms"], 4500)

    def test_missing_dimensions_preserve_original_cover_ratio(self) -> None:
        _seed_work(
            self.db_stream,
            source="site_a",
            work_id="w_nodim",
            pages=[
                {"rel_path": "site_a/nodim_p0.jpg", "media_type": "image", "width": 800, "height": 1200},
                {"rel_path": "site_a/nodim_p1.jpg", "media_type": "image", "width": 0, "height": 0},
            ],
            ai_work_tags=[{"tag_name": "hatsune_miku", "namespace": "character", "score": 0.92}],
            ai_media_tags={
                1: [("hatsune_miku", 0.92)],
            },
        )
        res = self.db_stream.query_works_stream(query="#hatsune_miku")
        item = res["items"][0]
        self.assertEqual(item["media_index"], 1)
        self.assertEqual(item["cover_rel_path"], "site_a/nodim_p1.jpg")
        self.assertEqual(item["cover_width"], 800)
        self.assertEqual(item["cover_height"], 1200)

    def test_chinese_tag_expands_and_matches_page(self) -> None:
        _seed_work(
            self.db_stream,
            source="site_a",
            work_id="w_zh",
            pages=[
                {"rel_path": "site_a/zh_p0.jpg", "width": 600, "height": 800},
                {"rel_path": "site_a/zh_p1.jpg", "width": 700, "height": 900},
                {"rel_path": "site_a/zh_p2.jpg", "width": 1000, "height": 1400},
            ],
            ai_work_tags=[{"tag_name": "hatsune_miku", "namespace": "character", "score": 0.91}],
            ai_media_tags={
                0: [("solo", 0.80)],
                2: [("hatsune_miku", 0.91)],
            },
        )
        res = self.db_stream.query_works_stream(query="#初音未来")
        self.assertEqual(res["total"], 1)
        item = res["items"][0]
        self.assertEqual(item["media_index"], 2)
        self.assertEqual(item["cover_rel_path"], "site_a/zh_p2.jpg")
        self.assertEqual(item["cover_width"], 1000)
        self.assertEqual(item["cover_height"], 1400)

    def test_multi_group_or_ranking_prefers_more_distinct_groups(self) -> None:
        # 第 0 页命中组 0 的两个 OR 词，总分 1.90（仅 1 组）
        # 第 1 页命中组 0 与组 1，总分 1.10（2 组） -> 必须胜出
        # 第 2 页同样命中 2 组但总分 1.00 -> 劣于第 1 页
        _seed_work(
            self.db_stream,
            source="site_a",
            work_id="w_rank",
            pages=[
                {"rel_path": "site_a/rank_p0.jpg", "width": 500, "height": 500},
                {"rel_path": "site_a/rank_p1.jpg", "width": 600, "height": 600},
                {"rel_path": "site_a/rank_p2.jpg", "width": 700, "height": 700},
            ],
            ai_work_tags=[
                {"tag_name": "tag_a", "namespace": "general", "score": 0.95},
                {"tag_name": "tag_b", "namespace": "general", "score": 0.95},
                {"tag_name": "tag_c", "namespace": "general", "score": 0.60},
            ],
            ai_media_tags={
                0: [("tag_a", 0.95), ("tag_b", 0.95)],
                1: [("tag_a", 0.55), ("tag_c", 0.55)],
                2: [("tag_b", 0.50), ("tag_c", 0.50)],
            },
        )
        res = self.db_stream.query_works_stream(query="(#tag_a OR #tag_b) #tag_c")
        self.assertEqual(res["total"], 1)
        item = res["items"][0]
        self.assertEqual(item["media_index"], 1)
        self.assertEqual(item["cover_rel_path"], "site_a/rank_p1.jpg")

        # 同样验证无 AST 时通过 tags + or_groups 直接调用 apply_matched_media_covers
        synthetic_items = [
            {
                "id": item["id"],
                "source": "site_a",
                "media_count": 3,
                "cover_rel_path": "site_a/rank_p0.jpg",
                "cover_type": "image",
                "cover_width": 500,
                "cover_height": 500,
                "cover_duration_ms": 0,
            }
        ]
        apply_matched_media_covers(
            self.db_stream,
            self.db_stream._get_conn(),
            synthetic_items,
            {"tags": ["tag_c"], "or_groups": [["tag_a", "tag_b"]], "not_tags": ["tag_ignored"]},
        )
        self.assertEqual(synthetic_items[0]["media_index"], 1)
        self.assertEqual(synthetic_items[0]["cover_rel_path"], "site_a/rank_p1.jpg")

    def test_gallery_work_as_folder_keeps_page_zero_cover(self) -> None:
        _seed_work(
            self.db_gallery,
            source="site_gallery",
            work_id="g1",
            pages=[
                {"rel_path": "site_gallery/g1_p0.jpg", "width": 800, "height": 1200},
                {"rel_path": "site_gallery/g1_p1.jpg", "width": 900, "height": 1300},
                {"rel_path": "site_gallery/g1_p2.jpg", "width": 1000, "height": 1400},
            ],
            ai_work_tags=[{"tag_name": "hatsune_miku", "namespace": "character", "score": 0.96}],
            ai_media_tags={
                2: [("hatsune_miku", 0.96)],
            },
        )
        res = self.db_gallery.query_works_stream(query="#hatsune_miku")
        self.assertEqual(res["total"], 1)
        item = res["items"][0]
        self.assertEqual(item["cover_rel_path"], "site_gallery/g1_p0.jpg")
        self.assertNotIn("media_index", item)

    def test_below_active_threshold_does_not_switch_cover(self) -> None:
        # character 阈值默认 0.85，0.75 高于 general(0.45) 但低于 character(0.85)
        # 即使作品级因原站标签匹配进入结果集，分页 1 也不应误换封面
        _seed_work(
            self.db_stream,
            source="site_a",
            work_id="w_low_char",
            work_tags=["hatsune_miku"],
            pages=[
                {"rel_path": "site_a/low_p0.jpg", "width": 800, "height": 800},
                {"rel_path": "site_a/low_p1.jpg", "width": 900, "height": 900},
            ],
            ai_work_tags=[{"tag_name": "hatsune_miku", "namespace": "character", "score": 0.75}],
            ai_media_tags={
                1: [("hatsune_miku", 0.75)],
            },
        )
        # general 阈值默认 0.45，0.30 不应误换封面
        _seed_work(
            self.db_stream,
            source="site_a",
            work_id="w_low_gen",
            work_tags=["twintails"],
            pages=[
                {"rel_path": "site_a/lowg_p0.jpg", "width": 800, "height": 800},
                {"rel_path": "site_a/lowg_p1.jpg", "width": 900, "height": 900},
            ],
            ai_work_tags=[{"tag_name": "twintails", "namespace": "general", "score": 0.30}],
            ai_media_tags={
                1: [("twintails", 0.30)],
            },
        )
        res_char = self.db_stream.query_works_stream(query="#hatsune_miku")
        self.assertEqual(res_char["total"], 1)
        self.assertEqual(res_char["items"][0]["cover_rel_path"], "site_a/low_p0.jpg")
        self.assertNotIn("media_index", res_char["items"][0])

        res_gen = self.db_stream.query_works_stream(query="#twintails")
        self.assertEqual(res_gen["total"], 1)
        self.assertEqual(res_gen["items"][0]["cover_rel_path"], "site_a/lowg_p0.jpg")
        self.assertNotIn("media_index", res_gen["items"][0])

    def test_negation_single_image_and_tagless_queries_unchanged(self) -> None:
        _seed_work(
            self.db_stream,
            source="site_a",
            work_id="w_multi",
            pages=[
                {"rel_path": "site_a/m_p0.jpg"},
                {"rel_path": "site_a/m_p1.jpg"},
            ],
            work_tags=["safe"],
            ai_work_tags=[{"tag_name": "hatsune_miku", "namespace": "character", "score": 0.90}],
            ai_media_tags={1: [("hatsune_miku", 0.90)]},
        )
        _seed_work(
            self.db_stream,
            source="site_a",
            work_id="w_single",
            pages=[{"rel_path": "site_a/s_p0.jpg"}],
            ai_work_tags=[{"tag_name": "hatsune_miku", "namespace": "character", "score": 0.95}],
            ai_media_tags={0: [("hatsune_miku", 0.95)]},
        )

        # 否定标签 -#blue_hair 不应触发换封面
        res_neg = self.db_stream.query_works_stream(query="-#hatsune_miku")
        self.assertEqual(res_neg["total"], 0)
        items_neg = [{"id": 1, "source": "site_a", "media_count": 2, "cover_rel_path": "site_a/m_p0.jpg"}]
        apply_matched_media_covers(
            self.db_stream,
            self.db_stream._get_conn(),
            items_neg,
            parse_search_query("-#hatsune_miku"),
        )
        self.assertEqual(items_neg[0]["cover_rel_path"], "site_a/m_p0.jpg")
        self.assertNotIn("media_index", items_neg[0])

        # 纯文本/空查询不触发换封面
        for q in ("", "title"):
            res = self.db_stream.query_works_stream(query=q)
            self.assertEqual(res["total"], 2)
            by_wid = {it["work_id"]: it for it in res["items"]}
            self.assertEqual(by_wid["w_multi"]["cover_rel_path"], "site_a/m_p0.jpg")
            self.assertNotIn("media_index", by_wid["w_multi"])

        # 单图作品即使命中正向标签也不改写条目
        res_pos = self.db_stream.query_works_stream(query="#hatsune_miku")
        by_wid = {it["work_id"]: it for it in res_pos["items"]}
        self.assertEqual(by_wid["w_multi"]["media_index"], 1)
        self.assertEqual(by_wid["w_multi"]["cover_rel_path"], "site_a/m_p1.jpg")
        self.assertNotIn("media_index", by_wid["w_single"])
        self.assertEqual(by_wid["w_single"]["cover_rel_path"], "site_a/s_p0.jpg")

    def test_dual_db_isolation_same_work_id(self) -> None:
        db_b = MediaDatabase(
            os.path.join(self.root, "stream_b.db"),
            capabilities=SourceCapabilities(work_as_folder=False),
        )
        try:
            wid_a, _ = _seed_work(
                self.db_stream,
                source="site_a",
                work_id="shared_100",
                pages=[
                    {"rel_path": "site_a/shared_p0.jpg", "width": 500, "height": 500},
                    {"rel_path": "site_a/shared_p1.jpg", "width": 600, "height": 600},
                    {"rel_path": "site_a/shared_p2.jpg", "width": 700, "height": 700},
                ],
                ai_work_tags=[{"tag_name": "hatsune_miku", "namespace": "character", "score": 0.94}],
                ai_media_tags={1: [("hatsune_miku", 0.94)]},
            )
            wid_b, _ = _seed_work(
                db_b,
                source="site_b",
                work_id="shared_100",
                pages=[
                    {"rel_path": "site_b/shared_p0.jpg", "width": 500, "height": 500},
                    {"rel_path": "site_b/shared_p1.jpg", "width": 600, "height": 600},
                    {"rel_path": "site_b/shared_p2.jpg", "width": 900, "height": 1200},
                ],
                ai_work_tags=[{"tag_name": "hatsune_miku", "namespace": "character", "score": 0.96}],
                ai_media_tags={2: [("hatsune_miku", 0.96)]},
            )
            self.assertEqual(wid_a, wid_b)

            res_a = self.db_stream.query_works_stream(query="#hatsune_miku")
            res_b = db_b.query_works_stream(query="#hatsune_miku")
            self.assertEqual(res_a["items"][0]["media_index"], 1)
            self.assertEqual(res_a["items"][0]["cover_rel_path"], "site_a/shared_p1.jpg")
            self.assertEqual(res_b["items"][0]["media_index"], 2)
            self.assertEqual(res_b["items"][0]["cover_rel_path"], "site_b/shared_p2.jpg")
        finally:
            db_b.close_all()

    def test_missing_ai_media_tags_table_fails_gracefully(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            items = [{"id": 1, "source": "site_a", "media_count": 2, "cover_rel_path": "site_a/p0.jpg"}]
            apply_matched_media_covers(self.db_stream, conn, items, parse_search_query("#hatsune_miku"))
            self.assertEqual(items[0]["cover_rel_path"], "site_a/p0.jpg")
            self.assertNotIn("media_index", items[0])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
