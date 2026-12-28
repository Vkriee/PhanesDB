"""WD14 / Face 无痛换模型增量升级与旧标签原子替换验收测试。"""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
import unittest
from typing import Any

from PIL import Image

from core.db import MediaDatabase
from core.db.capabilities import SourceCapabilities
from core.tagger.pipeline import TaggingJobOptions, run_folder_tagging_pipeline


def _seed_two_works(db: MediaDatabase, lib_root: str) -> tuple[int, list[int], dict[int, list[int]]]:
    ts = int(time.time())
    os.makedirs(os.path.join(lib_root, "maker"), exist_ok=True)
    wids: list[int] = []
    mmap: dict[int, list[int]] = {}
    with db._write_lock:
        conn = db._get_conn()
        cid = int(
            conn.execute(
                "INSERT INTO creators (source, handle, display_name, folder_rel_path, updated_at) VALUES (?, ?, ?, ?, ?)",
                ("demo", "maker", "Maker", "maker", ts),
            ).lastrowid
        )
        for ext_id, pages in (("m1", 2), ("m2", 1)):
            wid = int(
                conn.execute(
                    "INSERT INTO works (source, creator_id, work_id, title, content_text, published_at, crawled_at, "
                    "media_count, cover_rel_path, tags_json) VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, '[]')",
                    ("demo", cid, ext_id, f"Work {ext_id}", ts, ts, pages, f"maker/{ext_id}_0.jpg"),
                ).lastrowid
            )
            wids.append(wid)
            mids: list[int] = []
            for p in range(pages):
                rel = f"maker/{ext_id}_{p}.jpg"
                Image.new("RGB", (64, 64), color=(80, 120, 160)).save(os.path.join(lib_root, rel))
                mid = int(
                    conn.execute(
                        "INSERT INTO media_files (work_id, media_index, rel_path, media_type, width, height) "
                        "VALUES (?, ?, ?, 'image', 64, 64)",
                        (wid, p, rel),
                    ).lastrowid
                )
                mids.append(mid)
            mmap[wid] = mids
        conn.commit()
    return cid, wids, mmap


class _ModelAwareMockWorker:
    """按 model_id 产出不同标签与人脸框的模拟推理客户端。"""

    def __init__(self) -> None:
        self.tagger_invocations: list[tuple[str, list[int]]] = []
        self.face_invocations: list[tuple[str, list[int]]] = []

    async def run_batch_tagger(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
        mids = [int(it["media_id"]) for it in items]
        self.tagger_invocations.append((model_id, mids))
        prefix = "old_swin" if "swinv2" in model_id else "new_eva02"
        results = []
        for mid in mids:
            results.append({
                "media_id": mid,
                "ok": True,
                "slice_count": 1,
                "tags": [
                    {"name": f"{prefix}_only_tag", "namespace": "general", "score": 0.92},
                    {"name": f"{prefix}_char", "namespace": "character", "score": 0.90},
                ],
                "rating_probs": {"general": 0.9, "sensitive": 0.06, "questionable": 0.02, "explicit": 0.02},
            })
        return {"model_id": model_id, "results": results, "pacing_ms": 0.0}

    async def run_batch_face(self, *, model_id: str, items: list[dict[str, Any]], **kwargs) -> dict[str, Any]:
        mids = [int(it["media_id"]) for it in items]
        self.face_invocations.append((model_id, mids))
        results = []
        for mid in mids:
            results.append({
                "media_id": mid,
                "ok": True,
                "faces": [{"face_index": 0, "bbox": [5, 5, 50, 50], "score": 0.95}],
            })
        return {"model_id": model_id, "results": results, "pacing_ms": 0.0}


class TestModelSwitchingIncrementalUpgrade(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = os.path.join(self.tmpdir.name, "plugins", "demo", "data")
        self.lib_root = os.path.join(self.tmpdir.name, "library")
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.lib_root, exist_ok=True)
        self.db = MediaDatabase(os.path.join(self.data_dir, "demo.db"), library_root=self.lib_root)

    def tearDown(self) -> None:
        self.db.close_all()
        self.tmpdir.cleanup()

    def test_wd_swinv2_to_eva02_incremental_upgrade(self) -> None:
        cid, _wids, _mmap = _seed_two_works(self.db, self.lib_root)
        worker = _ModelAwareMockWorker()
        opts = TaggingJobOptions(source="demo", creator_id=cid, gallery_sampling="all_images", batch_size=2)

        # 阶段 A：轻量档首次打标（wd-swinv2-tagger-v3）
        cfg_light = {"active_wd_model": "wd-swinv2-tagger-v3"}
        r1 = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker,  # type: ignore[arg-type]
                options=opts,
                ai_settings=cfg_light,
            )
        )
        self.assertEqual(r1.processed_media, 3)

        # 阶段 B：同模型配置再次运行（force_recompute=False）-> 全量跳过，零推理
        worker.tagger_invocations.clear()
        r2 = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker,  # type: ignore[arg-type]
                options=opts,
                ai_settings=cfg_light,
            )
        )
        self.assertEqual(r2.processed_media, 0)
        self.assertEqual(r2.skipped_media, 3)
        self.assertEqual(worker.tagger_invocations, [])

        # 阶段 C：升级 WD14（wd-swinv2 -> wd-eva02）
        cfg_wd_upgraded = {"active_wd_model": "wd-eva02-large-v3"}
        r3 = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker,  # type: ignore[arg-type]
                options=opts,
                ai_settings=cfg_wd_upgraded,
            )
        )
        self.assertEqual(r3.processed_media, 3)
        self.assertGreater(len(worker.tagger_invocations), 0)

        conn = self.db._get_conn()
        # 验证旧 WD14 标签零残留（ai_work_tags 与 ai_media_tags 均无 old_swin_*）
        old_wt = conn.execute("SELECT COUNT(*) FROM ai_work_tags WHERE tag_name LIKE 'old_swin%'").fetchone()[0]
        old_mt = conn.execute("SELECT COUNT(*) FROM ai_media_tags WHERE tag_name LIKE 'old_swin%'").fetchone()[0]
        new_wt = conn.execute("SELECT COUNT(*) FROM ai_work_tags WHERE tag_name LIKE 'new_eva02%'").fetchone()[0]
        self.assertEqual(old_wt, 0)
        self.assertEqual(old_mt, 0)
        self.assertEqual(new_wt, 4)  # 2 个作品 × 2 个新标签

    def test_face_model_switch_incremental(self) -> None:
        # 注入图集能力以验证 cover_only 抽样语义（非图集按方案 A 始终全量打标）
        self.db.set_capabilities(SourceCapabilities(work_as_folder=True))
        cid, _wids, _mmap = _seed_two_works(self.db, self.lib_root)
        worker = _ModelAwareMockWorker()
        opts = TaggingJobOptions(
            source="demo",
            creator_id=cid,
            enable_wd14=False,
            enable_rating=False,
            enable_face_extract=True,
            gallery_sampling="cover_only",
        )
        r1 = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker,  # type: ignore[arg-type]
                options=opts,
                ai_settings={"active_face_model": "buffalo_l"},
            )
        )
        self.assertEqual(r1.processed_media, 2)

        # 同模型再跑全量跳过
        worker.face_invocations.clear()
        r_skip = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker,  # type: ignore[arg-type]
                options=opts,
                ai_settings={"active_face_model": "buffalo_l"},
            )
        )
        self.assertEqual(r_skip.processed_media, 0)
        self.assertEqual(r_skip.skipped_media, 2)

        # 换人脸检测模型 -> 自动识别 face_model != active_face_model 增量重跑
        r2 = asyncio.run(
            run_folder_tagging_pipeline(
                db=self.db,
                worker_client=worker,  # type: ignore[arg-type]
                options=opts,
                ai_settings={"active_face_model": "buffalo_s"},
            )
        )
        self.assertEqual(r2.processed_media, 2)
        conn = self.db._get_conn()
        models = {r[0] for r in conn.execute("SELECT DISTINCT model_name FROM media_faces").fetchall()}
        self.assertEqual(models, {"buffalo_s"})


if __name__ == "__main__":
    unittest.main()
