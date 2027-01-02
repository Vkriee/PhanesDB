"""离线单元测试：本地 AI 标注依赖纯元数据探测、CUDA 检测、DXGI 多卡校准与异步安装管理。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from core.tagger.engines import runtime as ort_runtime
from core.tagger.hardware import GpuAdapterInfo, HardwareRecommendation, recommend_hardware


def _make_fake_dist(name: str, version: str):
  class _FakeDist:
    def __init__(self, n: str, v: str) -> None:
      self.metadata = {"Name": n}
      self.version = v

  return _FakeDist(name, version)


class TestRuntimeEnvDetection(unittest.TestCase):
  def test_detect_installed_ort_metadata_variants_without_importing_ort(self) -> None:
    from core.tagger.runtime_env import detect_installed_ort_metadata

    cases = [
      ([], "none", False),
      ([_make_fake_dist("numpy", "2.2.0")], "none", False),
      ([_make_fake_dist("onnxruntime-directml", "1.24.4")], "directml", False),
      ([_make_fake_dist("numpy", "2.2.0"), _make_fake_dist("onnxruntime-directml", "1.24.4")], "directml", True),
      ([_make_fake_dist("numpy", "2.2.0"), _make_fake_dist("onnxruntime", "1.24.4")], "cpu", True),
      (
        [
          _make_fake_dist("numpy", "2.2.0"),
          _make_fake_dist("onnxruntime-gpu", "1.24.4"),
          _make_fake_dist("nvidia-cublas-cu12", "12.8.0"),
        ],
        "nvidia",
        True,
      ),
    ]
    had_ort = "onnxruntime" in sys.modules
    for dists, expected_variant, expected_ready in cases:
      with patch("importlib.metadata.distributions", return_value=dists):
        info = detect_installed_ort_metadata(python_executable=sys.executable)
      self.assertEqual(info.variant, expected_variant)
      self.assertEqual(info.ready, expected_ready)
    if not had_ort:
      self.assertNotIn("onnxruntime", sys.modules)

  def test_detect_installed_ort_metadata_conflict_packages(self) -> None:
    from core.tagger.runtime_env import detect_installed_ort_metadata

    dists = [
      _make_fake_dist("numpy", "2.2.0"),
      _make_fake_dist("onnxruntime", "1.20.0"),
      _make_fake_dist("onnxruntime-gpu", "1.24.4"),
    ]
    with patch("importlib.metadata.distributions", return_value=dists):
      info = detect_installed_ort_metadata(python_executable=sys.executable)
    self.assertEqual(set(info.installed_ort_packages), {"onnxruntime", "onnxruntime-gpu"})
    self.assertFalse(info.ready)

  def test_detect_cuda_runtime_dlls_system_and_venv(self) -> None:
    from core.tagger.runtime_env import detect_cuda_runtime_dlls

    with tempfile.TemporaryDirectory() as td:
      sys_dir = os.path.join(td, "sys_cuda")
      venv_nv_dir = os.path.join(td, "venv_cuda", "cublas", "bin")
      os.makedirs(sys_dir)
      os.makedirs(venv_nv_dir)

      # 空目录
      with patch.dict(os.environ, {"CUDA_PATH": "", "PATH": sys_dir}, clear=False):
        empty = detect_cuda_runtime_dlls(python_executable=None, extra_dirs=(sys_dir,))
      self.assertFalse(empty.ready)
      self.assertFalse(empty.system_cuda_ready)

      # 写入系统 CUDA 12 + cuDNN 9 最小特征 DLL
      for fname in ("cudart64_12.dll", "cublas64_12.dll", "cudnn64_9.dll"):
        with open(os.path.join(sys_dir, fname), "wb") as f:
          f.write(b"MZ")
      with patch.dict(os.environ, {"CUDA_PATH": sys_dir, "PATH": ""}, clear=False):
        found = detect_cuda_runtime_dlls(python_executable=None)
      self.assertTrue(found.system_cuda_ready)
      self.assertTrue(found.ready)
      self.assertIn("cublas64_12.dll", found.matched_dlls)
      # 不泄露绝对目录路径
      for item in found.matched_dlls:
        self.assertNotIn(td, item)

  def test_resolve_dml_device_index_matches_amd_adapter_and_falls_back(self) -> None:
    from core.tagger.runtime_env import resolve_dml_device_index

    amd_gpu = GpuAdapterInfo(
      name="AMD Radeon RX 7800 XT",
      vendor="amd",
      vram_bytes=16 * (1024 ** 3),
      source="winreg",
      device_index=0,
      is_discrete=True,
    )
    dxgi = [
      {"index": 0, "name": "NVIDIA GeForce RTX 4070", "vendor_id": 0x10DE, "vram_bytes": 12 * (1024 ** 3)},
      {"index": 1, "name": "AMD Radeon RX 7800 XT", "vendor_id": 0x1002, "vram_bytes": 16 * (1024 ** 3)},
    ]
    self.assertEqual(resolve_dml_device_index(amd_gpu, dxgi_adapters=dxgi), 1)
    # 名称略有差异时按 vendor_id 匹配
    amd_short = GpuAdapterInfo(
      name="Radeon RX 7800",
      vendor="amd",
      vram_bytes=16 * (1024 ** 3),
      source="winreg",
      device_index=0,
      is_discrete=True,
    )
    self.assertEqual(resolve_dml_device_index(amd_short, dxgi_adapters=dxgi), 1)
    # DXGI 为空时安全回退 device_index
    self.assertEqual(resolve_dml_device_index(amd_gpu, dxgi_adapters=[]), 0)
    self.assertEqual(resolve_dml_device_index(None, dxgi_adapters=dxgi), 0)

  def test_build_backend_options_and_effective_resolution(self) -> None:
    from core.tagger.runtime_env import (
      CudaRuntimeStatus,
      InstalledOrtInfo,
      build_backend_options,
      resolve_effective_backend_and_device,
    )

    nv = GpuAdapterInfo("NVIDIA GeForce RTX 4080", "nvidia", 16 * 1024**3, "nvidia-smi", 0, True)
    amd = GpuAdapterInfo("AMD Radeon(TM) Graphics", "amd", 2 * 1024**3, "winreg", 0, False)
    cuda_missing = CudaRuntimeStatus(system_cuda_ready=False, venv_cuda_ready=False, ready=False, matched_dlls=())
    dml_old = InstalledOrtInfo(
      variant="directml",
      package_name="onnxruntime-directml",
      version="1.24.4",
      numpy_version="2.2.0",
      ready=True,
      installed_ort_packages=("onnxruntime-directml",),
      nvidia_cuda_packages=(),
    )

    hw_dual = recommend_hardware([nv, amd], available_providers=["DmlExecutionProvider", "CPUExecutionProvider"])
    opts = build_backend_options(hw_dual, dml_old, cuda_missing, selected_backend="auto")
    by_id = {o["id"]: o for o in opts}
    self.assertEqual([o["id"] for o in opts], ["cpu", "nvidia", "amd"])
    self.assertTrue(by_id["nvidia"]["available"])
    self.assertTrue(by_id["nvidia"]["recommended"])
    self.assertTrue(by_id["nvidia"]["needs_cuda_download"])
    self.assertFalse(by_id["nvidia"]["installed"])
    self.assertTrue(by_id["amd"]["available"])
    self.assertTrue(by_id["amd"]["installed"])

    # 老用户 auto + directml 仍能正常解析为 DmlExecutionProvider
    prov, dev, eff = resolve_effective_backend_and_device(
      hw_dual,
      dml_old,
      "auto",
      available_providers=["DmlExecutionProvider", "CPUExecutionProvider"],
      dxgi_adapters=[
        {"index": 0, "name": "NVIDIA GeForce RTX 4080", "vendor_id": 0x10DE, "vram_bytes": 16 * 1024**3},
        {"index": 1, "name": "AMD Radeon(TM) Graphics", "vendor_id": 0x1002, "vram_bytes": 2 * 1024**3},
      ],
    )
    self.assertEqual(prov, "DmlExecutionProvider")
    self.assertEqual(dev, 0)
    self.assertEqual(eff, "nvidia")

    # 显式选 amd 时必须绑定 DXGI index 1
    prov_amd, dev_amd, eff_amd = resolve_effective_backend_and_device(
      hw_dual,
      dml_old,
      "amd",
      available_providers=["DmlExecutionProvider", "CPUExecutionProvider"],
      dxgi_adapters=[
        {"index": 0, "name": "NVIDIA GeForce RTX 4080", "vendor_id": 0x10DE, "vram_bytes": 16 * 1024**3},
        {"index": 1, "name": "AMD Radeon(TM) Graphics", "vendor_id": 0x1002, "vram_bytes": 2 * 1024**3},
      ],
    )
    self.assertEqual((prov_amd, dev_amd, eff_amd), ("DmlExecutionProvider", 1, "amd"))

    # 仅 CPU 环境
    hw_cpu: HardwareRecommendation = recommend_hardware([], available_providers=["CPUExecutionProvider"])
    opts_cpu = build_backend_options(hw_cpu, InstalledOrtInfo(), cuda_missing, selected_backend="auto")
    cpu_map = {o["id"]: o for o in opts_cpu}
    self.assertTrue(cpu_map["cpu"]["recommended"])
    self.assertFalse(cpu_map["nvidia"]["available"])
    self.assertFalse(cpu_map["amd"]["available"])

  def test_preload_cuda_dlls_handles_present_missing_and_error(self) -> None:
    calls: list[dict] = []

    class _OrtOk:
      @staticmethod
      def preload_dlls(**kw):
        calls.append(kw)

    class _OrtMissing:
      pass

    class _OrtBoom:
      @staticmethod
      def preload_dlls(**_kw):
        raise OSError("missing dll")

    self.assertTrue(ort_runtime.preload_cuda_dlls(_OrtOk()))
    self.assertTrue(calls[0].get("cuda"))
    self.assertTrue(calls[0].get("cudnn"))
    self.assertFalse(ort_runtime.preload_cuda_dlls(_OrtMissing()))
    self.assertFalse(ort_runtime.preload_cuda_dlls(_OrtBoom()))

  def test_runtime_state_atomic_save_and_load(self) -> None:
    from core.tagger.runtime_env import load_runtime_state, save_runtime_state

    with tempfile.TemporaryDirectory() as td:
      self.assertEqual(load_runtime_state(td), {})
      save_runtime_state(td, {"installed_backend": "nvidia", "verified_providers": ["CUDAExecutionProvider"]})
      loaded = load_runtime_state(td)
      self.assertEqual(loaded["installed_backend"], "nvidia")
      state_file = os.path.join(td, "data", "ai_runtime_state.json")
      self.assertTrue(os.path.isfile(state_file))
      self.assertFalse(os.path.exists(state_file + ".tmp"))
      with open(state_file, "r", encoding="utf-8") as f:
        self.assertEqual(json.load(f)["verified_providers"], ["CUDAExecutionProvider"])

  def test_detect_hardware_for_backend_filters_vendor(self) -> None:
    from core.tagger.hardware import detect_hardware_for_backend

    nv = GpuAdapterInfo("NVIDIA GeForce RTX 4070", "nvidia", 12 * 1024**3, "nvidia-smi", 0, True)
    amd = GpuAdapterInfo("AMD Radeon RX 7600", "amd", 8 * 1024**3, "winreg", 0, True)
    with (
      patch("core.tagger.hardware.detect_nvidia_smi_gpus", return_value=([nv], [])),
      patch("core.tagger.hardware.detect_winreg_gpus", return_value=([amd], [])),
    ):
      hw_cpu = detect_hardware_for_backend("cpu", available_providers=["CPUExecutionProvider"])
      self.assertIsNone(hw_cpu.selected_gpu)
      self.assertEqual(hw_cpu.provider, "CPUExecutionProvider")

      hw_amd = detect_hardware_for_backend("amd", available_providers=["DmlExecutionProvider", "CPUExecutionProvider"])
      self.assertIsNotNone(hw_amd.selected_gpu)
      self.assertEqual(hw_amd.selected_gpu.vendor, "amd")
      self.assertEqual(hw_amd.provider, "DmlExecutionProvider")


class TestAiDepsInstallManager(unittest.IsolatedAsyncioTestCase):
  def _make_hw(self, *, nvidia: bool = False, amd: bool = False) -> HardwareRecommendation:
    gpus: list[GpuAdapterInfo] = []
    if nvidia:
      gpus.append(GpuAdapterInfo("NVIDIA GeForce RTX 4080", "nvidia", 16 * 1024**3, "nvidia-smi", 0, True))
    if amd:
      gpus.append(GpuAdapterInfo("AMD Radeon RX 7800 XT", "amd", 16 * 1024**3, "winreg", 0, True))
    return recommend_hardware(gpus, available_providers=["CPUExecutionProvider"])

  async def _wait_until_idle(self, mgr, timeout: float = 5.0) -> dict:
    import asyncio
    import time

    deadline = time.monotonic() + timeout
    while mgr.is_busy() and time.monotonic() < deadline:
      await asyncio.sleep(0.02)
    return mgr.get_snapshot()

  async def test_sanitize_log_line_masks_proxy_credentials(self) -> None:
    from core.tagger.deps_installer import sanitize_log_line

    self.assertNotIn("secret", sanitize_log_line("using proxy http://alice:secret@127.0.0.1:7890"))
    self.assertIn("***:***@127.0.0.1:7890", sanitize_log_line("using proxy http://alice:secret@127.0.0.1:7890"))
    self.assertNotIn("p%40ss", sanitize_log_line("HTTPS_PROXY=https://user:p%40ss@proxy.local:8443/path"))
    self.assertNotIn("tok123", sanitize_log_line("Authorization: Bearer tok123"))

  async def test_nvidia_install_uses_cuda_extras_when_system_cuda_missing(self) -> None:
    from core.tagger.deps_installer import AiDepsInstallManager
    from core.tagger.runtime_env import CudaRuntimeStatus, InstalledOrtInfo

    commands: list[list[str]] = []
    events: list[dict] = []
    stopped = []
    ready_backends = []

    def fake_pip(cmd, *, cwd, env, log_cb, cancel_event):
      commands.append(list(cmd))
      log_cb("pip ok http://u:pw@127.0.0.1:7890")
      return 0

    def fake_verify(_py, _backend):
      return {"ok": True, "providers": ["CUDAExecutionProvider", "CPUExecutionProvider"], "error": ""}

    async def on_stop():
      stopped.append(True)

    async def on_ready(be: str):
      ready_backends.append(be)

    with tempfile.TemporaryDirectory() as td:
      mgr = AiDepsInstallManager(
        project_root=td,
        python_getter=lambda: sys.executable,
        settings_provider=lambda: {"ai_tagging": {"hardware_backend": "auto"}},
        stop_runtime_cb=on_stop,
        on_backend_ready=on_ready,
        broadcast_cb=events.append,
        pip_runner=fake_pip,
        verify_runner=fake_verify,
        hardware_detector=lambda: self._make_hw(nvidia=True),
        metadata_detector=lambda _py: InstalledOrtInfo(variant="none", numpy_version="", ready=False),
        cuda_detector=lambda _py: CudaRuntimeStatus(system_cuda_ready=False, venv_cuda_ready=False, ready=False),
      )
      mgr.start_install("nvidia")
      snap = await self._wait_until_idle(mgr)

    self.assertEqual(snap["status"], "completed")
    self.assertEqual(stopped, [True])
    self.assertEqual(ready_backends, ["nvidia"])
    joined = [" ".join(c) for c in commands]
    self.assertTrue(any("numpy>=2.0" in j for j in joined))
    nv_cmd = next(j for j in joined if "onnxruntime-gpu" in j)
    self.assertIn("onnxruntime-gpu[cuda,cudnn]>=1.21.0", nv_cmd)
    self.assertNotIn("--no-deps", nv_cmd)
    self.assertTrue(any("***:***@127.0.0.1:7890" in line for line in snap["logs"]))
    self.assertFalse(any("pw@" in line for line in snap["logs"]))
    self.assertTrue(any(e["type"] == "ai_deps_install_progress" for e in events))

  async def test_nvidia_install_reuses_system_cuda_and_fails_on_cpu_only_verify(self) -> None:
    from core.tagger.deps_installer import AiDepsInstallManager
    from core.tagger.runtime_env import CudaRuntimeStatus, InstalledOrtInfo

    commands: list[list[str]] = []

    def fake_pip(cmd, *, cwd, env, log_cb, cancel_event):
      commands.append(list(cmd))
      return 0

    def fake_verify_bad(_py, _backend):
      return {"ok": True, "providers": ["CPUExecutionProvider"], "error": ""}

    with tempfile.TemporaryDirectory() as td:
      mgr = AiDepsInstallManager(
        project_root=td,
        python_getter=lambda: sys.executable,
        settings_provider=lambda: {"ai_tagging": {"hardware_backend": "auto"}},
        pip_runner=fake_pip,
        verify_runner=fake_verify_bad,
        hardware_detector=lambda: self._make_hw(nvidia=True),
        metadata_detector=lambda _py: InstalledOrtInfo(variant="none", numpy_version="2.2.0", ready=False),
        cuda_detector=lambda _py: CudaRuntimeStatus(system_cuda_ready=True, venv_cuda_ready=False, ready=True),
      )
      mgr.start_install("nvidia")
      snap = await self._wait_until_idle(mgr)

    nv_cmd = next(" ".join(c) for c in commands if "onnxruntime-gpu" in " ".join(c))
    self.assertIn("onnxruntime-gpu>=1.21.0", nv_cmd)
    self.assertNotIn("[cuda,cudnn]", nv_cmd)
    # 校验未见 CUDAExecutionProvider 时严禁伪报成功
    self.assertEqual(snap["status"], "failed")
    self.assertIn("CUDA", snap["error"])

  async def test_cpu_no_deps_retries_with_deps_on_missing_module_and_mirror_fallback(self) -> None:
    from core.tagger.deps_installer import AiDepsInstallManager
    from core.tagger.runtime_env import CudaRuntimeStatus, InstalledOrtInfo

    commands: list[list[str]] = []
    verify_calls = 0

    def fake_pip(cmd, *, cwd, env, log_cb, cancel_event):
      commands.append(list(cmd))
      # 首个镜像源安装失败，验证自动回退下一个源
      if "onnxruntime>=1.19.0" in cmd and "--no-deps" in cmd and len(commands) == 1:
        return 1
      return 0

    def fake_verify(_py, _backend):
      nonlocal verify_calls
      verify_calls += 1
      if verify_calls == 1:
        return {"ok": False, "providers": [], "error": "ModuleNotFoundError: No module named 'packaging'"}
      return {"ok": True, "providers": ["CPUExecutionProvider"], "error": ""}

    with tempfile.TemporaryDirectory() as td:
      mgr = AiDepsInstallManager(
        project_root=td,
        python_getter=lambda: sys.executable,
        settings_provider=lambda: {"ai_tagging": {"hardware_backend": "auto"}},
        pip_runner=fake_pip,
        verify_runner=fake_verify,
        hardware_detector=lambda: self._make_hw(),
        metadata_detector=lambda _py: InstalledOrtInfo(variant="none", numpy_version="2.2.0", ready=False),
        cuda_detector=lambda _py: CudaRuntimeStatus(),
      )
      mgr.start_install("cpu")
      snap = await self._wait_until_idle(mgr)

    self.assertEqual(snap["status"], "completed")
    self.assertEqual(verify_calls, 2)
    self.assertTrue(any("--no-deps" not in c and "onnxruntime>=1.19.0" in c for c in commands))

  async def test_uninstall_removes_ort_nvidia_and_numpy_and_blocks_missing_hardware(self) -> None:
    from core.tagger.deps_installer import (
      AiDepsHardwareUnavailableError,
      AiDepsInstallConflictError,
      AiDepsInstallManager,
    )
    from core.tagger.runtime_env import CudaRuntimeStatus, InstalledOrtInfo, load_runtime_state, save_runtime_state

    commands: list[list[str]] = []

    def fake_pip(cmd, *, cwd, env, log_cb, cancel_event):
      commands.append(list(cmd))
      return 0

    with tempfile.TemporaryDirectory() as td:
      save_runtime_state(td, {"installed_backend": "nvidia"})
      mgr = AiDepsInstallManager(
        project_root=td,
        python_getter=lambda: sys.executable,
        settings_provider=lambda: {"ai_tagging": {"hardware_backend": "nvidia"}},
        pip_runner=fake_pip,
        hardware_detector=lambda: self._make_hw(amd=True),
        metadata_detector=lambda _py: InstalledOrtInfo(
          variant="nvidia",
          package_name="onnxruntime-gpu",
          version="1.24.4",
          numpy_version="2.2.0",
          ready=True,
          installed_ort_packages=("onnxruntime-gpu",),
          nvidia_cuda_packages=("nvidia-cublas-cu12", "nvidia-cudnn-cu12"),
        ),
        cuda_detector=lambda _py: CudaRuntimeStatus(),
      )
      with self.assertRaises(AiDepsHardwareUnavailableError):
        mgr.start_install("nvidia")

      mgr.start_uninstall()
      with self.assertRaises(AiDepsInstallConflictError):
        mgr.start_install("cpu")
      snap = await self._wait_until_idle(mgr)
      self.assertEqual(snap["status"], "completed")
      self.assertEqual(load_runtime_state(td), {})

    uninstall_cmd = " ".join(commands[0])
    self.assertIn("uninstall", uninstall_cmd)
    for pkg in ("onnxruntime-gpu", "nvidia-cublas-cu12", "nvidia-cudnn-cu12", "numpy"):
      self.assertIn(pkg, uninstall_cmd)

  async def test_stop_runtime_failure_aborts_and_cancel_marks_cancelled(self) -> None:
    import asyncio
    from core.tagger.deps_installer import AiDepsInstallManager
    from core.tagger.runtime_env import CudaRuntimeStatus, InstalledOrtInfo

    async def boom_stop():
      raise RuntimeError("worker busy")

    with tempfile.TemporaryDirectory() as td:
      mgr_fail = AiDepsInstallManager(
        project_root=td,
        python_getter=lambda: sys.executable,
        settings_provider=lambda: {"ai_tagging": {"hardware_backend": "auto"}},
        stop_runtime_cb=boom_stop,
        pip_runner=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("pip must not run when stop fails")),
        hardware_detector=lambda: self._make_hw(),
        metadata_detector=lambda _py: InstalledOrtInfo(),
        cuda_detector=lambda _py: CudaRuntimeStatus(),
      )
      mgr_fail.start_install("cpu")
      snap_fail = await self._wait_until_idle(mgr_fail)
      self.assertEqual(snap_fail["status"], "failed")

      started = asyncio.Event()
      loop = asyncio.get_running_loop()

      def slow_pip(cmd, *, cwd, env, log_cb, cancel_event):
        loop.call_soon_threadsafe(started.set)
        while not cancel_event.is_set():
          cancel_event.wait(0.05)
        return -1

      mgr_cancel = AiDepsInstallManager(
        project_root=td,
        python_getter=lambda: sys.executable,
        settings_provider=lambda: {"ai_tagging": {"hardware_backend": "auto"}},
        pip_runner=slow_pip,
        hardware_detector=lambda: self._make_hw(),
        metadata_detector=lambda _py: InstalledOrtInfo(),
        cuda_detector=lambda _py: CudaRuntimeStatus(),
      )
      mgr_cancel.start_install("cpu")
      await asyncio.wait_for(started.wait(), timeout=2.0)
      mgr_cancel.cancel()
      snap_cancel = await self._wait_until_idle(mgr_cancel)
      self.assertEqual(snap_cancel["status"], "cancelled")


class TestWorkerBackendAndDepsRoutes(unittest.IsolatedAsyncioTestCase):
  async def test_worker_proc_resolves_backend_and_device_from_env(self) -> None:
    from core.tagger.worker_proc import InferenceWorkerServer

    nv = GpuAdapterInfo("NVIDIA GeForce RTX 4080", "nvidia", 16 * 1024**3, "nvidia-smi", 0, True)
    amd = GpuAdapterInfo("AMD Radeon RX 7800 XT", "amd", 16 * 1024**3, "winreg", 0, True)
    hw = recommend_hardware([nv, amd], available_providers=["DmlExecutionProvider", "CPUExecutionProvider"])
    dxgi = [
      {"index": 0, "name": "NVIDIA GeForce RTX 4080", "vendor_id": 0x10DE, "vram_bytes": 16 * 1024**3},
      {"index": 1, "name": "AMD Radeon RX 7800 XT", "vendor_id": 0x1002, "vram_bytes": 16 * 1024**3},
    ]

    with (
      patch("core.tagger.worker_proc.detect_hardware", return_value=hw),
      patch("core.tagger.worker_proc.get_available_providers", return_value=["DmlExecutionProvider", "CPUExecutionProvider"]),
      patch("core.tagger.runtime_env.enumerate_dxgi_adapters", return_value=dxgi),
    ):
      srv_amd = InferenceWorkerServer(hardware_backend="amd")
      self.assertEqual(srv_amd._resolve_provider_and_device(None, None), ("DmlExecutionProvider", 1))
      srv_cpu = InferenceWorkerServer(hardware_backend="cpu")
      self.assertEqual(srv_cpu._resolve_provider_and_device(None, None), ("CPUExecutionProvider", 0))

  async def test_worker_client_restarts_on_hardware_backend_change(self) -> None:
    from core.tagger.worker_client import TaggerWorkerClient

    cli = TaggerWorkerClient(hardware_backend="auto")
    self.assertEqual(cli.hardware_backend, "auto")
    restarted = await cli.update_runtime_config(hardware_backend="nvidia")
    self.assertTrue(restarted)
    self.assertEqual(cli.hardware_backend, "nvidia")
    restarted_same = await cli.update_runtime_config(hardware_backend="nvidia")
    self.assertFalse(restarted_same)

  async def test_routes_runtime_ready_and_deps_endpoints(self) -> None:
    from core.routes.ai_tagger import handle_ai_tagger_routes
    from core.routes.context import RequestContext
    from core.tagger.runtime_env import CudaRuntimeStatus, InstalledOrtInfo

    class _FakeServer:
      def __init__(self) -> None:
        self.settings = {}
        self.db = type("_Db", (), {"get_db": lambda _s, _src: object(), "all_dbs": lambda _s: []})()
        self.ai_job_manager = type("_Jm", (), {"list_jobs": lambda _s, limit=20: []})()
        self.ai_library_tagger = type(
          "_Lib",
          (),
          {"is_busy": lambda _s: False, "get_stats_async": lambda _s: None, "get_job_snapshot": lambda _s: {}},
        )()
        self.ai_rating_recomputer = type("_Rec", (), {"is_busy": lambda _s: False})()
        self.ai_threshold_refresher = type("_Ref", (), {"is_running": False})()
        self.ai_worker_client = None
        self.broadcasts: list[dict] = []
        self._last_resp: dict = {}

      def broadcast_sync(self, msg: dict) -> None:
        self.broadcasts.append(msg)

      async def _send_json(self, _writer, payload, *, status=200, keep_alive=True, cors_origin=None):
        self._last_resp = {"status": status, "body": payload}

    async def _call(srv, method: str, path: str, body: dict | None = None):
      import json as _json

      srv._last_resp = {}
      writer = type("_W", (), {"is_closing": lambda _s: False, "transport": None})()
      ctx = RequestContext(
        server=srv,
        method=method,
        path=path,
        qs={},
        headers={},
        body_bytes=_json.dumps(body or {}).encode("utf-8"),
        writer=writer,
        keep_alive=True,
      )
      handled = await handle_ai_tagger_routes(ctx)
      return handled, dict(srv._last_resp)

    srv = _FakeServer()
    hw_cpu = recommend_hardware([], available_providers=["CPUExecutionProvider"])
    not_ready = InstalledOrtInfo(variant="none", numpy_version="", ready=False)
    ready_dml = InstalledOrtInfo(
      variant="directml",
      package_name="onnxruntime-directml",
      version="1.24.4",
      numpy_version="2.2.0",
      ready=True,
      installed_ort_packages=("onnxruntime-directml",),
    )

    # 缺少 onnxruntime 时即使 python 存在也必须返回 ai_venv_ready=False
    with (
      patch("core.routes.ai_tagger.load_app_settings", return_value={"ai_tagging": {"hardware_backend": "auto"}}),
      patch("core.routes.ai_tagger.detect_hardware", return_value=hw_cpu),
      patch("core.routes.ai_tagger.detect_installed_ort_metadata", return_value=not_ready),
      patch("core.routes.ai_tagger.resolve_ai_python_executable", return_value=sys.executable),
      patch("core.routes.ai_tagger_deps.detect_installed_ort_metadata", return_value=not_ready),
      patch("core.routes.ai_tagger_deps.detect_cuda_runtime_dlls", return_value=CudaRuntimeStatus()),
    ):
      handled, res = await _call(srv, "GET", "/api/ai-tag/runtime")
      self.assertTrue(handled)
      self.assertEqual(res["status"], 200)
      self.assertFalse(res["body"]["ai_venv_ready"])
      self.assertIn("deps", res["body"])

      # 未安装依赖时拦截启动标注任务
      handled_job, res_job = await _call(srv, "POST", "/api/ai-tag/jobs", {"source": "twitter", "creator_id": 1})
      self.assertTrue(handled_job)
      self.assertEqual(res_job["status"], 503)

      # 无 NVIDIA 显卡时拒绝安装 nvidia
      handled_bad, res_bad = await _call(srv, "POST", "/api/ai-tag/deps/install", {"backend": "nvidia"})
      self.assertTrue(handled_bad)
      self.assertEqual(res_bad["status"], 400)

    # 老用户 directml 就绪时 ai_venv_ready=True
    with (
      patch("core.routes.ai_tagger.load_app_settings", return_value={"ai_tagging": {"hardware_backend": "auto"}}),
      patch("core.routes.ai_tagger.detect_hardware", return_value=hw_cpu),
      patch("core.routes.ai_tagger.detect_installed_ort_metadata", return_value=ready_dml),
      patch("core.routes.ai_tagger.resolve_ai_python_executable", return_value=sys.executable),
      patch("core.routes.ai_tagger_deps.detect_installed_ort_metadata", return_value=ready_dml),
      patch("core.routes.ai_tagger_deps.detect_cuda_runtime_dlls", return_value=CudaRuntimeStatus()),
    ):
      handled, res = await _call(srv, "GET", "/api/ai-tag/runtime")
      self.assertTrue(handled)
      self.assertTrue(res["body"]["ai_venv_ready"])

      # 未安装 nvidia 包时拒绝直接 select-backend=nvidia
      _, res_sel_bad = await _call(srv, "POST", "/api/ai-tag/deps/select-backend", {"backend": "nvidia"})
      self.assertEqual(res_sel_bad["status"], 400)

    # 全库一键标注未装依赖时同样返回 503
    with (
      patch("core.routes.ai_tagger_library.resolve_ai_python_executable", return_value=sys.executable),
      patch("core.routes.ai_tagger_library.detect_installed_ort_metadata", return_value=not_ready),
    ):
      _, res_lib = await _call(srv, "POST", "/api/ai-tag/library-job", {})
      self.assertEqual(res_lib["status"], 503)

    # 依赖变更期间，标注/全库标注/切换后端/修改硬件模式全部返回 409
    busy_mgr = type("_BusyMgr", (), {"is_busy": lambda _s: True, "get_snapshot": lambda _s: {"status": "installing"}})()
    srv.ai_deps_manager = busy_mgr
    with (
      patch("core.routes.ai_tagger.load_app_settings", return_value={"ai_tagging": {"hardware_backend": "auto"}}),
      patch("core.routes.ai_tagger.detect_installed_ort_metadata", return_value=ready_dml),
      patch("core.routes.ai_tagger_library.detect_installed_ort_metadata", return_value=ready_dml),
    ):
      _, res_j_busy = await _call(srv, "POST", "/api/ai-tag/jobs", {"source": "twitter", "creator_id": 1})
      self.assertEqual(res_j_busy["status"], 409)
      _, res_l_busy = await _call(srv, "POST", "/api/ai-tag/library-job", {})
      self.assertEqual(res_l_busy["status"], 409)
      _, res_s_busy = await _call(srv, "POST", "/api/ai-tag/deps/select-backend", {"backend": "cpu"})
      self.assertEqual(res_s_busy["status"], 409)
      _, res_m_busy = await _call(srv, "POST", "/api/ai-tag/models/switch", {"hardware_backend": "cpu"})
      self.assertEqual(res_m_busy["status"], 409)

  def test_cuda_major_mismatch_rejected_and_specs_match_major(self) -> None:
    from core.tagger.deps_pip import expected_package_for_backend
    from core.tagger.runtime_env import CudaRuntimeStatus, detect_cuda_runtime_dlls, resolve_nvidia_ort_package_spec

    with tempfile.TemporaryDirectory() as td:
      mixed_dir = os.path.join(td, "mixed")
      c13_dir = os.path.join(td, "c13")
      c12_dir = os.path.join(td, "c12")
      for d in (mixed_dir, c13_dir, c12_dir):
        os.makedirs(d)

      # 混搭 CUDA 12 cudart + CUDA 13 cublas + cuDNN 9 严禁判定就绪
      for fname in ("cudart64_12.dll", "cublas64_13.dll", "cudnn64_9.dll"):
        with open(os.path.join(mixed_dir, fname), "wb") as f:
          f.write(b"MZ")
      with patch.dict(os.environ, {"CUDA_PATH": "", "PATH": mixed_dir}, clear=False):
        mixed = detect_cuda_runtime_dlls(python_executable=None, extra_dirs=(mixed_dir,))
      self.assertFalse(mixed.system_cuda_ready)
      self.assertEqual(mixed.system_cuda_major, 0)
      self.assertEqual(resolve_nvidia_ort_package_spec(mixed), "onnxruntime-gpu[cuda,cudnn]>=1.21.0,<1.27.0")

      # 成套 CUDA 12
      for fname in ("cudart64_12.dll", "cublas64_12.dll", "cudnn64_9.dll"):
        with open(os.path.join(c12_dir, fname), "wb") as f:
          f.write(b"MZ")
      with patch.dict(os.environ, {"CUDA_PATH": c12_dir, "PATH": ""}, clear=False):
        st12 = detect_cuda_runtime_dlls(python_executable=None)
      self.assertTrue(st12.system_cuda_ready)
      self.assertEqual(st12.system_cuda_major, 12)
      self.assertEqual(expected_package_for_backend("nvidia", st12)[1], "onnxruntime-gpu>=1.21.0,<1.27.0")

      # 成套 CUDA 13
      for fname in ("cudart64_13.dll", "cublas64_13.dll", "cudnn_ops64_9.dll"):
        with open(os.path.join(c13_dir, fname), "wb") as f:
          f.write(b"MZ")
      with patch.dict(os.environ, {"CUDA_PATH": c13_dir, "PATH": ""}, clear=False):
        st13 = detect_cuda_runtime_dlls(python_executable=None)
      self.assertTrue(st13.system_cuda_ready)
      self.assertEqual(st13.system_cuda_major, 13)
      self.assertEqual(expected_package_for_backend("nvidia", st13)[1], "onnxruntime-gpu>=1.27.0")

    # 旧调用未填 major 字段时保持向后兼容 CUDA 12 区间
    compat = CudaRuntimeStatus(system_cuda_ready=True, venv_cuda_ready=False, ready=True)
    self.assertEqual(resolve_nvidia_ort_package_spec(compat), "onnxruntime-gpu>=1.21.0,<1.27.0")

  def test_default_verify_runner_checks_real_session(self) -> None:
    from core.tagger.deps_pip import default_verify_runner

    cpu_res = default_verify_runner(sys.executable, "cpu")
    self.assertTrue(cpu_res["ok"], cpu_res)
    self.assertIn("CPUExecutionProvider", cpu_res["providers"])

    # 即使在已装 onnxruntime 的环境中，虚假宣称或不可用的 nvidia 后端也必须失败
    fake_proc = type(
      "_P",
      (),
      {
        "returncode": 0,
        "stdout": json.dumps(
          {
            "ok": False,
            "providers": ["CPUExecutionProvider"],
            "available_providers": ["CUDAExecutionProvider", "CPUExecutionProvider"],
            "version": "1.24.4",
            "error": "",
          }
        ),
        "stderr": "",
      },
    )()
    with patch("core.tagger.deps_pip.subprocess.run", return_value=fake_proc):
      bad_res = default_verify_runner(sys.executable, "nvidia")
    self.assertFalse(bad_res["ok"])
    self.assertEqual(bad_res["providers"], ["CPUExecutionProvider"])

  async def test_worker_client_suspend_prevents_spawn_and_restart_and_resumes_in_installer(self) -> None:
    from core.routes.ai_tagger_deps import _resume_ai_runtime, _stop_ai_runtime
    from core.tagger.deps_installer import AiDepsInstallManager
    from core.tagger.runtime_env import CudaRuntimeStatus, InstalledOrtInfo
    from core.tagger.worker_client import TaggerWorkerClient, WorkerProcessError

    cli = TaggerWorkerClient(python_executable=sys.executable, hardware_backend="cpu")
    cli.suspend("维护暂停")
    self.assertTrue(cli.is_suspended)
    with self.assertRaises(WorkerProcessError) as ctx_err:
      await cli.call("health")
    self.assertEqual(ctx_err.exception.code, "Cancelled")
    self.assertFalse(ctx_err.exception.crashed)
    self.assertEqual(cli.start_count, 0)
    cli.resume()
    self.assertFalse(cli.is_suspended)

    events: list[str] = []

    class _FakeCli:
      def suspend(self, _reason: str = "") -> None:
        events.append("suspend")

      def resume(self) -> None:
        events.append("resume")

      async def shutdown(self, *, cancel_in_flight: bool = False) -> None:
        events.append(f"shutdown:{cancel_in_flight}")

    fake_srv = type(
      "_Srv",
      (),
      {"ai_worker_client": _FakeCli(), "ai_library_tagger": None, "ai_job_manager": None},
    )()
    await _stop_ai_runtime(fake_srv)
    await _resume_ai_runtime(fake_srv)
    self.assertEqual(events, ["suspend", "shutdown:True", "resume"])

    # 停机失败与成功路径均必须触发 resume_runtime_cb
    resumed = []

    async def fail_stop():
      raise RuntimeError("boom")

    async def on_resume():
      resumed.append(True)

    with tempfile.TemporaryDirectory() as td:
      mgr = AiDepsInstallManager(
        project_root=td,
        python_getter=lambda: sys.executable,
        settings_provider=lambda: {"ai_tagging": {"hardware_backend": "auto"}},
        stop_runtime_cb=fail_stop,
        resume_runtime_cb=on_resume,
        pip_runner=lambda *a, **k: 0,
        verify_runner=lambda _py, _be: {"ok": True, "providers": ["CPUExecutionProvider"], "error": ""},
        hardware_detector=lambda: recommend_hardware([], available_providers=["CPUExecutionProvider"]),
        metadata_detector=lambda _py: InstalledOrtInfo(variant="none", numpy_version="2.2.0", ready=False),
        cuda_detector=lambda _py: CudaRuntimeStatus(),
      )
      mgr.start_install("cpu")
      deadline = 5.0
      import asyncio as _asyncio

      loop_end = _asyncio.get_running_loop().time() + deadline
      while mgr.is_busy() and _asyncio.get_running_loop().time() < loop_end:
        await _asyncio.sleep(0.02)
      self.assertEqual(mgr.get_snapshot()["status"], "failed")
      self.assertEqual(resumed, [True])

  def test_server_app_passes_saved_hardware_backend_to_worker_client(self) -> None:
    import ast

    app_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "core", "server", "app.py")
    with open(app_path, "r", encoding="utf-8") as f:
      tree = ast.parse(f.read(), filename=app_path)
    matched_kw = False
    for node in ast.walk(tree):
      if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "TaggerWorkerClient":
        kw_names = {kw.arg for kw in node.keywords if kw.arg}
        if "hardware_backend" in kw_names:
          matched_kw = True
          break
    self.assertTrue(matched_kw, "core/server/app.py 构造 TaggerWorkerClient 时必须透传 hardware_backend")


if __name__ == "__main__":
  unittest.main()
