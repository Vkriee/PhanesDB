# @role: ModelProfile 注册、硬件探测、DirectML 护栏、SHA256 故障注入与配置单测
"""Phase 3 模型注册表、硬件探测、DirectML 护栏、下载 SHA256 故障注入与配置单测。"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import struct
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np

from core.app_config import get_default_app_settings, load_app_settings, save_app_settings, update_app_settings
from core.routes.ai_tagger import handle_ai_tagger_routes
from core.tagger.engines.runtime import (
    SilentCpuFallbackError,
    build_provider_specs,
    create_ort_session,
    ort_session_options,
)
from core.tagger.hardware import (
    GpuAdapterInfo,
    is_virtual_display_adapter,
    merge_detected_gpus,
    parse_nvidia_smi_output,
    parse_winreg_adapter_entries,
    recommend_hardware,
)
from core.tagger.job_manager import AiTaggingJobManager
from core.tagger.models import (
    MODEL_PROFILES,
    ModelChecksumError,
    ModelFileSpec,
    compute_file_sha256,
    download_model_file,
    get_model_profile,
    list_model_profiles,
)
from core.tagger.pipeline import PipelineResult, TaggingJobOptions
from core.tagger.selftest import build_minimal_identity_onnx_bytes, verify_gpu


class _FakeSessionOptions:
    def __init__(self) -> None:
        self.graph_optimization_level = None
        self.enable_mem_pattern = True
        self.execution_mode = None
        self.intra_op_num_threads = 0
        self.inter_op_num_threads = 0


class _FakeOrtModule:
    class GraphOptimizationLevel:
        ORT_ENABLE_ALL = "ORT_ENABLE_ALL"

    class ExecutionMode:
        ORT_SEQUENTIAL = "ORT_SEQUENTIAL"
        ORT_PARALLEL = "ORT_PARALLEL"

    SessionOptions = _FakeSessionOptions

    def __init__(self, *, available: list[str], active_providers: list[str]) -> None:
        self._available = available
        self._active = active_providers
        self.captured_calls: list[dict] = []

    def get_available_providers(self) -> list[str]:
        return list(self._available)

    def InferenceSession(self, model_path, sess_options=None, providers=None):
        self.captured_calls.append(
            {
                "model_path": model_path,
                "sess_options": sess_options,
                "providers": providers,
            }
        )
        active = list(self._active)

        class _Sess:
            def get_providers(self):
                return list(active)

            def run(self, _out, feed):
                return [np.asarray(feed["x"], dtype=np.float32)]

        return _Sess()


class _FakeHttpResponse:
    def __init__(self, payload: bytes, *, status: int = 200) -> None:
        self._buf = io.BytesIO(payload)
        self.status = status
        self.headers = {"Content-Length": str(len(payload))}

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self._buf.close()


class TestAiModelsHardwareAndRuntime(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = self._tmp.name

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_preset_model_profiles_complete_and_declarative(self) -> None:
        expected_ids = {
            "wd-eva02-large-v3",
            "wd-swinv2-tagger-v3",
            "buffalo_l",
        }
        self.assertEqual(set(MODEL_PROFILES.keys()), expected_ids)

        face = get_model_profile("buffalo_l")
        self.assertEqual(face.family, "face_detector")
        det_spec = face.get_file("detector")
        self.assertIsNotNone(det_spec)
        assert det_spec is not None
        self.assertIn("hf-mirror.com", det_spec.url)
        self.assertIsNone(face.get_file("embedder"))

        wd = get_model_profile("wd-eva02-large-v3")
        self.assertEqual(wd.store_thresholds["general"], 0.35)
        self.assertEqual(wd.store_thresholds["character"], 0.70)
        self.assertEqual(wd.default_thresholds["general"], 0.45)
        self.assertEqual(wd.default_thresholds["character"], 0.85)
        self.assertEqual(len(list_model_profiles("tagger_danbooru")), 2)

    def test_hardware_virtual_blacklist_64bit_vram_and_tier_recommendation(self) -> None:
        for bad in ("OrayIddDriver Device", "MuMu Virtual Display", "Microsoft Basic Display Adapter", "Parsec Virtual Display", "ToDesk Virtual Display"):
            self.assertTrue(is_virtual_display_adapter(bad), f"Expected virtual adapter filtered: {bad}")
        self.assertFalse(is_virtual_display_adapter("NVIDIA GeForce RTX 4080"))

        # 验证 winreg 64 位 qwMemorySize（16 GB > 4 GB WMI 截断上限）及虚拟适配器剔除
        vram_16gb_bin = struct.pack("<Q", 16 * (1024 ** 3))
        reg_gpus, reg_filtered = parse_winreg_adapter_entries(
            [
                {"DriverDesc": "OrayIddDriver", "HardwareInformation.qwMemorySize": 1024},
                {"DriverDesc": "Parsec Virtual Display Adapter", "HardwareInformation.qwMemorySize": 1024},
                {"DriverDesc": "AMD Radeon RX 7800 XT", "HardwareInformation.qwMemorySize": vram_16gb_bin},
            ]
        )
        self.assertEqual(len(reg_filtered), 2)
        self.assertEqual(len(reg_gpus), 1)
        self.assertEqual(reg_gpus[0].vendor, "amd")
        self.assertEqual(reg_gpus[0].vram_gb, 16.0)

        # >= 8 GB 推荐高质量档 (wd-eva02-large-v3)
        rec_hi = recommend_hardware(reg_gpus, available_providers=["DmlExecutionProvider", "CPUExecutionProvider"])
        self.assertEqual(rec_hi.provider, "DmlExecutionProvider")
        self.assertEqual(rec_hi.tier, "quality")
        self.assertEqual(rec_hi.recommended_wd_model, "wd-eva02-large-v3")
        self.assertGreaterEqual(rec_hi.safe_batch_size, 4)

        # < 8 GB (6 GB) 推荐轻量档 (wd-swinv2-tagger-v3)
        nv_gpus, _ = parse_nvidia_smi_output("0, NVIDIA GeForce RTX 3060 Laptop GPU, 6144\n")
        merged = merge_detected_gpus(nv_gpus, [])
        rec_lo = recommend_hardware(merged, available_providers=["CUDAExecutionProvider", "CPUExecutionProvider"])
        self.assertEqual(rec_lo.provider, "CUDAExecutionProvider")
        self.assertEqual(rec_lo.tier, "lite")
        self.assertEqual(rec_lo.recommended_wd_model, "wd-swinv2-tagger-v3")

        # 无 GPU / 纯 CPU -> lite, safe_batch_size=1
        rec_cpu = recommend_hardware([], available_providers=["CPUExecutionProvider"])
        self.assertEqual(rec_cpu.provider, "CPUExecutionProvider")
        self.assertEqual(rec_cpu.tier, "lite")
        self.assertEqual(rec_cpu.safe_batch_size, 1)

    def test_fault_injection_directml_options_and_silent_cpu_fallback_interception(self) -> None:
        # 1. DirectML 强制 enable_mem_pattern=False 与 ORT_SEQUENTIAL
        fake_dml_ok = _FakeOrtModule(
            available=["DmlExecutionProvider", "CPUExecutionProvider"],
            active_providers=["DmlExecutionProvider", "CPUExecutionProvider"],
        )
        opts = ort_session_options("DmlExecutionProvider", ort_module=fake_dml_ok)
        self.assertFalse(opts.enable_mem_pattern)
        self.assertEqual(opts.execution_mode, _FakeOrtModule.ExecutionMode.ORT_SEQUENTIAL)

        # CUDA 禁用 exhaustive cuDNN 算法搜索
        cuda_specs = build_provider_specs("CUDAExecutionProvider", device_id=0)
        self.assertEqual(cuda_specs[0][0], "CUDAExecutionProvider")
        self.assertEqual(cuda_specs[0][1]["cudnn_conv_algo_search"], "DEFAULT")

        # 2. 故障注入：请求 DmlExecutionProvider 却静默回落至 CPUExecutionProvider
        fake_dml_fallback = _FakeOrtModule(
            available=["DmlExecutionProvider", "CPUExecutionProvider"],
            active_providers=["CPUExecutionProvider"],
        )
        fallback_events: list[tuple[str, list[str]]] = []
        _, meta = create_ort_session(
            "dummy.onnx",
            provider="DmlExecutionProvider",
            ort_module=fake_dml_fallback,
            strict_gpu=False,
            on_fallback=lambda req, act: fallback_events.append((req, act)),
        )
        self.assertTrue(meta["fell_back_to_cpu"])
        self.assertFalse(meta["enable_mem_pattern"])
        self.assertEqual(len(fallback_events), 1)
        self.assertEqual(fallback_events[0], ("DmlExecutionProvider", ["CPUExecutionProvider"]))

        # strict_gpu=True 时直接抛出 SilentCpuFallbackError
        with self.assertRaises(SilentCpuFallbackError):
            create_ort_session(
                "dummy.onnx",
                provider="DmlExecutionProvider",
                ort_module=fake_dml_fallback,
                strict_gpu=True,
            )

        # 校验 selftest verify_gpu 也能拦截静默回落
        self.assertGreater(len(build_minimal_identity_onnx_bytes(4)), 40)
        res_fail = verify_gpu(ort_module=fake_dml_fallback)
        # 在有物理 GPU 环境下若请求了 GPU 且被静默回落，必报告 warnings
        if res_fail["hardware"]["provider"] != "CPUExecutionProvider":
            self.assertFalse(res_fail["ok"])
            self.assertTrue(any("Silent CPU fallback" in w for w in res_fail["warnings"]))

    def test_fault_injection_download_sha256_mismatch_preserves_existing_model(self) -> None:
        dest_dir = os.path.join(self.tmpdir, "wd-eva02-large-v3")
        os.makedirs(dest_dir, exist_ok=True)
        existing_path = os.path.join(dest_dir, "model.onnx")
        existing_bytes = b"EXISTING-GOOD-MODEL-V1"
        with open(existing_path, "wb") as f:
            f.write(existing_bytes)

        expected_payload = b"NEW-VALID-MODEL-V2"
        expected_sha = hashlib.sha256(expected_payload).hexdigest()
        corrupted_payload = b"CORRUPTED-MITM-PAYLOAD"

        spec = ModelFileSpec(
            filename="model.onnx",
            url="https://hf-mirror.com/mock/model.onnx",
            sha256=expected_sha,
        )

        # 注入 SHA256 不匹配：断言抛出 ModelChecksumError、不调用 os.replace、原文件完好且无残留 .part
        with self.assertRaises(ModelChecksumError):
            download_model_file(
                spec,
                dest_dir,
                opener=lambda _req, timeout=60.0: _FakeHttpResponse(corrupted_payload, status=200),
                force=True,
            )

        with open(existing_path, "rb") as f:
            self.assertEqual(f.read(), existing_bytes)
        self.assertFalse(os.path.exists(f"{existing_path}.part"))

    def test_download_resume_from_part_with_progress_and_atomic_replace(self) -> None:
        dest_dir = os.path.join(self.tmpdir, "wd-tagger")
        os.makedirs(dest_dir, exist_ok=True)
        full_payload = b"ABCDEFGHIJ0123456789"
        expected_sha = hashlib.sha256(full_payload).hexdigest()

        part_path = os.path.join(dest_dir, "model.onnx.part")
        with open(part_path, "wb") as f:
            f.write(full_payload[:8])

        seen_ranges: list[str | None] = []
        progress_events: list[tuple[str, int, int | None]] = []

        def fake_opener(req, timeout=60.0):
            rng = req.headers.get("Range")
            seen_ranges.append(rng)
            if rng == "bytes=8-":
                return _FakeHttpResponse(full_payload[8:], status=206)
            return _FakeHttpResponse(full_payload, status=200)

        spec = ModelFileSpec(
            filename="model.onnx",
            url="https://hf-mirror.com/mock/model.onnx",
            sha256=expected_sha,
            role="model",
        )
        final_path = download_model_file(
            spec,
            dest_dir,
            opener=fake_opener,
            progress_cb=lambda fn, done, total: progress_events.append((fn, done, total)),
        )
        self.assertEqual(seen_ranges, ["bytes=8-"])
        self.assertTrue(os.path.isfile(final_path))
        self.assertFalse(os.path.exists(part_path))
        self.assertEqual(compute_file_sha256(final_path), expected_sha)
        self.assertTrue(len(progress_events) >= 1)
        self.assertEqual(progress_events[-1][1], len(full_payload))

    def test_app_config_ai_tagging_defaults_and_normalization(self) -> None:
        defaults = get_default_app_settings()
        ai_cfg = defaults.get("ai_tagging")
        self.assertIsInstance(ai_cfg, dict)
        assert isinstance(ai_cfg, dict)
        self.assertEqual(ai_cfg["ai_venv_path"], ".venv")
        self.assertEqual(ai_cfg["models_dir"], "data/ai_models")
        self.assertEqual(ai_cfg["pacing_mode"], "balanced")
        self.assertEqual(ai_cfg["active_wd_model"], "wd-eva02-large-v3")
        self.assertEqual(ai_cfg["active_face_model"], "buffalo_l")
        self.assertEqual(ai_cfg["tag_thresholds"], {"general": 0.45, "character": 0.85})
        self.assertFalse(ai_cfg["questionable_as_r18"])
        self.assertFalse(ai_cfg["fp16_enabled"])
        self.assertNotIn("write_embed_model", ai_cfg)
        self.assertNotIn("search_embed_model", ai_cfg)
        self.assertNotIn("min_search_sim_override", ai_cfg)
        self.assertNotIn("enable_async_llm_refine", ai_cfg)

        cfg_path = os.path.join(self.tmpdir, "app_settings.json")
        # 故障注入：旧配置含已废弃的 SigLIP 2 键，规范化时静默忽略且不报错
        saved = save_app_settings(
            {
                "ai_tagging": {
                    "pacing_mode": "invalid_mode",
                    "tag_thresholds": {"general": 2.5, "character": 0.01},
                    "write_embed_model": "siglip2-so400m-patch14-384",
                    "min_search_sim_override": 0.22,
                    "questionable_as_r18": True,
                    "enable_async_llm_refine": True,
                }
            },
            path=cfg_path,
        )
        self.assertEqual(saved["ai_tagging"]["pacing_mode"], "balanced")
        self.assertEqual(saved["ai_tagging"]["tag_thresholds"]["general"], 0.99)
        self.assertEqual(saved["ai_tagging"]["tag_thresholds"]["character"], 0.05)
        self.assertTrue(saved["ai_tagging"]["questionable_as_r18"])
        self.assertNotIn("write_embed_model", saved["ai_tagging"])
        self.assertNotIn("min_search_sim_override", saved["ai_tagging"])

        updated = update_app_settings({"ai_tagging": {"pacing_mode": "eco"}}, path=cfg_path)
        self.assertEqual(updated["ai_tagging"]["pacing_mode"], "eco")
        reloaded = load_app_settings(cfg_path)
        self.assertEqual(reloaded["ai_tagging"]["pacing_mode"], "eco")

        # 旧配置遗留 ".ai_venv" 且项目根无 .ai_venv 时应自动回退为 ".venv"，自定义路径应保留
        legacy = save_app_settings({"ai_tagging": {"ai_venv_path": ".ai_venv"}}, path=cfg_path)
        self.assertEqual(legacy["ai_tagging"]["ai_venv_path"], ".venv")
        custom = save_app_settings({"ai_tagging": {"ai_venv_path": "custom_py_env"}}, path=cfg_path)
        self.assertEqual(custom["ai_tagging"]["ai_venv_path"], "custom_py_env")


class TestAiJobManagerB3(unittest.IsolatedAsyncioTestCase):
    async def test_notify_ui_busy_safe_without_loop_or_active_jobs(self) -> None:
        calls: list[float | None] = []

        class _FakeWorker:
            is_running = False

            def notify_ui_busy_nowait(self, duration_s: float | None = None) -> None:
                calls.append(duration_s)

        jm = AiTaggingJobManager(
            db_provider=lambda _src: SimpleNamespace(),
            worker_client=_FakeWorker(),
        )
        # 在独立无事件循环线程调用不应抛异常
        err: list[BaseException] = []

        def _invoke_in_thread() -> None:
            try:
                jm.notify_ui_busy(1.5)
            except BaseException as exc:
                err.append(exc)

        t = threading.Thread(target=_invoke_in_thread)
        t.start()
        t.join(timeout=2.0)
        self.assertEqual(err, [])
        self.assertEqual(calls, [1.5])

        # worker_client 为 None 时同样安全返回
        jm_none = AiTaggingJobManager(db_provider=lambda _src: SimpleNamespace(), worker_client=None)
        jm_none.notify_ui_busy(1.0)

    async def test_notify_ui_busy_cross_loop_dispatches_to_bound_loop(self) -> None:
        bound_loop = asyncio.get_running_loop()
        called_on: list[asyncio.AbstractEventLoop] = []

        class _FakeLoopWorker:
            is_running = True
            _bound_loop = bound_loop

            def notify_ui_busy_nowait(self, duration_s: float | None = None) -> None:
                _ = duration_s
                called_on.append(asyncio.get_running_loop())

        jm = AiTaggingJobManager(db_provider=lambda _src: SimpleNamespace(), worker_client=_FakeLoopWorker())
        t = threading.Thread(target=jm.notify_ui_busy, args=(2.0,))
        t.start()
        t.join(timeout=2.0)
        await asyncio.sleep(0.05)
        self.assertEqual(called_on, [bound_loop])

    async def test_job_manager_forces_balanced_even_when_global_pacing_changes(self) -> None:
        cfg = {"ai_tagging": {"pacing_mode": "max"}}
        seen_pacing: list[tuple[str | None, bool | None]] = []
        first_started = asyncio.Event()
        release_first = asyncio.Event()

        async def _runner(*, options: TaggingJobOptions, ai_settings: dict | None = None, **kwargs) -> PipelineResult:
            _ = kwargs
            s = ai_settings or {}
            seen_pacing.append((s.get("pacing_mode"), s.get("allow_live_pacing_switch")))
            if options.creator_id == 1:
                first_started.set()
                await release_first.wait()
            return PipelineResult(source=options.source)

        jm = AiTaggingJobManager(
            db_provider=lambda _src: SimpleNamespace(),
            worker_client=SimpleNamespace(),
            settings_provider=lambda: cfg,
            pipeline_runner=_runner,
        )
        j1 = jm.start_job(TaggingJobOptions(source="src_a", creator_id=1))
        await asyncio.wait_for(first_started.wait(), timeout=2.0)
        # 排队启动第二个任务，再把 pacing_mode 改成 eco，然后放行第一个任务
        j2 = jm.start_job(TaggingJobOptions(source="src_a", creator_id=2))
        cfg["ai_tagging"]["pacing_mode"] = "eco"
        release_first.set()
        await jm.wait_job(j1.job_id, timeout=2.0)
        await jm.wait_job(j2.job_id, timeout=2.0)
        self.assertEqual(seen_pacing, [("balanced", False), ("balanced", False)])

    async def test_models_switch_fp16_enabled_persistence_ws_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "app_settings.json")
            worker = SimpleNamespace(update_runtime_config=AsyncMock(return_value=True))
            broadcasts: list[dict] = []
            srv = SimpleNamespace(
                settings=get_default_app_settings(),
                ai_worker_client=worker,
                broadcast_sync=broadcasts.append,
            )

            async def _call_switch(body: dict) -> tuple[int, dict]:
                captured: list[tuple[int, dict]] = []

                async def _send_json(payload, status: int = 200) -> None:
                    captured.append((status, payload))

                ctx = SimpleNamespace(
                    server=srv,
                    path="/api/ai-tag/models/switch",
                    method="POST",
                    json_body=lambda: body,
                    send_json=_send_json,
                )
                handled = await handle_ai_tagger_routes(ctx)
                self.assertTrue(handled)
                self.assertEqual(len(captured), 1)
                return captured[0]

            with patch(
                "core.routes.ai_tagger.update_app_settings",
                side_effect=lambda patch_data: update_app_settings(patch_data, path=cfg_path),
            ):
                # 1. fp16_enabled=True 持久化 + WS 广播 + 同步 worker
                st, data = await _call_switch({"fp16_enabled": True})
                self.assertEqual(st, 200)
                self.assertTrue(data["ok"])
                self.assertIs(data["config"]["fp16_enabled"], True)
                self.assertIs(load_app_settings(cfg_path)["ai_tagging"]["fp16_enabled"], True)
                worker.update_runtime_config.assert_awaited_once_with(fp16_enabled=True)
                self.assertEqual(broadcasts[-1]["type"], "ai_tagging_updated")
                self.assertIs(broadcasts[-1]["data"]["config"]["fp16_enabled"], True)

                # 2. fp16_enabled=False 持久化 + WS 广播 + 同步 worker
                worker.update_runtime_config.reset_mock()
                st, data = await _call_switch({"fp16_enabled": False})
                self.assertEqual(st, 200)
                self.assertIs(data["config"]["fp16_enabled"], False)
                self.assertIs(load_app_settings(cfg_path)["ai_tagging"]["fp16_enabled"], False)
                worker.update_runtime_config.assert_awaited_once_with(fp16_enabled=False)

                # 3. 与 pacing_mode 同时传入
                worker.update_runtime_config.reset_mock()
                st, data = await _call_switch({"pacing_mode": "eco", "fp16_enabled": True})
                self.assertEqual(st, 200)
                worker.update_runtime_config.assert_awaited_once_with(pacing_mode="eco", fp16_enabled=True)

                # 4. 非布尔值拒绝（400），不覆盖已落盘状态、不调 worker
                worker.update_runtime_config.reset_mock()
                prev_broadcast_len = len(broadcasts)
                for bad_val in ("true", "false", 1, 0, None, [], {}):
                    st, data = await _call_switch({"fp16_enabled": bad_val})
                    self.assertEqual(st, 400, f"Expected 400 for {bad_val!r}")
                    self.assertFalse(data["ok"])
                worker.update_runtime_config.assert_not_awaited()
                self.assertEqual(len(broadcasts), prev_broadcast_len)
                self.assertIs(load_app_settings(cfg_path)["ai_tagging"]["fp16_enabled"], True)


if __name__ == "__main__":
    unittest.main()
