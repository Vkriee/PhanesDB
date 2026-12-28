"""
哈基米 阶段 3 + 阶段 4 自动化单元测试 (tests/test_hunter_stage3_stage4.py)。

覆盖：
1. 多图站解析器（Danbooru / Pixiv）与本地精确过滤器
2. 候选「收编 / 收编并收藏 / 丢弃」主库入库与严格数据隔离（hunter.db vs hunter_sessions.db）
3. 分站点内存排序池（按 score/点赞降序、轮询弹出最高、同步淘汰最低）与 009 迁移脚本幂等性
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest

from PIL import Image

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.db import MediaDatabase
from plugins.hunter.promote_service import promote_candidate_to_library, reject_candidate
from plugins.hunter.quality_filter import evaluate_candidate_precheck
from plugins.hunter.rank_pool import SiteRankPoolManager, format_candidate_score_label
from plugins.hunter.session_store import HunterSessionStore
from plugins.hunter.sources.pixiv import compile_pixiv_query_word, parse_pixiv_search_items
from plugins.hunter.wanderer import (
    BooruCandidate,
    _parse_danbooru_posts,
)


def _make_sample_jpeg(color: tuple[int, int, int], size: tuple[int, int] = (96, 96)) -> bytes:
    im = Image.new("RGB", size, color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


class TestHunterStage3Components(unittest.TestCase):
    def test_booru_parsers_and_local_filter(self) -> None:
        now_ts = int(time.time())
        dan_raw = [
            {
                "id": 1001,
                "file_url": "https://cdn.example.com/1001.jpg",
                "preview_file_url": "https://cdn.example.com/1001_p.jpg",
                "file_ext": "jpg",
                "tag_string": "silver_hair cyberpunk night_sky 1girl",
                "tag_string_artist": "alpha_artist",
                "score": 88,
                "image_width": 1200,
                "image_height": 1800,
                "created_at": "2026-12-01T10:00:00Z",
            },
            {
                "id": 1002,
                "file_url": "https://cdn.example.com/1002.mp4",
                "file_ext": "mp4",
                "tag_string": "silver_hair",
                "score": 99,
            },
        ]
        dan_items = _parse_danbooru_posts(dan_raw)
        self.assertEqual(len(dan_items), 1)
        self.assertEqual(dan_items[0].source_site, "danbooru")
        self.assertEqual(dan_items[0].artist_name, "alpha_artist")

        self.assertTrue(
            evaluate_candidate_precheck(
                dan_items[0],
                positive_tags=["silver_hair", "1girl", "cyberpunk"],
                negative_tags=["guro"],
                global_exclude_tags=["ai_generated"],
                min_score=50,
            )[0]
        )
        # Pixiv 标签英文->日文映射与列表解析（由 v2 会话词表驱动，自动过滤 AI 作品与动图，支持 likeCount>=100 门槛）
        v2_lex = {
            "white_hair": {"danbooru": ["white_hair"], "pixiv": ["白髪"], "zh": ["白发"]},
            "red_eyes": {"danbooru": ["red_eyes"], "pixiv": ["赤目"], "zh": ["红瞳"]},
            "loli": {"danbooru": ["loli"], "pixiv": ["ロリ"], "zh": ["萝莉"]},
        }
        q_px = compile_pixiv_query_word(["white_hair", "red_eyes"], [], session_lexicon=v2_lex)
        self.assertIn("白髪", q_px)
        self.assertIn("赤目", q_px)
        self.assertIn("ロリ", compile_pixiv_query_word(["loli"], [], session_lexicon=v2_lex))
        px_body = {
            "illustManga": {
                "data": [
                    {
                        "id": "998877",
                        "title": "银发少女",
                        "userName": "PixivArtist",
                        "illustType": 0,
                        "aiType": 1,
                        "likeCount": 180,
                        "width": 1200,
                        "height": 1600,
                        "url": "https://example.invalid/c/250x250_80_a2/custom-thumb/img/2026/01/01/998877_p0_custom1200.jpg",
                        "tags": ["白髪", "赤目"],
                        "createDate": "2026-01-01T00:00:00+09:00",
                    },
                    {
                        "id": "998878",
                        "title": "AI图",
                        "userName": "AIBot",
                        "illustType": 0,
                        "aiType": 2,
                        "width": 1200,
                        "height": 1600,
                        "url": "https://example.invalid/c/250x250_80_a2/custom-thumb/img/2026/01/01/998878_p0_custom1200.jpg",
                        "tags": ["白髪"],
                    },
                ]
            }
        }
        px_items = parse_pixiv_search_items(px_body, filter_ai=True, candidate_cls=BooruCandidate)
        self.assertEqual(len(px_items), 1)
        self.assertEqual(px_items[0].source_site, "pixiv")
        self.assertEqual(px_items[0].score, 180)
        self.assertIn("/img-original/", px_items[0].original_url)
        self.assertTrue(
            evaluate_candidate_precheck(
                px_items[0],
                positive_tags=["white_hair", "red_eyes"],
                negative_tags=[],
                global_exclude_tags=["gore"],
            )[0]
        )
        # Pixiv 点赞低于 100 应被默认门槛拒绝
        px_low = BooruCandidate(**{**px_items[0].__dict__, "score": 99})
        self.assertFalse(
            evaluate_candidate_precheck(
                px_low,
                positive_tags=["white_hair", "red_eyes"],
                negative_tags=[],
                global_exclude_tags=["gore"],
            )[0]
        )
        # 命中全局排除标签应被拒绝
        gore_dan = BooruCandidate(**{**dan_items[0].__dict__, "tags": ["silver_hair", "gore"]})
        self.assertFalse(
            evaluate_candidate_precheck(
                gore_dan,
                positive_tags=["silver_hair"],
                negative_tags=[],
                global_exclude_tags=["gore"],
            )[0]
        )
        # 低于用户显式 min_score 应被拒绝
        self.assertFalse(
            evaluate_candidate_precheck(
                dan_items[0],
                positive_tags=["silver_hair"],
                negative_tags=[],
                global_exclude_tags=[],
                min_score=100,
            )[0]
        )


class TestHunterPromoteAndReject(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.plugin_dir = os.path.join(self.tmpdir.name, "hunter")
        os.makedirs(os.path.join(self.plugin_dir, "data", "staging"), exist_ok=True)
        self.store = HunterSessionStore(os.path.join(self.plugin_dir, "data", "hunter_sessions.db"))
        self.hunter_db = MediaDatabase(os.path.join(self.plugin_dir, "data", "hunter.db"))

    def tearDown(self) -> None:
        self.store.close_all()
        self.hunter_db.close_all()
        self.tmpdir.cleanup()

    def test_promote_and_reject_isolation(self) -> None:
        sess = self.store.create_session(
            title="银发测试会话",
            policy={"positive_tags": ["silver_hair", "cyberpunk"]},
        )
        sid = sess["id"]
        st_dir = os.path.join(self.plugin_dir, "data", "staging", sid)
        os.makedirs(st_dir, exist_ok=True)

        p1 = os.path.join(st_dir, "danbooru_9001.jpg")
        p2 = os.path.join(st_dir, "danbooru_9002.jpg")
        with open(p1, "wb") as f:
            f.write(_make_sample_jpeg((180, 120, 240), (320, 240)))
        with open(p2, "wb") as f:
            f.write(_make_sample_jpeg((40, 40, 40), (320, 240)))

        c1 = self.store.add_candidate(
            sid,
            {
                "source_site": "danbooru",
                "source_work_id": "9001",
                "source_url": "https://danbooru.donmai.us/posts/9001",
                "title": "danbooru_9001",
                "preview_url": "https://cdn.example.com/9001_p.jpg",
                "staging_path": p1,
                "taste_score": 0.85,
                "vlm_score": 0.91,
                "vlm_reason": "光影极佳",
                "suggested_tags": ["neon", "1girl"],
            },
        )
        c2 = self.store.add_candidate(
            sid,
            {
                "source_site": "danbooru",
                "source_work_id": "9002",
                "staging_path": p2,
                "taste_score": 0.4,
            },
        )

        # 未收编前，hunter.db 应完全为空
        cnt_before = self.hunter_db._get_conn().execute("SELECT COUNT(*) FROM works").fetchone()[0]
        self.assertEqual(cnt_before, 0)

        # 丢弃 c2：删除暂存文件、记录 rejected 黑名单、绝不入主库
        rej = reject_candidate(store=self.store, session=sess, candidate=c2)
        self.assertTrue(rej["removed_file"])
        self.assertFalse(os.path.exists(p2))
        self.assertEqual(rej["candidate"]["decision"], "rejected")
        self.assertTrue(self.store.has_seen_source_work("danbooru", "9002"))
        cnt_after_rej = self.hunter_db._get_conn().execute("SELECT COUNT(*) FROM works").fetchone()[0]
        self.assertEqual(cnt_after_rej, 0)

        # 收编并收藏 c1：移入 hunter 正式图库、写入 hunter.db、合并会话标签
        uv = self.hunter_db._get_conn().execute("PRAGMA user_version").fetchone()[0]
        self.assertGreaterEqual(uv, 4)

        res = promote_candidate_to_library(
            store=self.store,
            session=sess,
            candidate=c1,
            plugin_dir=self.plugin_dir,
            plugin_cfg={
                "paths": {"library_path": os.path.join(self.tmpdir.name, "lib")},
                "runtime": {"write_session_tags": True},
            },
            hunter_db=self.hunter_db,
            also_favorite=True,
        )
        self.assertIsNotNone(res["work_row_id"])
        self.assertFalse(os.path.exists(p1))
        self.assertTrue(os.path.isfile(res["dest_path"]))
        self.assertEqual(res["candidate"]["decision"], "accepted")
        self.assertEqual(res["session"]["stats"]["kept_count"], 1)
        self.assertEqual(res["session"]["stats"]["starred_count"], 1)

        row = self.hunter_db._get_conn().execute(
            "SELECT id, is_favorite FROM works WHERE id = ?",
            (res["work_row_id"],),
        ).fetchone()
        self.assertEqual(int(row["is_favorite"]), 1)

        tags = [
            r[0]
            for r in self.hunter_db._get_conn().execute(
                """
                SELECT t.name FROM tags t
                JOIN work_tags wt ON wt.tag_id = t.id
                WHERE wt.work_id = ?
                """,
                (res["work_row_id"],),
            ).fetchall()
        ]
        self.assertIn("silver_hair", tags)
        self.assertIn("neon", tags)


class TestHunterSiteRankPoolAndMigration(unittest.TestCase):
    def _mk_cand(self, site: str, wid: str, score: int, ts: int = 1000) -> BooruCandidate:
        return BooruCandidate(
            source_site=site,
            source_work_id=wid,
            source_url=f"https://example.invalid/{site}/{wid}",
            title=f"{site}_{wid}",
            artist_name="artist",
            preview_url=f"https://example.invalid/{site}/{wid}_p.jpg",
            original_url=f"https://example.invalid/{site}/{wid}_o.jpg",
            tags=["silver_hair"],
            score=score,
            width=1200,
            height=1600,
            published_at=ts,
        )

    def test_site_rank_pool_sort_pop_and_drop_lowest(self) -> None:
        pool = SiteRankPoolManager()
        added_d = pool.add_candidates(
            [
                self._mk_cand("danbooru", "d1", 50),
                self._mk_cand("danbooru", "d2", 200),
                self._mk_cand("danbooru", "d3", 10),
                self._mk_cand("danbooru", "d2", 200),  # 重复应跳过
            ]
        )
        added_p = pool.add_candidates(
            [
                self._mk_cand("pixiv", "p1", 300),
                self._mk_cand("pixiv", "p2", 900),
                self._mk_cand("pixiv", "p3", 120),
            ]
        )
        self.assertEqual(added_d, 3)
        self.assertEqual(added_p, 3)

        # 轮询弹出：先 danbooru 最高 (200)，再 pixiv 最高 (900)
        first = pool.pop_highest_round_robin(["danbooru", "pixiv"])
        self.assertIsNotNone(first)
        assert first is not None
        self.assertEqual(first[0], "danbooru")
        self.assertEqual(first[1].source_work_id, "d2")
        self.assertIn("Danbooru 分数 200", format_candidate_score_label(first[1]))

        # 送入待审池后同步删除该站点排名最低的 d3 (score=10)
        dropped_d = pool.drop_lowest("danbooru")
        self.assertIsNotNone(dropped_d)
        assert dropped_d is not None
        self.assertEqual(dropped_d.source_work_id, "d3")
        self.assertEqual(pool.site_count("danbooru"), 1)

        second = pool.pop_highest_round_robin(["danbooru", "pixiv"])
        self.assertIsNotNone(second)
        assert second is not None
        self.assertEqual(second[0], "pixiv")
        self.assertEqual(second[1].source_work_id, "p2")
        self.assertIn("Pixiv 点赞 900", format_candidate_score_label(second[1]))

        dropped_p = pool.drop_lowest("pixiv")
        self.assertIsNotNone(dropped_p)
        assert dropped_p is not None
        self.assertEqual(dropped_p.source_work_id, "p3")
        self.assertEqual(pool.site_count("pixiv"), 1)

        pool.clear()
        self.assertEqual(pool.total_size(), 0)

    def test_migration_009_idempotent_cleanup(self) -> None:
        mig_path = os.path.join(REPO_ROOT, "tools", "migrations", "009_remove_hunter_onnx_vlm.py")
        spec = importlib.util.spec_from_file_location("mig009", mig_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            hdir = os.path.join(tmp, "plugins", "hunter")
            os.makedirs(os.path.join(hdir, "models"), exist_ok=True)
            os.makedirs(os.path.join(hdir, "data", "scored", "sess1"), exist_ok=True)
            with open(os.path.join(hdir, "models", "siglip2_vision.onnx"), "wb") as f:
                f.write(b"fake")
            with open(os.path.join(hdir, "data", "scored", "sess1", "a.jpg"), "wb") as f:
                f.write(b"fake")
            with open(os.path.join(hdir, "data", "taste_index.json"), "w", encoding="utf-8") as f:
                f.write("{}")
            cfg_path = os.path.join(hdir, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "vlm": {"api_base": "https://api.example.com/v1", "model": "gpt-4o-mini"},
                        "budget": {"max_keep_per_run": 15},
                        "taste": {"enabled": True, "threshold": 0.65},
                        "runtime": {"max_concurrent_sessions": 2},
                    },
                    f,
                )
            db_path = os.path.join(hdir, "data", "hunter_sessions.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE hunt_sessions (id TEXT PRIMARY KEY, policy_json TEXT NOT NULL, updated_at INTEGER NOT NULL)"
            )
            conn.execute("CREATE TABLE taste_negative_samples (id INTEGER PRIMARY KEY)")
            conn.execute(
                "INSERT INTO hunt_sessions VALUES (?, ?, ?)",
                ("s1", json.dumps({"run_constraints": {"target_keep_count": 12}}), 100),
            )
            conn.commit()
            conn.close()

            r1 = mod.migrate(tmp)
            self.assertIn("taste", r1["removed_keys"])
            self.assertIn("budget.max_keep_per_run", r1["removed_keys"])
            self.assertTrue(r1["dropped_negative_table"])
            self.assertEqual(r1["updated_sessions"], 1)
            self.assertFalse(os.path.exists(os.path.join(hdir, "models")))
            self.assertFalse(os.path.exists(os.path.join(hdir, "data", "scored")))
            self.assertFalse(os.path.exists(os.path.join(hdir, "data", "taste_index.json")))

            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg_after = json.load(f)
            self.assertNotIn("taste", cfg_after)
            self.assertNotIn("budget", cfg_after)
            self.assertIn("vlm", cfg_after)

            conn2 = sqlite3.connect(db_path)
            pol = json.loads(conn2.execute("SELECT policy_json FROM hunt_sessions WHERE id='s1'").fetchone()[0])
            self.assertEqual(pol["run_constraints"]["target_keep_count"], 30)
            tbl = conn2.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='taste_negative_samples'"
            ).fetchone()
            self.assertIsNone(tbl)
            conn2.close()

            # 二次执行幂等无变更
            r2 = mod.migrate(tmp)
            self.assertTrue(r2["skipped"])
            self.assertEqual(r2["removed_keys"], [])
            self.assertFalse(r2["dropped_negative_table"])
            self.assertEqual(r2["updated_sessions"], 0)
            self.assertEqual(r2["removed_paths"], [])


if __name__ == "__main__":
    unittest.main()
