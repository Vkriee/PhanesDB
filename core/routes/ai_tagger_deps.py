# @role: 本地 AI 标注推理依赖安装、硬件切换与卸载 REST API 路由
"""本地 AI 标注推理依赖与硬件选择控制面 REST API 路由。"""

from __future__ import annotations

import asyncio
from typing import Any

from ..app_config import PROJECT_ROOT, load_app_settings, update_app_settings
from ..tagger.deps_installer import (
  AiDepsHardwareUnavailableError,
  AiDepsInstallConflictError,
  AiDepsInstallManager,
)
from ..tagger.hardware import detect_hardware
from ..tagger.runtime_env import (
  CONCRETE_BACKENDS,
  VALID_BACKENDS,
  build_backend_options,
  detect_cuda_runtime_dlls,
  detect_installed_ort_metadata,
  pick_gpu_for_backend,
)
from ..tagger.worker_client import resolve_ai_python_executable
from .context import RequestContext


def _resolve_python_from_settings() -> str:
  settings = load_app_settings()
  ai_cfg = settings.get("ai_tagging") or {}
  return resolve_ai_python_executable(ai_cfg.get("ai_venv_path"), project_root=PROJECT_ROOT)


async def _stop_ai_runtime(srv: Any) -> None:
  cli = getattr(srv, "ai_worker_client", None)
  if cli is not None and callable(getattr(cli, "suspend", None)):
    cli.suspend("正在变更本地 AI 标注依赖，已暂停推理")

  lib_mgr = getattr(srv, "ai_library_tagger", None)
  if lib_mgr is not None and callable(getattr(lib_mgr, "is_busy", None)) and lib_mgr.is_busy():
    if callable(getattr(lib_mgr, "cancel_library_job", None)):
      lib_mgr.cancel_library_job()

  jm = getattr(srv, "ai_job_manager", None)
  if jm is not None and callable(getattr(jm, "list_jobs", None)) and callable(getattr(jm, "cancel_job", None)):
    for job in jm.list_jobs(limit=50) or []:
      if isinstance(job, dict) and str(job.get("status") or "") in ("queued", "running"):
        jid = str(job.get("job_id") or "")
        if jid:
          jm.cancel_job(jid)

  # 先暂停并关停推理子进程（在途 RPC 按取消退出，绝不自动重启），避免文件句柄继续占用
  if cli is not None and callable(getattr(cli, "shutdown", None)):
    try:
      await cli.shutdown(cancel_in_flight=True)
    except TypeError:
      await cli.shutdown()

  # 再给在途标注任务留出收口时间
  for _ in range(30):
    lib_busy = bool(lib_mgr is not None and callable(getattr(lib_mgr, "is_busy", None)) and lib_mgr.is_busy())
    jm_busy = False
    if jm is not None and callable(getattr(jm, "list_jobs", None)):
      jm_busy = any(
        isinstance(j, dict) and str(j.get("status") or "") in ("queued", "running")
        for j in (jm.list_jobs(limit=20) or [])
      )
    if not lib_busy and not jm_busy:
      break
    await asyncio.sleep(0.1)


async def _resume_ai_runtime(srv: Any) -> None:
  cli = getattr(srv, "ai_worker_client", None)
  if cli is not None and callable(getattr(cli, "resume", None)):
    cli.resume()


def is_ai_deps_busy(srv: Any) -> bool:
  """判断当前是否正在安装、切换或卸载本地 AI 标注推理依赖。"""
  mgr = getattr(srv, "ai_deps_manager", None)
  return bool(mgr is not None and callable(getattr(mgr, "is_busy", None)) and mgr.is_busy())


async def _on_backend_ready(srv: Any, backend: str) -> None:
  norm = str(backend or "auto").strip().lower()
  if norm not in VALID_BACKENDS:
    norm = "auto"
  updated = await asyncio.to_thread(update_app_settings, {"ai_tagging": {"hardware_backend": norm}})
  srv.settings = updated
  new_ai = updated.get("ai_tagging") or {}
  cli = getattr(srv, "ai_worker_client", None)
  if cli is not None and callable(getattr(cli, "update_runtime_config", None)):
    await cli.update_runtime_config(hardware_backend=norm)
  if callable(getattr(srv, "broadcast_sync", None)):
    srv.broadcast_sync({"type": "ai_tagging_updated", "data": {"config": new_ai}})


def get_or_create_deps_manager(srv: Any) -> AiDepsInstallManager:
  mgr = getattr(srv, "ai_deps_manager", None)
  if mgr is None:
    mgr = AiDepsInstallManager(
      project_root=PROJECT_ROOT,
      python_getter=_resolve_python_from_settings,
      settings_provider=load_app_settings,
      stop_runtime_cb=lambda: _stop_ai_runtime(srv),
      resume_runtime_cb=lambda: _resume_ai_runtime(srv),
      on_backend_ready=lambda be: _on_backend_ready(srv, be),
      broadcast_cb=getattr(srv, "broadcast_sync", None),
    )
    setattr(srv, "ai_deps_manager", mgr)
  return mgr


def build_deps_summary_sync(srv: Any, ai_cfg: dict[str, Any], hw: Any, ai_python: str) -> dict[str, Any]:
  installed = detect_installed_ort_metadata(ai_python)
  cuda = detect_cuda_runtime_dlls(ai_python)
  selected = str(ai_cfg.get("hardware_backend") or "auto").strip().lower()
  if selected not in VALID_BACKENDS:
    selected = "auto"
  mgr = get_or_create_deps_manager(srv)
  return {
    "ready": bool(installed.ready),
    "selected_backend": selected,
    "installed": installed.to_dict(),
    "cuda": cuda.to_dict(),
    "options": build_backend_options(hw, installed, cuda, selected_backend=selected),
    "task": mgr.get_snapshot(),
  }


async def handle_ai_tagger_deps_routes(ctx: RequestContext, method: str, path: str) -> bool:
  """分发 `/api/ai-tag/deps/*` 路由。"""
  if not path.startswith("/api/ai-tag/deps"):
    return False

  srv = ctx.server
  mgr = get_or_create_deps_manager(srv)

  if path == "/api/ai-tag/deps/status" and method == "GET":
    data = await mgr.get_status_async()
    await ctx.send_json({"ok": True, **data})
    return True

  if path == "/api/ai-tag/deps/install" and method == "POST":
    try:
      payload = ctx.json_body()
    except Exception:
      await ctx.send_json({"ok": False, "error": "请求体必须为合法 JSON 对象"}, status=400)
      return True
    backend = str((payload or {}).get("backend") or "").strip().lower()
    force = bool((payload or {}).get("force", False))
    if backend not in CONCRETE_BACKENDS:
      await ctx.send_json({"ok": False, "error": "请选择有效的硬件模式（cpu / nvidia / amd）"}, status=400)
      return True
    try:
      task = mgr.start_install(backend, force=force)
    except AiDepsHardwareUnavailableError as exc:
      await ctx.send_json({"ok": False, "error": str(exc)}, status=400)
      return True
    except AiDepsInstallConflictError as exc:
      await ctx.send_json({"ok": False, "error": str(exc), "task": mgr.get_snapshot()}, status=409)
      return True
    await ctx.send_json({"ok": True, "task": task}, status=202)
    return True

  if path == "/api/ai-tag/deps/cancel" and method == "POST":
    task = mgr.cancel()
    await ctx.send_json({"ok": True, "task": task})
    return True

  if path == "/api/ai-tag/deps/uninstall" and method == "POST":
    try:
      task = mgr.start_uninstall()
    except AiDepsInstallConflictError as exc:
      await ctx.send_json({"ok": False, "error": str(exc), "task": mgr.get_snapshot()}, status=409)
      return True
    await ctx.send_json({"ok": True, "task": task}, status=202)
    return True

  if path == "/api/ai-tag/deps/select-backend" and method == "POST":
    if mgr.is_busy():
      await ctx.send_json({"ok": False, "error": "正在变更本地 AI 标注依赖，请等待完成或先取消后再切换", "task": mgr.get_snapshot()}, status=409)
      return True
    try:
      payload = ctx.json_body()
    except Exception:
      await ctx.send_json({"ok": False, "error": "请求体必须为合法 JSON 对象"}, status=400)
      return True
    backend = str((payload or {}).get("backend") or "").strip().lower()
    if backend not in VALID_BACKENDS:
      await ctx.send_json({"ok": False, "error": "不支持的硬件后端（仅支持 auto / cpu / nvidia / amd）"}, status=400)
      return True

    if backend != "auto":
      py_exe = _resolve_python_from_settings()
      installed = await asyncio.to_thread(detect_installed_ort_metadata, py_exe)
      hw = await asyncio.to_thread(detect_hardware)
      if backend in ("nvidia", "amd") and pick_gpu_for_backend(hw, backend) is None:
        await ctx.send_json({"ok": False, "error": f"当前电脑未检测到 {backend.upper()} 显卡"}, status=400)
        return True
      if not installed.ready:
        await ctx.send_json({"ok": False, "error": "尚未安装本地 AI 标注依赖，请先下载安装"}, status=400)
        return True
      if backend == "nvidia" and installed.variant not in ("nvidia", "directml"):
        await ctx.send_json({"ok": False, "error": "尚未安装 NVIDIA CUDA 加速依赖，请先点击下载安装"}, status=400)
        return True
      if backend == "amd" and installed.variant != "directml":
        await ctx.send_json({"ok": False, "error": "尚未安装 AMD DirectML 加速依赖，请先点击下载安装"}, status=400)
        return True

    await _on_backend_ready(srv, backend)
    await ctx.send_json({"ok": True, "hardware_backend": backend})
    return True

  return False
