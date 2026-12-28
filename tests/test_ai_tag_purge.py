"""测试按模型/精度安全删标外挂引擎 purge_ai_tags_by_model 与控制面 API。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock

from core.db.ai_tag_ops import (
    get_model_coverage_stats,
    set_work_rating_locked,
    sync_works_fts_batch,
    upsert_media_ai_batch,
)
from core.db.ai_tag_purge import purge_ai_tags_by_model
from core.db.capabilities import SourceCapabilities
from core.db.database import MediaDatabase
from core.db.hub import MultiSourceDatabaseHub
from core.routes.ai_tagger import handle_ai_tagger_routes
from core.routes.context import RequestContext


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


def _fts_contains(db: MediaDatabase, wid: int, token: str) -> bool:
    conn = db._get_conn()
    r1 = conn.execute("SELECT 1 FROM works_fts WHERE rowid = ? AND works_fts MATCH ?", (wid, token)).fetchone()
    return r1 is not None


class _FakeServer:
    def __init__(
        self,
        hub: MultiSourceDatabaseHub,
        *,
        lib_busy: bool = False,
        jobs: list[dict[str, Any]] | None = None,
        refresher_running: bool = False,
    ) -> None:
        self.db = hub
        self.ai_library_tagger = SimpleNamespace(is_busy=lambda: lib_busy)
        self.ai_job_manager = SimpleNamespace(list_jobs=lambda: list(jobs or []))
        self.ai_threshold_refresher = SimpleNamespace(is_running=refresher_running)
        self.events: list[dict[str, Any]] = []
        self.responses: list[tuple[int, Any]] = []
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
        self.responses.append((status, payload))


def _make_ctx(srv: _FakeServer, method: str, path: str, body: Any = None, raw_bytes: bytes | None = None) -> RequestContext:
    if raw_bytes is not None:
        raw = raw_bytes
    elif body is not None:
        raw = json.dumps(body).encode("utf-8")
    else:
        raw = b""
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


class TestAiTagPurgeEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = MediaDatabase(
            os.path.join(self.tmp.name, "a.db"),
            library_root=self.tmp.name,
            capabilities=SourceCapabilities(work_as_folder=False),
        )
        self.hub = MultiSourceDatabaseHub()
        self.hub.register_db("src_a", self.db)
        self.cid = _insert_creator(self.db, "src_a", "artist_a")

    def tearDown(self) -> None:
        self.hub.close_all()
        self.tmp.cleanup()

    def test_validation_errors(self) -> None:
        for kw in (
            {"family": "bad", "model_id": "m", "precision": None},
            {"family": "wd", "model_id": "   ", "precision": None},
            {"family": "wd", "model_id": "m", "precision": "bf16"},
        ):
            with self.assertRaises(ValueError):
                purge_ai_tags_by_model(self.db, **kw)

    def test_wd_model_isolation_and_fts_cleanup(self) -> None:
        wid1, [m1] = _insert_work_with_media(self.db, source="src_a", creator_id=self.cid, work_id="w1")
        wid2, [m2] = _insert_work_with_media(self.db, source="src_a", creator_id=self.cid, work_id="w2")

        upsert_media_ai_batch(
            self.db,
            [
                {
                    "media_id": m1,
                    "work_id": wid1,
                    "wd_done": 1,
                    "wd_model": "wd-eva02-large-v3",
                    "wd_precision": "fp32",
                    "rating_level": "all_ages",
                    "media_tags": [{"tag_name": "alphatag", "score": 0.92, "namespace": "general", "translated_name": "阿尔法"}],
                },
                {
                    "media_id": m2,
                    "work_id": wid2,
                    "wd_done": 1,
                    "wd_model": "wd-swinv2-tagger-v3",
                    "wd_precision": "fp32",
                    "rating_level": "r15",
                    "media_tags": [{"tag_name": "betatag", "score": 0.88, "namespace": "general", "translated_name": "贝塔"}],
                },
            ],
        )
        sync_works_fts_batch(self.db, [wid1, wid2])
        self.assertTrue(_fts_contains(self.db, wid1, "alphatag"))
        self.assertTrue(_fts_contains(self.db, wid2, "betatag"))

        res = purge_ai_tags_by_model(self.db, family="wd", model_id="wd-eva02-large-v3", precision=None)
        self.assertEqual(res, {"deleted_media": 1, "affected_works": 1, "deleted_faces": 0})

        conn = self.db._get_conn()
        self.assertIsNone(conn.execute("SELECT 1 FROM media_ai_state WHERE media_id = ?", (m1,)).fetchone())
        self.assertIsNone(conn.execute("SELECT 1 FROM ai_media_tags WHERE media_id = ?", (m1,)).fetchone())
        self.assertIsNone(conn.execute("SELECT 1 FROM ai_work_tags WHERE work_id = ?", (wid1,)).fetchone())
        self.assertIsNone(conn.execute("SELECT 1 FROM work_ai_summary WHERE work_id = ?", (wid1,)).fetchone())
        self.assertFalse(_fts_contains(self.db, wid1, "alphatag"))

        # 另一模型完全保留
        self.assertIsNotNone(conn.execute("SELECT 1 FROM media_ai_state WHERE media_id = ?", (m2,)).fetchone())
        self.assertIsNotNone(conn.execute("SELECT 1 FROM ai_work_tags WHERE work_id = ? AND tag_name = 'betatag'", (wid2,)).fetchone())
        self.assertTrue(_fts_contains(self.db, wid2, "betatag"))

    def test_mixed_precision_work_reaggregates_preserving_meta_and_fts(self) -> None:
        wid, [m_fp32, m_fp16] = _insert_work_with_media(
            self.db, source="src_a", creator_id=self.cid, work_id="w_mix", media_count=2
        )
        upsert_media_ai_batch(
            self.db,
            [
                {
                    "media_id": m_fp32,
                    "work_id": wid,
                    "wd_done": 1,
                    "wd_model": "wd-eva02-large-v3",
                    "wd_precision": "fp32",
                    "rating_level": "all_ages",
                    "media_tags": [
                        {"tag_name": "miku_hatsune", "score": 0.90, "namespace": "character", "translated_name": "初音未来"},
                        {"tag_name": "sharedtag", "score": 0.72, "namespace": "general", "translated_name": "共有标签"},
                    ],
                },
                {
                    "media_id": m_fp16,
                    "work_id": wid,
                    "wd_done": 1,
                    "wd_model": "wd-eva02-large-v3",
                    "wd_precision": "fp16",
                    "rating_level": "r18",
                    "media_tags": [
                        {"tag_name": "onlyfp16tag", "score": 0.95, "namespace": "general", "translated_name": "仅FP16"},
                        {"tag_name": "sharedtag", "score": 0.96, "namespace": "general", "translated_name": "共有标签"},
                    ],
                },
            ],
        )
        sync_works_fts_batch(self.db, [wid])
        self.assertTrue(_fts_contains(self.db, wid, "onlyfp16tag"))

        # 仅删 FP16
        res = purge_ai_tags_by_model(self.db, family="wd", model_id="wd-eva02-large-v3", precision="fp16")
        self.assertEqual(res, {"deleted_media": 1, "affected_works": 1, "deleted_faces": 0})

        conn = self.db._get_conn()
        self.assertIsNotNone(conn.execute("SELECT 1 FROM media_ai_state WHERE media_id = ? AND wd_precision = 'fp32'", (m_fp32,)).fetchone())
        self.assertIsNone(conn.execute("SELECT 1 FROM media_ai_state WHERE media_id = ?", (m_fp16,)).fetchone())

        wt_rows = {
            r["tag_name"]: dict(r)
            for r in conn.execute("SELECT * FROM ai_work_tags WHERE work_id = ? AND tag_source = 'wd14'", (wid,)).fetchall()
        }
        self.assertIn("miku_hatsune", wt_rows)
        self.assertEqual(wt_rows["miku_hatsune"]["namespace"], "character")
        self.assertEqual(wt_rows["miku_hatsune"]["translated_name"], "初音未来")
        self.assertIn("sharedtag", wt_rows)
        self.assertAlmostEqual(float(wt_rows["sharedtag"]["score"]), 0.72, places=4)
        self.assertEqual(int(wt_rows["sharedtag"]["hit_pages"]), 1)
        self.assertNotIn("onlyfp16tag", wt_rows)

        summary = conn.execute("SELECT * FROM work_ai_summary WHERE work_id = ?", (wid,)).fetchone()
        self.assertEqual(int(summary["tagged_media_count"]), 1)
        self.assertEqual(str(summary["rating_level"]), "all_ages")

        self.assertTrue(_fts_contains(self.db, wid, "miku_hatsune"))
        self.assertFalse(_fts_contains(self.db, wid, "onlyfp16tag"))

    def test_mixed_precision_respects_rating_locked_on_reaggregate(self) -> None:
        wid, [m_fp32, m_fp16] = _insert_work_with_media(
            self.db, source="src_a", creator_id=self.cid, work_id="w_mix_lock", media_count=2
        )
        upsert_media_ai_batch(
            self.db,
            [
                {
                    "media_id": m_fp32,
                    "work_id": wid,
                    "wd_done": 1,
                    "wd_model": "wd-eva02-large-v3",
                    "wd_precision": "fp32",
                    "rating_level": "all_ages",
                    "media_tags": [{"tag_name": "keepme", "score": 0.9, "namespace": "general"}],
                },
                {
                    "media_id": m_fp16,
                    "work_id": wid,
                    "wd_done": 1,
                    "wd_model": "wd-eva02-large-v3",
                    "wd_precision": "fp16",
                    "rating_level": "r18",
                    "media_tags": [{"tag_name": "dropme", "score": 0.9, "namespace": "general"}],
                },
            ],
        )
        set_work_rating_locked(self.db, wid, "r18g", locked=True)
        purge_ai_tags_by_model(self.db, family="wd", model_id="wd-eva02-large-v3", precision="fp16")
        summary = self.db._get_conn().execute("SELECT * FROM work_ai_summary WHERE work_id = ?", (wid,)).fetchone()
        self.assertEqual(int(summary["tagged_media_count"]), 1)
        self.assertEqual(int(summary["rating_locked"]), 1)
        self.assertEqual(str(summary["rating_level"]), "r18g")

    def test_wd_face_isolation_and_rating_locked_protection(self) -> None:
        wid, [mid] = _insert_work_with_media(self.db, source="src_a", creator_id=self.cid, work_id="w_both")
        wid_face_only, [m_fo] = _insert_work_with_media(self.db, source="src_a", creator_id=self.cid, work_id="w_face_only")

        upsert_media_ai_batch(
            self.db,
            [
                {
                    "media_id": mid,
                    "work_id": wid,
                    "wd_done": 1,
                    "wd_model": "wd-eva02-large-v3",
                    "wd_precision": "fp32",
                    "rating_level": "r15",
                    "face_done": 1,
                    "face_model": "buffalo_l",
                    "media_tags": [{"tag_name": "smiling", "score": 0.91, "namespace": "general"}],
                    "faces": [{"face_index": 0, "bbox": [1, 2, 3, 4], "score": 0.95, "model_name": "buffalo_l"}],
                },
                {
                    "media_id": m_fo,
                    "work_id": wid_face_only,
                    "face_done": 1,
                    "face_model": "buffalo_l",
                    "faces": [{"face_index": 0, "bbox": [5, 6, 7, 8], "score": 0.92, "model_name": "buffalo_l"}],
                },
            ],
        )
        set_work_rating_locked(self.db, wid, "r18", locked=True)

        # 1) 删 WD 不伤 Face、不删 media_ai_state 行、保留锁定分级
        r_wd = purge_ai_tags_by_model(self.db, family="wd", model_id="wd-eva02-large-v3", precision="fp32")
        self.assertEqual(r_wd, {"deleted_media": 1, "affected_works": 1, "deleted_faces": 0})
        conn = self.db._get_conn()
        st = conn.execute("SELECT * FROM media_ai_state WHERE media_id = ?", (mid,)).fetchone()
        self.assertIsNotNone(st)
        self.assertEqual(int(st["wd_done"]), 0)
        self.assertEqual(str(st["wd_model"]), "")
        self.assertEqual(str(st["wd_precision"]), "")
        self.assertEqual(str(st["rating_level"]), "")
        self.assertEqual(int(st["face_done"]), 1)
        self.assertEqual(str(st["face_model"]), "buffalo_l")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM media_faces WHERE work_id = ?", (wid,)).fetchone()[0], 1)
        summ = conn.execute("SELECT * FROM work_ai_summary WHERE work_id = ?", (wid,)).fetchone()
        self.assertEqual(int(summ["tagged_media_count"]), 0)
        self.assertEqual(int(summ["face_count"]), 1)
        self.assertEqual(int(summ["rating_locked"]), 1)
        self.assertEqual(str(summ["rating_level"]), "r18")

        # 2) 重新补回 WD 标签后删 Face：不伤 WD 与锁定分级；仅 Face 作品连同 summary 清理
        upsert_media_ai_batch(
            self.db,
            [
                {
                    "media_id": mid,
                    "work_id": wid,
                    "wd_done": 1,
                    "wd_model": "wd-eva02-large-v3",
                    "wd_precision": "fp16",
                    "rating_level": "all_ages",
                    "media_tags": [{"tag_name": "keptwd", "score": 0.9, "namespace": "general"}],
                }
            ],
        )
        r_fc = purge_ai_tags_by_model(self.db, family="face", model_id="buffalo_l", precision=None)
        self.assertEqual(r_fc, {"deleted_media": 2, "affected_works": 2, "deleted_faces": 2})
        st_after = conn.execute("SELECT * FROM media_ai_state WHERE media_id = ?", (mid,)).fetchone()
        self.assertEqual(int(st_after["wd_done"]), 1)
        self.assertEqual(int(st_after["face_done"]), 0)
        self.assertIsNotNone(conn.execute("SELECT 1 FROM ai_work_tags WHERE work_id = ? AND tag_name = 'keptwd'", (wid,)).fetchone())
        summ_after = conn.execute("SELECT * FROM work_ai_summary WHERE work_id = ?", (wid,)).fetchone()
        self.assertEqual(int(summ_after["face_count"]), 0)
        self.assertEqual(int(summ_after["rating_locked"]), 1)
        self.assertEqual(str(summ_after["rating_level"]), "r18")
        # 仅 Face 作品彻底清空
        self.assertIsNone(conn.execute("SELECT 1 FROM media_ai_state WHERE media_id = ?", (m_fo,)).fetchone())
        self.assertIsNone(conn.execute("SELECT 1 FROM work_ai_summary WHERE work_id = ?", (wid_face_only,)).fetchone())

    def test_wd_batch_no_n_plus_one_and_single_commit(self) -> None:
        batch_items: list[dict[str, Any]] = []
        wids: list[int] = []
        for idx in range(150):
            wid, [mid] = _insert_work_with_media(
                self.db, source="src_a", creator_id=self.cid, work_id=f"w_bulk_{idx}"
            )
            wids.append(wid)
            batch_items.append({
                "media_id": mid, "work_id": wid, "wd_done": 1, "wd_model": "wd-eva02-large-v3",
                "wd_precision": "fp32", "rating_level": "all_ages",
                "media_tags": [{"tag_name": "bulktag", "score": 0.9, "namespace": "general"}],
            })
        upsert_media_ai_batch(self.db, batch_items)
        sync_works_fts_batch(self.db, wids)

        conn = self.db._get_conn()
        traced: list[str] = []
        conn.set_trace_callback(traced.append)
        try:
            res = purge_ai_tags_by_model(self.db, family="wd", model_id="wd-eva02-large-v3", precision=None)
        finally:
            conn.set_trace_callback(None)

        self.assertEqual(res, {"deleted_media": 150, "affected_works": 150, "deleted_faces": 0})
        select_cnt = sum(1 for s in traced if s.lstrip().upper().startswith("SELECT"))
        commit_cnt = sum(1 for s in traced if s.strip().rstrip(";").upper() == "COMMIT")
        self.assertLessEqual(select_cnt, 15, f"WD SELECT 语句过多: {select_cnt}\n" + "\n".join(traced))
        self.assertEqual(commit_cnt, 1, f"WD COMMIT 次数异常: {commit_cnt}")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM media_ai_state").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM ai_work_tags").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM work_ai_summary").fetchone()[0], 0)
        self.assertFalse(_fts_contains(self.db, wids[0], "bulktag"))

    def test_wd_empty_work_without_work_tags_skips_fts(self) -> None:
        wid, [mid] = _insert_work_with_media(
            self.db, source="src_a", creator_id=self.cid, work_id="w_no_wtags"
        )
        conn = self.db._get_conn()
        conn.execute(
            "INSERT INTO media_ai_state (media_id, work_id, wd_done, wd_model, wd_precision, rating_level, updated_at) "
            "VALUES (?, ?, 1, 'wd-eva02-large-v3', 'fp32', 'all_ages', 1)",
            (mid, wid),
        )
        conn.execute(
            "INSERT INTO work_ai_summary (work_id, rating_level, rating_locked, face_count, tagged_media_count, updated_at) "
            "VALUES (?, 'all_ages', 0, 0, 1, 1)",
            (wid,),
        )
        conn.commit()

        with mock.patch("core.db.ai_tag_purge.sync_works_fts_in_conn") as mocked_fts:
            res = purge_ai_tags_by_model(self.db, family="wd", model_id="wd-eva02-large-v3", precision=None)

        self.assertEqual(res, {"deleted_media": 1, "affected_works": 1, "deleted_faces": 0})
        mocked_fts.assert_not_called()
        self.assertIsNone(conn.execute("SELECT 1 FROM media_ai_state WHERE media_id = ?", (mid,)).fetchone())
        self.assertIsNone(conn.execute("SELECT 1 FROM work_ai_summary WHERE work_id = ?", (wid,)).fetchone())

    def test_wd_purge_rolls_back_atomically_on_fts_error(self) -> None:
        wid, [mid] = _insert_work_with_media(
            self.db, source="src_a", creator_id=self.cid, work_id="w_rollback"
        )
        upsert_media_ai_batch(self.db, [{
            "media_id": mid, "work_id": wid, "wd_done": 1, "wd_model": "wd-eva02-large-v3",
            "wd_precision": "fp32", "rating_level": "r15",
            "media_tags": [{"tag_name": "rollbacktag", "score": 0.93, "namespace": "general"}],
        }])
        sync_works_fts_batch(self.db, [wid])
        self.assertTrue(_fts_contains(self.db, wid, "rollbacktag"))

        with mock.patch("core.db.ai_tag_purge.sync_works_fts_in_conn", side_effect=RuntimeError("fts boom")):
            with self.assertRaisesRegex(RuntimeError, "fts boom"):
                purge_ai_tags_by_model(self.db, family="wd", model_id="wd-eva02-large-v3", precision=None)

        conn = self.db._get_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM ai_media_tags WHERE media_id = ?", (mid,)).fetchone()[0], 1)
        st = conn.execute("SELECT wd_done, wd_model FROM media_ai_state WHERE media_id = ?", (mid,)).fetchone()
        self.assertIsNotNone(st)
        self.assertEqual(int(st["wd_done"]), 1)
        self.assertEqual(str(st["wd_model"]), "wd-eva02-large-v3")
        self.assertIsNotNone(
            conn.execute("SELECT 1 FROM ai_work_tags WHERE work_id = ? AND tag_name = 'rollbacktag'", (wid,)).fetchone()
        )
        self.assertIsNotNone(conn.execute("SELECT 1 FROM work_ai_summary WHERE work_id = ?", (wid,)).fetchone())
        self.assertTrue(_fts_contains(self.db, wid, "rollbacktag"))

    def test_face_batch_isolation_and_no_n_plus_one(self) -> None:
        pure_face_wids: list[int] = []
        wd_face_wids: list[int] = []
        locked_face_wids: list[int] = []
        items: list[dict[str, Any]] = []

        for idx in range(20):
            wid, [mid] = _insert_work_with_media(
                self.db, source="src_a", creator_id=self.cid, work_id=f"w_f_pure_{idx}"
            )
            pure_face_wids.append(wid)
            items.append({
                "media_id": mid, "work_id": wid, "face_done": 1, "face_model": "buffalo_l",
                "faces": [{"face_index": 0, "bbox": [0, 0, 10, 10], "score": 0.9, "model_name": "buffalo_l"}],
            })
        for idx in range(5):
            wid, [mid] = _insert_work_with_media(
                self.db, source="src_a", creator_id=self.cid, work_id=f"w_f_wd_{idx}"
            )
            wd_face_wids.append(wid)
            items.append({
                "media_id": mid, "work_id": wid, "wd_done": 1, "wd_model": "wd-eva02-large-v3",
                "wd_precision": "fp32", "rating_level": "r15", "face_done": 1, "face_model": "buffalo_l",
                "media_tags": [{"tag_name": "wdkeep", "score": 0.9, "namespace": "general"}],
                "faces": [{"face_index": 0, "bbox": [1, 1, 9, 9], "score": 0.88, "model_name": "buffalo_l"}],
            })
        for idx in range(5):
            wid, [mid] = _insert_work_with_media(
                self.db, source="src_a", creator_id=self.cid, work_id=f"w_f_lock_{idx}"
            )
            locked_face_wids.append(wid)
            items.append({
                "media_id": mid, "work_id": wid, "face_done": 1, "face_model": "buffalo_l",
                "faces": [{"face_index": 0, "bbox": [2, 2, 8, 8], "score": 0.91, "model_name": "buffalo_l"}],
            })
        other_wid, [other_mid] = _insert_work_with_media(
            self.db, source="src_a", creator_id=self.cid, work_id="w_f_other"
        )
        items.append({
            "media_id": other_mid, "work_id": other_wid, "face_done": 1, "face_model": "antelopev2",
            "faces": [{"face_index": 0, "bbox": [3, 3, 7, 7], "score": 0.93, "model_name": "antelopev2"}],
        })
        upsert_media_ai_batch(self.db, items)
        for wid in locked_face_wids:
            set_work_rating_locked(self.db, wid, "r18", locked=True)

        conn = self.db._get_conn()
        traced: list[str] = []
        conn.set_trace_callback(traced.append)
        try:
            res = purge_ai_tags_by_model(self.db, family="face", model_id="buffalo_l", precision=None)
        finally:
            conn.set_trace_callback(None)

        self.assertEqual(res, {"deleted_media": 30, "affected_works": 30, "deleted_faces": 30})
        select_cnt = sum(1 for s in traced if s.lstrip().upper().startswith("SELECT"))
        commit_cnt = sum(1 for s in traced if s.strip().rstrip(";").upper() == "COMMIT")
        self.assertLessEqual(select_cnt, 15, f"Face SELECT 语句过多: {select_cnt}\n" + "\n".join(traced))
        self.assertEqual(commit_cnt, 1, f"Face COMMIT 次数异常: {commit_cnt}")

        for wid in pure_face_wids:
            self.assertIsNone(conn.execute("SELECT 1 FROM media_ai_state WHERE work_id = ?", (wid,)).fetchone())
            self.assertIsNone(conn.execute("SELECT 1 FROM work_ai_summary WHERE work_id = ?", (wid,)).fetchone())
        for wid in wd_face_wids:
            st = conn.execute("SELECT wd_done, face_done, face_model FROM media_ai_state WHERE work_id = ?", (wid,)).fetchone()
            self.assertEqual((int(st["wd_done"]), int(st["face_done"]), str(st["face_model"])), (1, 0, ""))
            summ = conn.execute("SELECT face_count, tagged_media_count, rating_level FROM work_ai_summary WHERE work_id = ?", (wid,)).fetchone()
            self.assertEqual((int(summ["face_count"]), int(summ["tagged_media_count"]), str(summ["rating_level"])), (0, 1, "r15"))
        for wid in locked_face_wids:
            self.assertIsNone(conn.execute("SELECT 1 FROM media_ai_state WHERE work_id = ?", (wid,)).fetchone())
            summ = conn.execute(
                "SELECT rating_locked, rating_level, face_count, tagged_media_count FROM work_ai_summary WHERE work_id = ?",
                (wid,),
            ).fetchone()
            self.assertEqual(
                (int(summ["rating_locked"]), str(summ["rating_level"]), int(summ["face_count"]), int(summ["tagged_media_count"])),
                (1, "r18", 0, 0),
            )
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM media_faces WHERE work_id = ?", (other_wid,)).fetchone()[0], 1)


class TestAiTagPurgeRoutes(unittest.IsolatedAsyncioTestCase):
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
            capabilities=SourceCapabilities(work_as_folder=True),
        )
        self.hub = MultiSourceDatabaseHub()
        self.hub.register_db("src_a", self.db_a)
        self.hub.register_db("src_b", self.db_b)

        ca = _insert_creator(self.db_a, "src_a", "aa")
        cb = _insert_creator(self.db_b, "src_b", "bb")
        wa, [ma1, ma2] = _insert_work_with_media(self.db_a, source="src_a", creator_id=ca, work_id="wa", media_count=2)
        wb, [mb1] = _insert_work_with_media(self.db_b, source="src_b", creator_id=cb, work_id="wb", media_count=1)
        upsert_media_ai_batch(
            self.db_a,
            [
                {"media_id": ma1, "work_id": wa, "wd_done": 1, "wd_model": "wd-eva02-large-v3", "wd_precision": "fp16", "rating_level": "all_ages", "media_tags": [{"tag_name": "t1", "score": 0.9}]},
                {"media_id": ma2, "work_id": wa, "wd_done": 1, "wd_model": "wd-eva02-large-v3", "wd_precision": "fp32", "rating_level": "all_ages", "face_done": 1, "face_model": "buffalo_l", "media_tags": [{"tag_name": "t2", "score": 0.9}], "faces": [{"face_index": 0, "bbox": [0, 0, 1, 1], "score": 0.9, "model_name": "buffalo_l"}]},
            ],
        )
        upsert_media_ai_batch(
            self.db_b,
            [
                {"media_id": mb1, "work_id": wb, "wd_done": 1, "wd_model": "wd-eva02-large-v3", "wd_precision": "fp16", "rating_level": "all_ages", "face_done": 1, "face_model": "buffalo_l", "media_tags": [{"tag_name": "t3", "score": 0.9}], "faces": [{"face_index": 0, "bbox": [0, 0, 1, 1], "score": 0.9, "model_name": "buffalo_l"}]},
            ],
        )

    def tearDown(self) -> None:
        self.hub.close_all()
        self.tmp.cleanup()

    async def test_coverage_buckets_and_purge_multi_db(self) -> None:
        srv = _FakeServer(self.hub)
        self.assertTrue(await handle_ai_tagger_routes(
            _make_ctx(srv, "GET", "/api/ai-tag/models/coverage"),
        ))
        self.assertEqual(srv.last_status, 200)
        g = srv.last_json["global"]
        self.assertIn("wd-eva02-large-v3", g["wd_models"])
        self.assertIn("buffalo_l", g["face_models"])
        self.assertEqual(
            g["wd_model_precisions"],
            [
                {"model_id": "wd-eva02-large-v3", "precision": "fp16", "works": 2, "media": 2},
                {"model_id": "wd-eva02-large-v3", "precision": "fp32", "works": 1, "media": 1},
            ],
        )
        self.assertEqual(
            g["buckets"],
            [
                {"family": "wd", "model_id": "wd-eva02-large-v3", "precision": "fp16", "works": 2, "media": 2},
                {"family": "wd", "model_id": "wd-eva02-large-v3", "precision": "fp32", "works": 1, "media": 1},
                {"family": "face", "model_id": "buffalo_l", "precision": None, "works": 2, "media": 2},
            ],
        )

        # 正常跨多库删除 FP16 并触发 WS 广播
        self.assertTrue(await handle_ai_tagger_routes(
            _make_ctx(srv, "POST", "/api/ai-tag/models/purge", {"family": "wd", "model_id": "wd-eva02-large-v3", "precision": "fp16"}),
        ))
        self.assertEqual(srv.last_status, 200)
        self.assertEqual(
            srv.last_json,
            {
                "ok": True,
                "family": "wd",
                "model_id": "wd-eva02-large-v3",
                "precision": "fp16",
                "deleted_media": 2,
                "affected_works": 2,
                "deleted_faces": 0,
            },
        )
        self.assertEqual(len(srv.events), 1)
        self.assertEqual(srv.events[0]["type"], "work_tags_updated")
        self.assertEqual(srv.events[0]["data"]["action"], "ai_model_purged")

        # 覆盖率仅剩 fp32 与 face
        cov_b = get_model_coverage_stats(self.db_b)
        self.assertEqual(cov_b["wd_model_precisions"], [])
        self.assertIn("buffalo_l", cov_b["face_models"])

    async def test_purge_conflict_409_guards(self) -> None:
        cases = [
            _FakeServer(self.hub, lib_busy=True),
            _FakeServer(self.hub, jobs=[{"status": "queued"}]),
            _FakeServer(self.hub, jobs=[{"status": "running"}]),
            _FakeServer(self.hub, refresher_running=True),
        ]
        for srv in cases:
            self.assertTrue(await handle_ai_tagger_routes(
                _make_ctx(srv, "POST", "/api/ai-tag/models/purge", {"family": "wd", "model_id": "wd-eva02-large-v3", "precision": "fp16"}),
            ))
            self.assertEqual(srv.last_status, 409)
            self.assertFalse(srv.last_json["ok"])
            self.assertIn("请先停止", srv.last_json["error"])
            self.assertEqual(srv.events, [])

    async def test_purge_bad_params_400(self) -> None:
        srv = _FakeServer(self.hub)
        bad_bodies = [
            {"family": "other", "model_id": "wd-eva02-large-v3", "precision": None},
            {"family": "wd", "model_id": "", "precision": "fp16"},
            {"family": "wd", "model_id": "wd-eva02-large-v3", "precision": "int8"},
        ]
        for body in bad_bodies:
            self.assertTrue(await handle_ai_tagger_routes(
                _make_ctx(srv, "POST", "/api/ai-tag/models/purge", body),
            ))
            self.assertEqual(srv.last_status, 400)
            self.assertFalse(srv.last_json["ok"])

        self.assertTrue(await handle_ai_tagger_routes(
            _make_ctx(srv, "POST", "/api/ai-tag/models/purge", raw_bytes=b"{invalid"),
        ))
        self.assertEqual(srv.last_status, 400)


if __name__ == "__main__":
    unittest.main()
