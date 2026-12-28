# @role: 全库一键打标、自动入库完整性校验与路由契约单元测试
"""测试 `AiLibraryTaggingManager`、`AutoIngestTagger` 与 `/api/ai-tag/library*` 路由。"""

from __future__ import annotations

import asyncio
import ctypes
import io
import json
import os
import queue
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from core.db.capabilities import SourceCapabilities
from core.db.database import MediaDatabase
from core.db.hub import MultiSourceDatabaseHub
from core.routes import dispatch_api_request
from core.routes.ai_tagger import handle_ai_tagger_routes
from core.routes.context import RequestContext
from core.tagger.auto_tagger import AutoIngestTagger, is_work_download_complete
from core.tagger.library_job import (
    AiLibraryTagConflictError,
    AiLibraryTaggingManager,
    DEFAULT_CHUNK_SIZE,
    MAX_MODE_CHUNK_SIZE,
    compute_library_stats_sync,
)
from core.tagger.worker_ipc import AsyncStdoutDispatcher, QueuedCommand, WorkerCommandIntake
from core.tagger.pipeline import PipelineProgress, PipelineResult, TaggingJobOptions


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
    media_specs: list[tuple[str, str]],
    media_count: int | None = None,
    extra_meta: dict[str, Any] | None = None,
    trashed_at: int = 0,
    cover_rel_path: str | None = None,
) -> tuple[int, list[int]]:
    conn = db._get_conn()
    eff_count = len(media_specs) if media_count is None else media_count
    eff_cover = (
        cover_rel_path
        if cover_rel_path is not None
        else (media_specs[0][0] if media_specs else "")
    )
    cur = conn.execute(
        "INSERT INTO works (source, work_id, creator_id, media_count, cover_rel_path, extra_metadata_json, trashed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            source,
            work_id,
            creator_id,
            eff_count,
            eff_cover,
            json.dumps(extra_meta or {}, ensure_ascii=False),
            trashed_at,
        ),
    )
    wid = int(cur.lastrowid)
    mids: list[int] = []
    for idx, (rel_path, media_type) in enumerate(media_specs):
        mc = conn.execute(
            "INSERT INTO media_files (work_id, media_index, rel_path, media_type) VALUES (?, ?, ?, ?)",
            (wid, idx, rel_path, media_type),
        )
        mids.append(int(mc.lastrowid))
    conn.commit()
    return wid, mids


def _mark_wd_done(
    db: MediaDatabase,
    *,
    work_id: int,
    media_ids: list[int],
    model_name: str,
) -> None:
    conn = db._get_conn()
    for mid in media_ids:
        conn.execute(
            "INSERT OR REPLACE INTO media_ai_state (media_id, work_id, wd_done, wd_model) VALUES (?, ?, 1, ?)",
            (mid, work_id, model_name),
        )
    conn.commit()


def _write_disk_file(root: str, rel_path: str, content: bytes = b"imgbytes") -> str:
    full = os.path.join(root, rel_path.replace("/", os.sep))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "wb") as f:
        f.write(content)
    return full


class _FakeServer:
    def __init__(self, ai_library_tagger: Any) -> None:
        self.ai_library_tagger = ai_library_tagger
        self.last_json: Any = None
        self.last_status: int = 0
        self.responses: list[tuple[int, Any]] = []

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
        self.last_json = payload
        self.last_status = status
        self.responses.append((status, payload))


def _make_ctx(srv: _FakeServer, method: str, path: str, body: dict[str, Any] | None = None) -> RequestContext:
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


class TestAiLibraryAndAutoTag(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root_feed = os.path.join(self.tmp.name, "feed_media")
        self.root_gallery = os.path.join(self.tmp.name, "gallery_media")
        os.makedirs(self.root_feed, exist_ok=True)
        os.makedirs(self.root_gallery, exist_ok=True)

        self.db_feed = MediaDatabase(
            os.path.join(self.tmp.name, "feed.db"),
            library_root=self.root_feed,
            capabilities=SourceCapabilities(work_as_folder=False),
        )
        self.db_gallery = MediaDatabase(
            os.path.join(self.tmp.name, "gallery.db"),
            library_root=self.root_gallery,
            capabilities=SourceCapabilities(work_as_folder=True),
        )
        self.hub = MultiSourceDatabaseHub()
        self.hub.register_db("src_feed", self.db_feed)
        self.hub.register_db("src_gallery", self.db_gallery)

    def tearDown(self) -> None:
        self.hub.close_all()
        self.tmp.cleanup()

    # ---------------- 故障注入 1：下载未完成严禁触发打标 ----------------
    async def test_auto_tagger_waits_for_complete_download(self) -> None:
        cid = _insert_creator(self.db_gallery, "src_gallery", "artist1")
        specs = [
            ("artist1/g1/001.jpg", "image"),
            ("artist1/g1/002.jpg", "image"),
            ("artist1/g1/003.jpg", "image"),
        ]
        # 仅写入前 2 页
        _write_disk_file(self.root_gallery, specs[0][0])
        _write_disk_file(self.root_gallery, specs[1][0])
        wid, _ = _insert_work_with_media(
            self.db_gallery,
            source="src_gallery",
            creator_id=cid,
            work_id="g1",
            media_specs=specs[:2],
            media_count=3,
            extra_meta={"download_completed": False},
        )

        # (a) 数量不足 + download_completed=False
        ok, reason = is_work_download_complete(self.db_gallery, wid)
        self.assertFalse(ok)
        self.assertEqual(reason, "download_incomplete")

        # (b) 置 download_completed=True 但 media_count 仍不足
        conn = self.db_gallery._get_conn()
        conn.execute(
            "UPDATE works SET extra_metadata_json = ? WHERE id = ?",
            (json.dumps({"download_completed": True}), wid),
        )
        conn.commit()
        ok, reason = is_work_download_complete(self.db_gallery, wid)
        self.assertFalse(ok)
        self.assertEqual(reason, "media_count_mismatch")

        # (c) 补齐 DB 记录，但第 3 页磁盘文件尚未出现
        conn.execute(
            "INSERT INTO media_files (work_id, media_index, rel_path, media_type) VALUES (?, 2, ?, 'image')",
            (wid, specs[2][0]),
        )
        conn.commit()
        ok, reason = is_work_download_complete(self.db_gallery, wid)
        self.assertFalse(ok)
        self.assertEqual(reason, "file_not_ready")

        # (d) 第 3 页落盘，但存在 .part 临时文件
        p3 = _write_disk_file(self.root_gallery, specs[2][0])
        with open(p3 + ".part", "wb") as f:
            f.write(b"partial")
        ok, reason = is_work_download_complete(self.db_gallery, wid)
        self.assertFalse(ok)
        self.assertEqual(reason, "file_not_ready")

        # 替换 .part 为 .tmp 依然严禁触发
        os.remove(p3 + ".part")
        with open(p3 + ".tmp", "wb") as f:
            f.write(b"temp")
        ok, reason = is_work_download_complete(self.db_gallery, wid)
        self.assertFalse(ok)
        self.assertEqual(reason, "file_not_ready")

        # 端到端验证：存在 .tmp 时 notify_work_event 不得调用 pipeline_runner
        tagged_calls: list[list[int]] = []
        ws_events: list[dict[str, Any]] = []
        lib_changed = 0

        def _on_changed() -> None:
            nonlocal lib_changed
            lib_changed += 1

        async def _fake_runner(
            *,
            db: Any,
            worker_client: Any,
            options: TaggingJobOptions,
            ai_settings: dict[str, Any] | None = None,
            cancel_event: asyncio.Event | None = None,
            progress_cb: Any = None,
        ) -> PipelineResult:
            _ = (db, worker_client, ai_settings, cancel_event, progress_cb)
            wids = list(options.work_ids or [])
            tagged_calls.append(wids)
            return PipelineResult(
                source=options.source,
                total_works=len(wids),
                processed_works=len(wids),
                total_media=3,
                processed_media=3,
                updated_work_ids=wids,
            )

        tagger = AutoIngestTagger(
            hub=self.hub,
            worker_client=SimpleNamespace(),
            settings_getter=lambda: {"ai_tagging": {"auto_tag_on_ingest": True}},
            emit_ws=ws_events.append,
            on_library_changed=_on_changed,
            pipeline_runner=_fake_runner,
            debounce_sec=0.03,
            retry_delay_sec=0.05,
        )
        try:
            tagger.notify_work_event("src_gallery", work_ids=[wid])
            await asyncio.sleep(0.08)
            self.assertEqual(tagged_calls, [])

            # 清除 .tmp 并重新通知（通过 rel_path 触发唤醒）
            os.remove(p3 + ".tmp")
            tagger.notify_work_event("src_gallery", rel_path=specs[2][0])
            await asyncio.sleep(0.12)
            self.assertEqual(tagged_calls, [[wid]])
            self.assertTrue(any(e.get("type") == "work_ai_updated" for e in ws_events))
            self.assertGreaterEqual(lib_changed, 1)
        finally:
            await tagger.shutdown()

    # ---------------- 故障注入 2：关闭态零开销零 DB 查询 ----------------
    async def test_auto_tagger_disabled_zero_db_access(self) -> None:
        db_lookup_count = 0

        class _CountingHub:
            def get_db(self, source: str) -> Any:
                nonlocal db_lookup_count
                db_lookup_count += 1
                raise AssertionError(f"关闭态不应访问 DB: {source}")

        called = False

        async def _should_not_run(**kwargs: Any) -> PipelineResult:
            nonlocal called
            called = True
            raise AssertionError("关闭态不应触发流水线")

        tagger = AutoIngestTagger(
            hub=_CountingHub(),
            worker_client=SimpleNamespace(),
            settings_getter=lambda: {"ai_tagging": {"auto_tag_on_ingest": False}},
            pipeline_runner=_should_not_run,
            debounce_sec=0.02,
        )
        try:
            tagger.notify_work_event("src_feed", work_ids=[1], external_work_ids=["ext1"], rel_path="a/b.jpg")
            await asyncio.sleep(0.08)
            self.assertEqual(db_lookup_count, 0)
            self.assertFalse(called)
        finally:
            await tagger.shutdown()

    # ---------------- 额外：忙碌退避 + 外部 ID 解析 + 回收站丢弃 + 重试上限 ----------------
    async def test_auto_tagger_busy_defer_and_trashed_drop(self) -> None:
        cid = _insert_creator(self.db_feed, "src_feed", "u1")
        _write_disk_file(self.root_feed, "u1/w1/1.jpg")
        wid_ok, _ = _insert_work_with_media(
            self.db_feed,
            source="src_feed",
            creator_id=cid,
            work_id="ext_ok",
            media_specs=[("u1/w1/1.jpg", "image")],
        )
        wid_trash, _ = _insert_work_with_media(
            self.db_feed,
            source="src_feed",
            creator_id=cid,
            work_id="ext_trash",
            media_specs=[("u1/w1/t.jpg", "image")],
            trashed_at=1700000000,
        )
        ok_t, reason_t = is_work_download_complete(self.db_feed, wid_trash)
        self.assertFalse(ok_t)
        self.assertEqual(reason_t, "missing_or_trashed")

        busy = True
        calls: list[list[int]] = []

        async def _fake_runner(*, options: TaggingJobOptions, **kwargs: Any) -> PipelineResult:
            wids = list(options.work_ids or [])
            calls.append(wids)
            return PipelineResult(source=options.source, updated_work_ids=wids)

        tagger = AutoIngestTagger(
            hub=self.hub,
            worker_client=SimpleNamespace(),
            settings_getter=lambda: {"ai_tagging": {"auto_tag_on_ingest": True}},
            is_library_busy=lambda: busy,
            pipeline_runner=_fake_runner,
            debounce_sec=0.02,
            retry_delay_sec=0.04,
            max_retries=5,
        )
        try:
            tagger.notify_work_event("src_feed", external_work_ids=["ext_ok", "ext_trash"])
            await asyncio.sleep(0.08)
            self.assertEqual(calls, [])
            busy = False
            await asyncio.sleep(0.10)
            self.assertEqual(calls, [[wid_ok]])
        finally:
            await tagger.shutdown()

    async def test_auto_tagger_max_retries_eviction(self) -> None:
        cid = _insert_creator(self.db_feed, "src_feed", "u2")
        wid, _ = _insert_work_with_media(
            self.db_feed,
            source="src_feed",
            creator_id=cid,
            work_id="incomplete",
            media_specs=[("u2/missing.jpg", "image")],
        )
        tagger = AutoIngestTagger(
            hub=self.hub,
            worker_client=SimpleNamespace(),
            settings_getter=lambda: {"ai_tagging": {"auto_tag_on_ingest": True}},
            debounce_sec=0.01,
            retry_delay_sec=0.02,
            max_retries=2,
        )
        try:
            tagger.notify_work_event("src_feed", work_ids=[wid])
            await asyncio.sleep(0.15)
            self.assertEqual(len(tagger._pending), 0)
        finally:
            await tagger.shutdown()

    # ---------------- 故障注入 3：方案 A 统计口径 + 取消 + 断点续跑 ----------------
    async def test_library_stats_cancel_and_resume(self) -> None:
        active_model = "wd-eva02-large-v3"
        # src_feed（非图集）：2 作品（w1 含 2 图 + 1 视频；w2 含 2 图，其中 1 图仅旧模型），1 回收站作品
        c_feed = _insert_creator(self.db_feed, "src_feed", "feed_u")
        w1, w1_mids = _insert_work_with_media(
            self.db_feed,
            source="src_feed",
            creator_id=c_feed,
            work_id="f1",
            media_specs=[
                ("f1/0.jpg", "image"),
                ("f1/1.png", "image"),
                ("f1/2.mp4", "video"),
            ],
        )
        w2, w2_mids = _insert_work_with_media(
            self.db_feed,
            source="src_feed",
            creator_id=c_feed,
            work_id="f2",
            media_specs=[("f2/0.jpg", "image"), ("f2/1.jpg", "image")],
        )
        _insert_work_with_media(
            self.db_feed,
            source="src_feed",
            creator_id=c_feed,
            work_id="f_trash",
            media_specs=[("ft/0.jpg", "image")],
            trashed_at=123456,
        )
        _mark_wd_done(self.db_feed, work_id=w1, media_ids=[w1_mids[0]], model_name=active_model)
        _mark_wd_done(self.db_feed, work_id=w2, media_ids=[w2_mids[0]], model_name="old-wd-model")

        # src_gallery（图集）：1 作品 10 页 -> 方案 A 抽样 = 封面 + 中间 5 张 = 6 张
        c_gal = _insert_creator(self.db_gallery, "src_gallery", "gal_u")
        g_specs = [(f"g1/{i:02d}.jpg", "image") for i in range(10)]
        gw1, g_mids = _insert_work_with_media(
            self.db_gallery,
            source="src_gallery",
            creator_id=c_gal,
            work_id="g1",
            media_specs=g_specs,
        )
        _mark_wd_done(self.db_gallery, work_id=gw1, media_ids=[g_mids[0]], model_name=active_model)

        stats = compute_library_stats_sync(self.hub, {"active_wd_model": active_model})
        # 非图集目标 5 张 (w1: 2图+1视频 + w2: 2图, 回收站排除) + 图集抽样 6 张 = 11 张
        # 已打标：w1_mids[0] + g_mids[0] = 2 张（old-wd-model 不计入）
        self.assertEqual(stats["total_images"], 11)
        self.assertEqual(stats["tagged_images"], 2)
        self.assertEqual(stats["pending_images"], 9)
        self.assertEqual(stats["percent"], round(2 * 100.0 / 11, 2))
        self.assertEqual(stats["active_wd_model"], active_model)

        ws_events: list[dict[str, Any]] = []
        run_seen: list[tuple[str, list[int]]] = []
        should_cancel_after_first = True

        async def _fake_lib_runner(
            *,
            db: MediaDatabase,
            worker_client: Any,
            options: TaggingJobOptions,
            ai_settings: dict[str, Any] | None = None,
            cancel_event: asyncio.Event | None = None,
            progress_cb: Any = None,
        ) -> PipelineResult:
            nonlocal should_cancel_after_first
            _ = (worker_client, ai_settings)
            wids = list(options.work_ids or [])
            run_seen.append((options.source, wids))
            processed = 0
            for wid in wids:
                if cancel_event is not None and cancel_event.is_set():
                    return PipelineResult(
                        source=options.source,
                        total_works=len(wids),
                        processed_works=processed,
                        total_media=len(wids),
                        processed_media=processed,
                        updated_work_ids=wids[:processed],
                        cancelled=True,
                    )
                conn = db._get_conn()
                mids = [
                    int(r[0])
                    for r in conn.execute(
                        "SELECT id FROM media_files WHERE work_id = ?",
                        (wid,),
                    ).fetchall()
                ]
                _mark_wd_done(db, work_id=wid, media_ids=mids, model_name=active_model)
                processed += 1
                if progress_cb is not None:
                    progress_cb(
                        PipelineProgress(
                            total_works=len(wids),
                            processed_works=processed,
                            total_media=10,
                            processed_media=processed,
                            skipped_media=0,
                            failed_media=0,
                            batch_updated_work_ids=[wid],
                        )
                    )
                await asyncio.sleep(0.01)
                if should_cancel_after_first:
                    should_cancel_after_first = False
                    if cancel_event is not None:
                        cancel_event.set()
            return PipelineResult(
                source=options.source,
                total_works=len(wids),
                processed_works=processed,
                total_media=10,
                processed_media=processed,
                updated_work_ids=wids,
            )

        mgr = AiLibraryTaggingManager(
            hub=self.hub,
            worker_client=SimpleNamespace(),
            settings_provider=lambda: {"ai_tagging": {"active_wd_model": active_model}},
            broadcast_cb=ws_events.append,
            pipeline_runner=_fake_lib_runner,
            chunk_size=1,
            ws_throttle_s=0.25,
        )

        # 第一轮：打标 w1 后取消
        snap1 = mgr.start_library_job()
        self.assertIn(snap1["status"], ("queued", "running"))
        # 并发重复触发必须抛 409
        with self.assertRaises(AiLibraryTagConflictError):
            mgr.start_library_job()

        assert mgr._task is not None
        await mgr._task
        done1 = mgr.get_job_snapshot()
        self.assertEqual(done1["status"], "cancelled")
        self.assertTrue(any(e["type"] == "ai_library_tag_done" for e in ws_events))
        # 验证 w1 已在第一轮被标记处理
        first_run_pairs = {(src, wid) for src, wids in run_seen for wid in wids}
        self.assertIn(("src_feed", w1), first_run_pairs)

        # 第二轮：断点续跑，不得重复处理 w1
        run_seen.clear()
        ws_events.clear()
        mgr.start_library_job()
        assert mgr._task is not None
        await mgr._task
        done2 = mgr.get_job_snapshot()
        self.assertEqual(done2["status"], "completed")
        second_run_pairs = {(src, wid) for src, wids in run_seen for wid in wids}
        self.assertNotIn(("src_feed", w1), second_run_pairs)
        self.assertIn(("src_feed", w2), second_run_pairs)
        self.assertIn(("src_gallery", gw1), second_run_pairs)

        # 全库最终统计 100%
        final_status = await mgr.get_status_async()
        self.assertEqual(final_status["stats"]["total_images"], 11)
        self.assertEqual(final_status["stats"]["tagged_images"], 11)
        self.assertEqual(final_status["stats"]["pending_images"], 0)
        self.assertEqual(final_status["stats"]["percent"], 100.0)
        await mgr.shutdown()

    # ---------------- 故障注入 4：shutdown() 无悬挂任务/定时器 ----------------
    async def test_shutdown_leaves_no_dangling_tasks_or_timers(self) -> None:
        cid = _insert_creator(self.db_feed, "src_feed", "s_u")
        _write_disk_file(self.root_feed, "s_u/1.jpg")
        wid, _ = _insert_work_with_media(
            self.db_feed,
            source="src_feed",
            creator_id=cid,
            work_id="s1",
            media_specs=[("s_u/1.jpg", "image")],
        )

        started = asyncio.Event()

        async def _slow_runner(**kwargs: Any) -> PipelineResult:
            started.set()
            cancel_event: asyncio.Event | None = kwargs.get("cancel_event")
            for _ in range(50):
                if cancel_event is not None and cancel_event.is_set():
                    return PipelineResult(source="src_feed", cancelled=True)
                await asyncio.sleep(0.02)
            return PipelineResult(source="src_feed")

        mgr = AiLibraryTaggingManager(
            hub=self.hub,
            worker_client=SimpleNamespace(),
            settings_provider=lambda: {"ai_tagging": {"active_wd_model": "wd-eva02-large-v3"}},
            pipeline_runner=_slow_runner,
        )
        tagger = AutoIngestTagger(
            hub=self.hub,
            worker_client=SimpleNamespace(),
            settings_getter=lambda: {"ai_tagging": {"auto_tag_on_ingest": True}},
            pipeline_runner=_slow_runner,
            debounce_sec=10.0,
        )

        mgr.start_library_job()
        await asyncio.wait_for(started.wait(), timeout=2.0)
        tagger.notify_work_event("src_feed", work_ids=[wid])
        self.assertIsNotNone(tagger._timer_handle)

        await mgr.shutdown()
        await tagger.shutdown()
        self.assertIsNone(mgr._task)
        self.assertIsNone(tagger._timer_handle)
        self.assertIsNone(tagger._flush_task)
        self.assertFalse(mgr.is_busy())
        self.assertEqual(len(tagger._pending), 0)

    # ---------------- 路由契约测试 ----------------
    async def test_library_routes_contract(self) -> None:
        cid = _insert_creator(self.db_feed, "src_feed", "r_u")
        _write_disk_file(self.root_feed, "r_u/1.jpg")
        _insert_work_with_media(
            self.db_feed,
            source="src_feed",
            creator_id=cid,
            work_id="r1",
            media_specs=[("r_u/1.jpg", "image")],
        )

        gate = asyncio.Event()

        async def _gated_runner(**kwargs: Any) -> PipelineResult:
            cancel_event: asyncio.Event | None = kwargs.get("cancel_event")
            while not gate.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    return PipelineResult(source="src_feed", cancelled=True)
                await asyncio.sleep(0.01)
            return PipelineResult(source="src_feed", updated_work_ids=[1])

        mgr = AiLibraryTaggingManager(
            hub=self.hub,
            worker_client=SimpleNamespace(),
            settings_provider=lambda: {"ai_tagging": {"active_wd_model": "wd-eva02-large-v3"}},
            pipeline_runner=_gated_runner,
        )
        srv = _FakeServer(mgr)

        # GET /api/ai-tag/library-stats
        handled = await handle_ai_tagger_routes(_make_ctx(srv, "GET", "/api/ai-tag/library-stats"))
        self.assertTrue(handled)
        self.assertEqual(srv.last_status, 200)
        self.assertTrue(srv.last_json["ok"])
        self.assertEqual(srv.last_json["stats"]["total_images"], 1)
        self.assertEqual(srv.last_json["stats"]["pending_images"], 1)

        # POST /api/ai-tag/library-job (启动)
        handled = await handle_ai_tagger_routes(_make_ctx(srv, "POST", "/api/ai-tag/library-job", {}))
        self.assertTrue(handled)
        self.assertEqual(srv.last_status, 200)
        self.assertTrue(srv.last_json["ok"])
        self.assertIn("job", srv.last_json)
        self.assertIn("stats", srv.last_json)

        # POST /api/ai-tag/library-job (冲突 409)
        handled = await handle_ai_tagger_routes(_make_ctx(srv, "POST", "/api/ai-tag/library-job", {}))
        self.assertTrue(handled)
        self.assertEqual(srv.last_status, 409)
        self.assertFalse(srv.last_json["ok"])
        self.assertTrue(srv.last_json["active_job_id"])

        # POST /api/ai-tag/library-job/cancel
        handled = await handle_ai_tagger_routes(_make_ctx(srv, "POST", "/api/ai-tag/library-job/cancel", {}))
        self.assertTrue(handled)
        self.assertEqual(srv.last_status, 200)
        self.assertTrue(srv.last_json["ok"])

        gate.set()
        await mgr.shutdown()

    # ---------------- B3：控制面热生效 + ui_busy 接线 + 止损全库快照 ----------------
    async def test_library_job_dynamic_pacing_and_single_terminal_snapshot(self) -> None:
        active_model = "wd-eva02-large-v3"
        cid = _insert_creator(self.db_feed, "src_feed", "b3_u")
        _insert_work_with_media(
            self.db_feed,
            source="src_feed",
            creator_id=cid,
            work_id="b3_w1",
            media_specs=[("b3/1.jpg", "image")],
        )
        _insert_work_with_media(
            self.db_feed,
            source="src_feed",
            creator_id=cid,
            work_id="b3_w2",
            media_specs=[("b3/2.jpg", "image")],
        )

        cfg: dict[str, Any] = {"ai_tagging": {"active_wd_model": active_model, "pacing_mode": "balanced"}}
        seen_pacing: list[tuple[str | None, bool | None]] = []
        lib_changed_calls = 0

        def _on_lib_changed() -> None:
            nonlocal lib_changed_calls
            lib_changed_calls += 1

        async def _chunk_runner(
            *,
            options: TaggingJobOptions,
            ai_settings: dict[str, Any] | None = None,
            **kwargs: Any,
        ) -> PipelineResult:
            _ = kwargs
            s = ai_settings or {}
            seen_pacing.append((s.get("pacing_mode"), s.get("allow_live_pacing_switch")))
            # 第一个 chunk 执行期间，尚未到终态，不应提前触发全库快照刷新
            self.assertEqual(lib_changed_calls, 0)
            # 在第一个 chunk 完成后动态切换 pacing_mode，第二个 chunk 应立即感知
            if len(seen_pacing) == 1:
                cfg["ai_tagging"]["pacing_mode"] = "max"
            wids = list(options.work_ids or [])
            return PipelineResult(
                source=options.source,
                total_works=len(wids),
                processed_works=len(wids),
                total_media=len(wids),
                processed_media=len(wids),
                updated_work_ids=wids,
            )

        mgr = AiLibraryTaggingManager(
            hub=self.hub,
            worker_client=SimpleNamespace(),
            settings_provider=lambda: cfg,
            on_library_changed=_on_lib_changed,
            pipeline_runner=_chunk_runner,
            chunk_size=1,
        )
        mgr.start_library_job()
        assert mgr._task is not None
        await mgr._task
        self.assertEqual(seen_pacing, [("balanced", True), ("max", True)])
        self.assertEqual(lib_changed_calls, 1)
        await mgr.shutdown()

    async def test_auto_tagger_forces_balanced_even_when_global_pacing_max(self) -> None:
        cid = _insert_creator(self.db_feed, "src_feed", "at_pacing_u")
        _write_disk_file(self.root_feed, "atp/1.jpg")
        wid, _ = _insert_work_with_media(
            self.db_feed,
            source="src_feed",
            creator_id=cid,
            work_id="at_pacing_w1",
            media_specs=[("atp/1.jpg", "image")],
        )
        seen_ai_settings: list[dict[str, Any]] = []

        async def _fake_runner(
            *,
            options: TaggingJobOptions,
            ai_settings: dict[str, Any] | None = None,
            **kwargs: Any,
        ) -> PipelineResult:
            _ = kwargs
            seen_ai_settings.append(dict(ai_settings or {}))
            wids = list(options.work_ids or [])
            return PipelineResult(source=options.source, updated_work_ids=wids)

        tagger = AutoIngestTagger(
            hub=self.hub,
            worker_client=SimpleNamespace(),
            settings_getter=lambda: {"ai_tagging": {"auto_tag_on_ingest": True, "pacing_mode": "max"}},
            pipeline_runner=_fake_runner,
            debounce_sec=0.01,
            retry_delay_sec=0.02,
        )
        try:
            tagger.notify_work_event("src_feed", work_ids=[wid])
            await asyncio.sleep(0.08)
            await tagger._flush_once()
        finally:
            await tagger.shutdown()

        self.assertTrue(seen_ai_settings)
        for cfg_seen in seen_ai_settings:
            self.assertEqual(cfg_seen.get("pacing_mode"), "balanced")
            self.assertIs(cfg_seen.get("allow_live_pacing_switch"), False)

    async def test_models_switch_syncs_pacing_mode_to_worker(self) -> None:
        synced_calls: list[str | None] = []

        class _FakeWorkerClient:
            async def update_runtime_config(self, *, pacing_mode: str | None = None, **kwargs: Any) -> bool:
                _ = kwargs
                synced_calls.append(pacing_mode)
                return False

        srv = _FakeServer(ai_library_tagger=SimpleNamespace())
        srv.ai_worker_client = _FakeWorkerClient()  # type: ignore[attr-defined]
        srv.settings = {"ai_tagging": {"pacing_mode": "balanced", "active_wd_model": "wd-eva02-large-v3"}}  # type: ignore[attr-defined]

        def _fake_update(patch: dict[str, Any]) -> dict[str, Any]:
            merged = dict(srv.settings["ai_tagging"])  # type: ignore[attr-defined]
            merged.update(patch.get("ai_tagging") or {})
            return {"ai_tagging": merged}

        with patch("core.routes.ai_tagger.update_app_settings", side_effect=_fake_update):
            handled = await handle_ai_tagger_routes(
                _make_ctx(srv, "POST", "/api/ai-tag/models/switch", {"pacing_mode": "eco"})
            )
            self.assertTrue(handled)
            self.assertEqual(srv.last_status, 200)
            self.assertEqual(synced_calls, ["eco"])

            # 仅切换模型且未传 pacing_mode 时不触发 update_runtime_config
            handled2 = await handle_ai_tagger_routes(
                _make_ctx(srv, "POST", "/api/ai-tag/models/switch", {"active_wd_model": "wd-swinv2-tagger-v3"})
            )
            self.assertTrue(handled2)
            self.assertEqual(srv.last_status, 200)
            self.assertEqual(synced_calls, ["eco"])

    async def test_dispatch_api_request_ui_busy_prefixes(self) -> None:
        busy_calls = 0

        class _FakeJobMgr:
            def notify_ui_busy(self) -> None:
                nonlocal busy_calls
                busy_calls += 1

        srv = _FakeServer(ai_library_tagger=SimpleNamespace())
        srv.ai_job_manager = _FakeJobMgr()  # type: ignore[attr-defined]

        async def _noop_handler(_ctx: RequestContext) -> bool:
            return True

        with (
            patch("core.routes.handle_internal_routes", _noop_handler),
        ):
            for hit_path in (
                "/api/thumb/abc.webp",
                "/api/media/1/file",
                "/api/works",
                "/api/works/123",
                "/api/gallery",
                "/api/creators/42",
            ):
                before = busy_calls
                await dispatch_api_request(_make_ctx(srv, "GET", hit_path))
                self.assertEqual(busy_calls, before + 1, f"expected ui_busy for {hit_path}")

            for miss_path in (
                "/api/ai-tag/status",
                "/api/ai-tag/library-stats",
                "/api/ai-tag/models/switch",
                "/api/settings",
            ):
                before = busy_calls
                await dispatch_api_request(_make_ctx(srv, "GET", miss_path))
                self.assertEqual(busy_calls, before, f"did not expect ui_busy for {miss_path}")

    # ---------------- A1：动态进程/I/O 优先级 + max 大 chunk + worker_ipc ----------------
    def test_set_process_priority_win32_mock_and_non_win32(self) -> None:
        from core.tagger.engines import runtime

        cpu_calls: list[tuple[Any, int]] = []
        io_calls: list[tuple[Any, int, int, int]] = []

        def _fake_get_proc() -> int:
            return 42

        def _fake_set_prio(handle: Any, prio_class: int) -> int:
            cpu_calls.append((handle, int(prio_class)))
            return 1

        def _fake_nt_set_info(handle: Any, info_cls: int, buf: Any, size: int) -> int:
            val = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint32)).contents.value
            io_calls.append((handle, int(info_cls), int(val), int(size)))
            return 0

        fake_kernel32 = SimpleNamespace(
            GetCurrentProcess=_fake_get_proc,
            SetPriorityClass=_fake_set_prio,
        )
        fake_ntdll = SimpleNamespace(NtSetInformationProcess=_fake_nt_set_info)
        fake_windll = SimpleNamespace(kernel32=fake_kernel32, ntdll=fake_ntdll)

        with (
            patch.object(sys, "platform", "win32"),
            patch.object(runtime.ctypes, "windll", fake_windll, create=True),
        ):
            self.assertTrue(runtime.set_process_priority(low=True, low_io=True))
            self.assertTrue(runtime.set_process_priority(low=False, low_io=False))
            compat = runtime.lower_process_priority(low_io=True)
            self.assertTrue(compat["cpu_priority_lowered"])
            self.assertTrue(compat["io_priority_lowered"])

        self.assertEqual(cpu_calls, [(42, 0x4000), (42, 0x20), (42, 0x4000)])
        self.assertEqual(
            [(cls, val) for _, cls, val, _ in io_calls],
            [(33, 1), (33, 2), (33, 1)],
        )

        with patch.object(sys, "platform", "linux"):
            self.assertFalse(runtime.set_process_priority(low=True, low_io=True))

    async def test_library_job_dynamic_max_chunk_and_custom_chunk(self) -> None:
        active_model = "wd-eva02-large-v3"
        cid = _insert_creator(self.db_feed, "src_feed", "a1_u")
        total_works = MAX_MODE_CHUNK_SIZE + DEFAULT_CHUNK_SIZE + 5
        conn = self.db_feed._get_conn()
        for i in range(total_works):
            cur = conn.execute(
                "INSERT INTO works (source, work_id, creator_id, media_count, cover_rel_path, extra_metadata_json, trashed_at) "
                "VALUES (?, ?, ?, 1, ?, '{}', 0)",
                ("src_feed", f"a1_w{i}", cid, f"a1/{i}.jpg"),
            )
            wid = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO media_files (work_id, media_index, rel_path, media_type) VALUES (?, 0, ?, 'image')",
                (wid, f"a1/{i}.jpg"),
            )
        conn.commit()

        cfg: dict[str, Any] = {"ai_tagging": {"active_wd_model": active_model, "pacing_mode": "max"}}
        chunk_sizes: list[int] = []
        seen_wids: list[int] = []

        async def _dynamic_runner(*, options: TaggingJobOptions, **kwargs: Any) -> PipelineResult:
            _ = kwargs
            wids = list(options.work_ids or [])
            chunk_sizes.append(len(wids))
            seen_wids.extend(wids)
            if len(chunk_sizes) == 1:
                cfg["ai_tagging"]["pacing_mode"] = "eco"
            return PipelineResult(
                source=options.source,
                total_works=len(wids),
                processed_works=len(wids),
                total_media=len(wids),
                processed_media=len(wids),
                updated_work_ids=wids,
            )

        mgr = AiLibraryTaggingManager(
            hub=self.hub,
            worker_client=SimpleNamespace(),
            settings_provider=lambda: cfg,
            pipeline_runner=_dynamic_runner,
        )
        mgr.start_library_job()
        assert mgr._task is not None
        await mgr._task
        self.assertEqual(chunk_sizes, [MAX_MODE_CHUNK_SIZE, DEFAULT_CHUNK_SIZE, 5])
        self.assertEqual(len(seen_wids), total_works)
        self.assertEqual(len(set(seen_wids)), total_works)
        await mgr.shutdown()

        # 显式传入 chunk_size=1 时即便处于 max 档也锁定为 1
        cfg["ai_tagging"]["pacing_mode"] = "max"
        custom_sizes: list[int] = []

        async def _custom_runner(*, options: TaggingJobOptions, **kwargs: Any) -> PipelineResult:
            _ = kwargs
            wids = list(options.work_ids or [])
            custom_sizes.append(len(wids))
            return PipelineResult(source=options.source, updated_work_ids=wids)

        mgr_custom = AiLibraryTaggingManager(
            hub=self.hub,
            worker_client=SimpleNamespace(),
            settings_provider=lambda: cfg,
            pipeline_runner=_custom_runner,
            chunk_size=1,
        )
        mgr_custom.start_library_job()
        assert mgr_custom._task is not None
        await mgr_custom._task
        self.assertEqual(custom_sizes, [1] * total_works)
        await mgr_custom.shutdown()

    def test_worker_command_intake_fast_lane_prefetch_and_close(self) -> None:
        in_q: "queue.Queue[str]" = queue.Queue()
        out_buf = io.StringIO()
        out_event = threading.Event()
        prefetch_events: list[Any] = []
        closed_handles: list[Any] = []
        fast_calls: list[tuple[str, dict[str, Any]]] = []
        shutdown_called = threading.Event()

        class _PipeIn:
            def readline(self) -> str:
                return in_q.get()

        class _PipeOut:
            def write(self, data: str) -> int:
                res = out_buf.write(data)
                if '"id":"p1"' in data:
                    out_event.set()
                return res

            def flush(self) -> None:
                pass

        class _FakePrefetch:
            def __init__(self, req_id: Any) -> None:
                self.req_id = req_id
                self.closed = False

            def close(self) -> None:
                self.closed = True
                closed_handles.append(self.req_id)

        def _on_fast(cmd: str, params: dict[str, Any]) -> dict[str, Any]:
            fast_calls.append((cmd, params))
            return {"pacing_mode": params.get("pacing_mode", "balanced")}

        def _start_prefetch(req: dict[str, Any]) -> _FakePrefetch:
            rid = req.get("id")
            prefetch_events.append(rid)
            return _FakePrefetch(rid)

        intake = WorkerCommandIntake(
            _PipeIn(),  # type: ignore[arg-type]
            _PipeOut(),  # type: ignore[arg-type]
            on_fast_cmd=_on_fast,
            prefetch_starter=_start_prefetch,
            on_shutdown=shutdown_called.set,
        )
        intake.start()
        try:
            # 模拟主推理线程完全未从队列取项（阻塞在 GPU 前向）
            in_q.put(json.dumps({"id": "b1", "cmd": "run_batch_tagger", "params": {"model_id": "m"}}) + "\n")
            in_q.put(json.dumps({"id": "b2", "cmd": "run_batch_tagger", "params": {"model_id": "m"}}) + "\n")
            in_q.put(json.dumps({"id": "p1", "cmd": "set_pacing", "params": {"pacing_mode": "max"}}) + "\n")

            self.assertTrue(out_event.wait(timeout=2.0), "set_pacing 快车道应在主线程阻塞期间立即响应")
            resp_lines = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
            self.assertEqual(resp_lines, [{"id": "p1", "ok": True, "result": {"pacing_mode": "max"}}])
            self.assertEqual(fast_calls, [("set_pacing", {"pacing_mode": "max"})])
            self.assertEqual(prefetch_events, ["b1", "b2"])

            # 消费第一条，保留第二条未消费
            item1 = intake.get(timeout=1.0)
            self.assertIsInstance(item1, QueuedCommand)
            assert item1 is not None
            self.assertEqual(item1.req["id"], "b1")  # type: ignore[index]
            self.assertIsNotNone(item1.prefetched)
            self.assertEqual(item1.prefetched.req_id, "b1")

            # 发送 shutdown，验证回调触发且不再启动新的预取
            in_q.put(json.dumps({"id": "s1", "cmd": "shutdown", "params": {}}) + "\n")
            self.assertTrue(shutdown_called.wait(timeout=2.0))
            in_q.put("")  # EOF
            intake.close(join_timeout=1.0)
            # 未消费的 b2 预取句柄必须已被 close() 自动清理
            self.assertEqual(closed_handles, ["b2"])
        finally:
            in_q.put("")
            intake.close(join_timeout=1.0)

    async def test_async_stdout_dispatcher_routing_and_error_close(self) -> None:
        # 1. 乱序多深度响应路由
        reader = asyncio.StreamReader()
        loop = asyncio.get_running_loop()
        f1 = loop.create_future()
        f2 = loop.create_future()
        pending: dict[Any, asyncio.Future[dict[str, Any]]] = {"r1": f1, "r2": f2}
        fatals: list[Exception] = []
        disp = AsyncStdoutDispatcher(reader, pending, on_fatal=fatals.append)
        disp.start()
        reader.feed_data((json.dumps({"id": "r2", "ok": True, "result": {"v": 2}}) + "\n").encode("utf-8"))
        reader.feed_data((json.dumps({"id": "r1", "ok": True, "result": {"v": 1}}) + "\n").encode("utf-8"))
        res2 = await asyncio.wait_for(f2, timeout=1.0)
        res1 = await asyncio.wait_for(f1, timeout=1.0)
        self.assertEqual(res1["result"]["v"], 1)
        self.assertEqual(res2["result"]["v"], 2)
        self.assertEqual(pending, {})
        self.assertEqual(fatals, [])
        await disp.stop()

        # 2. 四类异常帧/EOF 均收口全部 pending futures 并只触发一次 on_fatal
        cases = [
            ("eof", b""),
            ("bad_json", b"{not-json}\n"),
            ("missing_id", b'{"ok":true,"result":{}}\n'),
            ("unknown_id", b'{"id":"ghost","ok":true,"result":{}}\n'),
        ]
        for label, payload in cases:
            r = asyncio.StreamReader()
            p: dict[Any, asyncio.Future[dict[str, Any]]] = {
                "a": loop.create_future(),
                "b": loop.create_future(),
            }
            seen_fatals: list[Exception] = []
            d = AsyncStdoutDispatcher(r, p, on_fatal=seen_fatals.append)
            d.start()
            if payload:
                r.feed_data(payload)
            else:
                r.feed_eof()
            fa, fb = list(p.values())
            with self.assertRaises(RuntimeError, msg=f"case={label}"):
                await asyncio.wait_for(fa, timeout=1.0)
            with self.assertRaises(RuntimeError, msg=f"case={label}"):
                await asyncio.wait_for(fb, timeout=1.0)
            self.assertEqual(p, {}, msg=f"pending should be cleared for {label}")
            self.assertEqual(len(seen_fatals), 1, msg=f"on_fatal count for {label}")
            await d.stop()


if __name__ == "__main__":
    unittest.main()
