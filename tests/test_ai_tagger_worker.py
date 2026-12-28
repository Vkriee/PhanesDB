"""Phase 4 验收测试：隔离推理子进程 NDJSON-RPC、pacing 让步、空闲卸载与崩溃自动拉起。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import textwrap
import unittest

import numpy as np
from PIL import Image

from core.tagger.engines.face import FaceDetection
from core.tagger.engines.tagger import TagPrediction, TaggerResult
from core.tagger.worker_client import TaggerWorkerClient, WorkerProcessError, resolve_ai_python_executable
from core.tagger.worker_proc import (
    DEFAULT_UI_BUSY_PACING_MS,
    PACING_MODE_MS,
    PACING_PROFILES,
    InferenceWorkerServer,
)


class _FakeTaggerEngine:
    def __init__(self, model_id: str) -> None:
        self.model_id = model_id

    def predict_media(self, prepared, *, top_k=60, store_thresholds=None) -> TaggerResult:
        return TaggerResult(
            model_id=self.model_id,
            tags=[
                TagPrediction(name=f"tag_{self.model_id}", namespace="general", score=0.91),
                TagPrediction(name="heroine", namespace="character", score=0.88),
            ],
            rating_probs={"general": 0.9, "sensitive": 0.08, "questionable": 0.01, "explicit": 0.01},
            slice_count=len(prepared.tensors),
        )


class _FakeFaceEngine:
    def __init__(self, model_id: str) -> None:
        self.model_id = model_id

    def detect_faces(self, image, *, score_thresh=0.5, iou_thresh=0.4, max_faces=16):
        return [
            FaceDetection(
                bbox=(10.0, 20.0, 110.0, 120.0),
                score=0.95,
                landmarks=np.array([[30.0, 40.0], [70.0, 40.0], [50.0, 60.0], [35.0, 80.0], [65.0, 80.0]], dtype=np.float32),
            )
        ]


class TestInferenceWorkerServerUnit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.img_path = os.path.join(self.tmpdir.name, "sample.jpg")
        Image.new("RGB", (64, 64), color=(120, 180, 220)).save(self.img_path)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_commands_model_swap_and_dynamic_pacing(self) -> None:
        now = [100.0]
        sleeps: list[float] = []
        created_models: list[str] = []

        def fake_factory(profile, **kwargs):
            created_models.append(profile.model_id)
            if profile.family in ("tagger", "tagger_danbooru"):
                return _FakeTaggerEngine(profile.model_id)
            return _FakeFaceEngine(profile.model_id)

        srv = InferenceWorkerServer(
            models_root=self.tmpdir.name,
            pacing_mode="fast",
            sleep_fn=lambda s: sleeps.append(round(s * 1000.0, 2)),
            clock_fn=lambda: now[0],
            engine_factory=fake_factory,
        )

        # 1. health & load_profile + 同族切换自动卸载旧模型
        h = srv.handle_command("health")
        self.assertEqual(h["status"], "ok")
        self.assertEqual(h["pacing_ms"], 5.0)

        r1 = srv.handle_command("load_profile", {"model_id": "wd-swinv2-tagger-v3", "provider": "CPUExecutionProvider"})
        self.assertEqual(r1["loaded_models"]["tagger"], "wd-swinv2-tagger-v3")
        r2 = srv.handle_command("load_profile", {"model_id": "wd-eva02-large-v3", "provider": "CPUExecutionProvider"})
        self.assertEqual(r2["loaded_models"]["tagger"], "wd-eva02-large-v3")
        self.assertEqual(created_models, ["wd-swinv2-tagger-v3", "wd-eva02-large-v3"])

        # 2. 正常批打标 pacing = 5ms (fast)
        tag_res = srv.handle_command(
            "run_batch_tagger",
            {"model_id": "wd-eva02-large-v3", "provider": "CPUExecutionProvider", "items": [{"media_id": 1, "path": self.img_path}]},
        )
        self.assertTrue(tag_res["results"][0]["ok"])
        self.assertEqual(tag_res["pacing_ms"], 5.0)
        self.assertEqual(sleeps[-1], 5.0)

        # 3. 前台忙碌期动态延长 pacing 至 60ms（可中断短片段累加），TTL 过期后回落
        sleeps.clear()
        p_res = srv.handle_command("set_pacing", {"ui_busy_ms": 60.0, "ui_busy_ttl_s": 2.0})
        self.assertEqual(p_res["effective_pacing_ms"], 60.0)
        tag_res2 = srv.handle_command(
            "run_batch_tagger",
            {"model_id": "wd-eva02-large-v3", "provider": "CPUExecutionProvider", "items": [{"media_id": 1, "path": self.img_path}]},
        )
        self.assertTrue(tag_res2["results"][0]["ok"])
        self.assertEqual(tag_res2["pacing_ms"], 60.0)
        self.assertAlmostEqual(sum(sleeps), 60.0, places=2)
        self.assertTrue(all(s <= 25.0 for s in sleeps))

        now[0] += 3.0  # TTL 过期
        sleeps.clear()
        face_res = srv.handle_command(
            "run_batch_face",
            {"model_id": "buffalo_l", "provider": "CPUExecutionProvider", "items": [{"media_id": 1, "path": self.img_path}]},
        )
        self.assertTrue(face_res["results"][0]["ok"])
        self.assertEqual(len(face_res["results"][0]["faces"]), 1)
        self.assertNotIn("embedding", face_res["results"][0]["faces"][0])
        self.assertEqual(sleeps[-1], 5.0)

        # 4. 卸载与关机
        un = srv.handle_command("unload_models", {"family": "face"})
        self.assertNotIn("face", un["loaded_models"])
        sd = srv.handle_command("shutdown")
        self.assertTrue(sd["shutdown"])
        self.assertTrue(srv.shutdown_requested)

    def test_max_pacing_ignores_ui_busy_and_uses_batch_predict(self) -> None:
        from unittest import mock
        from core.tagger.engines.preprocess import PrefetchItem, PreparedMedia

        self.assertEqual(PACING_MODE_MS["max"], 0.0)
        sleeps: list[float] = []
        batch_calls: list[int] = []
        single_calls: list[str] = []
        prefetch_kwargs_seen: list[dict] = []

        class _BatchTaggerEngine:
            def __init__(self, model_id: str) -> None:
                self.model_id = model_id

            def predict_batch(self, prepared_list, *, top_k=60, store_thresholds=None):
                batch_calls.append(len(prepared_list))
                return [
                    TaggerResult(
                        model_id=self.model_id,
                        tags=[TagPrediction(name=f"t_{os.path.basename(p.path)}", namespace="general", score=0.9)],
                        rating_probs={"general": 0.9, "sensitive": 0.05, "questionable": 0.03, "explicit": 0.02},
                        slice_count=len(p.tensors),
                    )
                    for p in prepared_list
                ]

            def predict_media(self, prepared, *, top_k=60, store_thresholds=None):
                single_calls.append(os.path.basename(prepared.path))
                return TaggerResult(
                    model_id=self.model_id,
                    tags=[TagPrediction(name=f"t_{os.path.basename(prepared.path)}", namespace="general", score=0.9)],
                    rating_probs={"general": 0.9, "sensitive": 0.05, "questionable": 0.03, "explicit": 0.02},
                    slice_count=len(prepared.tensors),
                )

        def _fake_iter(items, profile, **kwargs):
            prefetch_kwargs_seen.append(dict(kwargs))
            for it in items:
                prep = PreparedMedia(
                    path=str(it["path"]),
                    media_kind="image",
                    tensors=[np.zeros((8, 8, 3), dtype=np.float32)],
                    slice_indices=[0],
                    orig_size=(8, 8),
                )
                yield PrefetchItem(item=it, prepared=prep, error=None)

        srv = InferenceWorkerServer(
            models_root=self.tmpdir.name,
            pacing_mode="MAX",
            sleep_fn=lambda s: sleeps.append(s),
            clock_fn=lambda: 100.0,
            engine_factory=lambda profile, **kw: _BatchTaggerEngine(profile.model_id),
        )
        # 即使 ui_busy 生效，max 档位仍返回 0.0ms 且不休眠
        p_res = srv.handle_command("set_pacing", {"ui_busy_ms": 60.0, "ui_busy_ttl_s": 10.0})
        self.assertEqual(p_res["pacing_mode"], "max")
        self.assertEqual(p_res["effective_pacing_ms"], 0.0)
        self.assertEqual(srv.handle_command("health")["pacing_ms"], 0.0)

        items = [{"media_id": i, "path": os.path.join(self.tmpdir.name, f"img_{i}.jpg")} for i in range(5)]
        with mock.patch("core.tagger.worker_proc.iter_prefetched_media", side_effect=_fake_iter):
            res = srv.handle_command(
                "run_batch_tagger",
                {
                    "model_id": "wd-swinv2-tagger-v3",
                    "provider": "CPUExecutionProvider",
                    "items": items,
                    "prefetch_workers": 5,
                    "gpu_batch_size": 2,
                },
            )
            # 非 max 档位（临时切换为 fast）保持低优先级与小队列，且逐张推理
            srv.handle_command("set_pacing", {"pacing_mode": "fast"})
            res_fast = srv.handle_command(
                "run_batch_tagger",
                {
                    "model_id": "wd-swinv2-tagger-v3",
                    "provider": "CPUExecutionProvider",
                    "items": items[:2],
                },
            )
            # 全局 fast 模式下，单次请求传 pacing_mode="max" 亦走批推理且不休眠、不破坏全局模式
            res_override = srv.handle_command(
                "run_batch_tagger",
                {
                    "model_id": "wd-swinv2-tagger-v3",
                    "provider": "CPUExecutionProvider",
                    "items": items[:2],
                    "pacing_mode": "max",
                    "gpu_batch_size": 4,
                },
            )

        self.assertEqual(res["pacing_ms"], 0.0)
        self.assertEqual([r["media_id"] for r in res["results"]], [0, 1, 2, 3, 4])
        self.assertTrue(all(r["ok"] for r in res["results"]))
        self.assertEqual(batch_calls, [2, 2, 2])
        self.assertEqual(prefetch_kwargs_seen[0]["num_workers"], 5)
        self.assertEqual(prefetch_kwargs_seen[0]["max_queue_size"], 24)
        self.assertFalse(prefetch_kwargs_seen[0]["lower_priority"])

        # fast 档位验证：2 线程、queue=4、lower_priority=True、逐图 ui_busy 生效 (60ms * 2 = 120ms)
        self.assertEqual(prefetch_kwargs_seen[1]["num_workers"], 2)
        self.assertEqual(prefetch_kwargs_seen[1]["max_queue_size"], 4)
        self.assertTrue(prefetch_kwargs_seen[1]["lower_priority"])
        self.assertEqual(res_fast["pacing_ms"], 120.0)
        self.assertEqual(single_calls, ["img_4.jpg", "img_0.jpg", "img_1.jpg"])
        self.assertAlmostEqual(sum(sleeps) * 1000.0, 120.0, places=2)

        # 单次 override 不破坏全局 fast 模式
        self.assertEqual(res_override["pacing_ms"], 0.0)
        self.assertEqual(srv.handle_command("health")["pacing_mode"], "fast")

        # 非法模式保持当前档位；数值 >0ms 覆盖可从 max 安全退出至 balanced (ui_busy=90ms)
        srv.handle_command("set_pacing", {"pacing_mode": "max"})
        self.assertEqual(srv.handle_command("set_pacing", {"pacing_mode": "bogus"})["pacing_mode"], "max")
        self.assertEqual(srv.handle_command("set_pacing", {"pacing_ms": 25.0})["effective_pacing_ms"], 90.0)

    def test_static_batch_one_model_auto_fallback_no_drop(self) -> None:
        from unittest import mock
        from core.tagger.engines.preprocess import PrefetchItem, PreparedMedia

        batch_attempts: list[int] = []
        single_attempts: list[str] = []

        class _StaticBatchOneEngine:
            def __init__(self, model_id: str) -> None:
                self.model_id = model_id

            def predict_batch(self, prepared_list, *, top_k=60, store_thresholds=None):
                batch_attempts.append(len(prepared_list))
                raise RuntimeError("[ONNXRuntimeError] : 2 : INVALID_ARGUMENT : Got invalid dimensions for input: expected: 1, got: 3")

            def predict_media(self, prepared, *, top_k=60, store_thresholds=None):
                single_attempts.append(os.path.basename(prepared.path))
                return TaggerResult(
                    model_id=self.model_id,
                    tags=[TagPrediction(name="ok", namespace="general", score=0.85)],
                    rating_probs={"general": 0.95, "sensitive": 0.03, "questionable": 0.01, "explicit": 0.01},
                    slice_count=len(prepared.tensors),
                )

        def _fake_iter(items, profile, **kwargs):
            for it in items:
                prep = PreparedMedia(
                    path=str(it["path"]),
                    media_kind="image",
                    tensors=[np.zeros((8, 8, 3), dtype=np.float32)],
                    slice_indices=[0],
                    orig_size=(8, 8),
                )
                yield PrefetchItem(item=it, prepared=prep, error=None)

        srv = InferenceWorkerServer(
            models_root=self.tmpdir.name,
            pacing_mode="max",
            sleep_fn=lambda _s: None,
            engine_factory=lambda profile, **kw: _StaticBatchOneEngine(profile.model_id),
        )
        items1 = [{"media_id": i, "path": os.path.join(self.tmpdir.name, f"b1_{i}.jpg")} for i in range(4)]
        items2 = [{"media_id": i + 10, "path": os.path.join(self.tmpdir.name, f"b2_{i}.jpg")} for i in range(3)]

        with mock.patch("core.tagger.worker_proc.iter_prefetched_media", side_effect=_fake_iter):
            r1 = srv.handle_command(
                "run_batch_tagger",
                {"model_id": "wd-eva02-large-v3", "provider": "CPUExecutionProvider", "items": items1, "gpu_batch_size": 3},
            )
            r2 = srv.handle_command(
                "run_batch_tagger",
                {"model_id": "wd-eva02-large-v3", "provider": "CPUExecutionProvider", "items": items2, "gpu_batch_size": 3},
            )

        self.assertIn("wd-eva02-large-v3", srv._static_batch_one_models)
        # 仅在首次 chunk 触发一次异常，本批剩余与后续批次均不再调用 predict_batch
        self.assertEqual(len(batch_attempts), 1)
        self.assertEqual(len(single_attempts), 7)
        self.assertEqual([r["media_id"] for r in r1["results"]], [0, 1, 2, 3])
        self.assertTrue(all(r["ok"] for r in r1["results"]))
        self.assertEqual([r["media_id"] for r in r2["results"]], [10, 11, 12])
        self.assertTrue(all(r["ok"] for r in r2["results"]))

    def test_prefetch_lower_priority_flag_and_predict_batch_consistency(self) -> None:
        from types import SimpleNamespace
        from unittest import mock
        from core.tagger.engines.preprocess import PreparedMedia, iter_prefetched_media
        from core.tagger.engines.tagger import OnnxTaggerEngine, TagLabelSpec
        from core.tagger.models import get_model_profile

        profile = get_model_profile("wd-swinv2-tagger-v3")
        with mock.patch("core.tagger.engines.preprocess.lower_current_thread_priority") as m_lower:
            list(iter_prefetched_media([self.img_path], profile, num_workers=1, lower_priority=False))
            self.assertEqual(m_lower.call_count, 0)
            list(iter_prefetched_media([self.img_path], profile, num_workers=1, lower_priority=True))
            self.assertEqual(m_lower.call_count, 1)

        labels = [
            TagLabelSpec("general", "rating"),
            TagLabelSpec("sensitive", "rating"),
            TagLabelSpec("questionable", "rating"),
            TagLabelSpec("explicit", "rating"),
            TagLabelSpec("1girl", "general"),
            TagLabelSpec("hatsune_miku", "character"),
        ]
        # 两条媒体：第 1 条 1 切片，第 2 条 2 切片（长条漫）
        out_table = np.array(
            [
                [0.90, 0.05, 0.03, 0.02, 0.80, 0.10],
                [0.20, 0.75, 0.03, 0.02, 0.60, 0.88],
                [0.10, 0.20, 0.05, 0.92, 0.95, 0.20],
            ],
            dtype=np.float32,
        )

        class _BatchSession:
            def get_inputs(self):
                return [SimpleNamespace(name="input")]

            def run(self, _out, feed):
                batch = feed["input"]
                idxs = [int(round(float(x[0, 0, 0]))) for x in batch]
                return [out_table[idxs]]

        engine = OnnxTaggerEngine(profile, session=_BatchSession(), labels=labels)
        t0 = np.full((4, 4, 3), 0.0, dtype=np.float32)
        t1 = np.full((4, 4, 3), 1.0, dtype=np.float32)
        t2 = np.full((4, 4, 3), 2.0, dtype=np.float32)
        p1 = PreparedMedia("a.jpg", "image", [t0], [0], (4, 4))
        p2 = PreparedMedia("b.png", "long_strip", [t1, t2], [0, 1], (4, 16))

        self.assertEqual(engine.predict_batch([]), [])
        b_res = engine.predict_batch([p1, p2], top_k=10)
        s1 = engine.predict_media(p1, top_k=10)
        s2 = engine.predict_media(p2, top_k=10)
        self.assertEqual([r.to_dict() for r in b_res], [s1.to_dict(), s2.to_dict()])

        # 输出 batch 维度异常时显式抛 RuntimeError 供 worker_proc 自动降级
        class _BadShapeSession:
            def get_inputs(self):
                return [SimpleNamespace(name="input")]

            def run(self, _out, _feed):
                return [out_table[:1]]

        bad_engine = OnnxTaggerEngine(profile, session=_BadShapeSession(), labels=labels)
        with self.assertRaisesRegex(RuntimeError, "shape mismatch"):
            bad_engine.predict_batch([p1, p2])

    def test_pacing_profiles_hot_switch_stale_seq_and_shutdown_cleanup(self) -> None:
        from unittest import mock
        from core.tagger.engines.preprocess import PrefetchItem, PreparedMedia

        # 1. 验证 4 档参数梯度
        self.assertEqual(PACING_PROFILES["eco"], {"num_workers": 1, "max_queue_size": 2, "gpu_batch_size": 1, "lower_priority": True, "per_item_sleep_ms": 50.0, "ui_busy_sleep_ms": 150.0})
        self.assertEqual(PACING_PROFILES["balanced"], {"num_workers": 1, "max_queue_size": 3, "gpu_batch_size": 1, "lower_priority": True, "per_item_sleep_ms": 20.0, "ui_busy_sleep_ms": 90.0})
        self.assertEqual(PACING_PROFILES["fast"], {"num_workers": 2, "max_queue_size": 4, "gpu_batch_size": 1, "lower_priority": True, "per_item_sleep_ms": 5.0, "ui_busy_sleep_ms": 60.0})
        self.assertEqual(PACING_PROFILES["max"]["max_queue_size"], 24)
        self.assertEqual(PACING_PROFILES["max"]["gpu_batch_size"], 16)
        self.assertFalse(PACING_PROFILES["max"]["lower_priority"])
        self.assertEqual(PACING_PROFILES["max"]["per_item_sleep_ms"], 0.0)
        self.assertEqual(PACING_PROFILES["max"]["ui_busy_sleep_ms"], 0.0)

        # 2. 批内实时热切 max -> eco -> max + 过期 pacing_seq 不得回滚全局模式
        sleeps_ms: list[float] = []
        srv_ref: list[InferenceWorkerServer] = []
        seen_count = [0]

        class _SwitchEngine:
            def __init__(self, model_id: str) -> None:
                self.model_id = model_id

            def predict_media(self, prepared, *, top_k=60, store_thresholds=None):
                seen_count[0] += 1
                # 第 1 张后切至 eco（触发 150ms ui_busy 让步），第 3 张后切回 max（立即 0ms）
                if seen_count[0] == 1:
                    srv_ref[0].handle_command("set_pacing", {"pacing_mode": "eco", "pacing_seq": 2})
                elif seen_count[0] == 3:
                    srv_ref[0].handle_command("set_pacing", {"pacing_mode": "max", "pacing_seq": 3})
                return TaggerResult(
                    model_id=self.model_id,
                    tags=[TagPrediction(name="ok", namespace="general", score=0.9)],
                    rating_probs={"general": 0.9, "sensitive": 0.05, "questionable": 0.03, "explicit": 0.02},
                    slice_count=len(prepared.tensors),
                )

        srv = InferenceWorkerServer(
            models_root=self.tmpdir.name,
            pacing_mode="max",
            sleep_fn=lambda s: sleeps_ms.append(round(s * 1000.0, 2)),
            clock_fn=lambda: 100.0,
            engine_factory=lambda profile, **kw: _SwitchEngine(profile.model_id),
        )
        srv_ref.append(srv)
        srv.handle_command("set_pacing", {"ui_busy_ms": 60.0, "ui_busy_ttl_s": 10.0, "pacing_seq": 1})

        def _fake_iter(items, profile, **kwargs):
            for it in items:
                prep = PreparedMedia(str(it["path"]), "image", [np.zeros((4, 4, 3), dtype=np.float32)], [0], (4, 4))
                yield PrefetchItem(item=it, prepared=prep, error=None)

        items = [{"media_id": i, "path": os.path.join(self.tmpdir.name, f"sw_{i}.jpg")} for i in range(4)]
        with mock.patch("core.tagger.worker_proc.iter_prefetched_media", side_effect=_fake_iter):
            res = srv.handle_command(
                "run_batch_tagger",
                {"model_id": "wd-swinv2-tagger-v3", "provider": "CPUExecutionProvider", "items": items, "pacing_mode": "max", "pacing_seq": 1},
            )
            # 过期 pacing_seq=1 传 max 不得覆盖当前 seq=3 / 之后 seq=4 的 eco
            srv.handle_command("set_pacing", {"pacing_mode": "eco", "pacing_seq": 4})
            sleeps_ms.clear()
            res_stale = srv.handle_command(
                "run_batch_tagger",
                {"model_id": "wd-swinv2-tagger-v3", "provider": "CPUExecutionProvider", "items": items[:1], "pacing_mode": "max", "pacing_seq": 1},
            )

        self.assertEqual([r["media_id"] for r in res["results"]], [0, 1, 2, 3])
        self.assertTrue(all(r["ok"] for r in res["results"]))
        # 第 2、3 张处于 eco + ui_busy -> 150ms * 2 = 300ms；第 1、4 张处于 max -> 0ms
        self.assertEqual(res["pacing_ms"], 300.0)
        self.assertEqual(res_stale["pacing_ms"], 150.0)
        self.assertEqual(srv.handle_command("health")["pacing_mode"], "eco")

        with mock.patch("core.tagger.worker_proc.shutdown_prefetch_pool") as m_sd:
            srv.handle_command("shutdown")
            m_sd.assert_called_once()

    def test_tensor_capped_batching_for_long_strips_and_static_fallback(self) -> None:
        from unittest import mock
        from core.tagger.engines.preprocess import PrefetchItem, PreparedMedia

        batch_tensor_totals: list[int] = []
        single_tensor_totals: list[int] = []

        class _TensorCheckEngine:
            def __init__(self, model_id: str) -> None:
                self.model_id = model_id

            def predict_batch(self, prepared_list, *, top_k=60, store_thresholds=None):
                batch_tensor_totals.append(sum(len(p.tensors) for p in prepared_list))
                return [
                    TaggerResult(
                        model_id=self.model_id,
                        tags=[TagPrediction(name="strip", namespace="general", score=0.9)],
                        rating_probs={"general": 0.9, "sensitive": 0.05, "questionable": 0.03, "explicit": 0.02},
                        slice_count=len(p.tensors),
                    )
                    for p in prepared_list
                ]

            def predict_media(self, prepared, *, top_k=60, store_thresholds=None):
                single_tensor_totals.append(len(prepared.tensors))
                return TaggerResult(
                    model_id=self.model_id,
                    tags=[TagPrediction(name="single", namespace="general", score=0.9)],
                    rating_probs={"general": 0.9, "sensitive": 0.05, "questionable": 0.03, "explicit": 0.02},
                    slice_count=len(prepared.tensors),
                )

        # 5 张 5 切片长条漫 + 1 张 1 切片 + 1 张 18 切片（超上限单独推理）
        slice_counts = [5, 5, 5, 5, 1, 5, 18]
        items = [{"media_id": i, "path": os.path.join(self.tmpdir.name, f"ls_{i}.png")} for i in range(len(slice_counts))]

        def _fake_iter(it_list, profile, **kwargs):
            for it, sc in zip(it_list, slice_counts):
                tensors = [np.zeros((4, 4, 3), dtype=np.float32) for _ in range(sc)]
                prep = PreparedMedia(str(it["path"]), "long_strip" if sc > 1 else "image", tensors, list(range(sc)), (4, 4 * sc))
                yield PrefetchItem(item=it, prepared=prep, error=None)

        srv = InferenceWorkerServer(
            models_root=self.tmpdir.name,
            pacing_mode="max",
            sleep_fn=lambda _s: None,
            engine_factory=lambda profile, **kw: _TensorCheckEngine(profile.model_id),
        )
        with mock.patch("core.tagger.worker_proc.iter_prefetched_media", side_effect=_fake_iter):
            res = srv.handle_command(
                "run_batch_tagger",
                {"model_id": "wd-swinv2-tagger-v3", "provider": "CPUExecutionProvider", "items": items, "gpu_batch_size": 16},
            )

        self.assertEqual([r["media_id"] for r in res["results"]], list(range(len(slice_counts))))
        self.assertTrue(all(r["ok"] for r in res["results"]))
        self.assertTrue(batch_tensor_totals)
        self.assertTrue(all(total <= 16 for total in batch_tensor_totals), msg=f"batch 超过 16 张量上限: {batch_tensor_totals}")
        # [5,5,5]=15, [5,1,5]=11, [18] 单独走 predict_media
        self.assertEqual(batch_tensor_totals, [15, 11])
        self.assertEqual(single_tensor_totals, [18])


class TestWorkerClientSubprocessLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.flag_file = os.path.join(self.tmpdir.name, "crash_once.flag")
        self.stub_script = os.path.join(self.tmpdir.name, "stub_worker.py")
        with open(self.stub_script, "w", encoding="utf-8") as f:
            f.write(
                textwrap.dedent(
                    """
                    import json, os, sys
                    pacing_ms = 20.0
                    ui_busy_ms = 60.0
                    ui_busy = False
                    flag = os.environ.get("TEST_CRASH_FLAG", "")
                    for raw in sys.stdin:
                        line = raw.strip()
                        if not line:
                            continue
                        req = json.loads(line)
                        rid, cmd, params = req.get("id"), req.get("cmd"), req.get("params") or {}
                        if cmd == "crash_once" and flag and not os.path.exists(flag):
                            with open(flag, "w") as fp:
                                fp.write("crashed")
                            os._exit(137)
                        if cmd == "health":
                            res = {"status": "ok", "pid": os.getpid(), "pacing_ms": ui_busy_ms if ui_busy else pacing_ms}
                        elif cmd == "set_pacing":
                            if "pacing_ms" in params:
                                pacing_ms = float(params["pacing_ms"])
                            if params.get("ui_busy_ttl_s", 0) > 0:
                                ui_busy = True
                                ui_busy_ms = float(params.get("ui_busy_ms", 60.0))
                            res = {"effective_pacing_ms": ui_busy_ms if ui_busy else pacing_ms, "ui_busy": ui_busy}
                        elif cmd == "crash_once":
                            res = {"recovered": True, "pid": os.getpid()}
                        elif cmd == "slow_batch":
                            import time as _t
                            _t.sleep(float(params.get("delay_s", 0.5)))
                            res = {"tag": params.get("tag"), "pid": os.getpid()}
                        elif cmd == "shutdown":
                            sys.stdout.write(json.dumps({"id": rid, "ok": True, "result": {"shutdown": True}}) + "\\n")
                            sys.stdout.flush()
                            break
                        else:
                            res = {"echo": cmd, "pid": os.getpid()}
                        sys.stdout.write(json.dumps({"id": rid, "ok": True, "result": res}) + "\\n")
                        sys.stdout.flush()
                    """
                ).strip()
            )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_resolve_ai_python_executable(self) -> None:
        # 默认 .venv 不存在时安全回退 sys.executable；遗留 .ai_venv 不存在时同步回退
        p_default = resolve_ai_python_executable(".venv", project_root=self.tmpdir.name)
        self.assertEqual(p_default, sys.executable)
        p_legacy = resolve_ai_python_executable(".ai_venv", project_root=self.tmpdir.name)
        self.assertEqual(p_legacy, sys.executable)

        # 自定义不存在目录仍返回预期路径，确保 ai_venv_ready 能精确报警
        p_custom = resolve_ai_python_executable("missing_custom_env", project_root=self.tmpdir.name)
        self.assertFalse(os.path.isfile(p_custom))
        self.assertTrue(p_custom.endswith("python.exe") if os.name == "nt" else p_custom.endswith("python"))

        # 当项目根存在 .venv 可执行文件时优先命中 .venv
        rel_bin = os.path.join(".venv", "Scripts", "python.exe") if os.name == "nt" else os.path.join(".venv", "bin", "python")
        fake_py = os.path.join(self.tmpdir.name, rel_bin)
        os.makedirs(os.path.dirname(fake_py), exist_ok=True)
        with open(fake_py, "wb") as f:
            f.write(b"")
        self.assertEqual(resolve_ai_python_executable(None, project_root=self.tmpdir.name), fake_py)
        self.assertEqual(resolve_ai_python_executable(".ai_venv", project_root=self.tmpdir.name), fake_py)

    def test_lazy_start_crash_auto_restart_ui_busy_and_idle_shutdown(self) -> None:
        async def _scenario() -> None:
            restarts: list[int] = []
            client = TaggerWorkerClient(
                python_executable=sys.executable,
                worker_args=["-u", self.stub_script],
                extra_env={"TEST_CRASH_FLAG": self.flag_file},
                idle_timeout_s=0.35,
                request_timeout_s=10.0,
                on_restart=lambda count, _msg: restarts.append(count),
            )
            try:
                # 懒启动：初始化与未启动时的 notify_ui_busy 均不拉起子进程
                self.assertFalse(client.is_running)
                self.assertFalse(await client.notify_ui_busy(1.0))
                self.assertFalse(client.is_running)

                # 首次调用触发启动
                h1 = await client.health()
                pid1 = h1["pid"]
                self.assertTrue(client.is_running)
                self.assertEqual(client.start_count, 1)

                # 故障注入：子进程中途 os._exit(137) -> 自动清理僵尸并拉起新子进程重试成功
                rec = await client.call("crash_once", {}, retry_on_crash=True)
                self.assertTrue(rec["recovered"])
                self.assertNotEqual(rec["pid"], pid1)
                self.assertEqual(client.restart_count, 1)
                self.assertEqual(restarts, [1])

                # 运行中收到前台忙碌心跳 -> 动态调整 pacing 至 60ms
                sent = await client.notify_ui_busy(2.0)
                self.assertTrue(sent)
                h2 = await client.health()
                self.assertEqual(h2["pacing_ms"], DEFAULT_UI_BUSY_PACING_MS)

                # 等待空闲超时自动 shutdown 释放进程
                await asyncio.sleep(0.55)
                self.assertFalse(client.is_running)
            finally:
                await client.close()

        asyncio.run(_scenario())

    def test_missing_venv_raises_clear_error(self) -> None:
        async def _scenario() -> None:
            client = TaggerWorkerClient(
                python_executable=os.path.join(self.tmpdir.name, "nonexistent_python.exe"),
                idle_timeout_s=0,
            )
            try:
                with self.assertRaises(WorkerProcessError) as ctx:
                    await client.health()
                self.assertEqual(ctx.exception.code, "VenvNotFound")
            finally:
                await client.close()

        asyncio.run(_scenario())

    def test_p0_provider_passthrough_win_priority_and_stdout_isolation(self) -> None:
        """P0 回归：Provider 透传、Windows x64 降权与子进程 stdout/fd1 污染隔离。"""
        import subprocess
        from unittest import mock
        from core.tagger.engines.runtime import lower_current_thread_priority, lower_process_priority
        from core.tagger.hardware import GpuAdapterInfo, recommend_hardware

        rt = InferenceWorkerServer(pacing_mode="fast", sleep_fn=lambda _s: None)
        seen_avail: list[Any] = []

        def _fake_detect_hw(*, available_providers=None, **kw):
            seen_avail.append(available_providers)
            fake_gpu = GpuAdapterInfo(
                name="Mock NVIDIA RTX 4070",
                vendor="nvidia",
                vram_bytes=12 * (1024 ** 3),
                source="mock",
            )
            return recommend_hardware([fake_gpu], available_providers=available_providers)

        with (
            mock.patch("core.tagger.worker_proc.get_available_providers", return_value=["DmlExecutionProvider", "CPUExecutionProvider"]),
            mock.patch("core.tagger.worker_proc.detect_hardware", side_effect=_fake_detect_hw),
        ):
            rt._default_provider_cache = None
            caps = rt.handle_command("capabilities", {})
            self.assertEqual(caps["hardware"]["provider"], "DmlExecutionProvider")
            self.assertEqual(seen_avail[-1], ["DmlExecutionProvider", "CPUExecutionProvider"])
            self.assertEqual(rt._resolve_provider(None), "DmlExecutionProvider")

        if sys.platform == "win32":
            prio = lower_process_priority(low_io=True)
            self.assertTrue(prio["cpu_priority_lowered"], msg=f"Windows 降权失败: {prio}")
            self.assertTrue(lower_current_thread_priority())

        # 真实子进程向 sys.stdout 与 POSIX fd 1 注入垃圾文本，NDJSON 协议仍必须 100% 干净解析
        script = (
            "import os, sys\n"
            "from core.tagger.worker_proc import InferenceWorkerServer\n"
            "class NoisyServer(InferenceWorkerServer):\n"
            "    def handle_command(self, cmd, params):\n"
            "        print('NOISY_PY_STDOUT_LINE', flush=True)\n"
            "        os.write(1, b'NOISY_C_FD1_LINE\\n')\n"
            "        return super().handle_command(cmd, params)\n"
            "NoisyServer().serve_stdio()\n"
        )
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        sub_env = dict(os.environ)
        sub_env["PYTHONPATH"] = repo_root + (os.pathsep + sub_env["PYTHONPATH"] if sub_env.get("PYTHONPATH") else "")
        proc = subprocess.run(
            [sys.executable, "-c", script],
            input='{"id":1,"cmd":"health","params":{}}\n{"id":2,"cmd":"shutdown","params":{}}\n',
            capture_output=True,
            text=True,
            cwd=repo_root,
            env=sub_env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2, msg=f"stdout 应仅含 2 条协议 JSON，实际: {proc.stdout!r}")
        self.assertTrue(json.loads(lines[0])["ok"])
        self.assertIn("NOISY_PY_STDOUT_LINE", proc.stderr)
        self.assertIn("NOISY_C_FD1_LINE", proc.stderr)

    def test_client_pacing_mode_property_and_cancel_keeps_rpc_sync(self) -> None:
        async def _scenario() -> None:
            client = TaggerWorkerClient(
                python_executable=sys.executable,
                worker_args=["-u", self.stub_script],
                pacing_mode="fast",
                idle_timeout_s=0,
            )
            try:
                self.assertEqual(client.pacing_mode, "fast")
                await client.set_pacing(pacing_mode="eco")
                self.assertEqual(client.pacing_mode, "eco")
                await client.update_runtime_config(pacing_mode="max")
                self.assertEqual(client.pacing_mode, "max")

                h1 = await client.health()
                pid1 = h1["pid"]
                slow_task = asyncio.create_task(client.call("slow_batch", {"delay_s": 0.6, "tag": "cancelled"}))
                await asyncio.sleep(0.08)
                slow_task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await slow_task

                # 取消后紧接的 health() 不得发生 IdMismatch 帧错位
                h2 = await client.health()
                self.assertEqual(h2["status"], "ok")
                self.assertNotEqual(h2["pid"], pid1)
            finally:
                await client.close()

        asyncio.run(_scenario())

    def test_cross_rpc_prefetch_fast_lane_priority_and_fp16_reload(self) -> None:
        """故障注入 1&3：跨 RPC 预取、快车道 set_pacing 零阻塞、动态优先级切换与 FP16 安全重载。"""
        import io
        import queue
        import threading
        from unittest import mock
        from core.tagger.engines.preprocess import PrefetchItem, PreparedMedia, start_prefetch_stream
        from core.tagger.models import get_model_profile

        # (a) PrefetchStream 构造即预提交首批 futures，幂等 close 不修改调用方 stop_event
        caller_stop = threading.Event()
        submits: list[int] = []
        gate = threading.Event()

        class _FakeFut:
            def __init__(self, idx: int) -> None:
                self.idx = idx
                self.cancelled = False

            def cancel(self) -> bool:
                self.cancelled = True
                return True

            def result(self, timeout=None):
                gate.wait(timeout=0.05)
                return PrefetchItem(item=self.idx, prepared=None, error=None)

        fake_futs: list[_FakeFut] = []

        class _FakePool:
            def submit(self, fn, item):
                submits.append(item)
                f = _FakeFut(item)
                fake_futs.append(f)
                return f

        profile = get_model_profile("wd-swinv2-tagger-v3")
        with mock.patch("core.tagger.engines.preprocess._get_prefetch_pool", return_value=_FakePool()):
            st = start_prefetch_stream(list(range(10)), profile, num_workers=2, max_queue_size=4, stop_event=caller_stop)
            self.assertEqual(submits, [0, 1, 2, 3])
            st.close()
            st.close()  # 幂等
        self.assertTrue(all(f.cancelled for f in fake_futs))
        self.assertFalse(caller_stop.is_set())

        # (b) serve_stdio 下：Batch 1 阻塞 GPU 期间 Batch 2 触发预取，set_pacing 快车道即时返回并切换优先级
        b1_entered = threading.Event()
        b1_release = threading.Event()
        b2_prefetch_started = threading.Event()
        fast_resp_received = threading.Event()
        prio_calls: list[tuple[bool, bool]] = []
        created_engines: list[tuple[str, bool]] = []
        fallback_iter_calls = 0

        class _BlockingFp16Engine:
            def __init__(self, model_id: str, fp16_enabled: bool = False) -> None:
                self.model_id = model_id
                self.fp16_enabled = bool(fp16_enabled)
                self.actual_precision = "fp16" if self.fp16_enabled else "fp32"

            def predict_batch(self, prepared_list, *, top_k=60, store_thresholds=None):
                if any("b1_" in p.path for p in prepared_list):
                    b1_entered.set()
                    b1_release.wait(timeout=5.0)
                return [
                    TaggerResult(
                        model_id=self.model_id,
                        tags=[TagPrediction(name=f"p_{self.actual_precision}", namespace="general", score=0.9)],
                        rating_probs={"general": 0.9, "sensitive": 0.05, "questionable": 0.03, "explicit": 0.02},
                        slice_count=1,
                    )
                    for _ in prepared_list
                ]

            def predict_media(self, prepared, *, top_k=60, store_thresholds=None):
                return self.predict_batch([prepared], top_k=top_k, store_thresholds=store_thresholds)[0]

        def _factory(prof, **kw):
            fp = bool(kw.get("fp16_enabled", False))
            created_engines.append((prof.model_id, fp))
            return _BlockingFp16Engine(prof.model_id, fp16_enabled=fp)

        class _QueueStream:
            def __init__(self) -> None:
                self._q: "queue.Queue[str]" = queue.Queue()

            def push(self, obj: dict) -> None:
                self._q.put(json.dumps(obj) + "\n")

            def close(self) -> None:
                self._q.put("")

            def readline(self) -> str:
                return self._q.get()

        out_q: "queue.Queue[dict]" = queue.Queue()

        class _OutStream:
            def write(self, data: str) -> int:
                for ln in data.splitlines():
                    if ln.strip():
                        out_q.put(json.loads(ln))
                return len(data)

            def flush(self) -> None:
                pass

        class _FakePrefetchStream:
            def __init__(self, items, prof, **kw) -> None:
                self.model_id = prof.model_id
                self._items = list(items)
                self.closed = False
                if any("b2_" in str(it.get("path", "")) for it in self._items):
                    b2_prefetch_started.set()

            def __iter__(self):
                for it in self._items:
                    yield PrefetchItem(
                        item=it,
                        prepared=PreparedMedia(str(it["path"]), "image", [np.zeros((4, 4, 3), dtype=np.float32)], [0], (4, 4)),
                    )

            def close(self) -> None:
                self.closed = True

        def _fake_iter_fallback(items, prof, **kw):
            nonlocal fallback_iter_calls
            fallback_iter_calls += 1
            return iter(_FakePrefetchStream(items, prof))

        in_s = _QueueStream()
        out_s = _OutStream()
        srv = InferenceWorkerServer(models_root=self.tmpdir.name, pacing_mode="max", fp16_enabled=False, sleep_fn=lambda _s: None, engine_factory=_factory)
        with (
            mock.patch("core.tagger.worker_proc.lower_process_priority", return_value={"cpu_priority_lowered": True, "io_priority_lowered": True}),
            mock.patch("core.tagger.worker_proc.set_process_priority", side_effect=lambda *, low=True, low_io=True: (prio_calls.append((low, low_io)) or True)),
            mock.patch("core.tagger.worker_proc.start_prefetch_stream", side_effect=lambda items, prof, **kw: _FakePrefetchStream(items, prof, **kw)),
            mock.patch("core.tagger.worker_proc.iter_prefetched_media", side_effect=_fake_iter_fallback),
        ):
            t = threading.Thread(target=srv.serve_stdio, args=(in_s, out_s), daemon=True)
            t.start()
            in_s.push({"id": "load", "cmd": "load_profile", "params": {"model_id": "wd-swinv2-tagger-v3", "provider": "CPUExecutionProvider"}})
            load_resp = out_q.get(timeout=5.0)
            self.assertTrue(load_resp["ok"])
            self.assertEqual(prio_calls, [(False, False), (True, False), (False, False)])  # 启动切 normal，冷加载降 CPU 保 IO 后恢复 normal

            in_s.push({"id": "b1", "cmd": "run_batch_tagger", "params": {"model_id": "wd-swinv2-tagger-v3", "provider": "CPUExecutionProvider", "pacing_mode": "max", "items": [{"media_id": 1, "path": os.path.join(self.tmpdir.name, "b1_1.jpg")}]}})
            self.assertTrue(b1_entered.wait(timeout=5.0))

            # Batch 1 阻塞期间发 Batch 2 -> 立即在读线程触发预取
            in_s.push({"id": "b2", "cmd": "run_batch_tagger", "params": {"model_id": "wd-swinv2-tagger-v3", "provider": "CPUExecutionProvider", "pacing_mode": "max", "items": [{"media_id": 2, "path": os.path.join(self.tmpdir.name, "b2_1.jpg")}]}})
            self.assertTrue(b2_prefetch_started.wait(timeout=5.0))

            # Batch 1 阻塞期间发 set_pacing(eco, fp16_enabled=True) -> 零阻塞即时响应并切换优先级为 low
            in_s.push({"id": "sp1", "cmd": "set_pacing", "params": {"pacing_mode": "eco", "fp16_enabled": True, "pacing_seq": 5}})
            sp_resp = out_q.get(timeout=2.0)
            self.assertEqual(sp_resp["id"], "sp1")
            self.assertTrue(sp_resp["result"]["fp16_enabled"])
            fast_resp_received.set()
            self.assertEqual(prio_calls[-1], (True, True))

            # 重复 eco 不重复调 set_process_priority；切回 max 调 (False, False)
            cnt_before = len(prio_calls)
            in_s.push({"id": "sp2", "cmd": "set_pacing", "params": {"pacing_mode": "eco", "pacing_seq": 6}})
            self.assertEqual(out_q.get(timeout=2.0)["id"], "sp2")
            self.assertEqual(len(prio_calls), cnt_before)

            in_s.push({"id": "sp3", "cmd": "set_pacing", "params": {"pacing_mode": "max", "pacing_seq": 7}})
            self.assertEqual(out_q.get(timeout=2.0)["id"], "sp3")
            self.assertEqual(prio_calls[-1], (False, False))

            # 释放 Batch 1；Batch 2 执行时检测到 fp16_enabled 已变更为 True，安全卸载并重载
            b1_release.set()
            resps = {r["id"]: r for r in [out_q.get(timeout=5.0), out_q.get(timeout=5.0)]}
            self.assertTrue(resps["b1"]["ok"])
            self.assertTrue(resps["b2"]["ok"])
            self.assertEqual(resps["b1"]["result"]["results"][0]["tags"][0]["name"], "p_fp32")
            self.assertEqual(resps["b2"]["result"]["results"][0]["tags"][0]["name"], "p_fp16")
            self.assertEqual(created_engines, [("wd-swinv2-tagger-v3", False), ("wd-swinv2-tagger-v3", True)])
            # Batch 2 命中预取流（零回退）
            self.assertEqual(fallback_iter_calls, 0)

            in_s.push({"id": "sd", "cmd": "shutdown", "params": {}})
            sd_resp = out_q.get(timeout=5.0)
            self.assertEqual(sd_resp["id"], "sd")
            self.assertTrue(sd_resp["result"]["shutdown"])
            in_s.close()
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())

    def test_client_two_depth_pipeline_cancel_timeout_and_fp16_env(self) -> None:
        """故障注入 2&3：客户端 2 深度并发、快车道零等待、取消/超时回收零 IdMismatch、FP16 热切与重启回退。"""
        pipe_script = os.path.join(self.tmpdir.name, "pipe_stub_worker.py")
        with open(pipe_script, "w", encoding="utf-8") as f:
            f.write(
                textwrap.dedent(
                    """
                    import json, os, sys, threading, time
                    wlock = threading.Lock()
                    fp16 = os.environ.get("PHANES_AI_FP16", "0") == "1"
                    supports_fp16_hot = os.environ.get("TEST_NO_FP16_HOT", "0") != "1"
                    def emit(obj):
                        with wlock:
                            sys.stdout.write(json.dumps(obj) + "\\n")
                            sys.stdout.flush()
                    def run_slow(rid, params):
                        time.sleep(float(params.get("delay_s", 0.35)))
                        emit({"id": rid, "ok": True, "result": {"tag": params.get("tag"), "pid": os.getpid(), "fp16": fp16}})
                    for raw in sys.stdin:
                        line = raw.strip()
                        if not line: continue
                        req = json.loads(line)
                        rid, cmd, params = req.get("id"), req.get("cmd"), req.get("params") or {}
                        if cmd == "slow_batch":
                            threading.Thread(target=run_slow, args=(rid, params), daemon=True).start()
                        elif cmd == "set_pacing":
                            if supports_fp16_hot and "fp16_enabled" in params:
                                fp16 = bool(params["fp16_enabled"])
                            res = {"effective_pacing_ms": 0.0}
                            if supports_fp16_hot:
                                res["fp16_enabled"] = fp16
                            emit({"id": rid, "ok": True, "result": res})
                        elif cmd == "health":
                            emit({"id": rid, "ok": True, "result": {"status": "ok", "pid": os.getpid(), "fp16_enabled": fp16}})
                        elif cmd == "shutdown":
                            emit({"id": rid, "ok": True, "result": {"shutdown": True}})
                            break
                    """
                ).strip()
            )

        async def _scenario() -> None:
            client = TaggerWorkerClient(
                python_executable=sys.executable,
                worker_args=["-u", pipe_script],
                fp16_enabled=False,
                idle_timeout_s=0,
            )
            try:
                self.assertFalse(client.fp16_enabled)
                h0 = await client.health()
                pid0 = h0["pid"]
                self.assertFalse(h0["fp16_enabled"])

                # 2 深度并发 + 快车道 set_pacing 零等待即时返回
                t1 = asyncio.create_task(client.call("slow_batch", {"delay_s": 0.25, "tag": "b1"}))
                t2 = asyncio.create_task(client.call("slow_batch", {"delay_s": 0.25, "tag": "b2"}))
                await asyncio.sleep(0.05)
                t0 = asyncio.get_running_loop().time()
                restarted = await client.update_runtime_config(fp16_enabled=True)
                elapsed = asyncio.get_running_loop().time() - t0
                self.assertFalse(restarted)
                self.assertTrue(client.fp16_enabled)
                self.assertLess(elapsed, 0.15)
                r1, r2 = await asyncio.gather(t1, t2)
                self.assertEqual({r1["tag"], r2["tag"]}, {"b1", "b2"})
                self.assertEqual(r1["pid"], pid0)

                # 在途 2 深度期间触发 CancelledError -> 回收重建，其余 pending 失败，零 IdMismatch
                c1 = asyncio.create_task(client.call("slow_batch", {"delay_s": 1.0, "tag": "c1"}))
                c2 = asyncio.create_task(client.call("slow_batch", {"delay_s": 1.0, "tag": "c2"}, retry_on_crash=False))
                await asyncio.sleep(0.06)
                c1.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await c1
                with self.assertRaises(WorkerProcessError):
                    await c2
                self.assertEqual(len(client._pending), 0)
                h_after_cancel = await client.health()
                self.assertNotEqual(h_after_cancel["pid"], pid0)
                self.assertTrue(h_after_cancel["fp16_enabled"])  # PHANES_AI_FP16=1 透传给重启后的子进程

                # 在途 2 深度期间触发超时 -> 回收重建，零残留 pending
                pid1 = h_after_cancel["pid"]
                to1 = asyncio.create_task(client.call("slow_batch", {"delay_s": 1.0, "tag": "t1"}, timeout=0.08, retry_on_crash=False))
                to2 = asyncio.create_task(client.call("slow_batch", {"delay_s": 1.0, "tag": "t2"}, timeout=2.0, retry_on_crash=False))
                with self.assertRaises(WorkerProcessError) as ctx:
                    await to1
                self.assertEqual(ctx.exception.code, "Timeout")
                with self.assertRaises(WorkerProcessError):
                    await to2
                self.assertEqual(len(client._pending), 0)
                h_after_to = await client.health()
                self.assertNotEqual(h_after_to["pid"], pid1)
            finally:
                await client.close()

            # 不支持热切 fp16 的旧 worker -> update_runtime_config 安全重启
            legacy_client = TaggerWorkerClient(
                python_executable=sys.executable,
                worker_args=["-u", pipe_script],
                extra_env={"TEST_NO_FP16_HOT": "1"},
                fp16_enabled=False,
                idle_timeout_s=0,
            )
            try:
                old_pid = (await legacy_client.health())["pid"]
                did_restart = await legacy_client.update_runtime_config(fp16_enabled=True)
                self.assertTrue(did_restart)
                new_h = await legacy_client.health()
                self.assertNotEqual(new_h["pid"], old_pid)
                self.assertTrue(new_h["fp16_enabled"])
            finally:
                await legacy_client.close()

        asyncio.run(_scenario())

    def test_load_engine_lowers_cpu_priority_keeps_io_and_restores(self) -> None:
        """F2-1: 冷加载临时降 CPU 优先级保正常 I/O，退出/异常恢复；缓存命中零系统调用。"""
        from unittest import mock

        prio_calls: list[tuple[bool, bool]] = []
        fail_next = [False]

        def _factory(prof, **kw):
            self.assertEqual(prio_calls[-1], (True, False))
            if fail_next[0]:
                raise RuntimeError("boom during DML compile")
            return _FakeTaggerEngine(prof.model_id)

        srv = InferenceWorkerServer(models_root=self.tmpdir.name, pacing_mode="max", sleep_fn=lambda _s: None, engine_factory=_factory)
        with mock.patch("core.tagger.worker_proc.set_process_priority", side_effect=lambda *, low=True, low_io=True: (prio_calls.append((low, low_io)) or True)):
            srv._priority_is_low = False
            # max 档冷加载 -> (True, False) -> 恢复 (False, False)
            srv._load_engine("wd-swinv2-tagger-v3", provider="CPUExecutionProvider")
            self.assertEqual(prio_calls, [(True, False), (False, False)])

            # 缓存命中 -> 零额外 set_process_priority 调用
            prio_calls.clear()
            srv._load_engine("wd-swinv2-tagger-v3", provider="CPUExecutionProvider")
            self.assertEqual(prio_calls, [])

            # 冷加载抛异常 -> finally 仍恢复 (False, False)
            fail_next[0] = True
            with self.assertRaisesRegex(RuntimeError, "boom during DML compile"):
                srv._load_engine("wd-eva02-large-v3", provider="CPUExecutionProvider")
            self.assertEqual(prio_calls, [(True, False), (False, False)])

            # 非 max 档位（当前已 low=True, low_io=True）冷加载 -> (True, False) -> 强制恢复 (True, True)
            prio_calls.clear()
            fail_next[0] = False
            srv._pacing_mode = "balanced"
            srv._priority_is_low = True
            srv._load_engine("wd-eva02-large-v3", provider="CPUExecutionProvider")
            self.assertEqual(prio_calls, [(True, False), (True, True)])

    def test_fp16_warmup_timeout_grace_and_rearm(self) -> None:
        """F2-2: FP16 首次推理自动获 240s 宽限超时，后续恢复默认 120s，重开/重启重新置位。"""
        from unittest import mock

        async def _scenario() -> None:
            seen_timeouts: list[float | None] = []
            client = TaggerWorkerClient(
                python_executable=sys.executable,
                worker_args=["-u", self.stub_script],
                fp16_enabled=True,
                idle_timeout_s=0,
            )
            try:
                async def _fake_call(cmd, params=None, *, timeout=None, retry_on_crash=True):
                    seen_timeouts.append(timeout)
                    return {"ok": True}

                with mock.patch.object(client, "call", side_effect=_fake_call):
                    # 1. 首次 FP16 批处理使用 240.0s 宽限超时
                    await client.run_batch_tagger(model_id="wd-swinv2-tagger-v3", items=[])
                    # 2. 后续批次恢复默认 (None -> call 内使用 request_timeout_s=120.0)
                    await client.run_batch_tagger(model_id="wd-swinv2-tagger-v3", items=[])
                    self.assertEqual(seen_timeouts, [240.0, None])

                    # 3. 切回关闭再重新开启 FP16 -> 重新置位 240.0s
                    await client.update_runtime_config(fp16_enabled=False)
                    self.assertFalse(client._fp16_warmup_pending)
                    await client.run_batch_tagger(model_id="wd-swinv2-tagger-v3", items=[])
                    await client.update_runtime_config(fp16_enabled=True)
                    self.assertTrue(client._fp16_warmup_pending)
                    await client.run_batch_tagger(model_id="wd-swinv2-tagger-v3", items=[], timeout=45.0)
                    self.assertTrue(client._fp16_warmup_pending)
                    await client.run_batch_tagger(model_id="wd-swinv2-tagger-v3", items=[])
                    await client.run_batch_tagger(model_id="wd-swinv2-tagger-v3", items=[])
                    self.assertEqual(seen_timeouts, [240.0, None, None, 45.0, 240.0, None])
            finally:
                await client.close()

            # 4. 子进程重启（新进程 _spawn_locked）且 fp16_enabled=True 时重新置位 240.0s
            live = TaggerWorkerClient(
                python_executable=sys.executable,
                worker_args=["-u", self.stub_script],
                fp16_enabled=True,
                idle_timeout_s=0,
            )
            try:
                await live.health()
                live._fp16_warmup_pending = False
                await live.shutdown()
                await live.health()
                self.assertTrue(live._fp16_warmup_pending)
            finally:
                await live.close()

        asyncio.run(_scenario())

    def test_run_batch_tagger_reports_actual_precision_and_runtime_fallback(self) -> None:
        """M2: 每批/每张推理完成后读取 engine.actual_precision；FP16 运行时回退 FP32 时如实回报 fp32。"""
        from unittest import mock
        from core.tagger.engines.preprocess import PrefetchItem, PreparedMedia

        class _FallbackEngine:
            def __init__(self, model_id: str) -> None:
                self.model_id = model_id
                self.actual_precision = "FP16"
                self.batch_n = 0
                self.single_n = 0

            def predict_batch(self, prepared_list, *, top_k=60, store_thresholds=None):
                self.batch_n += 1
                if self.batch_n == 2:
                    self.actual_precision = "fp32"
                return [
                    TaggerResult(
                        model_id=self.model_id,
                        tags=[TagPrediction(name="ok", namespace="general", score=0.9)],
                        rating_probs={"general": 0.9, "sensitive": 0.05, "questionable": 0.03, "explicit": 0.02},
                        slice_count=1,
                    )
                    for _ in prepared_list
                ]

            def predict_media(self, prepared, *, top_k=60, store_thresholds=None):
                self.single_n += 1
                if self.single_n == 2:
                    self.actual_precision = "fp32"
                return TaggerResult(
                    model_id=self.model_id,
                    tags=[TagPrediction(name="ok", namespace="general", score=0.9)],
                    rating_probs={"general": 0.9, "sensitive": 0.05, "questionable": 0.03, "explicit": 0.02},
                    slice_count=1,
                )

        def _fake_iter(items, profile, **kwargs):
            for it in items:
                prep = PreparedMedia(str(it["path"]), "image", [np.zeros((4, 4, 3), dtype=np.float32)], [0], (4, 4))
                yield PrefetchItem(item=it, prepared=prep, error=None)

        srv_batch = InferenceWorkerServer(
            models_root=self.tmpdir.name,
            pacing_mode="max",
            fp16_enabled=True,
            sleep_fn=lambda _s: None,
            engine_factory=lambda profile, **kw: _FallbackEngine(profile.model_id),
        )
        items = [{"media_id": i, "path": os.path.join(self.tmpdir.name, f"p_{i}.jpg")} for i in range(6)]
        with mock.patch("core.tagger.worker_proc.iter_prefetched_media", side_effect=_fake_iter):
            # 第 1 批 (0,1) 为 fp16；第 2 批 (2,3) 批内触发回退 -> fp32；第 3 批 (4,5) 延续 fp32
            res_b = srv_batch.handle_command(
                "run_batch_tagger",
                {"model_id": "wd-swinv2-tagger-v3", "provider": "CPUExecutionProvider", "items": items, "gpu_batch_size": 2},
            )
            self.assertEqual([r["actual_precision"] for r in res_b["results"]], ["fp16", "fp16", "fp32", "fp32", "fp32", "fp32"])

            # 逐张模式：第 1 张 fp16，第 2 张运行中回退 -> 第 2 张与第 3 张均为 fp32
            srv_single = InferenceWorkerServer(
                models_root=self.tmpdir.name,
                pacing_mode="fast",
                fp16_enabled=True,
                sleep_fn=lambda _s: None,
                engine_factory=lambda profile, **kw: _FallbackEngine(profile.model_id),
            )
            res_s = srv_single.handle_command(
                "run_batch_tagger",
                {"model_id": "wd-swinv2-tagger-v3", "provider": "CPUExecutionProvider", "items": items[:3]},
            )
            self.assertEqual([r["actual_precision"] for r in res_s["results"]], ["fp16", "fp32", "fp32"])

            # 引擎未定义 actual_precision 时默认回报 fp32
            srv_def = InferenceWorkerServer(
                models_root=self.tmpdir.name,
                pacing_mode="fast",
                sleep_fn=lambda _s: None,
                engine_factory=lambda profile, **kw: _FakeTaggerEngine(profile.model_id),
            )
            res_d = srv_def.handle_command(
                "run_batch_tagger",
                {"model_id": "wd-swinv2-tagger-v3", "provider": "CPUExecutionProvider", "items": items[:1]},
            )
            self.assertEqual(res_d["results"][0]["actual_precision"], "fp32")

    def test_restart_backoff_recovers_after_two_crashes_and_resets_counter(self) -> None:
        """故障注入：连续 2 次崩溃后第 3 次重启成功恢复，成功后连续崩溃计数清零并保留运行态/冷加载宽限。"""
        counter_file = os.path.join(self.tmpdir.name, "crash_counter.txt")
        script = os.path.join(self.tmpdir.name, "retry_stub.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(
                textwrap.dedent(
                    """
                    import json, os, sys
                    counter_path = os.environ["TEST_COUNTER_FILE"]
                    fp16 = os.environ.get("PHANES_AI_FP16", "0") == "1"
                    pacing_mode = os.environ.get("PHANES_AI_PACING_MODE", "balanced")
                    ui_busy = False
                    for raw in sys.stdin:
                        line = raw.strip()
                        if not line: continue
                        req = json.loads(line)
                        rid, cmd, params = req["id"], req["cmd"], req.get("params") or {}
                        if cmd == "set_pacing":
                            if params.get("ui_busy_ttl_s", 0) > 0:
                                ui_busy = True
                            if "pacing_mode" in params:
                                pacing_mode = str(params["pacing_mode"])
                            if "fp16_enabled" in params:
                                fp16 = bool(params["fp16_enabled"])
                            res = {"effective_pacing_ms": 60.0 if ui_busy else 0.0, "fp16_enabled": fp16}
                        elif cmd == "run_batch_tagger":
                            n = 0
                            if os.path.exists(counter_path):
                                n = int(open(counter_path, "r").read().strip() or "0")
                            n += 1
                            open(counter_path, "w").write(str(n))
                            if n <= 2:
                                os._exit(137)
                            res = {"results": [], "attempt_seen": n, "pid": os.getpid(), "fp16": fp16, "pacing_mode": pacing_mode, "ui_busy": ui_busy}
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

        async def _scenario() -> None:
            restarts: list[int] = []
            client = TaggerWorkerClient(
                python_executable=sys.executable,
                worker_args=["-u", script],
                extra_env={"TEST_COUNTER_FILE": counter_file},
                pacing_mode="max",
                fp16_enabled=False,
                idle_timeout_s=0,
                max_restart_retries=2,
                restart_backoff_s=(0.01, 0.02),
                max_consecutive_crashes=5,
                on_restart=lambda c, _m: restarts.append(c),
            )
            try:
                await client.notify_ui_busy(5.0)
                res = await client.run_batch_tagger(model_id="wd-swinv2-tagger-v3", items=[])
                self.assertEqual(res["attempt_seen"], 3)
                self.assertEqual(res["pacing_mode"], "max")
                self.assertTrue(res["ui_busy"])
                self.assertEqual(client.restart_count, 2)
                self.assertEqual(restarts, [1, 2])
                self.assertEqual(client.start_count, 3)
                self.assertEqual(client._restart_policy.consecutive_crashes, 0)
                self.assertFalse(client._cold_load_grace_pending)

                # 验证冷加载宽限重算：重启后 non-FP16 -> cold_load_timeout_s；FP16 -> fp16_warmup_timeout_s
                pol = client._restart_policy
                self.assertEqual(pol.resolve_timeout("run_batch_tagger", timeout=None, base_timeout_s=120.0, cold_load_grace_pending=True), 180.0)
                self.assertEqual(pol.resolve_timeout("run_batch_tagger", timeout=None, base_timeout_s=120.0, fp16_warmup_pending=True), 240.0)
                self.assertEqual(pol.resolve_timeout("run_batch_tagger", timeout=15.0, base_timeout_s=120.0, fp16_warmup_pending=True), 15.0)
            finally:
                await client.close()

        asyncio.run(_scenario())

    def test_consecutive_crash_circuit_breaker_stops_retrying(self) -> None:
        """故障注入：跨请求连续崩溃触达熔断上限后抛出 CircuitOpen 并停止继续拉起子进程。"""
        script = os.path.join(self.tmpdir.name, "always_crash_stub.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write("import os, sys\nfor _ in sys.stdin:\n    os._exit(139)\n")

        async def _scenario() -> None:
            client = TaggerWorkerClient(
                python_executable=sys.executable,
                worker_args=["-u", script],
                idle_timeout_s=0,
                max_restart_retries=2,
                restart_backoff_s=(0.0, 0.0),
                max_consecutive_crashes=5,
            )
            try:
                # Call 1: 第 1~3 次崩溃 -> 重试 2 次耗尽 (consecutive_crashes = 3)
                with self.assertRaises(WorkerProcessError) as ctx1:
                    await client.call("boom", {})
                self.assertNotEqual(ctx1.exception.code, "CircuitOpen")
                self.assertEqual(client._restart_policy.consecutive_crashes, 3)
                self.assertEqual(client.start_count, 3)

                # Call 2: 第 4、5 次崩溃 -> 触达熔断上限 5，抛 CircuitOpen 且不再重启
                with self.assertRaises(WorkerProcessError) as ctx2:
                    await client.call("boom", {})
                self.assertEqual(ctx2.exception.code, "CircuitOpen")
                self.assertTrue(client._restart_policy.circuit_open)
                self.assertEqual(client.start_count, 5)

                # Call 3: 熔断已打开 -> 立即拒绝，不再额外拉起任何子进程
                with self.assertRaises(WorkerProcessError) as ctx3:
                    await client.call("boom", {})
                self.assertEqual(ctx3.exception.code, "CircuitOpen")
                self.assertEqual(client.start_count, 5)
            finally:
                await client.close()

        asyncio.run(_scenario())

    def test_two_depth_companion_recovers_on_new_epoch_without_extra_restart(self) -> None:
        """故障注入：2 深度并发下 1 个请求超时或崩溃触发重启，同伴在新 epoch 自动恢复且不虚增 restart_count。"""
        from core.tagger.worker_ipc import WorkerRestartPolicy

        # (a) 纯状态机验证：同伴被 epoch 1 回收打断后不消耗主重试额度，后续 epoch 2 崩溃仍保留完整额度
        pol = WorkerRestartPolicy(max_retries_per_call=2, backoff_schedule_s=(0.0, 0.0), max_consecutive_crashes=5)
        d1 = pol.plan_retry(1, primary_attempts=0, collateral_attempts=0, is_collateral=False)
        self.assertEqual((d1.action, d1.count_restart), ("retry_primary", True))
        d2 = pol.plan_retry(1, primary_attempts=0, collateral_attempts=0, is_collateral=True)
        self.assertEqual((d2.action, d2.count_restart), ("retry_collateral", False))
        self.assertEqual(pol.consecutive_crashes, 1)

        # (b) 真实 2 深度并发超时场景：t1 超时触发重启，t2 同伴连带中断后自动在新 epoch 成功返回
        flag_to = os.path.join(self.tmpdir.name, "to_once.flag")
        flag_eof = os.path.join(self.tmpdir.name, "eof_once.flag")
        script = os.path.join(self.tmpdir.name, "two_depth_recover_stub.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(
                textwrap.dedent(
                    """
                    import json, os, sys, threading, time
                    wlock = threading.Lock()
                    to_flag = os.environ["TEST_TO_FLAG"]
                    eof_flag = os.environ["TEST_EOF_FLAG"]
                    def emit(obj):
                        with wlock:
                            sys.stdout.write(json.dumps(obj) + "\\n")
                            sys.stdout.flush()
                    def handle_slow(rid, params):
                        tag = params.get("tag")
                        if params.get("mode") == "to_once" and not os.path.exists(to_flag):
                            if tag == "a":
                                open(to_flag, "w").write("1")
                            time.sleep(1.5)
                        elif params.get("mode") == "eof_once" and not os.path.exists(eof_flag):
                            if tag == "a":
                                open(eof_flag, "w").write("1")
                                time.sleep(0.05)
                                os._exit(137)
                            time.sleep(1.5)
                        emit({"id": rid, "ok": True, "result": {"tag": tag, "pid": os.getpid()}})
                    for raw in sys.stdin:
                        line = raw.strip()
                        if not line: continue
                        req = json.loads(line)
                        rid, cmd, params = req["id"], req["cmd"], req.get("params") or {}
                        if cmd == "batch":
                            threading.Thread(target=handle_slow, args=(rid, params), daemon=True).start()
                        elif cmd == "shutdown":
                            emit({"id": rid, "ok": True, "result": {"shutdown": True}})
                            break
                        else:
                            emit({"id": rid, "ok": True, "result": {"status": "ok", "pid": os.getpid()}})
                    """
                ).strip()
            )

        async def _scenario() -> None:
            restarts: list[int] = []
            client = TaggerWorkerClient(
                python_executable=sys.executable,
                worker_args=["-u", script],
                extra_env={"TEST_TO_FLAG": flag_to, "TEST_EOF_FLAG": flag_eof},
                idle_timeout_s=0,
                max_restart_retries=2,
                restart_backoff_s=(0.01, 0.02),
                max_consecutive_crashes=5,
                on_restart=lambda c, _m: restarts.append(c),
            )
            try:
                h0 = await client.health()
                pid0 = h0["pid"]
                t1 = asyncio.create_task(client.call("batch", {"tag": "a", "mode": "to_once"}, timeout=0.12))
                t2 = asyncio.create_task(client.call("batch", {"tag": "b", "mode": "to_once"}, timeout=2.0))
                r1, r2 = await asyncio.gather(t1, t2)
                self.assertEqual((r1["tag"], r2["tag"]), ("a", "b"))
                self.assertNotEqual(r1["pid"], pid0)
                self.assertEqual(r1["pid"], r2["pid"])
                self.assertEqual(client.restart_count, 1)
                self.assertEqual(restarts, [1])
                self.assertEqual(client.start_count, 2)
                self.assertEqual(client._restart_policy.consecutive_crashes, 0)

                # (c) 真实 2 深度并发 EOF 崩溃场景：同 epoch 崩溃仅计 1 次重启
                pid1 = r1["pid"]
                e1 = asyncio.create_task(client.call("batch", {"tag": "a", "mode": "eof_once"}, timeout=2.0))
                e2 = asyncio.create_task(client.call("batch", {"tag": "b", "mode": "eof_once"}, timeout=2.0))
                er1, er2 = await asyncio.gather(e1, e2)
                self.assertEqual((er1["tag"], er2["tag"]), ("a", "b"))
                self.assertNotEqual(er1["pid"], pid1)
                self.assertEqual(er1["pid"], er2["pid"])
                self.assertEqual(client.restart_count, 2)
                self.assertEqual(restarts, [1, 2])
                self.assertEqual(client.start_count, 3)
            finally:
                await client.close()

        asyncio.run(_scenario())

    def test_cancel_close_never_restart_and_stderr_drain_timeout(self) -> None:
        """取消与 close() 绝不触发重启；_stderr_task 挂起时按短超时护栏快速收口不挂死。"""
        async def _scenario() -> None:
            restarts: list[int] = []
            client = TaggerWorkerClient(
                python_executable=sys.executable,
                worker_args=["-u", self.stub_script],
                idle_timeout_s=0,
                stderr_drain_timeout_s=0.05,
                on_restart=lambda c, _m: restarts.append(c),
            )
            try:
                await client.health()
                slow = asyncio.create_task(client.call("slow_batch", {"delay_s": 1.0}))
                await asyncio.sleep(0.06)
                slow.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await slow
                self.assertEqual(client.restart_count, 0)
                self.assertEqual(restarts, [])

                # 模拟 Windows 孙进程持有 stderr 管道导致 _stderr_task 忽略取消挂起
                async def _stuck_stderr() -> None:
                    while True:
                        try:
                            await asyncio.sleep(10.0)
                        except asyncio.CancelledError:
                            await asyncio.sleep(10.0)

                stuck = asyncio.create_task(_stuck_stderr())
                client._stderr_task = stuck
                t0 = asyncio.get_running_loop().time()
                await client._reap_proc_locked()
                elapsed = asyncio.get_running_loop().time() - t0
                self.assertLess(elapsed, 0.5)
                stuck.cancel()

                # close() 后再调用绝不拉起新子进程
                starts_before = client.start_count
                await client.close()
                with self.assertRaises(WorkerProcessError) as ctx:
                    await client.health()
                self.assertEqual(ctx.exception.code, "ClientClosed")
                self.assertEqual(client.start_count, starts_before)
                self.assertEqual(restarts, [])
            finally:
                await client.close()

        asyncio.run(_scenario())

    def test_lock_pacing_isolates_from_global_max_and_concurrent_set_pacing(self) -> None:
        """非图库任务 lock_pacing=True 必须锁定 balanced，不被全局 max 或并发 set_pacing 污染。"""
        from unittest import mock
        from core.tagger.engines.preprocess import PrefetchItem, PreparedMedia

        priority_events: list[tuple[bool, bool]] = []
        during_batch_priorities: list[tuple[bool, bool]] = []
        sleeps_ms: list[float] = []
        batch_called = [0]
        seen_count = [0]
        srv_ref: list[InferenceWorkerServer] = []

        class _LockEngine:
            def __init__(self, model_id: str) -> None:
                self.model_id = model_id
                self.fp16_enabled = False

            def predict_media(self, prepared, *, top_k=60, store_thresholds=None):
                seen_count[0] += 1
                if seen_count[0] == 1:
                    # 模拟批内并发收到 set_pacing(pacing_mode="max")
                    before_len = len(priority_events)
                    srv_ref[0].handle_command("set_pacing", {"pacing_mode": "max", "pacing_seq": 5})
                    during_batch_priorities.extend(priority_events[before_len:])
                return TaggerResult(
                    model_id=self.model_id,
                    tags=[TagPrediction(name="ok", namespace="general", score=0.9)],
                    rating_probs={"general": 0.9, "sensitive": 0.05, "questionable": 0.03, "explicit": 0.02},
                    slice_count=len(prepared.tensors),
                )

            def predict_batch(self, prepared_list, *, top_k=60, store_thresholds=None):
                batch_called[0] += 1
                return [self.predict_media(p, top_k=top_k, store_thresholds=store_thresholds) for p in prepared_list]

        srv = InferenceWorkerServer(
            models_root=self.tmpdir.name,
            pacing_mode="max",
            sleep_fn=lambda s: sleeps_ms.append(round(s * 1000.0, 2)),
            clock_fn=lambda: 100.0,
            engine_factory=lambda profile, **kw: _LockEngine(profile.model_id),
        )
        srv_ref.append(srv)

        def _fake_iter(items, profile, **kwargs):
            for it in items:
                prep = PreparedMedia(str(it["path"]), "image", [np.zeros((4, 4, 3), dtype=np.float32)], [0], (4, 4))
                yield PrefetchItem(item=it, prepared=prep, error=None)

        items = [{"media_id": i, "path": os.path.join(self.tmpdir.name, f"lk_{i}.jpg")} for i in range(3)]
        with mock.patch("core.tagger.worker_proc.set_process_priority", side_effect=lambda *, low, low_io: priority_events.append((low, low_io))):
            # 1) _maybe_prefetch_req 对 lock_pacing=True 的 balanced 请求不得启动 max 预取流
            srv._engines["tagger"] = {"model_id": "wd-swinv2-tagger-v3", "provider": "CPUExecutionProvider", "engine": _LockEngine("wd-swinv2-tagger-v3"), "profile": mock.MagicMock()}
            pf_res = srv._maybe_prefetch_req({
                "cmd": "run_batch_tagger",
                "params": {"model_id": "wd-swinv2-tagger-v3", "items": items, "pacing_mode": "balanced", "lock_pacing": True},
            })
            self.assertIsNone(pf_res)
            srv._engines.clear()

            # 2) 批内收到 set_pacing("max") 期间仍保持 balanced (20ms * 3 = 60ms)、低优先级、零批推理；完成后恢复 max 优先级
            with mock.patch("core.tagger.worker_proc.iter_prefetched_media", side_effect=_fake_iter):
                res = srv.handle_command(
                    "run_batch_tagger",
                    {
                        "model_id": "wd-swinv2-tagger-v3",
                        "provider": "CPUExecutionProvider",
                        "items": items,
                        "pacing_mode": "balanced",
                        "lock_pacing": True,
                    },
                )
            self.assertEqual(batch_called[0], 0)
            self.assertEqual(res["pacing_ms"], 60.0)
            self.assertEqual(during_batch_priorities, [])
            self.assertIn((True, True), priority_events)
            self.assertEqual(priority_events[-1], (False, False))
            self.assertEqual(srv.handle_command("health")["pacing_mode"], "max")

            # 3) 即使 base_pacing_ms 被 pacing_ms 改写为 50ms，strict_profile=True 仍严格按 balanced (20ms) 执行
            srv.handle_command("set_pacing", {"pacing_mode": "balanced"})
            srv.handle_command("set_pacing", {"pacing_ms": 50.0})
            sleeps_ms.clear()
            with mock.patch("core.tagger.worker_proc.iter_prefetched_media", side_effect=_fake_iter):
                res2 = srv.handle_command(
                    "run_batch_tagger",
                    {
                        "model_id": "wd-swinv2-tagger-v3",
                        "provider": "CPUExecutionProvider",
                        "items": items[:1],
                        "pacing_mode": "balanced",
                        "lock_pacing": True,
                    },
                )
            self.assertEqual(res2["pacing_ms"], 20.0)

        # 4) 客户端 _send_on_proc 不得覆写 lock_pacing=True 的 pacing_mode 与 pacing_seq
        async def _check_client_send() -> None:
            client = TaggerWorkerClient(pacing_mode="max", idle_timeout_s=0)
            client._pacing_seq = 9
            sent_payloads: list[dict[str, Any]] = []

            class _FakeStdin:
                def write(self, data: bytes) -> None:
                    sent_payloads.append(json.loads(data.decode("utf-8")))

                async def drain(self) -> None:
                    return None

            fake_proc = mock.MagicMock()
            fake_proc.stdin = _FakeStdin()
            fake_proc.stdout = object()
            fake_proc.returncode = None
            client._proc = fake_proc
            client._proc_epoch = 1

            async def _auto_resolve() -> None:
                while not client._pending:
                    await asyncio.sleep(0.001)
                for req_id, fut in list(client._pending.items()):
                    if not fut.done():
                        fut.set_result({"id": req_id, "ok": True, "result": {"results": []}})

            t_locked = asyncio.create_task(_auto_resolve())
            await client._send_on_proc(
                fake_proc, 1, "run_batch_tagger",
                {"model_id": "m", "pacing_mode": "balanced", "pacing_seq": 0, "lock_pacing": True},
                timeout=5.0,
            )
            await t_locked

            t_unlocked = asyncio.create_task(_auto_resolve())
            await client._send_on_proc(
                fake_proc, 1, "run_batch_tagger",
                {"model_id": "m", "pacing_mode": "eco", "pacing_seq": 0, "lock_pacing": False},
                timeout=5.0,
            )
            await t_unlocked

            self.assertEqual(sent_payloads[0]["params"]["pacing_mode"], "balanced")
            self.assertEqual(sent_payloads[0]["params"]["pacing_seq"], 0)
            self.assertTrue(sent_payloads[0]["params"]["lock_pacing"])
            self.assertEqual(sent_payloads[1]["params"]["pacing_mode"], "max")
            self.assertEqual(sent_payloads[1]["params"]["pacing_seq"], 9)

        asyncio.run(_check_client_send())


if __name__ == "__main__":
    unittest.main()
