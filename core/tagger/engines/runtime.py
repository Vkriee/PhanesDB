# @role: ONNX 推理运行时护栏、DirectML 防回落校验与 Windows 进程降权工具
"""ONNX Runtime 会话配置护栏（DirectML/CUDA 防静默回落）与低扰动进程降权工具。"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
from typing import Any, Callable

logger = logging.getLogger(__name__)

NORMAL_PRIORITY_CLASS = 0x00000020
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
THREAD_PRIORITY_BELOW_NORMAL = -1
_PROCESS_IO_PRIORITY = 33
_IO_PRIORITY_LOW = 1
_IO_PRIORITY_NORMAL = 2


class SilentCpuFallbackError(RuntimeError):
    """请求 GPU Provider（CUDA/DirectML）却静默回落至 CPU 时抛出的硬错误。"""


def _import_ort(ort_module: Any | None = None) -> Any:
    if ort_module is not None:
        return ort_module
    try:
        import onnxruntime as ort  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(
            "onnxruntime is not installed in the current Python environment; run pip install -r requirements.txt in .venv."
        ) from exc
    return ort


def get_available_providers(ort_module: Any | None = None) -> list[str]:
    """返回当前环境可用的 ONNX Runtime Execution Providers。"""
    try:
        ort = _import_ort(ort_module)
        return [str(p) for p in ort.get_available_providers()]
    except Exception:
        return []


def ort_session_options(
    provider: str = "CPUExecutionProvider",
    *,
    ort_module: Any | None = None,
    intra_op_threads: int | None = None,
    inter_op_threads: int = 1,
) -> Any:
    """构造统一 ORT SessionOptions（DirectML 强制关闭内存复用模式并串行执行）。"""
    ort = _import_ort(ort_module)
    opts = ort.SessionOptions()
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

    if provider == "DmlExecutionProvider":
        opts.enable_mem_pattern = False
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    else:
        opts.enable_mem_pattern = True
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL

    cpu_total = max(1, os.cpu_count() or 2)
    if intra_op_threads is not None:
        opts.intra_op_num_threads = max(1, int(intra_op_threads))
    elif provider == "CPUExecutionProvider":
        opts.intra_op_num_threads = max(1, min(4, cpu_total // 2 or 1))
    else:
        opts.intra_op_num_threads = 2

    opts.inter_op_num_threads = max(1, int(inter_op_threads))
    return opts


def build_provider_specs(
    provider: str = "CPUExecutionProvider",
    *,
    device_id: int = 0,
    allow_cpu_fallback: bool = True,
) -> list[str | tuple[str, dict[str, Any]]]:
    """构造 ORT Provider 列表（CUDA 禁用 exhaustive cuDNN 算法搜索防显存抖动与卡顿）。"""
    prov = str(provider or "CPUExecutionProvider").strip()
    if prov == "CUDAExecutionProvider":
        specs: list[str | tuple[str, dict[str, Any]]] = [
            (
                "CUDAExecutionProvider",
                {
                    "device_id": int(device_id),
                    "cudnn_conv_algo_search": "DEFAULT",
                    "arena_extend_strategy": "kSameAsRequested",
                    "do_copy_in_default_stream": True,
                },
            )
        ]
        if allow_cpu_fallback:
            specs.append("CPUExecutionProvider")
        return specs

    if prov == "DmlExecutionProvider":
        specs = [("DmlExecutionProvider", {"device_id": int(device_id)})]
        if allow_cpu_fallback:
            specs.append("CPUExecutionProvider")
        return specs

    return ["CPUExecutionProvider"]


def create_ort_session(
    model_path: str,
    *,
    provider: str = "CPUExecutionProvider",
    device_id: int = 0,
    ort_module: Any | None = None,
    intra_op_threads: int | None = None,
    strict_gpu: bool = False,
    on_fallback: Callable[[str, list[str]], None] | None = None,
) -> tuple[Any, dict[str, Any]]:
    """创建 ORT InferenceSession，并校验 session.get_providers() 防止静默回落 CPU。"""
    ort = _import_ort(ort_module)
    req_provider = str(provider or "CPUExecutionProvider").strip()
    sess_options = ort_session_options(
        req_provider,
        ort_module=ort,
        intra_op_threads=intra_op_threads,
    )
    provider_specs = build_provider_specs(req_provider, device_id=device_id)
    session = ort.InferenceSession(
        model_path,
        sess_options=sess_options,
        providers=provider_specs,
    )

    active_providers = [str(p) for p in session.get_providers()]
    effective = active_providers[0] if active_providers else "CPUExecutionProvider"
    fell_back = req_provider != "CPUExecutionProvider" and req_provider not in active_providers

    if fell_back:
        msg = (
            f"Requested ONNX provider {req_provider!r} silently fell back to {active_providers!r} "
            f"for model {os.path.basename(model_path)!r}"
        )
        logger.warning(msg)
        if on_fallback is not None:
            on_fallback(req_provider, active_providers)
        if strict_gpu:
            raise SilentCpuFallbackError(msg)

    meta = {
        "requested_provider": req_provider,
        "provider_specs": provider_specs,
        "active_providers": active_providers,
        "effective_provider": effective,
        "fell_back_to_cpu": fell_back,
        "enable_mem_pattern": bool(sess_options.enable_mem_pattern),
        "execution_mode": sess_options.execution_mode,
    }
    return session, meta


def _apply_win32_process_priority(
    *,
    low: bool = True,
    low_io: bool = True,
    set_io: bool = True,
) -> dict[str, Any]:
    """在 Win32 平台对称设置当前进程 CPU 与 I/O 优先级，返回详细状态字典。"""
    detail: dict[str, Any] = {
        "cpu_ok": False,
        "io_ok": False,
    }
    kernel32 = ctypes.windll.kernel32
    get_proc = kernel32.GetCurrentProcess
    get_proc.argtypes = []
    get_proc.restype = ctypes.c_void_p
    set_prio = kernel32.SetPriorityClass
    set_prio.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    set_prio.restype = ctypes.c_int

    handle = get_proc()
    cpu_class = BELOW_NORMAL_PRIORITY_CLASS if low else NORMAL_PRIORITY_CLASS
    detail["cpu_ok"] = bool(set_prio(handle, cpu_class))

    if set_io:
        try:
            ntdll = ctypes.windll.ntdll
            nt_set_info = ntdll.NtSetInformationProcess
            nt_set_info.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.c_uint32,
            ]
            nt_set_info.restype = ctypes.c_long
            io_level = _IO_PRIORITY_LOW if low_io else _IO_PRIORITY_NORMAL
            prio = ctypes.c_uint32(io_level)
            status = int(
                nt_set_info(
                    handle,
                    _PROCESS_IO_PRIORITY,
                    ctypes.byref(prio),
                    ctypes.sizeof(prio),
                )
            )
            detail["io_ok"] = status == 0
        except Exception:
            detail["io_ok"] = False
    return detail


def set_process_priority(*, low: bool = True, low_io: bool = True) -> bool:
    """在 Win32 平台对称设置当前进程 CPU 与 I/O 优先级；非 Windows 平台安全 no-op 返回 False。"""
    if sys.platform != "win32":
        return False
    try:
        detail = _apply_win32_process_priority(low=low, low_io=low_io, set_io=True)
        return bool(detail["cpu_ok"] and detail["io_ok"])
    except Exception:
        return False


def lower_process_priority(*, low_io: bool = True) -> dict[str, Any]:
    """将当前进程设为 Windows BELOW_NORMAL + 低 I/O 优先级，避免后台推理抢占桌面交互。"""
    result: dict[str, Any] = {
        "platform": sys.platform,
        "cpu_priority_lowered": False,
        "io_priority_lowered": False,
    }
    if sys.platform == "win32":
        try:
            detail = _apply_win32_process_priority(low=True, low_io=low_io, set_io=low_io)
            result["cpu_priority_lowered"] = bool(detail["cpu_ok"])
            result["io_priority_lowered"] = bool(detail["io_ok"]) if low_io else False
        except Exception as exc:
            result["error"] = f"{type(exc).__name__}: {exc}"
        return result

    try:
        os.nice(5)
        result["cpu_priority_lowered"] = True
    except Exception:
        pass
    return result


def lower_current_thread_priority() -> bool:
    """将当前工作线程降权为 BELOW_NORMAL（用于 CPU 解码预取线程）。"""
    if sys.platform != "win32":
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        get_thread = kernel32.GetCurrentThread
        get_thread.argtypes = []
        get_thread.restype = ctypes.c_void_p
        set_thread_prio = kernel32.SetThreadPriority
        set_thread_prio.argtypes = [ctypes.c_void_p, ctypes.c_int]
        set_thread_prio.restype = ctypes.c_int
        handle = get_thread()
        return bool(set_thread_prio(handle, THREAD_PRIORITY_BELOW_NORMAL))
    except Exception:
        return False
