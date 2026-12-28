# @role: 作品详情原站标签与 AI 标签分离及单页分类增强单元测试
"""验收 T2-B：get_work_detail 原站 tags 纯净、ai_tags 与 media_files[i].ai_tags 独立及分类/阈值过滤。"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest

from core.db import MediaDatabase


def _seed_work(
    db: MediaDatabase,
    *,
    source: str = "alpha",
    creator_handle: str = "artist1",
    work_id: str = "w1",
    tags: list[dict[str, str]] | None = None,
    media_count: int = 1,
) -> tuple[int, int, list[int]]:
    ts = int(time.time())
    tag_list = list(tags or [])
    with db._write_lock:
        conn = db._get_conn()
        c_row = conn.execute(
            "SELECT id FROM creators WHERE source = ? AND handle = ?",
            (source, creator_handle),
        ).fetchone()
        if c_row is not None:
            creator_id = int(c_row["id"])
        else:
            cur = conn.execute(
                """
                INSERT INTO creators (source, handle, display_name, folder_rel_path, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (source, creator_handle, creator_handle, creator_handle, ts),
            )
            creator_id = int(cur.lastrowid)

        cur = conn.execute(
            """
            INSERT INTO works (
                source, creator_id, work_id, title, content_text,
                published_at, crawled_at, media_count, cover_rel_path, tags_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source,
                creator_id,
                work_id,
                f"title {work_id}",
                f"desc {work_id}",
                ts,
                ts,
                media_count,
                f"{creator_handle}/{work_id}_0.jpg",
                json.dumps(tag_list, ensure_ascii=False),
            ),
        )
        work_row_id = int(cur.lastrowid)

        mids: list[int] = []
        for idx in range(media_count):
            mcur = conn.execute(
                """
                INSERT INTO media_files (
                    work_id, media_index, rel_path, media_type, width, height, file_size
                ) VALUES (?, ?, ?, 'image', 1000, 1200, 10240)
                """,
                (work_row_id, idx, f"{creator_handle}/{work_id}_{idx}.jpg"),
            )
            mids.append(int(mcur.lastrowid))

        for tg in tag_list:
            tname = str(tg.get("name") or "").strip()
            if not tname:
                continue
            tr = str(tg.get("translated_name") or "").strip()
            ns = str(tg.get("namespace") or "general").strip() or "general"
            conn.execute(
                "INSERT OR IGNORE INTO tags (name, translated_name, namespace) VALUES (?, ?, ?)",
                (tname, tr, ns),
            )
            tid = int(conn.execute("SELECT id FROM tags WHERE name = ?", (tname,)).fetchone()["id"])
            conn.execute(
                "INSERT OR IGNORE INTO work_tags (work_id, tag_id) VALUES (?, ?)",
                (work_row_id, tid),
            )

        db._sync_work_fts(conn, work_row_id)
        conn.commit()
    return creator_id, work_row_id, mids


class TestAiDetailTags(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "detail_ai.db")
        self.db = MediaDatabase(self.db_path)

    def tearDown(self) -> None:
        self.db.close_all()
        self._tmp.cleanup()

    def test_origin_tags_isolated_and_ai_tags_enriched(self) -> None:
        _, wid, mids = _seed_work(
            self.db,
            work_id="w_sep",
            tags=[
                {"name": "orig_tag", "translated_name": "原站标签", "namespace": "general"},
                {"name": "Blue_Eyes", "translated_name": "原站蓝眼", "namespace": "general"},
            ],
            media_count=1,
        )
        self.db.upsert_media_ai_batch(
            [
                {
                    "media_id": mids[0],
                    "work_id": wid,
                    "wd_done": 1,
                    "wd_model": "wd-v3",
                    "rating_level": "r15",
                    "media_tags": [
                        {"tag_name": "hatsune_miku", "namespace": "character", "score": 0.94126},
                        {"tag_name": "blue_eyes", "namespace": "general", "score": 0.8123},
                        {"tag_name": "long_hair", "namespace": "general", "score": 0.72},
                    ],
                }
            ],
            work_tags=[
                {"work_id": wid, "tag_name": "hatsune_miku", "namespace": "character", "tag_source": "wd14", "score": 0.94126},
                {"work_id": wid, "tag_name": "blue_eyes", "namespace": "general", "tag_source": "wd14", "score": 0.8123},
                {"work_id": wid, "tag_name": "long_hair", "namespace": "general", "tag_source": "wd14", "score": 0.72},
            ],
        )

        detail = self.db.get_work_detail(wid)
        assert detail is not None

        # 原站 tags 绝对纯净，不含 AI 独有标签，也不含 score/tag_source 等 AI 字段
        orig_names = [t["name"] for t in detail["tags"]]
        self.assertEqual(orig_names, ["orig_tag", "Blue_Eyes"])
        for tg in detail["tags"]:
            self.assertNotIn("score", tg)
            self.assertNotIn("tag_source", tg)
            self.assertNotIn("ai_category", tg)

        # 作品级 ai_tags 独立存在且按 score DESC 排序
        ai_tags = detail["ai_tags"]
        self.assertEqual([t["name"] for t in ai_tags], ["hatsune_miku", "blue_eyes", "long_hair"])

        required_fields = (
            "score",
            "tag_source",
            "ai_category",
            "ai_zh_category",
            "ai_subcategory",
            "ai_zh_subcategory",
            "ai_category_order",
            "note",
        )
        for tg in ai_tags:
            for field in required_fields:
                self.assertIn(field, tg)

        miku = ai_tags[0]
        self.assertEqual(miku["score"], 0.9413)
        self.assertEqual(miku["tag_source"], "wd14")
        self.assertEqual(miku["namespace"], "character")
        self.assertEqual(miku["translated_name"], "初音未来")
        self.assertEqual(miku["ai_zh_category"], "角色")
        self.assertEqual(miku["ai_zh_subcategory"], "VOCALOID与语音合成角色")
        self.assertTrue(miku["ai_category"])
        self.assertTrue(miku["ai_subcategory"])
        self.assertIsInstance(miku["ai_category_order"], int)
        self.assertTrue(miku["note"])

        self.assertEqual(detail["rating_level"], "r15")
        self.assertFalse(detail["rating_locked"])

    def test_multipage_media_ai_tags_independent_sorted_and_threshold_filtered(self) -> None:
        _, wid, mids = _seed_work(
            self.db,
            work_id="w_multi",
            tags=[{"name": "site_only", "translated_name": "", "namespace": "general"}],
            media_count=3,
        )
        self.db.upsert_media_ai_batch(
            [
                {
                    "media_id": mids[0],
                    "work_id": wid,
                    "wd_done": 1,
                    "wd_model": "wd-v3",
                    "rating_level": "all_ages",
                    "media_tags": [
                        {"tag_name": "smile", "namespace": "general", "score": 0.62},
                        {"tag_name": "hatsune_miku", "namespace": "character", "score": 0.91},
                        # 低于 general 默认阈值 0.45，应被过滤
                        {"tag_name": "low_general", "namespace": "general", "score": 0.40},
                    ],
                },
                {
                    "media_id": mids[1],
                    "work_id": wid,
                    "wd_done": 1,
                    "wd_model": "wd-v3",
                    "rating_level": "r18",
                    "media_tags": [
                        {"tag_name": "night", "namespace": "general", "score": 0.88},
                        {"tag_name": "rain", "namespace": "general", "score": 0.55},
                        # 高于 general 0.45 但低于 character 默认阈值 0.85，必须按 namespace 精确过滤
                        {"tag_name": "borderline_char", "namespace": "character", "score": 0.78},
                    ],
                },
                # 第 2 页无 AI 标签，应返回 []
            ],
            work_tags=[
                {"work_id": wid, "tag_name": "hatsune_miku", "namespace": "character", "tag_source": "wd14", "score": 0.91},
                {"work_id": wid, "tag_name": "night", "namespace": "general", "tag_source": "wd14", "score": 0.88},
                {"work_id": wid, "tag_name": "smile", "namespace": "general", "tag_source": "wd14", "score": 0.62},
                {"work_id": wid, "tag_name": "rain", "namespace": "general", "tag_source": "wd14", "score": 0.55},
                {"work_id": wid, "tag_name": "low_general", "namespace": "general", "tag_source": "wd14", "score": 0.40},
                {"work_id": wid, "tag_name": "borderline_char", "namespace": "character", "tag_source": "wd14", "score": 0.78},
            ],
        )

        # 默认阈值：general=0.45, character=0.85
        detail = self.db.get_work_detail(wid)
        assert detail is not None
        self.assertEqual([t["name"] for t in detail["tags"]], ["site_only"])
        self.assertEqual(
            [t["name"] for t in detail["ai_tags"]],
            ["hatsune_miku", "night", "smile", "rain"],
        )

        p0_tags = detail["media_files"][0]["ai_tags"]
        p1_tags = detail["media_files"][1]["ai_tags"]
        p2_tags = detail["media_files"][2]["ai_tags"]

        self.assertEqual([t["name"] for t in p0_tags], ["hatsune_miku", "smile"])
        self.assertEqual([t["name"] for t in p1_tags], ["night", "rain"])
        self.assertEqual(p2_tags, [])
        self.assertEqual(p0_tags[0]["ai_zh_category"], "角色")
        self.assertEqual(p0_tags[0]["ai_zh_subcategory"], "VOCALOID与语音合成角色")
        self.assertEqual(detail["rating_level"], "r18")

        # 动态下调活跃阈值后，原先被过滤的单页/作品级标签立即显现
        self.db.set_ai_tag_thresholds({"general": 0.35, "character": 0.75})
        detail_low = self.db.get_work_detail(wid)
        assert detail_low is not None
        self.assertIn("low_general", [t["name"] for t in detail_low["ai_tags"]])
        self.assertIn("borderline_char", [t["name"] for t in detail_low["ai_tags"]])
        self.assertEqual(
            [t["name"] for t in detail_low["media_files"][0]["ai_tags"]],
            ["hatsune_miku", "smile", "low_general"],
        )
        self.assertEqual(
            [t["name"] for t in detail_low["media_files"][1]["ai_tags"]],
            ["night", "borderline_char", "rain"],
        )

        # 显式传参覆盖阈值
        detail_strict = self.db.get_work_detail(wid, ai_thresholds={"general": 0.80, "character": 0.95})
        assert detail_strict is not None
        self.assertEqual([t["name"] for t in detail_strict["ai_tags"]], ["night"])
        self.assertEqual(detail_strict["media_files"][0]["ai_tags"], [])
        self.assertEqual([t["name"] for t in detail_strict["media_files"][1]["ai_tags"]], ["night"])

    def test_empty_ai_data_and_missing_ai_tables_fault_injection(self) -> None:
        _, wid, _ = _seed_work(
            self.db,
            work_id="w_empty",
            tags=[{"name": "pure_origin", "translated_name": "纯原站", "namespace": "general"}],
            media_count=2,
        )

        # 无 AI 记录
        detail_empty = self.db.get_work_detail(wid)
        assert detail_empty is not None
        self.assertEqual([t["name"] for t in detail_empty["tags"]], ["pure_origin"])
        self.assertEqual(detail_empty["ai_tags"], [])
        self.assertEqual(detail_empty["media_files"][0]["ai_tags"], [])
        self.assertEqual(detail_empty["media_files"][1]["ai_tags"], [])
        self.assertEqual(detail_empty["rating_level"], "")
        self.assertFalse(detail_empty["rating_locked"])

        # 锁定评分后透出 rating_level 与 rating_locked
        self.db.set_work_rating_locked(wid, "r15")
        detail_locked = self.db.get_work_detail(wid)
        assert detail_locked is not None
        self.assertEqual(detail_locked["rating_level"], "r15")
        self.assertTrue(detail_locked["rating_locked"])

        # 故障注入：模拟旧库完全缺少 AI 相关表，不抛异常
        conn = self.db._get_conn()
        for tbl in ("ai_media_tags", "ai_work_tags", "work_ai_summary"):
            conn.execute(f"DROP TABLE IF EXISTS {tbl}")
        conn.commit()

        detail_no_tables = self.db.get_work_detail(wid)
        assert detail_no_tables is not None
        self.assertEqual([t["name"] for t in detail_no_tables["tags"]], ["pure_origin"])
        self.assertEqual(detail_no_tables["ai_tags"], [])
        self.assertEqual(detail_no_tables["media_files"][0]["ai_tags"], [])
        self.assertEqual(detail_no_tables["media_files"][1]["ai_tags"], [])
        self.assertEqual(detail_no_tables["rating_level"], "")
        self.assertFalse(detail_no_tables["rating_locked"])

    def test_media_tag_missing_from_work_tags_uses_lexicon_character_threshold(self) -> None:
        _, wid, mids = _seed_work(self.db, work_id="w_lex_fb", media_count=1)
        # 仅写入 ai_media_tags，刻意不写入 ai_work_tags，验证回退词典判定 character 阈值 0.85
        self.db.upsert_media_ai_batch(
            [
                {
                    "media_id": mids[0],
                    "work_id": wid,
                    "wd_done": 1,
                    "wd_model": "wd-v3",
                    "rating_level": "all_ages",
                    "media_tags": [
                        {"tag_name": "hatsune_miku", "namespace": "character", "score": 0.72},
                        {"tag_name": "smile", "namespace": "general", "score": 0.72},
                    ],
                }
            ],
            work_tags=[],
        )
        detail = self.db.get_work_detail(wid)
        assert detail is not None
        p0_names = [t["name"] for t in detail["media_files"][0]["ai_tags"]]
        # hatsune_miku 词典 category=character -> 阈值 0.85 -> 0.72 被过滤；smile -> general 0.45 -> 保留
        self.assertEqual(p0_names, ["smile"])


if __name__ == "__main__":
    unittest.main()
