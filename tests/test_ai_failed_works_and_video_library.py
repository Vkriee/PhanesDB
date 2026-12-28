# @role: 离线单测与故障注入：视频全库打标、失败原因持久化、迁移 040 与失败作品 API
"""本地 AI 打标视频覆盖与失败作品明细离线验收测试。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.db import CURRENT_SCHEMA_VERSION, MediaDatabase, MultiSourceDatabaseHub, SourceCapabilities
from core.db.ai_tag_ops import upsert_media_ai_batch
from core.db.ai_tag_purge import purge_ai_tags_by_model


def _load_migration_040():
    mig_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "tools", "migrations", "040_ai_media_error.py")
    )
    spec = importlib.util.spec_from_file_location("phanes_mig_040_test", mig_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_v14_db(db_path: str) -> None:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE works (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                work_id TEXT NOT NULL,
                trashed_at INTEGER NOT NULL DEFAULT 0,
                cover_rel_path TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE media_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                work_id INTEGER NOT NULL,
                media_index INTEGER NOT NULL DEFAULT 0,
                rel_path TEXT NOT NULL,
                media_type TEXT NOT NULL DEFAULT 'image'
            );
            CREATE TABLE media_ai_state (
                media_id INTEGER PRIMARY KEY,
                work_id INTEGER NOT NULL,
                wd_done INTEGER NOT NULL DEFAULT 0,
                wd_model TEXT NOT NULL DEFAULT '',
                wd_precision TEXT NOT NULL DEFAULT '',
                wd14_rating_json TEXT NOT NULL DEFAULT '{}',
                face_done INTEGER NOT NULL DEFAULT 0,
                face_model TEXT NOT NULL DEFAULT '',
                rating_level TEXT NOT NULL DEFAULT '',
                rating_scores_json TEXT NOT NULL DEFAULT '{}',
                updated_at INTEGER NOT NULL DEFAULT 0
            );
            PRAGMA user_version = 14;
            """
        )
        conn.commit()
    finally:
        conn.close()


def _seed_creator(db: MediaDatabase, source: str, handle: str, display_name: str = "") -> int:
    ts = int(time.time())
    with db._write_lock:
        cur = db._get_conn().execute(
            "INSERT INTO creators (source, handle, display_name, folder_rel_path, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (source, handle, display_name or handle, handle, ts),
        )
        db._get_conn().commit()
        return int(cur.lastrowid)


def _seed_work(
    db: MediaDatabase,
    *,
    source: str,
    creator_id: int,
    work_external_id: str,
    title: str = "",
    cover_type: str = "image",
    cover_width: int = 1000,
    cover_height: int = 1200,
    media_specs: list[tuple[str, str]] | None = None,
    trashed_at: int = 0,
) -> tuple[int, list[int]]:
    ts = int(time.time())
    specs = media_specs or [(f"{work_external_id}/0.jpg", "image")]
    with db._write_lock:
        conn = db._get_conn()
        cur = conn.execute(
            "INSERT INTO works ("
            "source, creator_id, work_id, title, published_at, crawled_at, "
            "media_count, cover_rel_path, cover_type, cover_width, cover_height, trashed_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                source,
                creator_id,
                work_external_id,
                title,
                ts,
                ts,
                len(specs),
                specs[0][0],
                cover_type,
                cover_width,
                cover_height,
                trashed_at,
            ),
        )
        wid = int(cur.lastrowid)
        mids: list[int] = []
        for idx, (rel_path, mtype) in enumerate(specs):
            mcur = conn.execute(
                "INSERT INTO media_files (work_id, media_index, rel_path, media_type, width, height) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (wid, idx, rel_path, mtype, cover_width, cover_height),
            )
            mids.append(int(mcur.lastrowid))
        conn.commit()
    return wid, mids


class TestAiFailedWorksStorageAndMigration(unittest.TestCase):
    def test_migration_040_idempotent_and_creates_backup(self) -> None:
        mig = _load_migration_040()
        with tempfile.TemporaryDirectory() as tmp:
            douyin_db = os.path.join(tmp, "plugins", "douyin", "data", "douyin.db")
            local_db = os.path.join(tmp, "data", "local.db")
            hunter_db = os.path.join(tmp, "plugins", "hunter", "data", "hunter_sessions.db")
            _make_v14_db(douyin_db)
            _make_v14_db(local_db)
            _make_v14_db(hunter_db)

            res1 = mig.migrate(tmp)
            self.assertFalse(res1["skipped"])
            self.assertTrue(res1["backup_dir"] and os.path.isdir(res1["backup_dir"]))
            self.assertEqual(len(res1["databases"]), 2)

            for path in (douyin_db, local_db):
                conn = sqlite3.connect(path)
                try:
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
                    self.assertIn("wd_error", cols)
                    self.assertIn("wd_error_at", cols)
                    idx = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_media_ai_state_wd_error'"
                    ).fetchone()
                    self.assertIsNotNone(idx)
                    self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), 15)
                finally:
                    conn.close()

            # hunter_sessions.db 必须被排除
            hconn = sqlite3.connect(hunter_db)
            try:
                self.assertEqual(int(hconn.execute("PRAGMA user_version").fetchone()[0]), 14)
            finally:
                hconn.close()

            # 二次执行幂等跳过且不产生新备份
            res2 = mig.migrate(tmp)
            self.assertTrue(res2["skipped"])
            self.assertIsNone(res2["backup_dir"])

    def test_record_query_clear_purge_and_trash_isolation(self) -> None:
        from core.db.ai_tag_failures import (
            count_failed_ai_works_sync,
            format_ai_tag_error,
            query_failed_ai_works_sync,
            record_media_ai_errors_batch,
        )

        self.assertGreaterEqual(CURRENT_SCHEMA_VERSION, 15)
        self.assertIn("文件缺失", format_ai_tag_error("FileNotFoundError: Media file not found: /a/b.mp4"))
        self.assertIn("视频解码失败", format_ai_tag_error("RuntimeError: Failed to decode video keyframes"))
        self.assertIn("超时", format_ai_tag_error("timeout_skipped: deadline exceeded"))
        self.assertLessEqual(len(format_ai_tag_error("x\n" * 400)), 300)
        self.assertNotIn("\n", format_ai_tag_error("line1\nline2"))

        with tempfile.TemporaryDirectory() as tmp:
            db_dy = MediaDatabase(
                os.path.join(tmp, "dy.db"),
                library_root=tmp,
                capabilities=SourceCapabilities(work_as_folder=False),
            )
            db_eh = MediaDatabase(
                os.path.join(tmp, "eh.db"),
                library_root=tmp,
                capabilities=SourceCapabilities(work_as_folder=True),
            )
            hub = MultiSourceDatabaseHub()
            hub.register_db("douyin", db_dy)
            hub.register_db("ehentai", db_eh)
            try:
                c_dy = _seed_creator(db_dy, "douyin", "dy_user", "抖音作者")
                c_eh = _seed_creator(db_eh, "ehentai", "eh_user", "EH 作者")

                w_dy, dy_mids = _seed_work(
                    db_dy,
                    source="douyin",
                    creator_id=c_dy,
                    work_external_id="aweme_1",
                    title="竖屏视频",
                    cover_type="video",
                    cover_width=1080,
                    cover_height=1920,
                    media_specs=[("aweme_1/0.mp4", "video")],
                )
                w_dy_trash, dy_trash_mids = _seed_work(
                    db_dy,
                    source="douyin",
                    creator_id=c_dy,
                    work_external_id="aweme_trash",
                    title="已回收视频",
                    cover_type="video",
                    media_specs=[("aweme_trash/0.mp4", "video")],
                    trashed_at=1700000000,
                )
                w_eh, eh_mids = _seed_work(
                    db_eh,
                    source="ehentai",
                    creator_id=c_eh,
                    work_external_id="gid_42",
                    title="图集测试",
                    cover_type="image",
                    cover_width=800,
                    cover_height=1200,
                    media_specs=[("gid_42/0.jpg", "image"), ("gid_42/1.jpg", "image")],
                )

                # 记录错误（含回收站作品 + 图集多页失败）
                record_media_ai_errors_batch(
                    db_dy,
                    [
                        {"media_id": dy_mids[0], "work_id": w_dy, "error": "RuntimeError: Failed to decode video keyframes"},
                        {"media_id": dy_trash_mids[0], "work_id": w_dy_trash, "error": "FileNotFoundError: missing"},
                    ],
                    now_ts=100,
                )
                record_media_ai_errors_batch(
                    db_eh,
                    [
                        {"media_id": eh_mids[0], "work_id": w_eh, "error": "UnidentifiedImageError: cannot identify"},
                        {"media_id": eh_mids[1], "work_id": w_eh, "error": "UnidentifiedImageError: cannot identify"},
                    ],
                    now_ts=200,
                )

                # 回收站排除，跨库总量 = 2
                self.assertEqual(count_failed_ai_works_sync(hub), 2)
                # 即使未执行 ANALYZE，COUNT(DISTINCT +mas.work_id) 也必须命中部分索引 idx_media_ai_state_wd_error
                plan_rows = db_dy._get_conn().execute(
                    "EXPLAIN QUERY PLAN "
                    "SELECT COUNT(DISTINCT +mas.work_id) FROM media_ai_state mas "
                    "JOIN works w ON w.id = mas.work_id "
                    "WHERE mas.wd_error != '' AND w.trashed_at = 0 AND w.cover_rel_path != ''"
                ).fetchall()
                plan_text = " ".join(str(r[3]) for r in plan_rows)
                self.assertIn("idx_media_ai_state_wd_error", plan_text)
                page1 = query_failed_ai_works_sync(hub, limit=1, offset=0)
                self.assertEqual(page1["total"], 2)
                self.assertEqual(page1["limit"], 1)
                self.assertEqual(page1["offset"], 0)
                self.assertTrue(page1["has_more"])
                eh_item = page1["items"][0]
                self.assertEqual(eh_item["source"], "ehentai")
                self.assertEqual(eh_item["work_id"], w_eh)
                self.assertEqual(eh_item["creator_id"], c_eh)
                self.assertTrue(eh_item["is_gallery"])
                self.assertEqual(eh_item["failed_media_count"], 2)
                self.assertEqual(eh_item["cover_width"], 800)
                self.assertEqual(eh_item["cover_height"], 1200)

                page2 = query_failed_ai_works_sync(hub, limit=1, offset=1)
                self.assertFalse(page2["has_more"])
                dy_item = page2["items"][0]
                self.assertEqual(dy_item["source"], "douyin")
                self.assertEqual(dy_item["work_id"], w_dy)
                self.assertEqual(dy_item["creator_id"], c_dy)
                self.assertFalse(dy_item["is_gallery"])
                self.assertEqual(dy_item["cover_type"], "video")
                self.assertEqual(dy_item["cover_width"], 1080)
                self.assertEqual(dy_item["cover_height"], 1920)
                self.assertIn("视频解码失败", dy_item["error_message"])

                # 仅更新 face_done 不应误清 wd_error
                upsert_media_ai_batch(
                    db_dy,
                    [{"media_id": dy_mids[0], "work_id": w_dy, "face_done": 1, "face_model": "buffalo_l", "faces": []}],
                )
                self.assertEqual(count_failed_ai_works_sync(hub), 2)

                # WD14 重试成功后自动清除 wd_error
                upsert_media_ai_batch(
                    db_dy,
                    [
                        {
                            "media_id": dy_mids[0],
                            "work_id": w_dy,
                            "wd_done": 1,
                            "wd_model": "wd-eva02-large-v3",
                            "wd_precision": "fp32",
                            "wd14_rating": {"general": 0.9},
                            "media_tags": [{"tag_name": "solo", "score": 0.9}],
                            "tag_source": "wd14",
                        }
                    ],
                )
                self.assertEqual(count_failed_ai_works_sync(hub), 1)
                # 已打标成功的媒体调用 record_media_ai_errors_batch 不应覆盖 wd_done=1
                record_media_ai_errors_batch(
                    db_dy,
                    [{"media_id": dy_mids[0], "work_id": w_dy, "error": "timeout_skipped"}],
                    now_ts=300,
                )
                row_check = db_dy._get_conn().execute(
                    "SELECT wd_done, wd_error FROM media_ai_state WHERE media_id = ?",
                    (dy_mids[0],),
                ).fetchone()
                self.assertEqual(int(row_check["wd_done"]), 1)
                self.assertEqual(str(row_check["wd_error"]), "")

                # WD 模型删除同时清除该模型相关行上的 wd_error
                with db_eh._write_lock:
                    db_eh._get_conn().execute(
                        "UPDATE media_ai_state SET wd_done = 1, wd_model = 'wd-test', wd_precision = 'fp32' "
                        "WHERE media_id = ?",
                        (eh_mids[0],),
                    )
                    db_eh._get_conn().commit()
                purge_ai_tags_by_model(db_eh, family="wd", model_id="wd-test", precision="fp32")
                eh_row = db_eh._get_conn().execute(
                    "SELECT * FROM media_ai_state WHERE media_id = ?",
                    (eh_mids[0],),
                ).fetchone()
                self.assertIsNone(eh_row)
            finally:
                hub.close_all()


class TestVideoLibraryTaggingAndPipelineFailures(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.db_dy = MediaDatabase(
            os.path.join(self.root, "douyin.db"),
            library_root=self.root,
            capabilities=SourceCapabilities(work_as_folder=False),
        )
        self.hub = MultiSourceDatabaseHub()
        self.hub.register_db("douyin", self.db_dy)

    def tearDown(self) -> None:
        self.hub.close_all()
        self._tmp.cleanup()

    async def test_library_stats_and_job_include_douyin_videos(self) -> None:
        from core.tagger.library_job import AiLibraryTaggingManager, compute_library_stats_sync
        from core.tagger.pipeline import PipelineResult, TaggingJobOptions

        cid = _seed_creator(self.db_dy, "douyin", "dy_author")
        expected_wids: list[int] = []
        for i in range(10):
            wid, _ = _seed_work(
                self.db_dy,
                source="douyin",
                creator_id=cid,
                work_external_id=f"vid_{i}",
                cover_type="video",
                media_specs=[(f"vid_{i}/0.mp4", "video")],
            )
            expected_wids.append(wid)
        img_wid, _ = _seed_work(
            self.db_dy,
            source="douyin",
            creator_id=cid,
            work_external_id="img_0",
            cover_type="image",
            media_specs=[("img_0/0.jpg", "image")],
        )
        expected_wids.append(img_wid)

        stats = compute_library_stats_sync(self.hub, {"active_wd_model": "wd-eva02-large-v3"})
        self.assertEqual(stats["total_images"], 11)
        self.assertEqual(stats["pending_images"], 11)
        self.assertEqual(stats["failed_works_count"], 0)

        captured: list[TaggingJobOptions] = []

        async def _fake_runner(*, options: TaggingJobOptions, **kwargs) -> PipelineResult:
            captured.append(options)
            return PipelineResult(
                source=options.source,
                total_works=len(options.work_ids or []),
                processed_works=len(options.work_ids or []),
                total_media=len(options.work_ids or []),
                processed_media=len(options.work_ids or []),
            )

        mgr = AiLibraryTaggingManager(
            hub=self.hub,
            worker_client=SimpleNamespace(),
            settings_provider=lambda: {"ai_tagging": {"active_wd_model": "wd-eva02-large-v3"}},
            pipeline_runner=_fake_runner,
        )
        mgr.start_library_job(initial_stats=stats)
        if mgr._task is not None:
            await mgr._task

        self.assertTrue(captured)
        self.assertTrue(all(opt.include_video_keyframes for opt in captured))
        dispatched = sorted(w for opt in captured for w in (opt.work_ids or []))
        self.assertEqual(dispatched, sorted(expected_wids))

    async def test_auto_tagger_passes_include_video_keyframes_true(self) -> None:
        from core.tagger.auto_tagger import AutoIngestTagger
        from core.tagger.pipeline import PipelineResult, TaggingJobOptions

        cid = _seed_creator(self.db_dy, "douyin", "dy_auto")
        wid, _ = _seed_work(
            self.db_dy,
            source="douyin",
            creator_id=cid,
            work_external_id="auto_v1",
            cover_type="video",
            media_specs=[("auto_v1/0.mp4", "video")],
        )
        abs_vid = os.path.join(self.root, "auto_v1", "0.mp4")
        os.makedirs(os.path.dirname(abs_vid), exist_ok=True)
        with open(abs_vid, "wb") as fp:
            fp.write(b"\x00" * 64)

        captured: list[TaggingJobOptions] = []

        async def _fake_runner(*, options: TaggingJobOptions, **kwargs) -> PipelineResult:
            captured.append(options)
            return PipelineResult(source=options.source, updated_work_ids=list(options.work_ids or []))

        tagger = AutoIngestTagger(
            hub=self.hub,
            worker_client=SimpleNamespace(),
            settings_getter=lambda: {"ai_tagging": {"auto_tag_on_ingest": True, "active_wd_model": "wd-eva02-large-v3"}},
            pipeline_runner=_fake_runner,
            debounce_sec=0.01,
        )
        try:
            tagger.notify_work_event("douyin", work_ids=[wid])
            await tagger._flush_once()
        finally:
            await tagger.shutdown()

        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0].include_video_keyframes)
        self.assertEqual(captured[0].work_ids, [wid])

    async def test_pipeline_persists_wd_errors_and_clears_on_retry(self) -> None:
        from core.db.ai_tag_failures import query_failed_ai_works_sync
        from core.tagger.pipeline import TaggingJobOptions, run_folder_tagging_pipeline

        cid = _seed_creator(self.db_dy, "douyin", "dy_err")
        w_fail, m_fail = _seed_work(
            self.db_dy,
            source="douyin",
            creator_id=cid,
            work_external_id="err_v1",
            cover_type="video",
            media_specs=[("err_v1/0.mp4", "video")],
        )
        w_ok, m_ok = _seed_work(
            self.db_dy,
            source="douyin",
            creator_id=cid,
            work_external_id="ok_i1",
            cover_type="image",
            media_specs=[("ok_i1/0.jpg", "image")],
        )

        class _MockWorker:
            def __init__(self, fail_mid: int | None) -> None:
                self.fail_mid = fail_mid
                self.pacing_mode = "balanced"

            async def run_batch_tagger(self, *, items, **kwargs):
                out = []
                for it in items:
                    mid = int(it["media_id"])
                    if self.fail_mid == mid:
                        out.append({"media_id": mid, "ok": False, "error": "FileNotFoundError: Media file not found"})
                    else:
                        out.append(
                            {
                                "media_id": mid,
                                "ok": True,
                                "actual_precision": "fp32",
                                "rating_probs": {"general": 0.9},
                                "tags": [{"name": "solo", "namespace": "general", "score": 0.9}],
                            }
                        )
                return {"results": out}

        res1 = await run_folder_tagging_pipeline(
            db=self.db_dy,
            worker_client=_MockWorker(m_fail[0]),
            options=TaggingJobOptions(source="douyin", creator_id=cid, include_video_keyframes=True),
            ai_settings={"active_wd_model": "wd-eva02-large-v3"},
        )
        self.assertEqual(res1.failed_media, 1)
        self.assertEqual(res1.processed_media, 1)
        failed1 = query_failed_ai_works_sync(self.hub)
        self.assertEqual(failed1["total"], 1)
        self.assertEqual(failed1["items"][0]["work_id"], w_fail)
        self.assertIn("文件缺失", failed1["items"][0]["error_message"])

        res2 = await run_folder_tagging_pipeline(
            db=self.db_dy,
            worker_client=_MockWorker(None),
            options=TaggingJobOptions(source="douyin", creator_id=cid, include_video_keyframes=True),
            ai_settings={"active_wd_model": "wd-eva02-large-v3"},
        )
        self.assertEqual(res2.failed_media, 0)
        self.assertEqual(res2.processed_media, 1)
        failed2 = query_failed_ai_works_sync(self.hub)
        self.assertEqual(failed2["total"], 0)
        self.assertEqual(w_ok > 0 and m_ok[0] > 0, True)

        # 换模型升级失败时，保留原 wd_done=1 / 旧模型标签，但记录新错误供用户排查
        res3 = await run_folder_tagging_pipeline(
            db=self.db_dy,
            worker_client=_MockWorker(m_fail[0]),
            options=TaggingJobOptions(source="douyin", creator_id=cid, include_video_keyframes=True),
            ai_settings={"active_wd_model": "wd-new-model"},
        )
        self.assertEqual(res3.failed_media, 1)
        row_after = self.db_dy._get_conn().execute(
            "SELECT wd_done, wd_model, wd_error FROM media_ai_state WHERE media_id = ?",
            (m_fail[0],),
        ).fetchone()
        self.assertEqual(int(row_after["wd_done"]), 1)
        self.assertEqual(str(row_after["wd_model"]), "wd-eva02-large-v3")
        self.assertIn("文件缺失", str(row_after["wd_error"]))
        failed3 = query_failed_ai_works_sync(self.hub)
        self.assertEqual(failed3["total"], 1)
        self.assertEqual(failed3["items"][0]["work_id"], w_fail)

    async def test_pipeline_caps_batch_size_for_videos_in_max_mode(self) -> None:
        from core.tagger.pipeline import (
            TaggingJobOptions,
            VIDEO_BATCH_SIZE,
            VIDEO_MAX_MODE_BATCH_SIZE,
            run_folder_tagging_pipeline,
        )

        cid_v = _seed_creator(self.db_dy, "douyin", "dy_vids")
        for i in range(15):
            _seed_work(
                self.db_dy,
                source="douyin",
                creator_id=cid_v,
                work_external_id=f"maxv_{i}",
                cover_type="video",
                media_specs=[(f"maxv_{i}/0.mp4", "video")],
            )
        cid_i = _seed_creator(self.db_dy, "douyin", "dy_imgs")
        for i in range(10):
            _seed_work(
                self.db_dy,
                source="douyin",
                creator_id=cid_i,
                work_external_id=f"maxi_{i}",
                cover_type="image",
                media_specs=[(f"maxi_{i}/0.jpg", "image")],
            )

        class _RecordingWorker:
            def __init__(self, pacing_mode: str = "max") -> None:
                self.pacing_mode = pacing_mode
                self.batch_sizes: list[int] = []

            async def run_batch_tagger(self, *, items, **kwargs):
                self.batch_sizes.append(len(items))
                return {
                    "results": [
                        {"media_id": int(it["media_id"]), "ok": True, "actual_precision": "fp32", "rating_probs": {"general": 0.9}, "tags": []}
                        for it in items
                    ]
                }

        self.assertEqual(VIDEO_BATCH_SIZE, 4)
        self.assertEqual(VIDEO_MAX_MODE_BATCH_SIZE, 8)

        w_vid_max = _RecordingWorker("max")
        await run_folder_tagging_pipeline(
            db=self.db_dy,
            worker_client=w_vid_max,
            options=TaggingJobOptions(source="douyin", creator_id=cid_v, include_video_keyframes=True),
            ai_settings={"active_wd_model": "wd-eva02-large-v3", "pacing_mode": "max", "allow_live_pacing_switch": True},
        )
        self.assertEqual(w_vid_max.batch_sizes, [8, 7])

        w_vid_bal = _RecordingWorker("balanced")
        await run_folder_tagging_pipeline(
            db=self.db_dy,
            worker_client=w_vid_bal,
            options=TaggingJobOptions(source="douyin", creator_id=cid_v, include_video_keyframes=True, force_recompute=True),
            ai_settings={"active_wd_model": "wd-eva02-large-v3", "pacing_mode": "balanced", "allow_live_pacing_switch": True},
        )
        self.assertTrue(all(sz <= VIDEO_BATCH_SIZE for sz in w_vid_bal.batch_sizes), w_vid_bal.batch_sizes)
        self.assertEqual(w_vid_bal.batch_sizes, [4, 4, 4, 3])

        w_img = _RecordingWorker("max")
        await run_folder_tagging_pipeline(
            db=self.db_dy,
            worker_client=w_img,
            options=TaggingJobOptions(source="douyin", creator_id=cid_i, include_video_keyframes=True),
            ai_settings={"active_wd_model": "wd-eva02-large-v3", "pacing_mode": "max", "allow_live_pacing_switch": True},
        )
        self.assertEqual(w_img.batch_sizes, [10])

    def test_worker_face_extracts_video_keyframe(self) -> None:
        from PIL import Image
        from core.tagger.worker_proc import InferenceWorkerServer

        vid_path = os.path.join(self.root, "sample.mp4")
        with open(vid_path, "wb") as fp:
            fp.write(b"\x00" * 64)

        fake_frame = Image.new("RGB", (64, 64), (10, 20, 30))

        class _FakeFaceEngine:
            def detect_faces(self, rgb, **kwargs):
                self.got_size = rgb.size
                return []

        worker = InferenceWorkerServer()
        fake_engine = _FakeFaceEngine()
        fake_profile = SimpleNamespace(model_id="buffalo_l")
        with (
            patch.object(worker, "_load_engine", return_value=(fake_profile, fake_engine)),
            patch("core.tagger.engines.preprocess.extract_video_keyframes", return_value=([fake_frame], False)) as mock_extract,
        ):
            resp = worker._cmd_run_batch_face(
                {"model_id": "buffalo_l", "items": [{"media_id": 7, "path": vid_path}]}
            )
        mock_extract.assert_called_once()
        self.assertEqual(len(resp["results"]), 1)
        self.assertTrue(resp["results"][0]["ok"])
        self.assertEqual(fake_engine.got_size, (64, 64))

    async def test_route_library_failed_pagination_and_503(self) -> None:
        from core.db.ai_tag_failures import record_media_ai_errors_batch
        from core.routes.ai_tagger_library import handle_ai_tagger_library_routes
        from core.routes.context import RequestContext
        from core.tagger.library_job import AiLibraryTaggingManager

        cid = _seed_creator(self.db_dy, "douyin", "dy_api", "API 作者")
        w1, m1 = _seed_work(
            self.db_dy,
            source="douyin",
            creator_id=cid,
            work_external_id="api_1",
            title="视频一",
            cover_type="video",
            cover_width=720,
            cover_height=1280,
            media_specs=[("api_1/0.mp4", "video")],
        )
        w2, m2 = _seed_work(
            self.db_dy,
            source="douyin",
            creator_id=cid,
            work_external_id="api_2",
            title="图片二",
            cover_type="image",
            cover_width=1200,
            cover_height=900,
            media_specs=[("api_2/0.jpg", "image")],
        )
        record_media_ai_errors_batch(
            self.db_dy,
            [
                {"media_id": m1[0], "work_id": w1, "error": "Failed to decode video keyframes"},
                {"media_id": m2[0], "work_id": w2, "error": "UnidentifiedImageError: bad jpg"},
            ],
            now_ts=500,
        )

        class _FakeSrv:
            def __init__(self, mgr: Any) -> None:
                self.ai_library_tagger = mgr
                self.status = 0
                self.payload: Any = None

            async def _send_json(self, writer, payload, *, status=200, keep_alive=True, cors_origin=None):
                self.status = status
                self.payload = payload

        def _make_ctx(srv: _FakeSrv, qs: dict[str, list[str]]) -> RequestContext:
            return RequestContext(
                server=srv,  # type: ignore[arg-type]
                method="GET",
                path="/api/ai-tag/library-failed",
                qs=qs,
                headers={},
                body_bytes=b"",
                writer=SimpleNamespace(is_closing=lambda: False),  # type: ignore[arg-type]
                keep_alive=False,
            )

        # 未就绪返回 503
        srv_unready = _FakeSrv(None)
        handled = await handle_ai_tagger_library_routes(_make_ctx(srv_unready, {}), "GET", "/api/ai-tag/library-failed")
        self.assertTrue(handled)
        self.assertEqual(srv_unready.status, 503)

        # 分页与字段断言
        mgr = AiLibraryTaggingManager(hub=self.hub, worker_client=SimpleNamespace())
        srv = _FakeSrv(mgr)
        handled = await handle_ai_tagger_library_routes(
            _make_ctx(srv, {"limit": ["1"], "offset": ["0"]}),
            "GET",
            "/api/ai-tag/library-failed",
        )
        self.assertTrue(handled)
        self.assertEqual(srv.status, 200)
        self.assertTrue(srv.payload["ok"])
        self.assertEqual(srv.payload["total"], 2)
        self.assertEqual(srv.payload["limit"], 1)
        self.assertEqual(srv.payload["offset"], 0)
        self.assertTrue(srv.payload["has_more"])
        self.assertEqual(len(srv.payload["items"]), 1)
        item = srv.payload["items"][0]
        for key in (
            "source",
            "work_id",
            "work_external_id",
            "creator_id",
            "creator_name",
            "creator_handle",
            "title",
            "cover_rel_path",
            "cover_type",
            "cover_width",
            "cover_height",
            "cover_duration_ms",
            "media_count",
            "has_video",
            "is_favorite",
            "rating_level",
            "published_at",
            "crawled_at",
            "media_index",
            "is_gallery",
            "failed_media_count",
            "error_message",
            "failed_at",
        ):
            self.assertIn(key, item)
        self.assertEqual(item["creator_handle"], "dy_api")
        self.assertIsInstance(item["has_video"], bool)
        self.assertIsInstance(item["is_favorite"], bool)
        self.assertIsInstance(item["cover_duration_ms"], int)
        self.assertIsInstance(item["media_count"], int)
        self.assertIsInstance(item["published_at"], int)
        self.assertIsInstance(item["crawled_at"], int)

        # 超大 limit 必须截断至 200，负 offset 截断至 0
        await handle_ai_tagger_library_routes(
            _make_ctx(srv, {"limit": ["9999"], "offset": ["-5"]}),
            "GET",
            "/api/ai-tag/library-failed",
        )
        self.assertEqual(srv.status, 200)
        self.assertEqual(srv.payload["limit"], 200)
        self.assertEqual(srv.payload["offset"], 0)
        self.assertFalse(srv.payload["has_more"])
        self.assertEqual(srv.payload["available_sources"], ["douyin"])

        # 按 source 筛选隔离并保留全局 available_sources
        await handle_ai_tagger_library_routes(
            _make_ctx(srv, {"source": ["twitter"]}),
            "GET",
            "/api/ai-tag/library-failed",
        )
        self.assertEqual(srv.status, 200)
        self.assertEqual(srv.payload["total"], 0)
        self.assertEqual(srv.payload["items"], [])
        self.assertEqual(srv.payload["available_sources"], ["douyin"])

    def test_probe_mp4_duration_fast_variants(self) -> None:
        import struct
        from core.tagger.engines.video_frames import _probe_mp4_duration_fast

        def _box(btype: bytes, body: bytes) -> bytes:
            return struct.pack(">I4s", 8 + len(body), btype) + body

        def _mvhd_v0(timescale: int, duration: int) -> bytes:
            body = struct.pack(">BBHII", 0, 0, 0, 0, 0) + struct.pack(">II", timescale, duration) + (b"\x00" * 80)
            return _box(b"mvhd", body)

        def _mvhd_v1(timescale: int, duration: int) -> bytes:
            body = struct.pack(">BBHQQ", 1, 0, 0, 0, 0) + struct.pack(">IQ", timescale, duration) + (b"\x00" * 80)
            return _box(b"mvhd", body)

        ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2mp41")
        mdat = _box(b"mdat", b"\x00" * 128)
        moov_v0 = _box(b"moov", _mvhd_v0(1000, 12345))
        moov_v1 = _box(b"moov", _mvhd_v1(90000, 450000))
        ext_moov_body = _mvhd_v0(1000, 6789)
        ext_moov = struct.pack(">I4sQ", 1, b"moov", 16 + len(ext_moov_body)) + ext_moov_body
        eof_moov = struct.pack(">I4s", 0, b"moov") + _mvhd_v0(1000, 4321)
        unknown_v0 = _box(b"moov", _mvhd_v0(1000, 0xFFFFFFFF))
        unknown_v1 = _box(b"moov", _mvhd_v1(90000, 0xFFFFFFFFFFFFFFFF))

        cases = [
            ("head.mp4", ftyp + moov_v0 + mdat, 12.345),
            ("tail.mp4", ftyp + mdat + moov_v0, 12.345),
            ("v1.mp4", ftyp + moov_v1, 5.0),
            ("ext64.mp4", ftyp + ext_moov, 6.789),
            ("eof_size0.mp4", ftyp + mdat + eof_moov, 4.321),
            ("unknown_v0.mp4", ftyp + unknown_v0, 0.0),
            ("unknown_v1.mp4", ftyp + unknown_v1, 0.0),
            ("bad_magic.bin", b"\x89PNG\r\n\x1a\n" + b"\x00" * 64, 0.0),
            ("zero_box.mp4", ftyp + struct.pack(">I4s", 4, b"free") + moov_v0, 0.0),
            ("tiny.mp4", b"abc", 0.0),
        ]
        for name, data, expected in cases:
            p = os.path.join(self.root, name)
            with open(p, "wb") as fp:
                fp.write(data)
            got = _probe_mp4_duration_fast(p)
            self.assertAlmostEqual(got, expected, places=3, msg=name)

    def test_extract_video_with_ffmpeg_single_call_and_fallbacks(self) -> None:
        import io
        import shutil
        import subprocess
        from PIL import Image
        from core.tagger.engines.preprocess import extract_video_keyframes
        from core.tagger.engines.video_frames import _decode_mjpeg_stream, extract_video_with_ffmpeg

        def _jpeg_bytes(color: tuple[int, int, int], size: tuple[int, int] = (160, 120)) -> bytes:
            buf = io.BytesIO()
            Image.new("RGB", size, color).save(buf, format="JPEG", quality=90)
            return buf.getvalue()

        # 拼接 MJPEG 流中夹杂损坏片段应安全跳过
        stream = _jpeg_bytes((255, 0, 0)) + b"\xff\xd8corrupt\xff\xd9" + _jpeg_bytes((0, 0, 255))
        decoded = _decode_mjpeg_stream(stream)
        self.assertEqual(len(decoded), 2)

        # 真实合成短 MP4（若本机存在 ffmpeg）测试单次调用提取 3 个不同关键帧
        ffmpeg_exe = shutil.which("ffmpeg")
        if ffmpeg_exe:
            vid_path = os.path.join(self.root, "synth_3s.mp4")
            gen_cmd = [
                ffmpeg_exe, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=size=640x360:rate=10:duration=3",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "10", "-movflags", "+faststart",
                vid_path,
            ]
            gen = subprocess.run(gen_cmd, capture_output=True, timeout=15, check=False)
            if gen.returncode == 0 and os.path.isfile(vid_path):
                real_run = subprocess.run
                calls: list[list[str]] = []

                def _spy_run(cmd, *args, **kwargs):
                    calls.append(list(cmd))
                    return real_run(cmd, *args, **kwargs)

                with patch("core.tagger.engines.video_frames.subprocess.run", side_effect=_spy_run):
                    frames = extract_video_with_ffmpeg(vid_path, max_frames=3, target_size=320)
                self.assertEqual(len(calls), 1)
                self.assertEqual(len(frames), 3)
                for im in frames:
                    self.assertLessEqual(max(im.size), 320)
                # 确认 3 帧像素不完全相同（非重复第 0 帧）
                self.assertNotEqual(frames[0].tobytes(), frames[2].tobytes())

        # 多帧失败应回退到一次单帧抽取
        fake_mp4 = os.path.join(self.root, "fb_case.mp4")
        with open(fake_mp4, "wb") as fp:
            fp.write(b"\x00" * 32)
        one_jpg = _jpeg_bytes((12, 34, 56))
        fake_calls: list[list[str]] = []

        def _fail_multi_then_ok(cmd, *args, **kwargs):
            fake_calls.append(list(cmd))
            if len(fake_calls) == 1:
                return SimpleNamespace(returncode=1, stdout=b"")
            return SimpleNamespace(returncode=0, stdout=one_jpg)

        with (
            patch("core.tagger.engines.video_frames._resolve_bin", return_value="ffmpeg"),
            patch("core.tagger.engines.video_frames._probe_mp4_duration_fast", return_value=5.0),
            patch("core.tagger.engines.video_frames.subprocess.run", side_effect=_fail_multi_then_ok),
        ):
            fb_frames = extract_video_with_ffmpeg(fake_mp4, max_frames=3, target_size=256)
        self.assertEqual(len(fake_calls), 2)
        self.assertEqual(len(fb_frames), 1)

        # 完全解码失败：有缩略图兜底返回 (frames, True)，无缩略图抛 RuntimeError
        thumb_path = os.path.join(self.root, "thumb.jpg")
        with open(thumb_path, "wb") as fp:
            fp.write(one_jpg)
        with (
            patch("core.tagger.engines.preprocess._extract_video_with_cv2", return_value=[]),
            patch("core.tagger.engines.preprocess._extract_video_with_ffmpeg", return_value=[]),
        ):
            frames_t, used_thumb = extract_video_keyframes(fake_mp4, fallback_thumb_path=thumb_path)
            self.assertTrue(used_thumb)
            self.assertEqual(len(frames_t), 1)
            with self.assertRaises(RuntimeError):
                extract_video_keyframes(fake_mp4, fallback_thumb_path=None)

    def test_scan_db_targets_places_failed_retry_works_after_healthy(self) -> None:
        from core.db.ai_tag_failures import record_media_ai_errors_batch
        from core.tagger.library_job import _scan_db_targets_sync

        cid = _seed_creator(self.db_dy, "douyin", "dy_order")
        w1, m1 = _seed_work(self.db_dy, source="douyin", creator_id=cid, work_external_id="ord_1", cover_type="video", media_specs=[("ord_1/0.mp4", "video")])
        w2, m2 = _seed_work(self.db_dy, source="douyin", creator_id=cid, work_external_id="ord_2", cover_type="image", media_specs=[("ord_2/0.jpg", "image")])
        w3, m3 = _seed_work(self.db_dy, source="douyin", creator_id=cid, work_external_id="ord_3", cover_type="image", media_specs=[("ord_3/0.jpg", "image")])
        w4, m4 = _seed_work(self.db_dy, source="douyin", creator_id=cid, work_external_id="ord_4", cover_type="image", media_specs=[("ord_4/0.jpg", "image")])

        # w4 已打标完成；w1 失败待重试；w2, w3 健康待打标
        upsert_media_ai_batch(
            self.db_dy,
            [{"media_id": m4[0], "work_id": w4, "wd_done": 1, "wd_model": "wd-eva02-large-v3", "wd_precision": "fp32", "wd14_rating": {"general": 0.9}, "media_tags": [], "tag_source": "wd14"}],
        )
        record_media_ai_errors_batch(self.db_dy, [{"media_id": m1[0], "work_id": w1, "error": "boom"}])

        pending_wids, total_images, tagged_images = _scan_db_targets_sync(self.db_dy, "douyin", "wd-eva02-large-v3")
        self.assertEqual(total_images, 4)
        self.assertEqual(tagged_images, 1)
        self.assertEqual(total_images - tagged_images, 3)
        self.assertEqual(pending_wids, [w2, w3, w1])

    def test_worker_balanced_video_bumps_prefetch_workers_only_for_balanced(self) -> None:
        from core.tagger.worker_proc import InferenceWorkerServer

        worker = InferenceWorkerServer()
        fake_profile = SimpleNamespace(model_id="wd-test", input_size=(448, 448))
        fake_engine = SimpleNamespace(predict_media=lambda *a, **k: SimpleNamespace(rating_probs={"general": 0.9}, tags=[]), actual_precision="fp32")
        captured: list[dict[str, Any]] = []

        def _fake_iter(items, profile, **kwargs):
            captured.append(dict(kwargs))
            return []

        with (
            patch.object(worker, "_load_engine", return_value=(fake_profile, fake_engine)),
            patch("core.tagger.worker_proc.iter_prefetched_media", side_effect=_fake_iter),
            patch("core.tagger.worker_proc.os.cpu_count", return_value=8),
        ):
            worker._cmd_run_batch_tagger({"model_id": "wd-test", "pacing_mode": "balanced", "items": [{"media_id": 1, "path": "a.mp4"}]})
            worker._cmd_run_batch_tagger({"model_id": "wd-test", "pacing_mode": "eco", "items": [{"media_id": 2, "path": "b.mp4"}]})
            worker._cmd_run_batch_tagger({"model_id": "wd-test", "pacing_mode": "balanced", "items": [{"media_id": 3, "path": "c.jpg"}]})
            worker._cmd_run_batch_tagger({"model_id": "wd-test", "pacing_mode": "balanced", "prefetch_workers": 1, "items": [{"media_id": 4, "path": "d.mp4"}]})

        self.assertEqual(captured[0]["num_workers"], 2)
        self.assertGreaterEqual(captured[0]["max_queue_size"], 4)
        self.assertTrue(captured[0]["lower_priority"])
        self.assertEqual(captured[1]["num_workers"], 1)
        self.assertTrue(captured[1]["lower_priority"])
        self.assertEqual(captured[2]["num_workers"], 1)
        self.assertEqual(captured[3]["num_workers"], 1)


if __name__ == "__main__":
    unittest.main()
