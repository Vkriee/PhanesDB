"""文件夹打标流水线、多页聚合、取消断点续跑、阈值异步 FTS 刷新与任务调度器验收测试。"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import textwrap
import time
import unittest
from typing import Any
from unittest import mock

from PIL import Image

from core.db import MediaDatabase
from core.db.ai_tag_ops import upsert_media_ai_batch
from core.db.capabilities import SourceCapabilities
from core.tagger.job_manager import AiTaggingConflictError, AiTaggingJobManager
from core.tagger.pipeline import (
    MAX_WORK_TAGS_STORED,
    TaggingJobOptions,
    run_folder_tagging_pipeline,
    select_work_media_for_tagging,
)
from core.tagger.threshold_refresh import ThresholdFtsRefresher
from core.tagger.worker_client import TaggerWorkerClient


def _seed_folder_works(
    db: MediaDatabase,
    lib_root: str,
    *,
    source: str = "demo",
    creator_handle: str = "artist_a",
    work_specs: list[tuple[str, int]],
) -> tuple[int, list[int], dict[int, list[int]]]:
    """创建真实测试图片与 DB 记录，返回 (creator_id, work_ids, work_id -> media_ids)。"""
    ts = int(time.time())
    work_ids: list[int] = []
    media_map: dict[int, list[int]] = {}
    folder_dir = os.path.join(lib_root, creator_handle)
    os.makedirs(folder_dir, exist_ok=True)

    with db._write_lock:
        conn = db._get_conn()
        cur = conn.execute(
            "INSERT INTO creators (source, handle, display_name, folder_rel_path, updated_at) VALUES (?, ?, ?, ?, ?)",
            (source, creator_handle, creator_handle, creator_handle, ts),
        )
        creator_id = int(cur.lastrowid)
        for ext_id, page_count in work_specs:
            cover_rel = f"{creator_handle}/{ext_id}_0.jpg"
            wcur = conn.execute(
                "INSERT INTO works (source, creator_id, work_id, title, content_text, published_at, crawled_at, "
                "media_count, cover_rel_path, tags_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (source, creator_id, ext_id, f"Title {ext_id}", "", ts, ts, page_count, cover_rel, "[]"),
            )
            wid = int(wcur.lastrowid)
            work_ids.append(wid)
            mids: list[int] = []
            for p_idx in range(page_count):
                rel = f"{creator_handle}/{ext_id}_{p_idx}.jpg"
                Image.new("RGB", (64, 64), color=(50 + p_idx * 10, 100, 150)).save(os.path.join(lib_root, rel))
                mcur = conn.execute(
                    "INSERT INTO media_files (work_id, media_index, rel_path, media_type, width, height) "
                    "VALUES (?, ?, ?, 'image', 64, 64)",
                    (wid, p_idx, rel),
                )
                mids.append(int(mcur.lastrowid))
            media_map[wid] = mids
        conn.commit()
    return creator_id, work_ids, media_map


class _MockWorkerClient:
    """可控离线假 Worker 客户端，支持按批次钩子触发取消、软删或统计调用次数。"""

    def __init__(
        self,
        *,
        tag_count: int = 5,
        on_after_tagger_batch=None,
        rating_by_media: dict[int, dict[str, float]] | None = None,
    ) -> None:
        self.tag_count = tag_count
        self.on_after_tagger_batch = on_after_tagger_batch
        self.rating_by_media = dict(rating_by_media or {})
        self.tagger_calls: list[list[int]] = []
        self.tagger_kwargs: list[dict[str, Any]] = []
        self.face_calls: list[list[int]] = []
        self.ui_busy_calls = 0

    def notify_ui_busy_nowait(self, duration_s: float | None = None) -> None:
        self.ui_busy_calls += 1

    async def run_batch_tagger(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
        mids = [int(it["media_id"]) for it in items]
        self.tagger_calls.append(mids)
        self.tagger_kwargs.append(dict(kwargs))
        results = []
        for mid in mids:
            tags = [
                {
                    "name": f"t_{i:03d}",
                    "namespace": "character" if i == 0 else "general",
                    "score": round(max(0.36, 0.99 - i * 0.008), 4),
                }
                for i in range(self.tag_count)
            ]
            rprobs = self.rating_by_media.get(
                mid, {"general": 0.90, "sensitive": 0.06, "questionable": 0.02, "explicit": 0.02}
            )
            results.append({"media_id": mid, "ok": True, "slice_count": 1, "tags": tags, "rating_probs": rprobs})
        if self.on_after_tagger_batch is not None:
            self.on_after_tagger_batch(len(self.tagger_calls), mids)
        return {"model_id": model_id, "results": results, "pacing_ms": 0.0}

    async def run_batch_face(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
        mids = [int(it["media_id"]) for it in items]
        self.face_calls.append(mids)
        results = []
        for mid in mids:
            results.append({
                "media_id": mid,
                "ok": True,
                "faces": [
                    {"face_index": 0, "bbox": [1.0, 2.0, 30.0, 40.0], "score": 0.96}
                ],
            })
        return {"model_id": model_id, "results": results, "pacing_ms": 0.0}


class TestFolderTaggingPipelineAndManager(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = os.path.join(self.tmpdir.name, "plugins", "demo", "data")
        self.lib_root = os.path.join(self.tmpdir.name, "library")
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.lib_root, exist_ok=True)
        self.db_path = os.path.join(self.data_dir, "demo.db")
        self.db = MediaDatabase(self.db_path, library_root=self.lib_root)

    def tearDown(self) -> None:
        self.db.close_all()
        self.tmpdir.cleanup()

    def test_options_rejects_unscoped_full_library(self) -> None:
        with self.assertRaises(ValueError):
            TaggingJobOptions(source="", creator_id=1)
        with self.assertRaises(ValueError):
            TaggingJobOptions(source="demo", creator_id=0)
        with self.assertRaises(ValueError):
            TaggingJobOptions(source="demo", creator_id=1, gallery_sampling="invalid")

    def test_pipeline_top60_rating_lock_face_and_trash_guard(self) -> None:
        cid, wids, mmap = _seed_folder_works(
            self.db, self.lib_root, work_specs=[("w1", 2), ("w2", 1), ("w3", 1)]
        )
        # 锁定 w2 分级，验证不被 AI 覆盖
        self.db.set_work_rating_locked(wids[1], "all_ages", locked=True)

        # w3 在批打标落库前被移入回收站，验证二次校验拦截
        def _trash_w3_after_tagger(_call_no: int, _mids: list[int]) -> None:
            with self.db._write_lock:
                conn = self.db._get_conn()
                conn.execute("UPDATE works SET trashed_at = ? WHERE id = ?", (int(time.time()), wids[2]))
                conn.commit()

        worker = _MockWorkerClient(
            tag_count=75,  # 超过 60 条上限，验证严格按 score 降序截断为 60
            on_after_tagger_batch=_trash_w3_after_tagger,
            rating_by_media={
                mmap[wids[0]][0]: {"general": 0.92, "sensitive": 0.05, "questionable": 0.02, "explicit": 0.01},
                mmap[wids[0]][1]: {"general": 0.01, "sensitive": 0.02, "questionable": 0.05, "explicit": 0.92},
                mmap[wids[1]][0]: {"general": 0.01, "sensitive": 0.02, "questionable": 0.05, "explicit": 0.92},
            },
        )
        opts = TaggingJobOptions(
            source="demo",
            creator_id=cid,
            enable_face_extract=True,
            gallery_sampling="all_images",
            batch_size=8,
        )
        res = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker,  # type: ignore[arg-type]
                options=opts,
                ai_settings={
                    "active_wd_model": "wd-eva02-large-v3",
                    "active_face_model": "buffalo_l",
                },
            )
        )
        self.assertFalse(res.cancelled)
        self.assertEqual(res.updated_work_ids, [wids[0], wids[1]])

        conn = self.db._get_conn()
        # 1. w1 多页聚合严格截断 60 条且 hit_pages = 2
        w1_tags = conn.execute(
            "SELECT tag_name, score, hit_pages FROM ai_work_tags WHERE work_id = ? ORDER BY score DESC",
            (wids[0],),
        ).fetchall()
        self.assertEqual(len(w1_tags), MAX_WORK_TAGS_STORED)
        self.assertEqual(int(w1_tags[0]["hit_pages"]), 2)
        self.assertGreaterEqual(float(w1_tags[0]["score"]), float(w1_tags[-1]["score"]))

        # 2. w1 取最严 r18；w2 受 rating_locked 保护保持 all_ages
        s1 = conn.execute("SELECT rating_level, face_count FROM work_ai_summary WHERE work_id = ?", (wids[0],)).fetchone()
        s2 = conn.execute("SELECT rating_level, rating_locked FROM work_ai_summary WHERE work_id = ?", (wids[1],)).fetchone()
        self.assertEqual(s1["rating_level"], "r18")
        self.assertEqual(int(s1["face_count"]), 2)
        self.assertEqual(s2["rating_level"], "all_ages")
        self.assertEqual(int(s2["rating_locked"]), 1)

        # 3. w3 已移入回收站，无 ai 状态写入
        w3_cnt = conn.execute("SELECT COUNT(*) FROM media_ai_state WHERE work_id = ?", (wids[2],)).fetchone()[0]
        self.assertEqual(w3_cnt, 0)

    def test_cancel_midway_commits_completed_batches_and_resumes_from_checkpoint(self) -> None:
        cid, wids, _mmap = _seed_folder_works(
            self.db, self.lib_root, work_specs=[(f"w{i}", 1) for i in range(6)]
        )
        cancel_ev = asyncio.Event()

        def _cancel_after_batch1(call_no: int, _mids: list[int]) -> None:
            if call_no == 1:
                cancel_ev.set()

        worker1 = _MockWorkerClient(on_after_tagger_batch=_cancel_after_batch1)
        opts = TaggingJobOptions(source="demo", creator_id=cid, batch_size=2)
        cfg = {"active_wd_model": "wd-eva02-large-v3"}

        res1 = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker1,  # type: ignore[arg-type]
                options=opts,
                ai_settings=cfg,
                cancel_event=cancel_ev,
            )
        )
        self.assertTrue(res1.cancelled)
        self.assertEqual(res1.processed_media, 2)
        self.assertEqual(res1.updated_work_ids, wids[:2])

        # 第二次运行（无 force_recompute）：自动跳过前 2 条，仅补齐剩余 4 条
        worker2 = _MockWorkerClient()
        res2 = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker2,  # type: ignore[arg-type]
                options=opts,
                ai_settings=cfg,
            )
        )
        self.assertFalse(res2.cancelled)
        self.assertEqual(res2.skipped_media, 2)
        self.assertEqual(res2.processed_media, 4)
        self.assertEqual(res2.updated_work_ids, wids[2:])
        self.assertEqual(sum(len(c) for c in worker2.tagger_calls), 4)

    def test_subprocess_crash_mid_pipeline_recovers_and_keeps_checkpoint(self) -> None:
        """真实子进程故障注入：第 2 批首次推理子进程崩溃，自动拉起后保留第 1 批并跑完剩余批。"""
        cid, wids, _mmap = _seed_folder_works(
            self.db, self.lib_root, work_specs=[(f"wc{i}", 1) for i in range(4)]
        )
        flag_path = os.path.join(self.tmpdir.name, "pipe_crash_once.flag")
        stub = os.path.join(self.tmpdir.name, "pipe_worker_stub.py")
        with open(stub, "w", encoding="utf-8") as f:
            f.write(
                textwrap.dedent(
                    """
                    import json, os, sys

                    flag = os.environ["PIPE_CRASH_FLAG"]
                    tagger_batch_count = 0
                    for raw in sys.stdin:
                        line = raw.strip()
                        if not line:
                            continue
                        req = json.loads(line)
                        rid, cmd, p = req["id"], req["cmd"], req.get("params") or {}
                        if cmd == "run_batch_tagger":
                            tagger_batch_count += 1
                            if tagger_batch_count == 2 and not os.path.exists(flag):
                                with open(flag, "w") as fp:
                                    fp.write("boom")
                                os._exit(139)
                            res = {
                                "model_id": p["model_id"],
                                "results": [
                                    {"media_id": int(it["media_id"]), "ok": True, "slice_count": 1,
                                     "tags": [{"name": "ok_tag", "namespace": "general", "score": 0.9}],
                                     "rating_probs": {"general": 0.95, "sensitive": 0.03, "questionable": 0.01, "explicit": 0.01}}
                                    for it in p["items"]
                                ],
                                "pacing_ms": 0.0,
                            }
                        elif cmd == "shutdown":
                            sys.stdout.write(json.dumps({"id": rid, "ok": True, "result": {"shutdown": True}}) + "\\n")
                            sys.stdout.flush()
                            break
                        else:
                            res = {"status": "ok", "pid": os.getpid()}
                        sys.stdout.write(json.dumps({"id": rid, "ok": True, "result": res}) + "\\n")
                        sys.stdout.flush()
                    """
                ).strip()
            )

        async def _run() -> None:
            client = TaggerWorkerClient(
                python_executable=sys.executable,
                worker_args=["-u", stub],
                extra_env={"PIPE_CRASH_FLAG": flag_path},
                idle_timeout_s=0,
            )
            try:
                res = await run_folder_tagging_pipeline(
                    db=self.db,
                    worker_client=client,
                    options=TaggingJobOptions(source="demo", creator_id=cid, batch_size=2),
                    ai_settings={"active_wd_model": "wd-eva02-large-v3"},
                )
                self.assertFalse(res.cancelled)
                self.assertEqual(res.updated_work_ids, wids)
                self.assertEqual(client.restart_count, 1)
                self.assertTrue(os.path.isfile(flag_path))
            finally:
                await client.close()
                self.assertFalse(client.is_running)

        asyncio.run(_run())

    def test_threshold_fts_refresher_latest_wins(self) -> None:
        _cid, wids, mmap = _seed_folder_works(self.db, self.lib_root, work_specs=[("th1", 1), ("th2", 1)])
        upsert_media_ai_batch(
            self.db,
            [
                {"media_id": mmap[wids[0]][0], "work_id": wids[0], "wd_done": 1, "wd_model": "wd-eva02-large-v3"},
                {"media_id": mmap[wids[1]][0], "work_id": wids[1], "wd_done": 1, "wd_model": "wd-eva02-large-v3"},
            ],
            work_tags=[
                {"work_id": wids[0], "tag_name": "sky", "namespace": "general", "score": 0.50},
                {"work_id": wids[1], "tag_name": "sea", "namespace": "general", "score": 0.60},
            ],
        )

        async def _test_refresher() -> None:
            refresher = ThresholdFtsRefresher(chunk_size=1, pause_ms=10.0)
            t_old = refresher.schedule_refresh({"demo": self.db}, {"general": 0.45, "character": 0.85})
            t_new = refresher.schedule_refresh({"demo": self.db}, {"general": 0.55, "character": 0.90})
            old_cancelled = False
            try:
                res_old = await t_old
                old_cancelled = bool(res_old.get("cancelled"))
            except asyncio.CancelledError:
                old_cancelled = True
            res_new = await t_new
            self.assertTrue(old_cancelled)
            self.assertFalse(res_new["cancelled"])
            self.assertGreaterEqual(res_new["synced_count"], 2)

        asyncio.run(_test_refresher())

    def test_threshold_fts_refresher_progress_events_and_empty_db(self) -> None:
        async def _run_empty() -> None:
            events: list[dict[str, Any]] = []
            refresher = ThresholdFtsRefresher(chunk_size=1, pause_ms=0.0)
            res = await refresher.schedule_refresh(
                {"demo": self.db},
                {"general": 0.45},
                on_progress=events.append,
            )
            self.assertFalse(res["cancelled"])
            self.assertEqual(res["synced_count"], 0)
            self.assertEqual(
                events,
                [{"status": "done", "done": 0, "total": 0, "synced_total": 0}],
            )

        asyncio.run(_run_empty())

        _cid, wids, mmap = _seed_folder_works(
            self.db, self.lib_root, work_specs=[("pr1", 1), ("pr2", 1), ("pr3", 1)]
        )
        upsert_media_ai_batch(
            self.db,
            [
                {"media_id": mmap[wids[i]][0], "work_id": wids[i], "wd_done": 1, "wd_model": "wd-eva02-large-v3"}
                for i in range(3)
            ],
            work_tags=[
                {"work_id": wids[0], "tag_name": "sky", "namespace": "general", "score": 0.60},
                {"work_id": wids[1], "tag_name": "sea", "namespace": "general", "score": 0.70},
                {"work_id": wids[2], "tag_name": "sun", "namespace": "general", "score": 0.80},
            ],
        )

        async def _run_normal() -> None:
            events: list[dict[str, Any]] = []
            refresher = ThresholdFtsRefresher(chunk_size=1, pause_ms=0.0)
            res = await refresher.schedule_refresh(
                {"demo": self.db},
                {"general": 0.50},
                on_progress=events.append,
            )
            self.assertFalse(res["cancelled"])
            running = [e for e in events if e.get("status") == "running"]
            done_ev = [e for e in events if e.get("status") == "done"]
            self.assertEqual(len(running), 3)
            self.assertEqual([e["done"] for e in running], [1, 2, 3])
            self.assertTrue(all(e["total"] == 3 for e in running))
            self.assertTrue(all(e["synced_total"] == e["done"] for e in running))
            self.assertTrue(all(e["source"] == "demo" and e["total_source"] == 3 for e in running))
            self.assertEqual(len(done_ev), 1)
            self.assertEqual(done_ev[0], {"status": "done", "done": 3, "total": 3, "synced_total": 3})
            self.assertIs(events[-1], done_ev[0])

        asyncio.run(_run_normal())

    def test_threshold_fts_refresher_fault_injection_cancel_and_callback_error(self) -> None:
        _cid, wids, mmap = _seed_folder_works(
            self.db, self.lib_root, work_specs=[("fi1", 1), ("fi2", 1)]
        )
        upsert_media_ai_batch(
            self.db,
            [
                {"media_id": mmap[wids[0]][0], "work_id": wids[0], "wd_done": 1, "wd_model": "wd-eva02-large-v3"},
                {"media_id": mmap[wids[1]][0], "work_id": wids[1], "wd_done": 1, "wd_model": "wd-eva02-large-v3"},
            ],
            work_tags=[
                {"work_id": wids[0], "tag_name": "sky", "namespace": "general", "score": 0.60},
                {"work_id": wids[1], "tag_name": "sea", "namespace": "general", "score": 0.70},
            ],
        )

        # 故障注入 1：latest-wins 取消旧任务时，旧任务不得发出过期的 status="done"
        async def _run_cancel() -> None:
            old_events: list[dict[str, Any]] = []
            new_events: list[dict[str, Any]] = []
            refresher = ThresholdFtsRefresher(chunk_size=1, pause_ms=30.0)
            t_old = refresher.schedule_refresh(
                {"demo": self.db}, {"general": 0.40}, on_progress=old_events.append
            )
            await asyncio.sleep(0.005)
            t_new = refresher.schedule_refresh(
                {"demo": self.db}, {"general": 0.50}, on_progress=new_events.append
            )
            try:
                res_old = await t_old
                self.assertTrue(res_old["cancelled"])
            except asyncio.CancelledError:
                pass
            res_new = await t_new
            self.assertFalse(res_new["cancelled"])
            self.assertFalse(any(e.get("status") == "done" for e in old_events))
            self.assertEqual([e for e in new_events if e.get("status") == "done"][-1]["done"], 2)

        asyncio.run(_run_cancel())

        # 故障注入 2：on_progress 回调抛 RuntimeError 时不中断 FTS 刷新
        async def _run_cb_error() -> None:
            calls = 0

            def _boom(_payload: dict[str, Any]) -> None:
                nonlocal calls
                calls += 1
                raise RuntimeError("injected progress callback failure")

            refresher = ThresholdFtsRefresher(chunk_size=1, pause_ms=0.0)
            res = await refresher.schedule_refresh(
                {"demo": self.db}, {"general": 0.50}, on_progress=_boom
            )
            self.assertFalse(res["cancelled"])
            self.assertEqual(res["synced_count"], 2)
            self.assertEqual(calls, 3)  # 2 running + 1 done

        asyncio.run(_run_cb_error())

    def test_job_manager_conflict_409_ws_throttling_and_restore(self) -> None:
        cid, wids, _mmap = _seed_folder_works(self.db, self.lib_root, work_specs=[(f"jm{i}", 1) for i in range(6)])
        events: list[dict[str, Any]] = []

        async def slow_mock_pipeline(
            *, db, worker_client, options, ai_settings, cancel_event, progress_cb
        ):
            from core.tagger.pipeline import PipelineProgress, PipelineResult

            for idx, wid in enumerate(wids, start=1):
                if cancel_event.is_set():
                    return PipelineResult(source=options.source, creator_id=options.creator_id, cancelled=True)
                await asyncio.sleep(0.015)
                progress_cb(PipelineProgress(len(wids), idx, len(wids), idx, 0, 0, [wid]))
            return PipelineResult(
                source=options.source,
                creator_id=options.creator_id,
                total_works=len(wids),
                processed_works=len(wids),
                total_media=len(wids),
                processed_media=len(wids),
                updated_work_ids=list(wids),
            )

        async def _scenario() -> None:
            mgr = AiTaggingJobManager(
                db_provider=lambda s: self.db,
                worker_client=_MockWorkerClient(),  # type: ignore[arg-type]
                broadcast_cb=lambda ev: events.append(ev),
                settings_provider=lambda: {"ai_tagging": {"active_wd_model": "wd-eva02-large-v3"}},
                pipeline_runner=slow_mock_pipeline,
                ws_throttle_s=0.12,
                max_history=3,
            )
            opts = TaggingJobOptions(source="demo", creator_id=cid)
            st = mgr.start_job(opts)
            self.assertEqual(st.source, "demo")

            # 同文件夹并发重复触发 -> 409 Conflict 并携带在途 job_id
            with self.assertRaises(AiTaggingConflictError) as ctx:
                mgr.start_job(opts)
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertEqual(ctx.exception.active_job_id, st.job_id)

            # 前端切走切回 restore() 能恢复在途任务
            restored = mgr.restore(source="demo", creator_id=cid)
            self.assertEqual(len(restored["active_jobs"]), 1)
            self.assertEqual(restored["active_jobs"][0]["job_id"], st.job_id)

            done_state = await mgr.wait_job(st.job_id, timeout=5.0)
            self.assertIsNotNone(done_state)
            self.assertEqual(done_state.status, "completed")

            # 验证 WS 节流合并：6 批次高频回调合并为远少于 6 次的 progress/work_tags_updated，且 6 个 work_id 无遗漏
            prog_events = [e for e in events if e["type"] == "ai_tag_progress"]
            upd_events = [e for e in events if e["type"] == "work_tags_updated"]
            done_events = [e for e in events if e["type"] == "ai_tag_done"]
            self.assertEqual(len(done_events), 1)
            self.assertLess(len(prog_events), len(wids))
            merged_wids = sorted({w for e in upd_events for w in e["data"]["work_ids"]})
            self.assertEqual(merged_wids, sorted(wids))

            # 验证 LRU 历史淘汰（max_history=3）
            for _ in range(4):
                s_i = mgr.start_job(opts)
                await mgr.wait_job(s_i.job_id, timeout=5.0)
            self.assertEqual(len(mgr.list_jobs()), 3)

        asyncio.run(_scenario())

    def test_p1_atomic_upgrade_rollback_preserves_old_media_tags(self) -> None:
        """故障注入：换模型清理旧 ai_media_tags 与写入在同一事务内，若异常回滚，旧模型页标签完好无损。"""
        _cid, wids, mmap = _seed_folder_works(self.db, self.lib_root, work_specs=[("atomic_up", 2)])
        wid = wids[0]
        m1, m2 = mmap[wid][0], mmap[wid][1]

        upsert_media_ai_batch(
            self.db,
            [
                {
                    "media_id": m1,
                    "work_id": wid,
                    "wd_done": 1,
                    "wd_model": "old-wd-model",
                    "tag_source": "wd14",
                    "media_tags": [{"tag_name": "old_tag", "score": 0.9}],
                }
            ],
        )
        with (
            mock.patch("core.db.ai_tag_ops._refresh_work_summaries", side_effect=RuntimeError("injected tx failure")),
            self.assertRaises(RuntimeError),
        ):
            upsert_media_ai_batch(
                self.db,
                [
                    {
                        "media_id": m2,
                        "work_id": wid,
                        "wd_done": 1,
                        "wd_model": "new-wd-model",
                        "tag_source": "wd14",
                        "media_tags": [{"tag_name": "new_tag", "score": 0.9}],
                    }
                ],
                prune_stale_media_tags=([wid], "new-wd-model"),
            )
        conn = self.db._get_conn()
        old_cnt = conn.execute(
            "SELECT COUNT(*) FROM ai_media_tags WHERE media_id = ? AND tag_name = 'old_tag'", (m1,)
        ).fetchone()[0]
        self.assertEqual(old_cnt, 1, msg="事务回滚后旧模型 ai_media_tags 不得被提前删除")

    def test_scheme_a_gallery_sampling_boundaries(self) -> None:
        # 1. 空输入
        self.assertEqual(select_work_media_for_tagging([], is_gallery=True), [])
        self.assertEqual(select_work_media_for_tagging([], is_gallery=False), [])

        # 2. 图集（work_as_folder=True）方案 A 边界：4 / 6 / 10 / 30 / 60 / 61 / 100
        for n, expected_len in ((4, 4), (6, 6), (10, 6), (30, 6), (60, 6), (61, 8), (100, 8)):
            rows = [{"idx": i} for i in range(n)]
            picked = select_work_media_for_tagging(rows, is_gallery=True, gallery_sampling="sample_k", sample_k=None)
            idxs = [r["idx"] for r in picked]
            self.assertEqual(len(idxs), expected_len, msg=f"n={n} 抽样数量不符合方案 A")
            self.assertEqual(idxs[0], 0, msg=f"n={n} 必须保留封面 idx=0")
            if n > 6:
                excluded = {1, 2, n - 2, n - 1}
                self.assertTrue(excluded.isdisjoint(idxs), msg=f"n={n} 不得入选前2/后2页: {idxs}")
            self.assertEqual(idxs, sorted(set(idxs)), msg=f"n={n} 应严格升序且无重复")

        # 3. 图集显式模式与 sample_k=1 边界
        rows10 = [{"idx": i} for i in range(10)]
        self.assertEqual(
            [r["idx"] for r in select_work_media_for_tagging(rows10, is_gallery=True, gallery_sampling="cover_only")],
            [0],
        )
        self.assertEqual(
            len(select_work_media_for_tagging(rows10, is_gallery=True, gallery_sampling="all_images")),
            10,
        )
        picked_k1 = select_work_media_for_tagging(rows10, is_gallery=True, gallery_sampling="sample_k", sample_k=1)
        self.assertEqual(len(picked_k1), 2)
        self.assertEqual(picked_k1[0]["idx"], 0)
        self.assertTrue(3 <= picked_k1[1]["idx"] <= 7)

        # 4. 非图集（work_as_folder=False）始终返回全部图片
        for mode in ("sample_k", "cover_only", "all_images"):
            picked_ng = select_work_media_for_tagging(rows10, is_gallery=False, gallery_sampling=mode)
            self.assertEqual([r["idx"] for r in picked_ng], list(range(10)))

    def test_non_gallery_tags_all_8_images_and_stores_separately(self) -> None:
        self.db.set_capabilities(SourceCapabilities(work_as_folder=False))
        cid, wids, mmap = _seed_folder_works(self.db, self.lib_root, work_specs=[("ng8", 8)])
        wid = wids[0]
        mids_expected = mmap[wid]

        class _DistinctTagWorker:
            def __init__(self) -> None:
                self.calls: list[list[int]] = []

            async def run_batch_tagger(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
                mids = [int(it["media_id"]) for it in items]
                self.calls.append(mids)
                results = [
                    {
                        "media_id": mid,
                        "ok": True,
                        "slice_count": 1,
                        "tags": [
                            {"name": f"unique_m{mid}", "namespace": "general", "score": 0.91},
                            {"name": "shared_tag", "namespace": "general", "score": 0.5 + (idx * 0.05)},
                            {"name": "SHARED_TAG", "namespace": "general", "score": 0.4 + (idx * 0.05)},
                        ],
                        "rating_probs": {"general": 0.95, "sensitive": 0.03, "questionable": 0.01, "explicit": 0.01},
                    }
                    for idx, mid in enumerate(mids)
                ]
                return {"model_id": model_id, "results": results, "pacing_ms": 0.0}

        worker = _DistinctTagWorker()
        res = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker,  # type: ignore[arg-type]
                options=TaggingJobOptions(source="demo", creator_id=cid, gallery_sampling="sample_k"),
                ai_settings={"active_wd_model": "wd-eva02-large-v3"},
            )
        )
        self.assertEqual(res.processed_media, 8)
        self.assertEqual(sorted(m for c in worker.calls for m in c), sorted(mids_expected))

        conn = self.db._get_conn()
        for mid in mids_expected:
            rows = conn.execute(
                "SELECT tag_name, score FROM ai_media_tags WHERE media_id = ? ORDER BY tag_name ASC", (mid,)
            ).fetchall()
            names = [r["tag_name"] for r in rows]
            self.assertEqual(names, ["shared_tag", f"unique_m{mid}"], msg=f"media {mid} 应独立存储且大小写去重")

        shared_wt = conn.execute(
            "SELECT hit_pages FROM ai_work_tags WHERE work_id = ? AND LOWER(tag_name) = 'shared_tag'", (wid,)
        ).fetchone()
        self.assertEqual(int(shared_wt["hit_pages"]), 8)

    def test_creator_none_work_ids_and_max_pacing_batching(self) -> None:
        # 两个不同 creator 的作品共 30 张图，验证 creator_id=None + work_ids 子集与 max 档 batch_size=24
        self.db.set_capabilities(SourceCapabilities(work_as_folder=False))
        self.db.source = "demo"  # type: ignore[attr-defined]
        _cid1, wids1, _m1 = _seed_folder_works(
            self.db, self.lib_root, creator_handle="artist_1", work_specs=[(f"a{i}", 1) for i in range(15)]
        )
        _cid2, wids2, _m2 = _seed_folder_works(
            self.db, self.lib_root, creator_handle="artist_2", work_specs=[(f"b{i}", 1) for i in range(15)]
        )
        target_wids = wids1 + wids2[:12]  # 共 27 个作品 -> max 档 batch_size=32 一次提交
        worker = _MockWorkerClient(tag_count=2)
        opts = TaggingJobOptions(source="", creator_id=None, work_ids=target_wids)
        res = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker,  # type: ignore[arg-type]
                options=opts,
                ai_settings={"active_wd_model": "wd-eva02-large-v3", "pacing_mode": "max", "allow_live_pacing_switch": True},
            )
        )
        self.assertFalse(res.cancelled)
        self.assertEqual(res.source, "demo")
        self.assertIsNone(res.creator_id)
        self.assertEqual(res.updated_work_ids, sorted(target_wids))
        self.assertEqual([len(c) for c in worker.tagger_calls], [27])
        for kw in worker.tagger_kwargs:
            self.assertEqual(kw.get("pacing_mode"), "max")
            self.assertEqual(kw.get("gpu_batch_size"), 16)

    def test_non_library_pipeline_forces_balanced_and_lock_pacing_even_when_max(self) -> None:
        """非图库作用域（默认 allow_live_pacing_switch=False）即使传入/全局处于 max，仍强制 balanced + lock_pacing。"""
        self.db.set_capabilities(SourceCapabilities(work_as_folder=False))
        cid, wids, _mmap = _seed_folder_works(
            self.db, self.lib_root, work_specs=[(f"nl{i}", 1) for i in range(10)]
        )

        class _GlobalMaxWorker(_MockWorkerClient):
            def __init__(self) -> None:
                super().__init__(tag_count=2)
                self.pacing_mode = "max"
                self.max_in_flight = 0
                self._in_flight = 0

            async def run_batch_tagger(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
                self._in_flight += 1
                self.max_in_flight = max(self.max_in_flight, self._in_flight)
                try:
                    await asyncio.sleep(0.01)
                    return await super().run_batch_tagger(model_id=model_id, items=items, **kwargs)
                finally:
                    self._in_flight -= 1

        worker = _GlobalMaxWorker()
        res = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker,  # type: ignore[arg-type]
                options=TaggingJobOptions(source="demo", creator_id=cid),
                ai_settings={"active_wd_model": "wd-eva02-large-v3", "pacing_mode": "max"},
            )
        )
        self.assertFalse(res.cancelled)
        self.assertEqual(res.updated_work_ids, sorted(wids))
        self.assertEqual([len(c) for c in worker.tagger_calls], [4, 4, 2])
        for kw in worker.tagger_kwargs:
            self.assertEqual(kw.get("pacing_mode"), "balanced")
            self.assertTrue(kw.get("lock_pacing"))
            self.assertNotIn("gpu_batch_size", kw)

    def test_worker_client_forwards_pacing_mode_and_gpu_batch_size(self) -> None:
        client = TaggerWorkerClient(idle_timeout_s=0)
        captured: list[tuple[str, dict[str, Any]]] = []

        async def _fake_call(cmd: str, params: dict[str, Any] | None = None, **kwargs) -> dict[str, Any]:
            captured.append((cmd, dict(params or {})))
            return {"results": []}

        client.call = _fake_call  # type: ignore[method-assign]
        asyncio.run(
            client.run_batch_tagger(
                model_id="wd-eva02-large-v3",
                items=[{"media_id": 1, "path": "a.jpg"}],
                pacing_mode="max",
                gpu_batch_size=16,
            )
        )
        self.assertEqual(len(captured), 1)
        cmd, payload = captured[0]
        self.assertEqual(cmd, "run_batch_tagger")
        self.assertEqual(payload.get("pacing_mode"), "max")
        self.assertEqual(payload.get("gpu_batch_size"), 16)

    def test_dynamic_hot_switch_max_eco_max_batch_sizes(self) -> None:
        """故障注入 1：2 深度 max 下运行中热切 max -> eco -> max，批大小 32/32 -> 4 -> 32/6 动态生效，零丢图零重复。"""
        self.db.set_capabilities(SourceCapabilities(work_as_folder=False))
        cid, wids, _mmap = _seed_folder_works(
            self.db, self.lib_root, work_specs=[(f"hs{i}", 1) for i in range(106)]
        )

        class _DynamicModeWorker(_MockWorkerClient):
            def __init__(self) -> None:
                super().__init__(tag_count=2)
                self.pacing_mode = "max"

            async def run_batch_tagger(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
                out = await super().run_batch_tagger(model_id=model_id, items=items, **kwargs)
                call_no = len(self.tagger_calls)
                if call_no == 1:
                    self.pacing_mode = "eco"
                elif call_no == 3:
                    self.pacing_mode = "max"
                return out

        worker = _DynamicModeWorker()
        res = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker,  # type: ignore[arg-type]
                options=TaggingJobOptions(source="demo", creator_id=cid),
                ai_settings={"active_wd_model": "wd-eva02-large-v3", "pacing_mode": "max", "allow_live_pacing_switch": True},
            )
        )
        seen_mids = [m for call in worker.tagger_calls for m in call]
        self.assertFalse(res.cancelled)
        self.assertEqual([len(c) for c in worker.tagger_calls], [32, 32, 4, 32, 6])
        self.assertEqual([kw.get("pacing_mode") for kw in worker.tagger_kwargs], ["max", "max", "eco", "max", "max"])
        self.assertEqual(len(seen_mids), 106)
        self.assertEqual(len(set(seen_mids)), 106)
        self.assertEqual(res.updated_work_ids, sorted(wids))

    def test_max_two_depth_pipeline_overlap_and_cancel_cleanup(self) -> None:
        """故障注入 2：max 档启用 2 深度预发，Batch 1 执行期间 Batch 2 已启动；中途取消安全收口零重复落盘。"""
        self.db.set_capabilities(SourceCapabilities(work_as_folder=False))
        cid, wids, _mmap = _seed_folder_works(
            self.db, self.lib_root, work_specs=[(f"m2d{i}", 1) for i in range(6)]
        )

        async def _scenario() -> None:
            b1_started = asyncio.Event()
            b2_started = asyncio.Event()
            b2_cancelled = False
            cancel_ev = asyncio.Event()

            class _TwoDepthWorker(_MockWorkerClient):
                def __init__(self) -> None:
                    super().__init__(tag_count=2)
                    self.pacing_mode = "max"

                async def run_batch_tagger(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
                    nonlocal b2_cancelled
                    idx = len(self.tagger_calls) + 1
                    self.tagger_calls.append([int(it["media_id"]) for it in items])
                    if idx == 1:
                        b1_started.set()
                        await asyncio.wait_for(b2_started.wait(), timeout=2.0)
                        results = [
                            {"media_id": int(it["media_id"]), "ok": True, "slice_count": 1,
                             "tags": [{"name": "ok", "namespace": "general", "score": 0.9}],
                             "rating_probs": {"general": 0.95, "sensitive": 0.03, "questionable": 0.01, "explicit": 0.01}}
                            for it in items
                        ]
                        return {"model_id": model_id, "results": results, "pacing_ms": 0.0}
                    if idx == 2:
                        b2_started.set()
                        try:
                            await asyncio.sleep(5.0)
                        except asyncio.CancelledError:
                            b2_cancelled = True
                            raise
                    return await super().run_batch_tagger(model_id=model_id, items=items, **kwargs)

            orig_upsert = upsert_media_ai_batch

            def _cancel_on_b1_commit(*args, **kwargs):
                ret = orig_upsert(*args, **kwargs)
                cancel_ev.set()
                return ret

            worker = _TwoDepthWorker()
            with mock.patch("core.tagger.pipeline.upsert_media_ai_batch", side_effect=_cancel_on_b1_commit):
                res = await run_folder_tagging_pipeline(
                    db=self.db,
                    worker_client=worker,  # type: ignore[arg-type]
                    options=TaggingJobOptions(source="demo", creator_id=cid, batch_size=2),
                    ai_settings={"active_wd_model": "wd-eva02-large-v3", "pacing_mode": "max", "allow_live_pacing_switch": True},
                    cancel_event=cancel_ev,
                )
            self.assertTrue(b1_started.is_set())
            self.assertTrue(b2_started.is_set())
            self.assertTrue(b2_cancelled)
            self.assertTrue(res.cancelled)
            self.assertEqual(res.updated_work_ids, wids[:2])
            self.assertEqual(res.processed_media, 2)

        asyncio.run(_scenario())

    def test_double_buffer_overlap_cancel_and_db_error_cleanup(self) -> None:
        """故障注入 3：双缓冲跨批重叠期触发取消或 DB/RPC 异常，在途任务安全收口、零重复落盘。"""
        cid, wids, _mmap = _seed_folder_works(
            self.db, self.lib_root, work_specs=[(f"dbuf{i}", 1) for i in range(6)]
        )

        # (a) Batch 2 RPC 在途期间，Batch 1 DB 提交阶段触发 cancel_event -> 安全取消收口且仅 Batch 1 落库
        async def _run_cancel_in_overlap() -> None:
            cancel_ev = asyncio.Event()
            b2_started = asyncio.Event()
            b2_cancelled = False

            class _SlowOverlapWorker(_MockWorkerClient):
                async def run_batch_tagger(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
                    nonlocal b2_cancelled
                    if len(self.tagger_calls) == 1:
                        b2_started.set()
                        self.tagger_calls.append([int(it["media_id"]) for it in items])
                        try:
                            await asyncio.sleep(5.0)
                        except asyncio.CancelledError:
                            b2_cancelled = True
                            raise
                    return await super().run_batch_tagger(model_id=model_id, items=items, **kwargs)

            orig_upsert = upsert_media_ai_batch

            def _cancel_on_commit(*args, **kwargs):
                ret = orig_upsert(*args, **kwargs)
                cancel_ev.set()
                return ret

            worker = _SlowOverlapWorker(tag_count=2)
            with mock.patch("core.tagger.pipeline.upsert_media_ai_batch", side_effect=_cancel_on_commit):
                res = await run_folder_tagging_pipeline(
                    db=self.db,
                    worker_client=worker,  # type: ignore[arg-type]
                    options=TaggingJobOptions(source="demo", creator_id=cid, batch_size=2),
                    ai_settings={"active_wd_model": "wd-eva02-large-v3"},
                    cancel_event=cancel_ev,
                )
            self.assertTrue(b2_started.is_set())
            self.assertTrue(b2_cancelled)
            self.assertTrue(res.cancelled)
            self.assertEqual(res.updated_work_ids, wids[:2])
            self.assertEqual(res.processed_media, 2)

        asyncio.run(_run_cancel_in_overlap())

        # (b) Batch 2 RPC 在途期间，Batch 1 DB 写抛错 -> 原异常透出且在途任务安全取消，无未处理异常
        async def _run_db_error_in_overlap() -> None:
            b2_cancelled = False

            class _SlowOverlapWorker2(_MockWorkerClient):
                async def run_batch_tagger(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
                    nonlocal b2_cancelled
                    if len(self.tagger_calls) == 1:
                        self.tagger_calls.append([int(it["media_id"]) for it in items])
                        try:
                            await asyncio.sleep(5.0)
                        except asyncio.CancelledError:
                            b2_cancelled = True
                            raise
                    return await super().run_batch_tagger(model_id=model_id, items=items, **kwargs)

            worker = _SlowOverlapWorker2(tag_count=2)
            with (
                mock.patch("core.tagger.pipeline.upsert_media_ai_batch", side_effect=RuntimeError("injected db boom")),
                self.assertRaisesRegex(RuntimeError, "injected db boom"),
            ):
                await run_folder_tagging_pipeline(
                    db=self.db,
                    worker_client=worker,  # type: ignore[arg-type]
                    options=TaggingJobOptions(source="demo", creator_id=cid, batch_size=2),
                    ai_settings={"active_wd_model": "wd-eva02-large-v3"},
                )
            self.assertTrue(b2_cancelled)

        asyncio.run(_run_db_error_in_overlap())

        # (c) 预提交的 Batch 2 RPC 抛错 -> 异常正常透出且不重复写入
        async def _run_rpc_error_in_overlap() -> None:
            class _FailBatch2Worker(_MockWorkerClient):
                async def run_batch_tagger(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
                    if len(self.tagger_calls) == 1:
                        self.tagger_calls.append([int(it["media_id"]) for it in items])
                        raise RuntimeError("injected rpc boom")
                    return await super().run_batch_tagger(model_id=model_id, items=items, **kwargs)

            worker = _FailBatch2Worker(tag_count=2)
            with self.assertRaisesRegex(RuntimeError, "injected rpc boom"):
                await run_folder_tagging_pipeline(
                    db=self.db,
                    worker_client=worker,  # type: ignore[arg-type]
                    options=TaggingJobOptions(source="demo", creator_id=cid, batch_size=2),
                    ai_settings={"active_wd_model": "wd-eva02-large-v3"},
                )

        asyncio.run(_run_rpc_error_in_overlap())

    def test_wd_precision_persistence_face_preserve_and_coverage_stats(self) -> None:
        """M2: pipeline 透传 fp16/fp32，纯人脸更新保留 wd_precision，覆盖率按 (model, precision) 精确分组。"""
        from core.db.ai_tag_ops import get_model_coverage_stats

        cid, wids, mmap = _seed_folder_works(
            self.db,
            self.lib_root,
            work_specs=[("pr_w1", 2), ("pr_w2", 1), ("pr_w3", 1), ("pr_trash", 1)],
        )
        m1a, m1b = mmap[wids[0]]
        m2 = mmap[wids[1]][0]
        m3 = mmap[wids[2]][0]
        m_trash = mmap[wids[3]][0]

        class _PrecisionWorker(_MockWorkerClient):
            def __init__(self, prec_map: dict[int, Any]) -> None:
                super().__init__(tag_count=2)
                self.prec_map = prec_map

            async def run_batch_tagger(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
                out = await super().run_batch_tagger(model_id=model_id, items=items, **kwargs)
                for r in out["results"]:
                    mid = int(r["media_id"])
                    if mid in self.prec_map:
                        r["actual_precision"] = self.prec_map[mid]
                return out

        # 1. w1: m1a=FP16(归一fp16), m1b=fp32; w2: 未传(归一fp32); w3: 异常值(归一fp32)
        worker1 = _PrecisionWorker({m1a: "FP16", m1b: "fp32", m3: "bf16"})
        asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker1,  # type: ignore[arg-type]
                options=TaggingJobOptions(source="demo", creator_id=cid, gallery_sampling="all_images", batch_size=8),
                ai_settings={"active_wd_model": "wd-eva02-large-v3"},
            )
        )
        conn = self.db._get_conn()
        precs = {
            int(r["media_id"]): str(r["wd_precision"])
            for r in conn.execute("SELECT media_id, wd_precision FROM media_ai_state").fetchall()
        }
        self.assertEqual(precs[m1a], "fp16")
        self.assertEqual(precs[m1b], "fp32")
        self.assertEqual(precs[m2], "fp32")
        self.assertEqual(precs[m3], "fp32")
        self.assertEqual(precs[m_trash], "fp32")

        # 2. 纯人脸更新（pipeline 与直调 upsert_media_ai_batch）均不得覆盖原 wd_precision='fp16'
        asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=_MockWorkerClient(),  # type: ignore[arg-type]
                options=TaggingJobOptions(
                    source="demo",
                    creator_id=cid,
                    work_ids=[wids[0]],
                    enable_wd14=False,
                    enable_rating=False,
                    enable_face_extract=True,
                ),
                ai_settings={"active_wd_model": "wd-eva02-large-v3", "active_face_model": "buffalo_l"},
            )
        )
        upsert_media_ai_batch(
            self.db,
            [{"media_id": m1a, "work_id": wids[0], "face_done": 1, "face_model": "buffalo_l", "wd_precision": "fp32"}],
        )
        m1a_row = conn.execute("SELECT wd_precision, face_done FROM media_ai_state WHERE media_id = ?", (m1a,)).fetchone()
        self.assertEqual(m1a_row["wd_precision"], "fp16")
        self.assertEqual(int(m1a_row["face_done"]), 1)

        # 3. w3 改用另一模型 wd-swinv2-tagger-v3 + fp32，w_trash 移入回收站后核对覆盖率统计
        upsert_media_ai_batch(
            self.db,
            [{"media_id": m3, "work_id": wids[2], "wd_done": 1, "wd_model": "wd-swinv2-tagger-v3", "wd_precision": ""}],
        )
        with self.db._write_lock:
            conn.execute("UPDATE works SET trashed_at = ? WHERE id = ?", (int(time.time()), wids[3]))
            conn.commit()

        stats = get_model_coverage_stats(self.db)
        self.assertEqual(stats["total_works"], 3)
        self.assertEqual(stats["total_media"], 4)
        self.assertEqual(stats["tagged_works"], 3)
        self.assertEqual(stats["faced_works"], 1)
        self.assertEqual(
            stats["wd_models"],
            {
                "wd-eva02-large-v3": {"works": 2, "media": 3},
                "wd-swinv2-tagger-v3": {"works": 1, "media": 1},
            },
        )
        self.assertEqual(stats["face_models"], {"buffalo_l": {"works": 1, "media": 2}})
        self.assertEqual(
            stats["wd_model_precisions"],
            [
                {"model_id": "wd-eva02-large-v3", "precision": "fp16", "works": 1, "media": 1},
                {"model_id": "wd-eva02-large-v3", "precision": "fp32", "works": 2, "media": 2},
                {"model_id": "wd-swinv2-tagger-v3", "precision": "fp32", "works": 1, "media": 1},
            ],
        )

    def test_album_keeps_all_distinct_ai_tags_over_60_and_all_alias(self) -> None:
        from core.db.ai_tag_purge import purge_ai_tags_by_model

        self.db.set_capabilities(SourceCapabilities(work_as_folder=True))
        cid, wids, mmap = _seed_folder_works(self.db, self.lib_root, work_specs=[("alb_big", 3)])
        wid = wids[0]
        m0, m1, m2 = mmap[wid]

        # "all" 别名归一为 "all_images"
        opts = TaggingJobOptions(source="demo", creator_id=cid, gallery_sampling="all")
        self.assertEqual(opts.gallery_sampling, "all_images")

        # 每页返回 35 个唯一标签，3 页合计 105 个不同 AI 标签（远超旧 60 上限）
        class _PageUniqueWorker:
            async def run_batch_tagger(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
                out = []
                for it in items:
                    mid = int(it["media_id"])
                    out.append({
                        "media_id": mid, "ok": True, "slice_count": 1,
                        "tags": [
                            {"name": f"alb_{mid}_{i:02d}", "namespace": "general", "score": round(0.95 - i * 0.01, 4)}
                            for i in range(35)
                        ],
                        "rating_probs": {"general": 0.02, "sensitive": 0.03, "questionable": 0.05, "explicit": 0.90},
                    })
                return {"model_id": model_id, "results": out, "pacing_ms": 0.0}

        res = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db, worker_client=_PageUniqueWorker(), options=opts,  # type: ignore[arg-type]
                ai_settings={"active_wd_model": "wd-eva02-large-v3"},
            )
        )
        self.assertFalse(res.cancelled)
        conn = self.db._get_conn()
        cnt = conn.execute("SELECT COUNT(*) FROM ai_work_tags WHERE work_id = ?", (wid,)).fetchone()[0]
        self.assertEqual(cnt, 105)
        # 末页低分独特标签也能通过 works_fts 检索到
        hit = conn.execute(
            "SELECT 1 FROM works_fts WHERE rowid = ? AND works_fts MATCH ?", (wid, f"alb_{m2}_34")
        ).fetchone()
        self.assertIsNotNone(hit)

        # 图集按模型删掉 1 页（改 m0 模型后删掉），剩余 2 页 70 个独特标签重聚合后仍不得截断为 60
        with self.db._write_lock:
            conn.execute("UPDATE media_ai_state SET wd_model = 'old-wd' WHERE media_id = ?", (m0,))
            conn.commit()
        purge_ai_tags_by_model(self.db, family="wd", model_id="old-wd")
        cnt_after = conn.execute("SELECT COUNT(*) FROM ai_work_tags WHERE work_id = ?", (wid,)).fetchone()[0]
        self.assertEqual(cnt_after, 70)

    def test_adaptive_round2_early_stop_and_skip_when_r18(self) -> None:
        from core.tagger.gallery_strategy import select_adaptive_followup_pages

        self.db.set_capabilities(SourceCapabilities(work_as_folder=True))
        # w_sfw: 20 页，首轮 6 页全 SFW -> 触发 Round 2 -> 第 2 个补扫页命中 R18 后立即早停
        # w_r18: 20 页，首轮封面已命中 R18 -> 完全跳过 Round 2
        cid, wids, mmap = _seed_folder_works(
            self.db, self.lib_root, work_specs=[("r2_sfw", 20), ("r2_r18", 20)]
        )
        w_sfw, w_r18 = wids
        sfw_mids = mmap[w_sfw]
        r18_mids = mmap[w_r18]
        r1_sfw = select_work_media_for_tagging(
            [{"id": m} for m in sfw_mids], is_gallery=True, gallery_sampling="adaptive"
        )
        followup_expected = select_adaptive_followup_pages(
            [{"id": m} for m in sfw_mids], {int(r["id"]) for r in r1_sfw}, extra_k=8
        )
        self.assertGreaterEqual(len(followup_expected), 3)
        hit_r18_mid = int(followup_expected[1]["id"])  # 第 2 张补扫页命中 R18

        class _AdaptiveWorker:
            def __init__(self) -> None:
                self.calls: list[list[int]] = []

            async def run_batch_tagger(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
                mids = [int(it["media_id"]) for it in items]
                self.calls.append(mids)
                results = []
                for mid in mids:
                    is_r18 = mid == r18_mids[0] or mid == hit_r18_mid
                    probs = (
                        {"general": 0.01, "sensitive": 0.02, "questionable": 0.05, "explicit": 0.92}
                        if is_r18
                        else {"general": 0.92, "sensitive": 0.05, "questionable": 0.02, "explicit": 0.01}
                    )
                    results.append({
                        "media_id": mid, "ok": True, "slice_count": 1,
                        "tags": [{"name": f"pg_{mid}", "namespace": "general", "score": 0.9}],
                        "rating_probs": probs,
                    })
                return {"model_id": model_id, "results": results, "pacing_ms": 0.0}

        worker = _AdaptiveWorker()
        res = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker,  # type: ignore[arg-type]
                options=TaggingJobOptions(source="demo", creator_id=cid, gallery_sampling="adaptive", batch_size=32),
                ai_settings={"active_wd_model": "wd-eva02-large-v3"},
            )
        )
        self.assertFalse(res.cancelled)
        all_called = [m for c in worker.calls for m in c]
        # w_r18 仅扫了首轮 6 页，未触发 Round 2
        r18_called = [m for m in all_called if m in r18_mids]
        self.assertEqual(len(r18_called), 6)
        # w_sfw 首轮 6 页 + Round 2 前 2 页即早停，第 3~8 张补扫页绝不调用
        sfw_called = [m for m in all_called if m in sfw_mids]
        self.assertEqual(len(sfw_called), 8)
        self.assertIn(hit_r18_mid, sfw_called)
        self.assertNotIn(int(followup_expected[2]["id"]), sfw_called)

        conn = self.db._get_conn()
        for wid in (w_sfw, w_r18):
            lv = conn.execute("SELECT rating_level FROM work_ai_summary WHERE work_id = ?", (wid,)).fetchone()[0]
            self.assertEqual(lv, "r18")

    def test_rating_floor_manifest_hints_origin_tags_and_lock(self) -> None:
        from core.db.capabilities import load_manifest_capabilities
        from core.tagger.gallery_strategy import apply_rating_floor, evaluate_work_rating_floor

        # 真实插件 manifest 契约校验
        load_manifest_capabilities.cache_clear()
        eh_caps = load_manifest_capabilities("ehentai")
        jm_caps = load_manifest_capabilities("jmcomic")
        self.assertEqual(evaluate_work_rating_floor(eh_caps, [], {"category": "Doujinshi"}), "r18")
        self.assertIsNone(evaluate_work_rating_floor(eh_caps, [], {"category": "Non-H"}))
        self.assertEqual(evaluate_work_rating_floor(eh_caps, [{"name": "nude"}], {"category": "Non-H"}), "r18")
        self.assertEqual(evaluate_work_rating_floor(jm_caps, [], {}), "r18")
        self.assertEqual(apply_rating_floor("r18g", "r18"), "r18g")
        self.assertEqual(apply_rating_floor("all_ages", "r18"), "r18")

        # 流水线集成：ehentai 策略下，Doujinshi 跳过 Round 2 并落 r18；Non-H 无 R18 标签触发 Round 2；locked 保持 all_ages
        self.db.set_capabilities(eh_caps)
        cid, wids, _mmap = _seed_folder_works(
            self.db, self.lib_root, work_specs=[("eh_dj", 12), ("eh_nonh", 12), ("eh_lock", 12)]
        )
        w_dj, w_nonh, w_lock = wids
        conn = self.db._get_conn()
        with self.db._write_lock:
            conn.execute("UPDATE works SET extra_metadata_json = ? WHERE id IN (?, ?)", ('{"category": "Doujinshi"}', w_dj, w_lock))
            conn.execute("UPDATE works SET extra_metadata_json = ? WHERE id = ?", ('{"category": "Non-H"}', w_nonh))
            conn.commit()
        self.db.set_work_rating_locked(w_lock, "all_ages", locked=True)

        worker = _MockWorkerClient(tag_count=2)
        asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker,  # type: ignore[arg-type]
                options=TaggingJobOptions(source="ehentai", creator_id=cid, gallery_sampling="adaptive", batch_size=32),
                ai_settings={"active_wd_model": "wd-eva02-large-v3"},
            )
        )
        # w_dj 与 w_lock 各仅首轮 6 页（因 floor=r18 跳过 Round 2）；w_nonh 触发 Round 2（6 + 6 剩余页 = 12）
        called = [m for c in worker.tagger_calls for m in c]
        self.assertEqual(sum(1 for m in called if m in _mmap[w_dj]), 6)
        self.assertEqual(sum(1 for m in called if m in _mmap[w_lock]), 6)
        self.assertEqual(sum(1 for m in called if m in _mmap[w_nonh]), 12)

        r_dj = conn.execute("SELECT rating_level FROM work_ai_summary WHERE work_id = ?", (w_dj,)).fetchone()[0]
        r_nonh = conn.execute("SELECT rating_level FROM work_ai_summary WHERE work_id = ?", (w_nonh,)).fetchone()[0]
        r_lock = conn.execute("SELECT rating_level, rating_locked FROM work_ai_summary WHERE work_id = ?", (w_lock,)).fetchone()
        self.assertEqual(r_dj, "r18")
        self.assertEqual(r_nonh, "all_ages")
        self.assertEqual(r_lock["rating_level"], "all_ages")
        self.assertEqual(int(r_lock["rating_locked"]), 1)

    def test_timeout_half_split_recovers_large_batch(self) -> None:
        """故障注入：大批持续超时时自动折半拆批至可通过粒度，所有作品全部落标。"""
        from core.tagger.worker_client import WorkerProcessError

        cid, wids, _mmap = _seed_folder_works(
            self.db, self.lib_root, work_specs=[(f"sp{i}", 1) for i in range(6)]
        )

        class _SplitWorker(_MockWorkerClient):
            async def run_batch_tagger(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
                if len(items) > 2:
                    self.tagger_calls.append([int(it["media_id"]) for it in items])
                    raise WorkerProcessError(f"timeout for {len(items)} items", code="Timeout", crashed=True)
                return await super().run_batch_tagger(model_id=model_id, items=items, **kwargs)

        worker = _SplitWorker(tag_count=2)
        res = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker,  # type: ignore[arg-type]
                options=TaggingJobOptions(source="demo", creator_id=cid, batch_size=6),
                ai_settings={"active_wd_model": "wd-eva02-large-v3"},
            )
        )
        self.assertFalse(res.cancelled)
        self.assertEqual(res.failed_media, 0)
        self.assertEqual(res.processed_media, 6)
        self.assertEqual(res.updated_work_ids, sorted(wids))
        # 6 -> [3, 3]; 3 -> [1, 2]
        self.assertEqual([len(c) for c in worker.tagger_calls], [6, 3, 1, 2, 3, 1, 2])

    def test_single_bad_image_timeout_skipped_without_aborting_batch(self) -> None:
        """故障注入：单张坏图持续超时被安全跳过并记录告警/错误，同批其余健康图片全部落标。"""
        from core.tagger.worker_client import WorkerProcessError

        cid, wids, mmap = _seed_folder_works(
            self.db, self.lib_root, work_specs=[(f"bad{i}", 1) for i in range(4)]
        )
        bad_mid = mmap[wids[2]][0]

        class _PoisonImageWorker(_MockWorkerClient):
            async def run_batch_tagger(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
                mids = [int(it["media_id"]) for it in items]
                if bad_mid in mids:
                    self.tagger_calls.append(mids)
                    raise WorkerProcessError(f"poison media timeout: {mids}", code="Timeout", crashed=True)
                return await super().run_batch_tagger(model_id=model_id, items=items, **kwargs)

        worker = _PoisonImageWorker(tag_count=2)
        res = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker,  # type: ignore[arg-type]
                options=TaggingJobOptions(source="demo", creator_id=cid, batch_size=4),
                ai_settings={"active_wd_model": "wd-eva02-large-v3"},
            )
        )
        self.assertFalse(res.cancelled)
        self.assertEqual(res.processed_media, 3)
        self.assertEqual(res.failed_media, 1)
        self.assertEqual(res.updated_work_ids, [wids[0], wids[1], wids[3]])
        self.assertTrue(any(f"media {bad_mid} wd14: timeout_skipped" in e for e in res.errors))

    def test_non_timeout_errors_propagate_without_splitting(self) -> None:
        """熔断/模型缺失/CancelledError 必须直接上抛，不得折半拆批或吞掉。"""
        from core.tagger.worker_client import WorkerProcessError

        cid, _wids, _mmap = _seed_folder_works(
            self.db, self.lib_root, work_specs=[(f"err{i}", 1) for i in range(4)]
        )

        for err in (
            WorkerProcessError("circuit open", code="CircuitOpen", crashed=True),
            WorkerProcessError("model missing", code="ModelNotFound", crashed=False),
            asyncio.CancelledError(),
        ):
            class _FailWorker(_MockWorkerClient):
                def __init__(self, exc: BaseException) -> None:
                    super().__init__()
                    self._exc = exc

                async def run_batch_tagger(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
                    self.tagger_calls.append([int(it["media_id"]) for it in items])
                    raise self._exc

            worker = _FailWorker(err)
            with self.assertRaises(type(err)):
                asyncio.run(
                    run_folder_tagging_pipeline(
                        db=self.db,
                        worker_client=worker,  # type: ignore[arg-type]
                        options=TaggingJobOptions(source="demo", creator_id=cid, batch_size=4),
                        ai_settings={"active_wd_model": "wd-eva02-large-v3"},
                    )
                )
            self.assertEqual(len(worker.tagger_calls), 1)


if __name__ == "__main__":
    unittest.main()
