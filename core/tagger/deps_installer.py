# @role: 本地 AI 标注推理依赖异步安装、硬件切换、卸载与取消管理器
"""本地 AI 标注依赖异步 pip 安装/切换/卸载管理器。

设计护栏：
1. 变更前必须先执行 stop_runtime_cb 停止标注任务并关闭推理子进程，释放 Windows .pyd/.dll 文件锁。
2. 遵循代理优先官方 PyPI、无代理国内镜像（清华→阿里→官方 PyPI）自动回退策略。
3. 日志环形缓冲最多 200 行，并脱敏代理凭据与鉴权令牌；广播按 >=250ms 节流推送。
4. 安装后在隔离子进程验证导入与真实 ExecutionProvider，NVIDIA 缺失 CUDAExecutionProvider 时严禁伪报成功。
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import os
import sys
import threading
import time
import uuid
from typing import Any, Awaitable, Callable

from .deps_pip import (
  build_pip_proxy_env,
  default_pip_runner,
  default_verify_runner,
  expected_package_for_backend,
  friendly_verify_failure,
  required_provider_for_backend,
  resolve_pip_index_candidates,
  sanitize_log_line,
)
from .hardware import HardwareRecommendation, detect_hardware
from .runtime_env import (
  CONCRETE_BACKENDS,
  RUNTIME_STATE_REL,
  CudaRuntimeStatus,
  InstalledOrtInfo,
  build_backend_options,
  detect_cuda_runtime_dlls,
  detect_installed_ort_metadata,
  list_managed_nvidia_packages,
  load_runtime_state,
  pick_gpu_for_backend,
  recommend_backend_id,
  save_runtime_state,
)

__all__ = ["AiDepsHardwareUnavailableError", "AiDepsInstallConflictError", "AiDepsInstallManager", "sanitize_log_line"]

_MAX_LOG_LINES = 200
_BROADCAST_THROTTLE_S = 0.25
_ACTIVE_STATUSES = frozenset({"stopping", "uninstalling", "installing", "verifying"})


class AiDepsInstallConflictError(RuntimeError):
  """已有依赖安装/切换/卸载任务在执行时抛出。"""


class AiDepsHardwareUnavailableError(ValueError):
  """目标显卡在当前电脑上未检测到或平台不支持时抛出。"""


@dataclass
class _TaskState:
  task_id: str = ""
  action: str = ""  # "install" | "uninstall"
  target_backend: str = ""
  status: str = "idle"
  stage_label: str = ""
  error: str = ""
  started_at: float = 0.0
  updated_at: float = 0.0
  logs: deque[str] = field(default_factory=lambda: deque(maxlen=_MAX_LOG_LINES))

  def to_dict(self) -> dict[str, Any]:
    return {
      "task_id": self.task_id,
      "action": self.action,
      "target_backend": self.target_backend,
      "status": self.status,
      "stage_label": self.stage_label,
      "error": self.error,
      "started_at": self.started_at,
      "updated_at": self.updated_at,
      "logs": list(self.logs),
    }


class AiDepsInstallManager:
  """管理本地 AI 标注依赖的异步下载安装、硬件切换、卸载与取消。"""

  def __init__(
    self,
    *,
    project_root: str,
    python_getter: Callable[[], str],
    settings_provider: Callable[[], dict[str, Any]],
    stop_runtime_cb: Callable[[], Awaitable[None]] | None = None,
    resume_runtime_cb: Callable[[], Awaitable[None]] | None = None,
    on_backend_ready: Callable[[str], Awaitable[None]] | None = None,
    broadcast_cb: Callable[[dict[str, Any]], None] | None = None,
    pip_runner: Callable[..., int] | None = None,
    verify_runner: Callable[[str, str], dict[str, Any]] | None = None,
    hardware_detector: Callable[[], HardwareRecommendation] | None = None,
    metadata_detector: Callable[[str], InstalledOrtInfo] | None = None,
    cuda_detector: Callable[[str], CudaRuntimeStatus] | None = None,
    nvidia_pkgs_lister: Callable[[str], list[str]] | None = None,
  ) -> None:
    self._project_root = os.path.abspath(project_root)
    self._python_getter = python_getter
    self._settings_provider = settings_provider
    self._stop_runtime_cb = stop_runtime_cb
    self._resume_runtime_cb = resume_runtime_cb
    self._on_backend_ready = on_backend_ready
    self._broadcast_cb = broadcast_cb
    self._pip_runner = pip_runner or default_pip_runner
    self._verify_runner = verify_runner or default_verify_runner
    self._hardware_detector = hardware_detector or detect_hardware
    self._metadata_detector = metadata_detector or detect_installed_ort_metadata
    self._cuda_detector = cuda_detector or detect_cuda_runtime_dlls
    self._nvidia_pkgs_lister = nvidia_pkgs_lister or list_managed_nvidia_packages

    self._lock = threading.Lock()
    self._state = _TaskState()
    self._cancel_event = threading.Event()
    self._last_broadcast_mono = 0.0
    self._active_task: asyncio.Task[None] | None = None

  def is_busy(self) -> bool:
    with self._lock:
      return self._state.status in _ACTIVE_STATUSES

  def get_snapshot(self) -> dict[str, Any]:
    with self._lock:
      return self._state.to_dict()

  def _emit_snapshot(self, *, force: bool = False) -> None:
    if self._broadcast_cb is None:
      return
    now = time.monotonic()
    with self._lock:
      if not force and (now - self._last_broadcast_mono) < _BROADCAST_THROTTLE_S:
        return
      self._last_broadcast_mono = now
      snap = self._state.to_dict()
    try:
      self._broadcast_cb({"type": "ai_deps_install_progress", "data": snap})
    except Exception:
      pass

  def _append_log(self, line: str, *, force_emit: bool = False) -> None:
    clean = sanitize_log_line(line)
    if not clean:
      return
    with self._lock:
      self._state.logs.append(clean)
      self._state.updated_at = time.time()
    self._emit_snapshot(force=force_emit)

  def _set_stage(self, status: str, stage_label: str = "", error: str = "") -> None:
    with self._lock:
      self._state.status = status
      if stage_label:
        self._state.stage_label = stage_label
      if error:
        self._state.error = sanitize_log_line(error)
      self._state.updated_at = time.time()
    self._emit_snapshot(force=True)

  def _build_status_sync(self) -> dict[str, Any]:
    py_exe = self._python_getter()
    hw = self._hardware_detector()
    installed = self._metadata_detector(py_exe)
    cuda = self._cuda_detector(py_exe)
    cfg = (self._settings_provider() or {}).get("ai_tagging") or {}
    selected = str(cfg.get("hardware_backend") or "auto").strip().lower()
    if selected not in ("auto", "cpu", "nvidia", "amd"):
      selected = "auto"
    return {
      "ready": bool(installed.ready),
      "python_exists": bool(py_exe and os.path.isfile(py_exe)),
      "selected_backend": selected,
      "recommended_backend": recommend_backend_id(hw),
      "installed": installed.to_dict(),
      "cuda": cuda.to_dict(),
      "hardware": hw.to_dict(),
      "options": build_backend_options(hw, installed, cuda, selected_backend=selected),
      "runtime_state": load_runtime_state(self._project_root),
      "task": self.get_snapshot(),
    }

  async def get_status_async(self) -> dict[str, Any]:
    return await asyncio.to_thread(self._build_status_sync)

  def _assert_hardware_supported(self, backend: str) -> HardwareRecommendation:
    hw = self._hardware_detector()
    if backend == "nvidia" and pick_gpu_for_backend(hw, "nvidia") is None:
      raise AiDepsHardwareUnavailableError("当前电脑未检测到 NVIDIA 显卡，无法安装 CUDA 加速依赖。")
    if backend == "amd":
      if sys.platform != "win32":
        raise AiDepsHardwareUnavailableError("AMD DirectML 加速仅支持 Windows 系统。")
      if pick_gpu_for_backend(hw, "amd") is None:
        raise AiDepsHardwareUnavailableError("当前电脑未检测到 AMD 显卡，无法安装 DirectML 加速依赖。")
    return hw

  def start_install(self, backend: str, *, force: bool = False) -> dict[str, Any]:
    target = str(backend or "").strip().lower()
    if target not in CONCRETE_BACKENDS:
      raise ValueError(f"不支持的硬件后端：{backend}（仅支持 cpu / nvidia / amd）")
    self._assert_hardware_supported(target)

    with self._lock:
      if self._state.status in _ACTIVE_STATUSES:
        raise AiDepsInstallConflictError("当前已有依赖变更任务正在执行中，请等待完成或先取消。")
      now = time.time()
      self._cancel_event = threading.Event()
      self._state = _TaskState(
        task_id=uuid.uuid4().hex[:12],
        action="install",
        target_backend=target,
        status="stopping",
        stage_label="正在准备环境并释放运行中的推理进程…",
        started_at=now,
        updated_at=now,
      )
      snap = self._state.to_dict()
      cancel_ev = self._cancel_event

    self._emit_snapshot(force=True)
    self._schedule_coro(self._run_install_flow(target, force=bool(force), cancel_event=cancel_ev))
    return snap

  def start_uninstall(self) -> dict[str, Any]:
    with self._lock:
      if self._state.status in _ACTIVE_STATUSES:
        raise AiDepsInstallConflictError("当前已有依赖变更任务正在执行中，请等待完成或先取消。")
      now = time.time()
      self._cancel_event = threading.Event()
      self._state = _TaskState(
        task_id=uuid.uuid4().hex[:12],
        action="uninstall",
        target_backend="",
        status="stopping",
        stage_label="正在停止活跃标注任务并释放推理进程…",
        started_at=now,
        updated_at=now,
      )
      snap = self._state.to_dict()
      cancel_ev = self._cancel_event

    self._emit_snapshot(force=True)
    self._schedule_coro(self._run_uninstall_flow(cancel_event=cancel_ev))
    return snap

  def cancel(self) -> dict[str, Any]:
    with self._lock:
      if self._state.status not in _ACTIVE_STATUSES:
        return self._state.to_dict()
      self._cancel_event.set()
      self._state.stage_label = "正在取消任务并清理子进程…"
      self._state.updated_at = time.time()
      snap = self._state.to_dict()
    self._emit_snapshot(force=True)
    return snap

  def _schedule_coro(self, coro: Awaitable[None]) -> None:
    try:
      loop = asyncio.get_running_loop()
      self._active_task = loop.create_task(coro, name="ai-deps-installer")
    except RuntimeError:
      t = threading.Thread(target=lambda: asyncio.run(coro), daemon=True, name="ai-deps-installer-thread")
      t.start()

  def _run_pip_with_mirrors(
    self,
    py_exe: str,
    pip_args: list[str],
    *,
    env: dict[str, str],
    cancel_event: threading.Event,
  ) -> tuple[bool, bool]:
    for idx, (label, index_url) in enumerate(resolve_pip_index_candidates(env)):
      if cancel_event.is_set():
        return False, True
      cmd = [py_exe, "-m", "pip", "install", "--disable-pip-version-check", *pip_args]
      if index_url:
        cmd.extend(["-i", index_url])
      msg = f"使用软件源：{label}" if idx == 0 else f"当前软件源安装失败，切换至：{label}"
      self._append_log(msg, force_emit=True)
      rc = self._pip_runner(cmd, cwd=self._project_root, env=env, log_cb=self._append_log, cancel_event=cancel_event)
      if cancel_event.is_set():
        return False, True
      if rc == 0:
        return True, False
    return False, False

  def _uninstall_packages_sync(
    self,
    py_exe: str,
    packages: list[str],
    *,
    env: dict[str, str],
    cancel_event: threading.Event,
  ) -> tuple[bool, bool]:
    uniq = sorted({p for p in packages if p})
    if not uniq:
      return True, False
    self._append_log(f"正在卸载旧依赖：{', '.join(uniq)}", force_emit=True)
    cmd = [py_exe, "-m", "pip", "uninstall", "-y", *uniq]
    rc = self._pip_runner(cmd, cwd=self._project_root, env=env, log_cb=self._append_log, cancel_event=cancel_event)
    if cancel_event.is_set():
      return False, True
    return rc == 0, False

  async def _stop_runtime_safely(self) -> bool:
    if self._stop_runtime_cb is None:
      return True
    try:
      await self._stop_runtime_cb()
      return True
    except Exception as exc:
      self._append_log(f"停止运行中推理进程失败：{exc}", force_emit=True)
      self._set_stage("failed", "无法释放运行中的推理进程", "无法停止正在运行的标注任务或推理进程，请稍后重试。")
      return False

  async def _resume_runtime_safely(self) -> None:
    if self._resume_runtime_cb is None:
      return
    try:
      await self._resume_runtime_cb()
    except Exception as exc:
      self._append_log(f"提示：恢复推理进程开关时出现警告：{exc}")

  async def _install_step(
    self, py_exe: str, args: list[str], *, env: dict[str, str], cancel_event: threading.Event, fail_msg: str
  ) -> bool:
    ok, cancelled = await asyncio.to_thread(self._run_pip_with_mirrors, py_exe, args, env=env, cancel_event=cancel_event)
    if cancelled:
      self._set_stage("cancelled", "已取消安装")
      return False
    if not ok:
      self._set_stage("failed", "安装失败", fail_msg)
      return False
    return True

  async def _run_install_flow(self, backend: str, *, force: bool, cancel_event: threading.Event) -> None:
    try:
      await self._run_install_flow_inner(backend, force=force, cancel_event=cancel_event)
    finally:
      await self._resume_runtime_safely()

  async def _run_install_flow_inner(self, backend: str, *, force: bool, cancel_event: threading.Event) -> None:
    if not await self._stop_runtime_safely():
      return
    if cancel_event.is_set():
      self._set_stage("cancelled", "已取消安装")
      return

    py_exe = self._python_getter()
    if not py_exe or not os.path.isfile(py_exe):
      self._set_stage("failed", "环境缺失", "未找到项目专属 Python 环境，请重启软件完成基础环境构建。")
      return

    proxy_env = build_pip_proxy_env(self._project_root)
    installed = await asyncio.to_thread(self._metadata_detector, py_exe)
    cuda = await asyncio.to_thread(self._cuda_detector, py_exe)
    base_pkg, install_spec, prefer_no_deps = expected_package_for_backend(backend, cuda)

    to_remove = [p for p in installed.installed_ort_packages if p != base_pkg or force]
    if backend != "nvidia":
      to_remove.extend(installed.nvidia_cuda_packages or await asyncio.to_thread(self._nvidia_pkgs_lister, py_exe))
    if to_remove:
      self._set_stage("uninstalling", "正在清理旧版推理依赖…")
      ok, cancelled = await asyncio.to_thread(self._uninstall_packages_sync, py_exe, to_remove, env=proxy_env, cancel_event=cancel_event)
      if cancelled:
        self._set_stage("cancelled", "已取消安装")
        return
      if not ok:
        self._set_stage("failed", "清理旧依赖失败", "卸载旧版推理依赖失败，可能仍有文件被占用，请查看日志后重试。")
        return

    self._set_stage("installing", f"正在下载并安装 {backend.upper()} 推理依赖…")
    if force or not installed.numpy_version:
      self._append_log("正在安装配套数值计算库 (numpy>=2.0)…", force_emit=True)
      if not await self._install_step(py_exe, ["numpy>=2.0"], env=proxy_env, cancel_event=cancel_event, fail_msg="安装 numpy 失败，请检查网络连接或展开日志查看详情。"):
        return

    first_args = ["--no-deps", install_spec] if prefer_no_deps else [install_spec]
    self._append_log(f"正在安装 {install_spec} …", force_emit=True)
    if not await self._install_step(py_exe, first_args, env=proxy_env, cancel_event=cancel_event, fail_msg=f"安装 {base_pkg} 失败，请检查网络/代理或展开日志查看详情。"):
      return

    self._set_stage("verifying", "正在验证推理依赖与硬件加速可用性…")
    verify_res = await asyncio.to_thread(self._verify_runner, py_exe, backend)
    if cancel_event.is_set():
      self._set_stage("cancelled", "已取消安装")
      return

    err_low = str(verify_res.get("error") or "").lower()
    if prefer_no_deps and not verify_res.get("ok") and ("modulenotfounderror" in err_low or "no module named" in err_low):
      self._append_log("精简安装缺少运行模块，正在自动补齐依赖…", force_emit=True)
      self._set_stage("installing", "正在补齐运行所需依赖…")
      if not await self._install_step(py_exe, [install_spec], env=proxy_env, cancel_event=cancel_event, fail_msg=f"补齐 {base_pkg} 依赖失败，请查看日志后重试。"):
        return
      self._set_stage("verifying", "正在重新验证推理依赖…")
      verify_res = await asyncio.to_thread(self._verify_runner, py_exe, backend)

    providers = [str(p) for p in (verify_res.get("providers") or [])]
    req_prov = required_provider_for_backend(backend)
    if not verify_res.get("ok") or (req_prov and req_prov not in providers):
      msg = friendly_verify_failure(backend, providers, str(verify_res.get("error") or ""))
      self._append_log(msg, force_emit=True)
      self._set_stage("failed", "硬件加速验证失败", msg)
      return

    try:
      await asyncio.to_thread(
        save_runtime_state,
        self._project_root,
        {"installed_backend": backend, "package_name": base_pkg, "package_spec": install_spec, "verified_providers": providers, "updated_at": time.time()},
      )
    except Exception:
      pass

    if self._on_backend_ready is not None:
      try:
        await self._on_backend_ready(backend)
      except Exception as exc:
        self._append_log(f"提示：同步推理配置时出现警告：{exc}")

    self._append_log(f"安装并验证完成（可用后端：{', '.join(providers) or 'CPUExecutionProvider'}）", force_emit=True)
    self._set_stage("completed", "安装完成并已就绪")

  async def _run_uninstall_flow(self, *, cancel_event: threading.Event) -> None:
    try:
      await self._run_uninstall_flow_inner(cancel_event=cancel_event)
    finally:
      await self._resume_runtime_safely()

  async def _run_uninstall_flow_inner(self, *, cancel_event: threading.Event) -> None:
    if not await self._stop_runtime_safely():
      return
    if cancel_event.is_set():
      self._set_stage("cancelled", "已取消卸载")
      return

    py_exe = self._python_getter()
    if not py_exe or not os.path.isfile(py_exe):
      self._set_stage("failed", "环境缺失", "未找到项目专属 Python 环境。")
      return

    proxy_env = build_pip_proxy_env(self._project_root)
    installed = await asyncio.to_thread(self._metadata_detector, py_exe)
    to_remove = list(installed.installed_ort_packages)
    to_remove.extend(installed.nvidia_cuda_packages or await asyncio.to_thread(self._nvidia_pkgs_lister, py_exe))
    if installed.numpy_version:
      to_remove.append("numpy")

    self._set_stage("uninstalling", "正在卸载标注推理依赖…")
    ok, cancelled = await asyncio.to_thread(self._uninstall_packages_sync, py_exe, to_remove, env=proxy_env, cancel_event=cancel_event)
    if cancelled:
      self._set_stage("cancelled", "已取消卸载")
      return
    if not ok:
      self._set_stage("failed", "卸载失败", "卸载部分依赖失败，可能仍有文件被占用，请查看日志后重试。")
      return

    state_file = os.path.join(self._project_root, RUNTIME_STATE_REL)
    try:
      if os.path.isfile(state_file):
        os.remove(state_file)
    except OSError:
      pass

    if self._on_backend_ready is not None:
      try:
        await self._on_backend_ready("auto")
      except Exception:
        pass

    self._append_log("已卸载标注推理依赖并释放磁盘空间。", force_emit=True)
    self._set_stage("completed", "已完成卸载")
