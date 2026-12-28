"""Hunter 主循环（方案 A 全站耗尽暂挂等改标签+热改恢复、无连续 6 页空页暂停）与仅 Pixiv 淘汰最低分单测。"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from plugins.hunter.hunt_loop import HuntSessionRunner
from plugins.hunter.hunt_pipeline import DROP_LOWEST_SITES, drain_rank_pool
from plugins.hunter.session_store import HunterSessionStore
from plugins.hunter.sources.base import BooruCandidate
from plugins.hunter.sources.danbooru import DanbooruSource
from plugins.hunter.sources.pixiv import PixivSource
from plugins.hunter.tag_resolver import default_tag_resolver
from plugins.hunter.wanderer import BooruWanderer


def _make_cand(site: str, wid: str, score: int) -> BooruCandidate:
    return BooruCandidate(
        source_site=site,
        source_work_id=wid,
        source_url=f"https://example.com/{site}/{wid}",
        title=f"{site}_{wid}",
        artist_name="tester",
        preview_url=f"https://example.com/{site}/{wid}_p.jpg",
        original_url=f"https://example.com/{site}/{wid}_o.jpg",
        tags=["white_hair", "1girl"],
        score=score,
        width=1600,
        height=2000,
        published_at=1700000000 + score,
        review_url=f"https://example.com/{site}/{wid}_r.jpg",
    )


class _FakeResp:
    def __init__(self, payload: object) -> None:
        self._payload = payload

    def json(self) -> object:
        return self._payload


class TestHunterLoopAndPool(unittest.TestCase):
    def test_drain_rank_pool_drops_lowest_only_for_pixiv(self) -> None:
        self.assertEqual(DROP_LOWEST_SITES, frozenset({"pixiv"}))

        with tempfile.TemporaryDirectory() as tmp:
            pdir = os.path.join(tmp, "plugins", "hunter")
            os.makedirs(os.path.join(pdir, "data"), exist_ok=True)
            store = HunterSessionStore(os.path.join(pdir, "data", "hunter_sessions.db"))
            try:
                sess = store.create_session(title="pool_test")
                store.update_session(
                    sess["id"],
                    {"policy": {**sess["policy"], "positive_tags": ["white_hair"]}},
                )
                sess = store.get_session(sess["id"])
                assert sess is not None

                stop_ev = threading.Event()
                paused_ev = threading.Event()
                with patch("plugins.hunter.hunt_loop.emit_event"), patch(
                    "plugins.hunter.hunt_pipeline.emit_event"
                ):
                    runner = HuntSessionRunner(
                        sid=sess["id"],
                        store=store,
                        sess=sess,
                        stop_ev=stop_ev,
                        paused_ev=paused_ev,
                        plugin_dir=pdir,
                        project_root=tmp,
                    )
                    runner.sites = ["danbooru", "pixiv"]
                    # 标记两个站点已耗尽，使 drain_rank_pool 完整排空排序池便于验证结果
                    runner.wanderer.mark_site_exhausted("danbooru")
                    runner.wanderer.mark_site_exhausted("pixiv")

                    runner.rank_pool.add_candidates(
                        [
                            _make_cand("danbooru", "d1", 500),
                            _make_cand("danbooru", "d2", 400),
                            _make_cand("danbooru", "d3", 300),
                            _make_cand("danbooru", "d4", 200),
                            _make_cand("danbooru", "d5", 100),
                            _make_cand("pixiv", "p1", 500),
                            _make_cand("pixiv", "p2", 400),
                            _make_cand("pixiv", "p3", 300),
                            _make_cand("pixiv", "p4", 200),
                            _make_cand("pixiv", "p5", 100),
                        ]
                    )

                    async def _fake_dl(_runner, _client, cand):
                        return (cand, b"\xff\xd8\xff\xe0" + b"0" * 64)

                    with patch("plugins.hunter.hunt_pipeline.download_candidate_preview", side_effect=_fake_dl):
                        restarted = asyncio.run(drain_rank_pool(runner, None, 1))  # type: ignore[arg-type]

                self.assertFalse(restarted)
                self.assertEqual(runner.rank_pool.total_size(), 0)

                staged = store.list_candidates(sess["id"], decision="pending")
                staged_ids = {(c["source_site"], c["source_work_id"]) for c in staged}
                # Danbooru 全部 5 张（含最低分 d4/d5）均应保留进入待审池，0 淘汰
                for wid in ("d1", "d2", "d3", "d4", "d5"):
                    self.assertIn(("danbooru", wid), staged_ids)
                # Pixiv 首批送入 p1/p2/p3 时同步淘汰池中最低分 p5/p4，仅 3 张入待审
                for wid in ("p1", "p2", "p3"):
                    self.assertIn(("pixiv", wid), staged_ids)
                self.assertNotIn(("pixiv", "p4"), staged_ids)
                self.assertNotIn(("pixiv", "p5"), staged_ids)
                self.assertEqual(runner.ranked_dropped_this_run, 2)
            finally:
                store.close_all()

    def test_danbooru_and_pixiv_mark_site_exhausted(self) -> None:
        resolver = default_tag_resolver()

        # 1. Danbooru：单档有 1 页，其余档位 0 页，第 1 次拉取后第 2 次判定耗尽
        w_dan = BooruWanderer({})
        w_dan._danbooru_alias_cache.update({"white_hair": "white_hair"})
        dan_calls: list[str] = []

        async def _fake_dan_get(client, url, *, params=None, **kwargs):
            q = str((params or {}).get("tags") or "")
            if "counts/posts.json" in url:
                return _FakeResp({"counts": {"posts": 5 if "score:>=16" in q else 0}})
            dan_calls.append(q)
            return _FakeResp([])

        w_dan._throttled_get = _fake_dan_get  # type: ignore[method-assign]
        dan_src = DanbooruSource()

        async def _run_dan() -> None:
            await dan_src.fetch_page(
                w_dan, None, positive_tags=["white_hair"], negative_tags=[], page=1, limit=24, resolver=resolver, random_page=True  # type: ignore[arg-type]
            )
            self.assertFalse(w_dan.is_site_exhausted("danbooru"))
            _, q2 = await dan_src.fetch_page(
                w_dan, None, positive_tags=["white_hair"], negative_tags=[], page=2, limit=24, resolver=resolver, random_page=True  # type: ignore[arg-type]
            )
            self.assertEqual(q2, "white_hair score:>=16")
            self.assertTrue(w_dan.is_site_exhausted("danbooru"))

        asyncio.run(_run_dan())
        self.assertEqual(len(dan_calls), 1)

        # 2. Pixiv：3 个标签共 3 个组合，每组合 1 页，3 次拉取后第 4 次判定耗尽且不再发请求
        w_px = BooruWanderer({}, pixiv_cookies="PHPSESSID=test_cookie")
        px_calls: list[tuple[str, int]] = []

        async def _fake_px_get(client, url, *, params=None, **kwargs):
            if "ajax/search/artworks" in url:
                word = str((params or {}).get("word") or "")
                p = int((params or {}).get("p") or 1)
                px_calls.append((word, p))
                return _FakeResp(
                    {
                        "error": False,
                        "body": {
                            "illustManga": {
                                "total": 10,
                                "data": [
                                    {
                                        "id": str(1000 + len(px_calls)),
                                        "title": "t",
                                        "userName": "u",
                                        "url": "https://i.pximg.net/c/250x250_80_a2/img-master/img/1_p0_square1200.jpg",
                                        "tags": ["白髪"],
                                        "likeCount": 200,
                                        "width": 1600,
                                        "height": 2000,
                                        "illustType": 0,
                                        "aiType": 1,
                                    }
                                ],
                            }
                        },
                    }
                )
            return _FakeResp({"error": False, "body": {}})

        w_px._throttled_get = _fake_px_get  # type: ignore[method-assign]
        px_src = PixivSource()

        async def _run_px() -> None:
            for p in range(1, 4):
                items, _ = await px_src.fetch_page(
                    w_px,
                    None,  # type: ignore[arg-type]
                    positive_tags=["white_hair", "red_eyes", "cat_ears"],
                    negative_tags=[],
                    page=p,
                    limit=24,
                    resolver=resolver,
                    random_page=True,
                )
                self.assertEqual(len(items), 1)
                self.assertFalse(w_px.is_site_exhausted("pixiv"))
            items4, q4 = await px_src.fetch_page(
                w_px,
                None,  # type: ignore[arg-type]
                positive_tags=["white_hair", "red_eyes", "cat_ears"],
                negative_tags=[],
                page=4,
                limit=24,
                resolver=resolver,
                random_page=True,
            )
            self.assertEqual(items4, [])
            self.assertEqual(q4, "")
            self.assertTrue(w_px.is_site_exhausted("pixiv"))

        asyncio.run(_run_px())
        self.assertEqual(len(px_calls), 3)

    def test_hunt_loop_pauses_on_exhaustion_and_resumes_on_tag_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = os.path.join(tmp, "plugins", "hunter")
            os.makedirs(os.path.join(pdir, "data"), exist_ok=True)
            store = HunterSessionStore(os.path.join(pdir, "data", "hunter_sessions.db"))
            try:
                sess = store.create_session(title="loop_test")
                store.update_session(
                    sess["id"],
                    {"policy": {**sess["policy"], "positive_tags": ["white_hair"]}},
                )
                sess = store.get_session(sess["id"])
                assert sess is not None

                stop_ev = threading.Event()
                paused_ev = threading.Event()
                events: list[tuple[str, dict]] = []
                paused_hits = 0

                def _capture_event(etype: str, data: dict) -> None:
                    nonlocal paused_hits
                    events.append((etype, data))
                    if etype == "hunt_mascot_state" and data.get("mascot_state") == "paused":
                        paused_hits += 1
                        if paused_hits == 1:
                            # 首次全部耗尽暂挂后：模拟用户修改标签触发自动恢复
                            store.update_session(
                                sess["id"],
                                {"policy": {"positive_tags": ["red_eyes"]}},
                            )
                        elif paused_hits == 2:
                            # 二次耗尽暂挂后：模拟用户手动点击停止退出
                            stop_ev.set()

                with patch("plugins.hunter.hunt_loop.emit_event", side_effect=_capture_event), patch(
                    "plugins.hunter.hunt_pipeline.emit_event", side_effect=_capture_event
                ):
                    runner = HuntSessionRunner(
                        sid=sess["id"],
                        store=store,
                        sess=sess,
                        stop_ev=stop_ev,
                        paused_ev=paused_ev,
                        plugin_dir=pdir,
                        project_root=tmp,
                    )
                    # 确认旧连续 6 页暂停属性与方法已彻底清理，新方案 A 暂挂方法存在
                    self.assertFalse(hasattr(runner, "consecutive_empty_pages"))
                    self.assertFalse(hasattr(runner, "_wait_after_empty_pages"))
                    self.assertTrue(hasattr(runner, "_wait_until_policy_changed"))
                    runner.sites = ["danbooru"]

                    fetch_count = 0
                    phase2_calls = 0

                    async def _fake_fetch_page(client, site, **kwargs):
                        nonlocal fetch_count, phase2_calls
                        pos_tags = kwargs.get("positive_tags") or []
                        if pos_tags == ["white_hair"]:
                            fetch_count += 1
                            runner.wanderer.last_site_queries[site] = "white_hair score:>=16"
                            # 前 8 页全部为空且未标记耗尽：不应触发任何暂停
                            if fetch_count <= 8:
                                return []
                            # 第 9 页返回 1 张合格候选
                            if fetch_count == 9:
                                return [_make_cand("danbooru", "final_ok", 180)]
                            # 第 10 页站点自动计算页数后耗尽
                            runner.wanderer.mark_site_exhausted("danbooru")
                            return []

                        # 热改标签为 red_eyes 后自动清空耗尽状态并恢复拉页
                        phase2_calls += 1
                        runner.wanderer.last_site_queries[site] = "red_eyes score:>=16"
                        if phase2_calls == 1:
                            return [_make_cand("danbooru", "after_tag_change", 240)]
                        runner.wanderer.mark_site_exhausted("danbooru")
                        return []

                    async def _fake_dl(_runner, _client, cand):
                        return (cand, b"\xff\xd8\xff\xe0" + b"1" * 64)

                    _orig_sleep = asyncio.sleep

                    async def _fast_sleep(_sec: float) -> None:
                        await _orig_sleep(0)

                    runner.wanderer.fetch_page = _fake_fetch_page  # type: ignore[method-assign]
                    with patch("plugins.hunter.hunt_pipeline.download_candidate_preview", side_effect=_fake_dl), patch(
                        "plugins.hunter.hunt_loop.asyncio.sleep", side_effect=_fast_sleep
                    ):
                        asyncio.run(runner.run())

                # 完整走完第一轮 10 页（含前 8 页空页无暂停）+ 热改标签恢复 + 二次耗尽后手动停止
                self.assertEqual(fetch_count, 10)
                self.assertEqual(phase2_calls, 2)
                self.assertEqual(paused_hits, 2)
                staged = store.list_candidates(sess["id"], decision="pending")
                self.assertEqual([c["source_work_id"] for c in staged], ["final_ok", "after_tag_change"])

                mascot_states = [d.get("mascot_state") for t, d in events if t == "hunt_mascot_state"]
                self.assertIn("paused", mascot_states)
                self.assertEqual(mascot_states[-1], "aborted")
                logs = [str(d.get("message") or "") for t, d in events if t == "log"]
                self.assertTrue(any("最后检索词：danbooru=[white_hair score:>=16]" in m for m in logs))
                self.assertTrue(any("自动恢复捕猎" in m for m in logs))
            finally:
                store.close_all()


if __name__ == "__main__":
    unittest.main()
