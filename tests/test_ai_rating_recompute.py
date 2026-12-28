"""测试 0-GPU 全库内容分级微批重算引擎、互斥保护、WS 广播与 REST 路由。"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock

from core.db.ai_rating_recompute import (
    apply_rating_recompute_updates,
    count_recomputable_works,
    fetch_rating_recompute_batch,
)
from core.db.capabilities import SourceCapabilities
from core.db.database import MediaDatabase
from core.db.hub import MultiSourceDatabaseHub
from core.routes.ai_tagger import handle_ai_tagger_routes
from core.routes.context import RequestContext
from core.tagger.rating_recompute import (
    AiRatingRecomputeConflictError,
    AiRatingRecomputeManager,
)

EXPECTED_STATE_KEYS = {
    "job_id",
    "status",
    "total_works",
    "processed_works",
    "updated_works",
    "updated_media",
    "locked_skipped",
    "current_source",
    "percent",
    "started_at",
    "finished_at",
    "error",
}


class _CountingLock:
    """包装真实写锁并记录 __enter__ 次数，用于验证零变更批零写锁快退。"""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.enter_count = 0

    def __enter__(self) -> Any:
        self.enter_count += 1
        return self._inner.__enter__()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        return self._inner.__exit__(exc_type, exc, tb)


class _FakeTagDict:
    def __init__(self, mapping: dict[str, str]) -> None:
        self._mapping = mapping

    def format_translated_name(self, name: str) -> str:
        return self._mapping.get(str(name or "").strip().lower(), "")


class _FakeServer:
    def __init__(
        self,
        hub: MultiSourceDatabaseHub,
        *,
        recomputer: Any = None,
        lib_busy: bool = False,
        jobs: list[dict[str, Any]] | None = None,
        refresher_running: bool = False,
    ) -> None:
        self.db = hub
        self.ai_rating_recomputer = recomputer
        self.ai_library_tagger = SimpleNamespace(
            is_busy=lambda: lib_busy,
            get_job_snapshot=lambda: {"job_id": "ailib_busy" if lib_busy else ""},
        )
        self.ai_job_manager = SimpleNamespace(list_jobs=lambda: list(jobs or []))
        self.ai_threshold_refresher = SimpleNamespace(is_running=refresher_running)
        self.events: list[dict[str, Any]] = []
        self.last_status = 0
        self.last_json: Any = None

    def broadcast_sync(self, event: dict[str, Any]) -> None:
        self.events.append(event)

    async def _send_json(
        self,
        writer: Any,
        payload: Any,
        *,
        status: int = 200,
        keep_alive: bool = True,
        cors_origin: str | None = None,
    ) -> None:
        _ = (writer, keep_alive, cors_origin)
        self.last_status = status
        self.last_json = payload


def _make_ctx(
    srv: _FakeServer,
    method: str,
    path: str,
    body: Any = None,
) -> RequestContext:
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    return RequestContext(
        server=srv,  # type: ignore[arg-type]
        method=method,
        path=path,
        qs={},
        headers={},
        body_bytes=raw,
        writer=SimpleNamespace(is_closing=lambda: False),  # type: ignore[arg-type]
        keep_alive=False,
    )


def _insert_creator(db: MediaDatabase, source: str, handle: str) -> int:
    conn = db._get_conn()
    cur = conn.execute(
        "INSERT INTO creators (source, handle, display_name) VALUES (?, ?, ?)",
        (source, handle, handle),
    )
    conn.commit()
    return int(cur.lastrowid)


def _insert_work_with_media(
    db: MediaDatabase,
    *,
    source: str,
    creator_id: int,
    work_id: str,
    media_count: int = 1,
) -> tuple[int, list[int]]:
    conn = db._get_conn()
    cur = conn.execute(
        "INSERT INTO works (source, work_id, creator_id, media_count, cover_rel_path, extra_metadata_json, trashed_at) "
        "VALUES (?, ?, ?, ?, ?, '{}', 0)",
        (source, work_id, creator_id, media_count, f"{source}/{work_id}/0.jpg"),
    )
    wid = int(cur.lastrowid)
    mids: list[int] = []
    for idx in range(media_count):
        mc = conn.execute(
            "INSERT INTO media_files (work_id, media_index, rel_path, media_type) VALUES (?, ?, ?, 'image')",
            (wid, idx, f"{source}/{work_id}/{idx}.jpg"),
        )
        mids.append(int(mc.lastrowid))
    conn.commit()
    return wid, mids


def _seed_media_ai(
    db: MediaDatabase,
    *,
    media_id: int,
    work_id: int,
    wd_done: int = 1,
    wd14_rating_json: str = "{}",
    rating_scores_json: str = "{}",
    rating_level: str = "all_ages",
    tags: list[tuple[str, float, str, str]] | None = None,
) -> None:
    conn = db._get_conn()
    conn.execute(
        "INSERT INTO media_ai_state "
        "(media_id, work_id, wd_done, wd_model, wd_precision, wd14_rating_json, "
        "face_done, face_model, rating_level, rating_scores_json, updated_at) "
        "VALUES (?, ?, ?, 'wd-eva02-large-v3', 'fp16', ?, 0, '', ?, ?, 100)",
        (media_id, work_id, wd_done, wd14_rating_json, rating_level, rating_scores_json),
    )
    for tname, score, ns, tr in tags or ():
        conn.execute(
            "INSERT INTO ai_media_tags (media_id, work_id, tag_name, score) VALUES (?, ?, ?, ?)",
            (media_id, work_id, tname, score),
        )
        conn.execute(
            "INSERT OR REPLACE INTO ai_work_tags "
            "(work_id, tag_name, translated_name, namespace, tag_source, score, hit_pages, updated_at) "
            "VALUES (?, ?, ?, ?, 'wd14', ?, 1, 100)",
            (work_id, tname, tr, ns, score),
        )
    conn.commit()


def _seed_work_summary(
    db: MediaDatabase,
    *,
    work_id: int,
    rating_level: str = "all_ages",
    rating_locked: int = 0,
) -> None:
    conn = db._get_conn()
    conn.execute(
        "INSERT INTO work_ai_summary (work_id, rating_level, rating_locked, face_count, tagged_media_count, updated_at) "
        "VALUES (?, ?, ?, 0, 1, 100)",
        (work_id, rating_level, rating_locked),
    )
    conn.commit()


def _get_ratings(db: MediaDatabase, work_id: int) -> tuple[str, dict[int, str]]:
    conn = db._get_conn()
    ws = conn.execute(
        "SELECT rating_level FROM work_ai_summary WHERE work_id = ?",
        (work_id,),
    ).fetchone()
    ms = conn.execute(
        "SELECT media_id, rating_level FROM media_ai_state WHERE work_id = ?",
        (work_id,),
    ).fetchall()
    return (str(ws["rating_level"]) if ws else "", {int(r["media_id"]): str(r["rating_level"]) for r in ms})


async def _wait_for_job_done(mgr: AiRatingRecomputeManager, timeout: float = 5.0) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while mgr.is_busy():
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError("AiRatingRecomputeManager 未在超时内结束")
        await asyncio.sleep(0.01)
    return mgr.get_state()


class TestAiRatingRecomputeDb(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = MediaDatabase(
            os.path.join(self.tmp.name, "a.db"),
            library_root=self.tmp.name,
            capabilities=SourceCapabilities(work_as_folder=False),
        )
        self.cid = _insert_creator(self.db, "src_a", "artist")

    def tearDown(self) -> None:
        self.db.close_all()
        self.tmp.cleanup()

    def test_empty_updates_never_acquire_write_lock(self) -> None:
        counter = _CountingLock(self.db._write_lock)
        with mock.patch.object(self.db, "_write_lock", counter):
            um, uw = apply_rating_recompute_updates(self.db, [], [])
        self.assertEqual((um, uw), (0, 0))
        self.assertEqual(counter.enter_count, 0)

    def test_batch_keyset_and_defense_in_depth_lock_guard(self) -> None:
        w1, [m1a, m1b] = _insert_work_with_media(self.db, source="src_a", creator_id=self.cid, work_id="w1", media_count=2)
        w2, [m2] = _insert_work_with_media(self.db, source="src_a", creator_id=self.cid, work_id="w2")

        _seed_media_ai(self.db, media_id=m1a, work_id=w1, wd_done=1, rating_level="all_ages")
        _seed_media_ai(self.db, media_id=m1b, work_id=w1, wd_done=0, rating_level="r15")
        _seed_work_summary(self.db, work_id=w1, rating_level="all_ages", rating_locked=0)

        _seed_media_ai(self.db, media_id=m2, work_id=w2, wd_done=1, rating_level="all_ages")
        _seed_work_summary(self.db, work_id=w2, rating_level="r15", rating_locked=1)

        self.assertEqual(count_recomputable_works(self.db), 2)
        b1 = fetch_rating_recompute_batch(self.db, 0, limit_works=1)
        self.assertEqual(b1.work_ids, [w1])
        # 多页作品必须拉取全部页面（包括 wd_done=0）
        self.assertEqual({r["media_id"] for r in b1.media_states}, {m1a, m1b})

        b2 = fetch_rating_recompute_batch(self.db, b1.last_work_id, limit_works=1)
        self.assertEqual(b2.work_ids, [w2])
        b3 = fetch_rating_recompute_batch(self.db, b2.last_work_id, limit_works=1)
        self.assertEqual(b3.work_ids, [])

        # 防御性 SQL 保护：即使传入 locked 作品也不会覆盖
        um, uw = apply_rating_recompute_updates(self.db, [("r18", m2)], [("r18", w2)])
        self.assertEqual((um, uw), (1, 0))
        self.assertEqual(_get_ratings(self.db, w2)[0], "r15")


class TestAiRatingRecomputeManager(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_a = MediaDatabase(
            os.path.join(self.tmp.name, "a.db"),
            library_root=self.tmp.name,
            capabilities=SourceCapabilities(work_as_folder=False),
        )
        self.db_b = MediaDatabase(
            os.path.join(self.tmp.name, "b.db"),
            library_root=self.tmp.name,
            capabilities=SourceCapabilities(work_as_folder=False),
        )
        self.hub = MultiSourceDatabaseHub()
        self.hub.register_db("src_a", self.db_a)
        self.hub.register_db("src_b", self.db_b)
        self.cid_a = _insert_creator(self.db_a, "src_a", "artist_a")
        self.cid_b = _insert_creator(self.db_b, "src_b", "artist_b")

    def tearDown(self) -> None:
        self.hub.close_all()
        self.tmp.cleanup()

    async def test_multi_source_nudity_threshold_zh_and_idempotency(self) -> None:
        # src_a:
        # w_nude: 标签 "nude" score=0.45 >= 0.45 -> r18
        w_nude, [m_nude] = _insert_work_with_media(self.db_a, source="src_a", creator_id=self.cid_a, work_id="nude")
        _seed_media_ai(
            self.db_a,
            media_id=m_nude,
            work_id=w_nude,
            wd14_rating_json=json.dumps({"general": 0.9, "sensitive": 0.05, "questionable": 0.03, "explicit": 0.02}),
            rating_level="all_ages",
            tags=[("nude", 0.45, "general", "")],
        )
        _seed_work_summary(self.db_a, work_id=w_nude, rating_level="all_ages")

        # w_low: 标签 "nude" score=0.40 < 0.45 -> 保持 all_ages
        w_low, [m_low] = _insert_work_with_media(self.db_a, source="src_a", creator_id=self.cid_a, work_id="low")
        _seed_media_ai(
            self.db_a,
            media_id=m_low,
            work_id=w_low,
            wd14_rating_json=json.dumps({"general": 0.9, "sensitive": 0.05, "questionable": 0.03, "explicit": 0.02}),
            rating_level="all_ages",
            tags=[("nude", 0.40, "general", "")],
        )
        _seed_work_summary(self.db_a, work_id=w_low, rating_level="all_ages")

        # src_b:
        # w_zh: 标签 "nudist" (不含 "nude"/"naked" 英文子串)，通过译名缓存解析为 "裸体主义" -> r18
        w_zh, [m_zh] = _insert_work_with_media(self.db_b, source="src_b", creator_id=self.cid_b, work_id="zh")
        _seed_media_ai(
            self.db_b,
            media_id=m_zh,
            work_id=w_zh,
            wd14_rating_json=json.dumps({"general": 0.85, "sensitive": 0.1, "questionable": 0.03, "explicit": 0.02}),
            rating_level="all_ages",
            tags=[("nudist", 0.60, "general", "")],
        )
        _seed_work_summary(self.db_b, work_id=w_zh, rating_level="all_ages")

        events: list[dict[str, Any]] = []
        snapshot_dirty_calls = 0

        def _on_dirty() -> None:
            nonlocal snapshot_dirty_calls
            snapshot_dirty_calls += 1

        mgr = AiRatingRecomputeManager(
            db_getter=lambda: self.hub,
            ws_broadcaster=events.append,
            on_snapshot_dirty=_on_dirty,
            settings_provider=lambda: {
                "ai_tagging": {
                    "questionable_as_r18": False,
                    "tag_thresholds": {"general": 0.45, "character": 0.85},
                }
            },
            batch_size=1,
            pause_s=0.0,
        )

        fake_dict = _FakeTagDict({"nudist": "裸体主义"})
        with mock.patch("core.tagger.rating_recompute.default_tag_dict", return_value=fake_dict):
            start_state = mgr.start()
            self.assertEqual(start_state["status"], "running")
            final = await _wait_for_job_done(mgr)

        self.assertEqual(final["status"], "done")
        self.assertEqual(final["total_works"], 3)
        self.assertEqual(final["processed_works"], 3)
        self.assertEqual(final["updated_works"], 2)
        self.assertEqual(final["updated_media"], 2)
        self.assertEqual(final["percent"], 100.0)
        self.assertEqual(snapshot_dirty_calls, 1)
        self.assertTrue(EXPECTED_STATE_KEYS.issubset(set(final.keys())))

        self.assertEqual(_get_ratings(self.db_a, w_nude), ("r18", {m_nude: "r18"}))
        self.assertEqual(_get_ratings(self.db_a, w_low), ("all_ages", {m_low: "all_ages"}))
        self.assertEqual(_get_ratings(self.db_b, w_zh), ("r18", {m_zh: "r18"}))

        # 校验 WS 事件契约：切库必发 progress 且终态必发 done，且顶层包含完整字段
        progress_sources = {e.get("current_source") for e in events if e.get("type") == "ai_rating_recompute_progress"}
        self.assertIn("src_a", progress_sources)
        self.assertIn("src_b", progress_sources)
        done_events = [e for e in events if e.get("type") == "ai_rating_recompute_done"]
        self.assertEqual(len(done_events), 1)
        self.assertTrue(EXPECTED_STATE_KEYS.issubset(set(done_events[0].keys())))

        # 幂等第二次重跑：updated_works == 0 且绝对不获取 db._write_lock
        lock_a = _CountingLock(self.db_a._write_lock)
        lock_b = _CountingLock(self.db_b._write_lock)
        with (
            mock.patch("core.tagger.rating_recompute.default_tag_dict", return_value=fake_dict),
            mock.patch.object(self.db_a, "_write_lock", lock_a),
            mock.patch.object(self.db_b, "_write_lock", lock_b),
        ):
            mgr.start()
            final2 = await _wait_for_job_done(mgr)

        self.assertEqual(final2["status"], "done")
        self.assertEqual(final2["updated_works"], 0)
        self.assertEqual(final2["updated_media"], 0)
        self.assertEqual(lock_a.enter_count, 0)
        self.assertEqual(lock_b.enter_count, 0)
        self.assertEqual(snapshot_dirty_calls, 1)  # 无变化不触发快照刷新

    async def test_questionable_toggle_both_directions_and_multipage(self) -> None:
        w1, [m1a, m1b] = _insert_work_with_media(
            self.db_a, source="src_a", creator_id=self.cid_a, work_id="q_multi", media_count=2
        )
        _seed_media_ai(
            self.db_a,
            media_id=m1a,
            work_id=w1,
            wd_done=1,
            wd14_rating_json=json.dumps({"general": 0.1, "sensitive": 0.1, "questionable": 0.75, "explicit": 0.05}),
            rating_level="r15",
        )
        _seed_media_ai(
            self.db_a,
            media_id=m1b,
            work_id=w1,
            wd_done=0,
            rating_level="all_ages",
        )
        _seed_work_summary(self.db_a, work_id=w1, rating_level="r15")

        # questionable_as_r18 = True -> r15 升至 r18
        mgr_on = AiRatingRecomputeManager(
            db_getter=lambda: self.hub,
            settings_provider=lambda: {"ai_tagging": {"questionable_as_r18": True}},
            pause_s=0.0,
        )
        mgr_on.start()
        s_on = await _wait_for_job_done(mgr_on)
        self.assertEqual((s_on["status"], s_on["updated_works"], s_on["updated_media"]), ("done", 1, 1))
        self.assertEqual(_get_ratings(self.db_a, w1), ("r18", {m1a: "r18", m1b: "all_ages"}))

        # questionable_as_r18 = False -> r18 回落至 r15
        mgr_off = AiRatingRecomputeManager(
            db_getter=lambda: self.hub,
            settings_provider=lambda: {"ai_tagging": {"questionable_as_r18": False}},
            pause_s=0.0,
        )
        mgr_off.start()
        s_off = await _wait_for_job_done(mgr_off)
        self.assertEqual((s_off["status"], s_off["updated_works"], s_off["updated_media"]), ("done", 1, 1))
        self.assertEqual(_get_ratings(self.db_a, w1), ("r15", {m1a: "r15", m1b: "all_ages"}))

        # 多页含非 wd_done=1 较高分级时，聚合取全页最大严重度
        w2, [m2a, m2b] = _insert_work_with_media(
            self.db_a, source="src_a", creator_id=self.cid_a, work_id="nonwd_max", media_count=2
        )
        _seed_media_ai(
            self.db_a,
            media_id=m2a,
            work_id=w2,
            wd_done=1,
            wd14_rating_json=json.dumps({"general": 0.9, "sensitive": 0.05, "questionable": 0.03, "explicit": 0.02}),
            rating_level="all_ages",
        )
        _seed_media_ai(
            self.db_a,
            media_id=m2b,
            work_id=w2,
            wd_done=0,
            rating_level="r18",
        )
        _seed_work_summary(self.db_a, work_id=w2, rating_level="all_ages")
        mgr_off.start()
        await _wait_for_job_done(mgr_off)
        self.assertEqual(_get_ratings(self.db_a, w2), ("r18", {m2a: "all_ages", m2b: "r18"}))

    async def test_fault_injections_protections_fallback_and_errors(self) -> None:
        # 1) rating_locked=1 受保护并计入 locked_skipped
        w_lock, [m_lock] = _insert_work_with_media(self.db_a, source="src_a", creator_id=self.cid_a, work_id="locked")
        _seed_media_ai(
            self.db_a,
            media_id=m_lock,
            work_id=w_lock,
            wd14_rating_json=json.dumps({"explicit": 0.95}),
            rating_level="all_ages",
        )
        _seed_work_summary(self.db_a, work_id=w_lock, rating_level="all_ages", rating_locked=1)

        # 2) r18g 永不降级
        w_g, [m_g] = _insert_work_with_media(self.db_a, source="src_a", creator_id=self.cid_a, work_id="r18g")
        _seed_media_ai(
            self.db_a,
            media_id=m_g,
            work_id=w_g,
            wd14_rating_json=json.dumps({"general": 0.99}),
            rating_level="r18g",
        )
        _seed_work_summary(self.db_a, work_id=w_g, rating_level="r18g")

        # 3) 损坏 JSON 回退至 rating_scores_json
        w_fb, [m_fb] = _insert_work_with_media(self.db_a, source="src_a", creator_id=self.cid_a, work_id="fallback")
        _seed_media_ai(
            self.db_a,
            media_id=m_fb,
            work_id=w_fb,
            wd14_rating_json="{bad-json",
            rating_scores_json=json.dumps({"explicit": 0.88}),
            rating_level="all_ages",
        )
        _seed_work_summary(self.db_a, work_id=w_fb, rating_level="all_ages")

        # 4) 遗留空/损坏 JSON 且无裸露标签 -> 保留原值
        w_leg, [m_leg] = _insert_work_with_media(self.db_a, source="src_a", creator_id=self.cid_a, work_id="legacy")
        _seed_media_ai(
            self.db_a,
            media_id=m_leg,
            work_id=w_leg,
            wd14_rating_json="{broken",
            rating_scores_json="{}",
            rating_level="r15",
        )
        _seed_work_summary(self.db_a, work_id=w_leg, rating_level="r15")

        mgr = AiRatingRecomputeManager(
            db_getter=lambda: self.hub,
            settings_provider=lambda: {"ai_tagging": {"questionable_as_r18": False}},
            pause_s=0.0,
        )
        mgr.start()
        final = await _wait_for_job_done(mgr)
        self.assertEqual(final["status"], "done")
        self.assertEqual(final["locked_skipped"], 1)
        self.assertEqual(_get_ratings(self.db_a, w_lock)[0], "all_ages")
        self.assertEqual(_get_ratings(self.db_a, w_g), ("r18g", {m_g: "r18g"}))
        self.assertEqual(_get_ratings(self.db_a, w_fb), ("r18", {m_fb: "r18"}))
        self.assertEqual(_get_ratings(self.db_a, w_leg), ("r15", {m_leg: "r15"}))

        # 5) 外部 busy_checker 触发 409 冲突
        busy_mgr = AiRatingRecomputeManager(
            db_getter=lambda: self.hub,
            busy_checker=lambda: "other_job_1",
        )
        with self.assertRaises(AiRatingRecomputeConflictError) as ctx_err:
            busy_mgr.start()
        self.assertEqual(ctx_err.exception.active_job_id, "other_job_1")

        # 6) 协作取消
        # 构造多个批并在首轮开始后立即 cancel
        for i in range(4):
            wi, [mi] = _insert_work_with_media(self.db_b, source="src_b", creator_id=self.cid_b, work_id=f"c_{i}")
            _seed_media_ai(self.db_b, media_id=mi, work_id=wi, wd14_rating_json=json.dumps({"explicit": 0.9}))
            _seed_work_summary(self.db_b, work_id=wi, rating_level="all_ages")

        cancel_mgr = AiRatingRecomputeManager(
            db_getter=lambda: self.hub,
            batch_size=1,
            pause_s=0.05,
        )
        cancel_mgr.start()
        # 重复启动自身抛出 409
        with self.assertRaises(AiRatingRecomputeConflictError):
            cancel_mgr.start()
        await asyncio.sleep(0.01)
        cancel_mgr.cancel()
        cancelled_state = await _wait_for_job_done(cancel_mgr)
        self.assertEqual(cancelled_state["status"], "cancelled")
        self.assertFalse(cancel_mgr.is_busy())

        # 7) DB 异常 -> status="failed", is_busy()==False, 并广播 done
        fail_events: list[dict[str, Any]] = []
        fail_mgr = AiRatingRecomputeManager(
            db_getter=lambda: self.hub,
            ws_broadcaster=fail_events.append,
        )
        with mock.patch("core.tagger.rating_recompute.fetch_rating_recompute_batch", side_effect=RuntimeError("db boom")):
            fail_mgr.start()
            fail_state = await _wait_for_job_done(fail_mgr)
        self.assertEqual(fail_state["status"], "failed")
        self.assertIn("db boom", fail_state["error"])
        self.assertFalse(fail_mgr.is_busy())
        self.assertEqual(fail_events[-1]["type"], "ai_rating_recompute_done")
        self.assertEqual(fail_events[-1]["status"], "failed")

    async def test_http_routes_and_mutual_exclusion(self) -> None:
        # 503 when service missing
        srv_none = _FakeServer(self.hub, recomputer=None)
        for method, path in (
            ("GET", "/api/ai-tag/ratings/recompute"),
            ("POST", "/api/ai-tag/ratings/recompute"),
            ("POST", "/api/ai-tag/ratings/recompute/cancel"),
        ):
            handled = await handle_ai_tagger_routes(_make_ctx(srv_none, method, path))
            self.assertTrue(handled)
            self.assertEqual(srv_none.last_status, 503)

        # Normal GET -> POST(202) -> CANCEL(200)
        recomputer = AiRatingRecomputeManager(db_getter=lambda: self.hub, pause_s=0.02)
        srv = _FakeServer(self.hub, recomputer=recomputer)

        await handle_ai_tagger_routes(_make_ctx(srv, "GET", "/api/ai-tag/ratings/recompute"))
        self.assertEqual(srv.last_status, 200)
        self.assertTrue(srv.last_json["ok"])
        self.assertEqual(srv.last_json["job"]["status"], "idle")

        w1, [m1] = _insert_work_with_media(self.db_a, source="src_a", creator_id=self.cid_a, work_id="http_w1")
        _seed_media_ai(self.db_a, media_id=m1, work_id=w1, wd14_rating_json=json.dumps({"explicit": 0.9}), rating_level="all_ages")
        _seed_work_summary(self.db_a, work_id=w1, rating_level="all_ages")

        await handle_ai_tagger_routes(_make_ctx(srv, "POST", "/api/ai-tag/ratings/recompute"))
        self.assertEqual(srv.last_status, 202)
        self.assertEqual(srv.last_json["job"]["status"], "running")

        # 并发再 POST -> 409
        await handle_ai_tagger_routes(_make_ctx(srv, "POST", "/api/ai-tag/ratings/recompute"))
        self.assertEqual(srv.last_status, 409)
        self.assertFalse(srv.last_json["ok"])

        await handle_ai_tagger_routes(_make_ctx(srv, "POST", "/api/ai-tag/ratings/recompute/cancel"))
        self.assertEqual(srv.last_status, 200)
        await _wait_for_job_done(recomputer)

        # purge 与 library-job 在 recomputer 忙碌时必须返回 409
        fake_busy_recomputer = SimpleNamespace(
            is_busy=lambda: True,
            get_state=lambda: {"job_id": "airate_busy"},
        )
        srv_busy = _FakeServer(self.hub, recomputer=fake_busy_recomputer)
        await handle_ai_tagger_routes(
            _make_ctx(srv_busy, "POST", "/api/ai-tag/models/purge", {"family": "wd", "model_id": "wd-eva02-large-v3"})
        )
        self.assertEqual(srv_busy.last_status, 409)

        await handle_ai_tagger_routes(_make_ctx(srv_busy, "POST", "/api/ai-tag/library-job", {}))
        self.assertEqual(srv_busy.last_status, 409)
        self.assertEqual(srv_busy.last_json["active_job_id"], "airate_busy")

    async def test_origin_tags_and_manifest_rating_hints_floor_in_recompute(self) -> None:
        from core.db.capabilities import load_manifest_capabilities

        load_manifest_capabilities.cache_clear()
        eh_caps = load_manifest_capabilities("ehentai")
        jm_caps = load_manifest_capabilities("jmcomic")
        self.db_a.set_capabilities(eh_caps)
        self.db_b.set_capabilities(jm_caps)

        # src_a (ehentai):
        # w_dj: Doujinshi + SFW WD14 -> floor r18
        w_dj, [m_dj] = _insert_work_with_media(self.db_a, source="src_a", creator_id=self.cid_a, work_id="eh_dj")
        self.db_a._get_conn().execute(
            "UPDATE works SET extra_metadata_json = ? WHERE id = ?", ('{"category": "Doujinshi"}', w_dj)
        )
        _seed_media_ai(self.db_a, media_id=m_dj, work_id=w_dj, wd14_rating_json=json.dumps({"general": 0.95}), rating_level="all_ages")
        _seed_work_summary(self.db_a, work_id=w_dj, rating_level="all_ages")

        # w_nonh: Non-H + SFW WD14 -> floor 取消 -> 保持 all_ages
        w_nonh, [m_nonh] = _insert_work_with_media(self.db_a, source="src_a", creator_id=self.cid_a, work_id="eh_nonh")
        self.db_a._get_conn().execute(
            "UPDATE works SET extra_metadata_json = ? WHERE id = ?", ('{"category": "Non-H"}', w_nonh)
        )
        _seed_media_ai(self.db_a, media_id=m_nonh, work_id=w_nonh, wd14_rating_json=json.dumps({"general": 0.95}), rating_level="all_ages")
        _seed_work_summary(self.db_a, work_id=w_nonh, rating_level="all_ages")

        # w_orig_r18: Non-H 但原站 tags_json 含明确 R18 标签 -> floor r18
        w_orig, [m_orig] = _insert_work_with_media(self.db_a, source="src_a", creator_id=self.cid_a, work_id="eh_orig")
        self.db_a._get_conn().execute(
            "UPDATE works SET extra_metadata_json = ?, tags_json = ? WHERE id = ?",
            ('{"category": "Non-H"}', json.dumps([{"name": "nude", "namespace": "general"}]), w_orig),
        )
        _seed_media_ai(self.db_a, media_id=m_orig, work_id=w_orig, wd14_rating_json=json.dumps({"general": 0.95}), rating_level="all_ages")
        _seed_work_summary(self.db_a, work_id=w_orig, rating_level="all_ages")

        # w_lock: Doujinshi 但人工锁定 all_ages -> 保持 all_ages
        w_lock, [m_lock] = _insert_work_with_media(self.db_a, source="src_a", creator_id=self.cid_a, work_id="eh_lock")
        self.db_a._get_conn().execute(
            "UPDATE works SET extra_metadata_json = ? WHERE id = ?", ('{"category": "Doujinshi"}', w_lock)
        )
        _seed_media_ai(self.db_a, media_id=m_lock, work_id=w_lock, wd14_rating_json=json.dumps({"general": 0.95}), rating_level="all_ages")
        _seed_work_summary(self.db_a, work_id=w_lock, rating_level="all_ages", rating_locked=1)

        # w_r18g: Doujinshi 且原为 r18g -> 绝不降级
        w_g, [m_g] = _insert_work_with_media(self.db_a, source="src_a", creator_id=self.cid_a, work_id="eh_g")
        self.db_a._get_conn().execute(
            "UPDATE works SET extra_metadata_json = ? WHERE id = ?", ('{"category": "Doujinshi"}', w_g)
        )
        _seed_media_ai(self.db_a, media_id=m_g, work_id=w_g, wd14_rating_json=json.dumps({"general": 0.95}), rating_level="r18g")
        _seed_work_summary(self.db_a, work_id=w_g, rating_level="r18g")

        # src_b (jmcomic): 默认 r18 下限
        w_jm, [m_jm] = _insert_work_with_media(self.db_b, source="src_b", creator_id=self.cid_b, work_id="jm_1")
        _seed_media_ai(self.db_b, media_id=m_jm, work_id=w_jm, wd14_rating_json=json.dumps({"general": 0.95}), rating_level="all_ages")
        _seed_work_summary(self.db_b, work_id=w_jm, rating_level="all_ages")

        mgr = AiRatingRecomputeManager(db_getter=lambda: self.hub, pause_s=0.0)
        mgr.start()
        final = await _wait_for_job_done(mgr)
        self.assertEqual(final["status"], "done")
        self.assertEqual(_get_ratings(self.db_a, w_dj)[0], "r18")
        self.assertEqual(_get_ratings(self.db_a, w_nonh)[0], "all_ages")
        self.assertEqual(_get_ratings(self.db_a, w_orig)[0], "r18")
        self.assertEqual(_get_ratings(self.db_a, w_lock)[0], "all_ages")
        self.assertEqual(_get_ratings(self.db_a, w_g)[0], "r18g")
        self.assertEqual(_get_ratings(self.db_b, w_jm)[0], "r18")


if __name__ == "__main__":
    unittest.main()
