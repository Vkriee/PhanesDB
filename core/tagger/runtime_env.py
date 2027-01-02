# @role: 纯元数据 ONNX 依赖探测、CUDA 运行库检测、多卡 DXGI 校准与硬件选项构建
"""本地 AI 标注运行环境纯元数据探测模块（主进程严禁 import onnxruntime）。"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import glob
import importlib.metadata as importlib_metadata
import json
import os
import re
import subprocess
import sys
from typing import Any, Literal, Sequence

from .hardware import GpuAdapterInfo, HardwareRecommendation

HardwareBackend = Literal["auto", "cpu", "nvidia", "amd"]
ConcreteBackend = Literal["cpu", "nvidia", "amd"]

VALID_BACKENDS: tuple[str, ...] = ("auto", "cpu", "nvidia", "amd")
CONCRETE_BACKENDS: tuple[str, ...] = ("cpu", "nvidia", "amd")

ORT_PACKAGE_TO_VARIANT: dict[str, str] = {
  "onnxruntime": "cpu",
  "onnxruntime-directml": "directml",
  "onnxruntime-gpu": "nvidia",
}

NVIDIA_RUNTIME_PREFIXES: tuple[str, ...] = (
  "nvidia-cuda-",
  "nvidia-cublas-",
  "nvidia-cudnn-",
  "nvidia-cufft-",
  "nvidia-curand-",
  "nvidia-cusolver-",
  "nvidia-cusparse-",
  "nvidia-nvjitlink-",
  "nvidia-nccl-",
  "nvidia-nvtx-",
)

RUNTIME_STATE_REL = os.path.join("data", "ai_runtime_state.json")

_VENDOR_ID_BY_NAME: dict[str, int] = {"nvidia": 0x10DE, "amd": 0x1002, "intel": 0x8086}
_DXGI_ADAPTER_FLAG_SOFTWARE = 0x2
_S_OK = 0

_METADATA_PROBE_CODE = (
  "import importlib.metadata as im, json, re; "
  "norm = lambda s: re.sub(r'[-_.]+', '-', str(s or '')).lower(); "
  "rows = {}; "
  "[rows.setdefault(norm(d.metadata.get('Name')), str(d.version or '')) "
  "for d in im.distributions() if d.metadata and d.metadata.get('Name')]; "
  "print(json.dumps(rows))"
)


@dataclass(frozen=True)
class InstalledOrtInfo:
  """基于发行包元数据的 ONNX Runtime 与 NumPy 安装快照。"""

  variant: str = "none"  # "none" | "cpu" | "directml" | "nvidia"
  package_name: str = ""
  version: str = ""
  numpy_version: str = ""
  ready: bool = False
  installed_ort_packages: tuple[str, ...] = ()
  nvidia_cuda_packages: tuple[str, ...] = ()

  def to_dict(self) -> dict[str, Any]:
    return {
      "variant": self.variant,
      "package_name": self.package_name,
      "version": self.version,
      "numpy_version": self.numpy_version,
      "ready": bool(self.ready),
      "installed_ort_packages": list(self.installed_ort_packages),
      "nvidia_cuda_packages": list(self.nvidia_cuda_packages),
    }


@dataclass(frozen=True)
class CudaRuntimeStatus:
  """CUDA 12/13 与 cuDNN 9 运行库 DLL 可用性检测结果（仅记录文件名，零本机路径泄露）。"""

  system_cuda_ready: bool = False
  venv_cuda_ready: bool = False
  ready: bool = False
  matched_dlls: tuple[str, ...] = ()
  system_cuda_major: int = 0
  venv_cuda_major: int = 0

  def to_dict(self) -> dict[str, Any]:
    return {
      "system_cuda_ready": bool(self.system_cuda_ready),
      "venv_cuda_ready": bool(self.venv_cuda_ready),
      "ready": bool(self.ready),
      "matched_dlls": list(self.matched_dlls),
      "system_cuda_major": int(self.system_cuda_major),
      "venv_cuda_major": int(self.venv_cuda_major),
    }


def _normalize_dist_name(name: str) -> str:
  return re.sub(r"[-_.]+", "-", str(name or "")).lower()


def _is_nvidia_runtime_pkg(norm_name: str) -> bool:
  return any(norm_name.startswith(prefix) for prefix in NVIDIA_RUNTIME_PREFIXES)


def _same_executable(py_exe: str | None) -> bool:
  if not py_exe:
    return True
  try:
    return os.path.normcase(os.path.abspath(py_exe)) == os.path.normcase(os.path.abspath(sys.executable))
  except Exception:
    return False


def _read_distributions_map(python_executable: str | None, *, timeout: float = 5.0) -> dict[str, str]:
  """读取指定 Python 环境的已安装包名与版本映射（绝不导入 onnxruntime 或 numpy）。"""
  if _same_executable(python_executable):
    rows: dict[str, str] = {}
    try:
      for dist in importlib_metadata.distributions():
        raw_name = dist.metadata.get("Name") if dist.metadata else None
        if not raw_name:
          continue
        norm = _normalize_dist_name(raw_name)
        rows.setdefault(norm, str(getattr(dist, "version", "") or ""))
    except Exception:
      return {}
    return rows

  exe = str(python_executable or "").strip()
  if not exe or not os.path.isfile(exe):
    return {}
  kwargs: dict[str, Any] = {
    "capture_output": True,
    "text": True,
    "encoding": "utf-8",
    "errors": "replace",
    "timeout": timeout,
    "check": False,
  }
  if os.name == "nt":
    kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
  try:
    proc = subprocess.run([exe, "-c", _METADATA_PROBE_CODE], **kwargs)
    if proc.returncode != 0:
      return {}
    raw = json.loads((proc.stdout or "{}").strip() or "{}")
    if isinstance(raw, dict):
      return {_normalize_dist_name(k): str(v or "") for k, v in raw.items()}
  except Exception:
    return {}
  return {}


def detect_installed_ort_metadata(python_executable: str | None = None, *, timeout: float = 5.0) -> InstalledOrtInfo:
  """纯元数据检测目标 Python 环境是否安装了 numpy 与唯一的 onnxruntime 变体。"""
  dists = _read_distributions_map(python_executable, timeout=timeout)
  if not dists:
    return InstalledOrtInfo()

  numpy_ver = dists.get("numpy", "")
  ort_pkgs = tuple(sorted(name for name in ORT_PACKAGE_TO_VARIANT if name in dists))
  nvidia_pkgs = tuple(sorted(name for name in dists if _is_nvidia_runtime_pkg(name)))

  if not ort_pkgs:
    return InstalledOrtInfo(
      variant="none",
      package_name="",
      version="",
      numpy_version=numpy_ver,
      ready=False,
      installed_ort_packages=(),
      nvidia_cuda_packages=nvidia_pkgs,
    )

  # 存在多个 onnxruntime 变体时易导致 DLL 加载冲突，按 nvidia > directml > cpu 汇报但标 ready=False
  preferred_order = ("onnxruntime-gpu", "onnxruntime-directml", "onnxruntime")
  chosen = next((pkg for pkg in preferred_order if pkg in ort_pkgs), ort_pkgs[0])
  ready = bool(numpy_ver) and len(ort_pkgs) == 1
  return InstalledOrtInfo(
    variant=ORT_PACKAGE_TO_VARIANT[chosen],
    package_name=chosen,
    version=dists.get(chosen, ""),
    numpy_version=numpy_ver,
    ready=ready,
    installed_ort_packages=ort_pkgs,
    nvidia_cuda_packages=nvidia_pkgs,
  )


def list_managed_nvidia_packages(python_executable: str | None = None) -> list[str]:
  """返回目标环境中匹配官方 CUDA/cuDNN 运行库前缀的已安装包列表。"""
  dists = _read_distributions_map(python_executable)
  return sorted(name for name in dists if _is_nvidia_runtime_pkg(name))


def _scan_cuda_dlls_in_dirs(dirs: Sequence[str]) -> tuple[bool, int, list[str]]:
  cudart_majors: set[int] = set()
  cublas_majors: set[int] = set()
  has_cudnn9 = False
  matched: list[str] = []
  seen: set[str] = set()
  for d in dirs:
    if not d or not os.path.isdir(d):
      continue
    try:
      entries = os.listdir(d)
    except OSError:
      continue
    for name in entries:
      low = name.lower()
      if not low.endswith(".dll"):
        continue
      is_hit = False
      if low.startswith("cudart64_12"):
        cudart_majors.add(12)
        is_hit = True
      elif low.startswith("cudart64_13"):
        cudart_majors.add(13)
        is_hit = True
      elif low.startswith("cublas64_12"):
        cublas_majors.add(12)
        is_hit = True
      elif low.startswith("cublas64_13"):
        cublas_majors.add(13)
        is_hit = True
      elif low.startswith(("cudnn64_9", "cudnn_ops64_9")):
        has_cudnn9 = True
        is_hit = True
      if is_hit and name not in seen:
        seen.add(name)
        matched.append(name)

  # 仅承认同主版本的成套 cudart + cublas 与 cuDNN 9，严禁跨主版本拼凑误判
  matched_major = 0
  if has_cudnn9:
    for major in (12, 13):
      if major in cudart_majors and major in cublas_majors:
        matched_major = major
        break
  return (matched_major > 0), matched_major, sorted(matched)


def _collect_system_cuda_dirs() -> list[str]:
  dirs: list[str] = []
  for key, val in os.environ.items():
    up = str(key or "").upper()
    if up == "CUDA_PATH" or up.startswith(("CUDA_PATH_V12", "CUDA_PATH_V13")):
      clean = str(val or "").strip()
      if clean:
        dirs.append(os.path.join(clean, "bin"))
        dirs.append(clean)
  for part in str(os.environ.get("PATH") or "").split(os.pathsep):
    clean = part.strip()
    if clean:
      dirs.append(clean)
  if os.name == "nt":
    for pattern in (
      r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12*\bin",
      r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v13*\bin",
      r"C:\Program Files\NVIDIA\CUDNN\v9*\bin",
    ):
      dirs.extend(glob.glob(pattern))
  return list(dict.fromkeys(dirs))


def _collect_venv_nvidia_dirs(python_executable: str | None) -> list[str]:
  dirs: list[str] = []
  exe = str(python_executable or sys.executable or "").strip()
  if exe:
    scripts_dir = os.path.dirname(os.path.abspath(exe))
    venv_root = os.path.dirname(scripts_dir)
    for sp in (
      os.path.join(venv_root, "Lib", "site-packages"),
      *glob.glob(os.path.join(venv_root, "lib", "python*", "site-packages")),
    ):
      nv_root = os.path.join(sp, "nvidia")
      if os.path.isdir(nv_root):
        dirs.extend(glob.glob(os.path.join(nv_root, "*", "bin")))
  return list(dict.fromkeys(dirs))


def detect_cuda_runtime_dlls(
  python_executable: str | None = None,
  *,
  extra_dirs: Sequence[str] = (),
) -> CudaRuntimeStatus:
  """探测系统或 .venv 内是否已具备同主版本成套的 CUDA 12/13 与 cuDNN 9 运行库 DLL。"""
  sys_dirs = [*_collect_system_cuda_dirs(), *extra_dirs]
  sys_ok, sys_major, sys_dlls = _scan_cuda_dlls_in_dirs(sys_dirs)
  venv_dirs = _collect_venv_nvidia_dirs(python_executable)
  venv_ok, venv_major, venv_dlls = _scan_cuda_dlls_in_dirs(venv_dirs)
  merged = tuple(sorted(set(sys_dlls) | set(venv_dlls)))
  return CudaRuntimeStatus(
    system_cuda_ready=sys_ok,
    venv_cuda_ready=venv_ok,
    ready=bool(sys_ok or venv_ok),
    matched_dlls=merged,
    system_cuda_major=sys_major,
    venv_cuda_major=venv_major,
  )


def resolve_nvidia_ort_package_spec(cuda: CudaRuntimeStatus) -> str:
  """按检测到的系统 CUDA 主版本返回匹配的 onnxruntime-gpu 安装规格（1.21–1.26 为 CUDA 12，1.27+ 为 CUDA 13）。"""
  if cuda.system_cuda_ready:
    if int(cuda.system_cuda_major or 0) == 13:
      return "onnxruntime-gpu>=1.27.0"
    return "onnxruntime-gpu>=1.21.0,<1.27.0"
  return "onnxruntime-gpu[cuda,cudnn]>=1.21.0,<1.27.0"


class _GUID(ctypes.Structure):
  _fields_ = [
    ("Data1", ctypes.c_uint32),
    ("Data2", ctypes.c_uint16),
    ("Data3", ctypes.c_uint16),
    ("Data4", ctypes.c_ubyte * 8),
  ]


class _LUID(ctypes.Structure):
  _fields_ = [("LowPart", ctypes.c_uint32), ("HighPart", ctypes.c_int32)]


class _DXGI_ADAPTER_DESC1(ctypes.Structure):
  _fields_ = [
    ("Description", ctypes.c_wchar * 128),
    ("VendorId", ctypes.c_uint32),
    ("DeviceId", ctypes.c_uint32),
    ("SubSysId", ctypes.c_uint32),
    ("Revision", ctypes.c_uint32),
    ("DedicatedVideoMemory", ctypes.c_size_t),
    ("DedicatedSystemMemory", ctypes.c_size_t),
    ("SharedSystemMemory", ctypes.c_size_t),
    ("AdapterLuid", _LUID),
    ("Flags", ctypes.c_uint32),
  ]


def _com_vtable_fn(obj_ptr: ctypes.c_void_p, slot: int, restype: Any, *argtypes: Any) -> Any:
  vtbl = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
  proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
  return proto(vtbl[slot])


def enumerate_dxgi_adapters() -> list[dict[str, Any]]:
  """通过 Windows DXGI 枚举真实适配器索引（DirectML device_id 与原始枚举顺序一致）。"""
  if sys.platform != "win32":
    return []
  adapters: list[dict[str, Any]] = []
  factory = ctypes.c_void_p()
  try:
    dxgi = ctypes.WinDLL("dxgi.dll")
    # IID_IDXGIFactory1 = {770aae78-f26f-4dba-a829-253c83d1b387}
    iid_factory1 = _GUID(
      0x770AAE78,
      0xF26F,
      0x4DBA,
      (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87),
    )
    create_factory = dxgi.CreateDXGIFactory1
    create_factory.argtypes = [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
    create_factory.restype = ctypes.c_long
    if create_factory(ctypes.byref(iid_factory1), ctypes.byref(factory)) != _S_OK or not factory.value:
      return []

    enum_adapters1 = _com_vtable_fn(factory, 12, ctypes.c_long, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))
    idx = 0
    while idx < 32:
      adapter = ctypes.c_void_p()
      hr = enum_adapters1(factory, idx, ctypes.byref(adapter))
      if hr != _S_OK or not adapter.value:
        break
      try:
        desc = _DXGI_ADAPTER_DESC1()
        get_desc1 = _com_vtable_fn(adapter, 10, ctypes.c_long, ctypes.POINTER(_DXGI_ADAPTER_DESC1))
        if get_desc1(adapter, ctypes.byref(desc)) == _S_OK:
          if not (int(desc.Flags) & _DXGI_ADAPTER_FLAG_SOFTWARE):
            adapters.append({
              "index": idx,
              "name": str(desc.Description or "").strip(),
              "vendor_id": int(desc.VendorId),
              "vram_bytes": int(desc.DedicatedVideoMemory),
            })
      finally:
        try:
          release_adapter = _com_vtable_fn(adapter, 2, ctypes.c_ulong)
          release_adapter(adapter)
        except Exception:
          pass
      idx += 1
  except Exception:
    return []
  finally:
    if factory.value:
      try:
        release_factory = _com_vtable_fn(factory, 2, ctypes.c_ulong)
        release_factory(factory)
      except Exception:
        pass
  return adapters


def resolve_dml_device_index(
  target_gpu: GpuAdapterInfo | None,
  *,
  dxgi_adapters: Sequence[dict[str, Any]] | None = None,
) -> int:
  """为 DirectML 校准目标 GPU 的真实 DXGI device_id；枚举失败时回退 target_gpu.device_index。"""
  if target_gpu is None:
    return 0
  adapters = list(dxgi_adapters) if dxgi_adapters is not None else enumerate_dxgi_adapters()
  if not adapters:
    return max(0, int(target_gpu.device_index or 0))

  want_name = target_gpu.name.strip().lower()
  for ad in adapters:
    if str(ad.get("name") or "").strip().lower() == want_name:
      return max(0, int(ad.get("index", 0)))

  want_vid = _VENDOR_ID_BY_NAME.get(target_gpu.vendor)
  if want_vid is not None:
    vendor_matches = [ad for ad in adapters if int(ad.get("vendor_id", 0)) == want_vid]
    if vendor_matches:
      best = max(vendor_matches, key=lambda a: int(a.get("vram_bytes", 0)))
      return max(0, int(best.get("index", 0)))

  return max(0, int(target_gpu.device_index or 0))


def pick_gpu_for_backend(hw: HardwareRecommendation, backend: str) -> GpuAdapterInfo | None:
  key = str(backend or "auto").strip().lower()
  if key == "cpu":
    return None
  if key in ("nvidia", "amd"):
    return next((g for g in hw.gpus if g.vendor == key), None)
  return hw.selected_gpu


def recommend_backend_id(hw: HardwareRecommendation) -> ConcreteBackend:
  if any(g.vendor == "nvidia" for g in hw.gpus):
    return "nvidia"
  if sys.platform == "win32" and any(g.vendor == "amd" for g in hw.gpus):
    return "amd"
  return "cpu"


def build_backend_options(
  hw: HardwareRecommendation,
  installed: InstalledOrtInfo,
  cuda: CudaRuntimeStatus,
  *,
  selected_backend: str = "auto",
) -> list[dict[str, Any]]:
  """构建前端展示的 CPU / NVIDIA / AMD 三个硬件选项描述列表。"""
  rec_id = recommend_backend_id(hw)
  nv_gpu = pick_gpu_for_backend(hw, "nvidia")
  amd_gpu = pick_gpu_for_backend(hw, "amd")
  norm_sel = str(selected_backend or "auto").strip().lower()
  if norm_sel not in VALID_BACKENDS:
    norm_sel = "auto"

  cpu_opt = {
    "id": "cpu",
    "label": "CPU 通用模式",
    "short_label": "CPU",
    "available": True,
    "recommended": rec_id == "cpu",
    "selected": norm_sel == "cpu" or (norm_sel == "auto" and installed.variant == "cpu"),
    "installed": installed.ready and installed.variant == "cpu",
    "compatible": installed.ready,
    "device_name": f"{hw.cpu_count} 逻辑核心",
    "vram_gb": 0.0,
    "package_spec": "onnxruntime>=1.19.0",
    "provider": "CPUExecutionProvider",
    "needs_cuda_download": False,
    "note": "兼容所有电脑，下载体积小，但批量标注速度较慢",
  }

  nv_has_cuda = bool(cuda.system_cuda_ready or cuda.venv_cuda_ready)
  nv_opt = {
    "id": "nvidia",
    "label": "NVIDIA 显卡加速（CUDA）",
    "short_label": "NVIDIA GPU",
    "available": nv_gpu is not None,
    "recommended": rec_id == "nvidia",
    "selected": norm_sel == "nvidia" or (norm_sel == "auto" and installed.variant == "nvidia"),
    "installed": installed.ready and installed.variant == "nvidia",
    "compatible": bool(nv_gpu is not None and installed.ready and installed.variant in ("nvidia", "directml")),
    "device_name": nv_gpu.name if nv_gpu else "未检测到 NVIDIA 显卡",
    "vram_gb": nv_gpu.vram_gb if nv_gpu else 0.0,
    "package_spec": resolve_nvidia_ort_package_spec(cuda),
    "provider": "CUDAExecutionProvider",
    "needs_cuda_download": not nv_has_cuda,
    "note": (
      "已检测到可用 CUDA 运行库，仅需下载轻量加速引擎"
      if nv_has_cuda
      else "性能最强；未检测到系统 CUDA 运行库，将自动下载配套运行库（约 1~2 GB）"
    ) if nv_gpu else "当前电脑未检测到 NVIDIA 显卡",
  }

  amd_available = amd_gpu is not None and sys.platform == "win32"
  amd_opt = {
    "id": "amd",
    "label": "AMD 显卡加速（DirectML）",
    "short_label": "AMD GPU",
    "available": amd_available,
    "recommended": rec_id == "amd",
    "selected": norm_sel == "amd" or (norm_sel == "auto" and installed.variant == "directml" and rec_id == "amd"),
    "installed": installed.ready and installed.variant == "directml",
    "compatible": bool(amd_available and installed.ready and installed.variant == "directml"),
    "device_name": amd_gpu.name if amd_gpu else "未检测到 AMD 显卡",
    "vram_gb": amd_gpu.vram_gb if amd_gpu else 0.0,
    "package_spec": "onnxruntime-directml>=1.19.0",
    "provider": "DmlExecutionProvider",
    "needs_cuda_download": False,
    "note": (
      "Windows 开箱即用，无需安装 ROCm；下载体积小"
      if amd_available
      else ("仅支持在 Windows 上启用 DirectML 加速" if amd_gpu else "当前电脑未检测到 AMD 显卡")
    ),
  }
  return [cpu_opt, nv_opt, amd_opt]


def resolve_effective_backend_and_device(
  hw: HardwareRecommendation,
  installed: InstalledOrtInfo,
  requested_backend: str = "auto",
  *,
  available_providers: Sequence[str] | None = None,
  dxgi_adapters: Sequence[dict[str, Any]] | None = None,
) -> tuple[str, int, str]:
  """解析推理实际应使用的 (provider, device_id, effective_backend)。"""
  req = str(requested_backend or "auto").strip().lower()
  if req not in VALID_BACKENDS:
    req = "auto"

  avail_set = set(available_providers) if available_providers is not None else None
  if avail_set is None:
    if installed.variant == "nvidia":
      avail_set = {"CUDAExecutionProvider", "CPUExecutionProvider"}
    elif installed.variant == "directml":
      avail_set = {"DmlExecutionProvider", "CPUExecutionProvider"}
    elif installed.variant == "cpu":
      avail_set = {"CPUExecutionProvider"}

  if req == "cpu":
    return "CPUExecutionProvider", 0, "cpu"

  target_gpu = pick_gpu_for_backend(hw, req)
  if req == "amd":
    if target_gpu is not None and (avail_set is None or "DmlExecutionProvider" in avail_set):
      return "DmlExecutionProvider", resolve_dml_device_index(target_gpu, dxgi_adapters=dxgi_adapters), "amd"
    return "CPUExecutionProvider", 0, "cpu"

  if req == "nvidia":
    if target_gpu is not None:
      if avail_set is None or "CUDAExecutionProvider" in avail_set:
        return "CUDAExecutionProvider", max(0, int(target_gpu.device_index or 0)), "nvidia"
      if "DmlExecutionProvider" in avail_set:
        return "DmlExecutionProvider", resolve_dml_device_index(target_gpu, dxgi_adapters=dxgi_adapters), "nvidia"
    return "CPUExecutionProvider", 0, "cpu"

  # auto 模式：优先匹配检测到的最佳显卡，兼容老用户已安装的 directml 包
  eff_backend = target_gpu.vendor if (target_gpu is not None and target_gpu.vendor in ("nvidia", "amd")) else "cpu"
  if target_gpu is not None:
    if target_gpu.vendor == "nvidia" and (avail_set is None or "CUDAExecutionProvider" in avail_set):
      return "CUDAExecutionProvider", max(0, int(target_gpu.device_index or 0)), "nvidia"
    if avail_set is None or "DmlExecutionProvider" in avail_set:
      return "DmlExecutionProvider", resolve_dml_device_index(target_gpu, dxgi_adapters=dxgi_adapters), eff_backend
  return "CPUExecutionProvider", 0, "cpu"


def _runtime_state_path(project_root: str) -> str:
  return os.path.join(os.path.abspath(project_root), RUNTIME_STATE_REL)


def load_runtime_state(project_root: str) -> dict[str, Any]:
  path = _runtime_state_path(project_root)
  if not os.path.isfile(path):
    return {}
  try:
    with open(path, "r", encoding="utf-8") as f:
      data = json.load(f)
    return data if isinstance(data, dict) else {}
  except Exception:
    return {}


def save_runtime_state(project_root: str, payload: dict[str, Any]) -> None:
  path = _runtime_state_path(project_root)
  os.makedirs(os.path.dirname(path), exist_ok=True)
  tmp = path + ".tmp"
  with open(tmp, "w", encoding="utf-8") as f:
    json.dump(payload, f, ensure_ascii=False, indent=2)
  os.replace(tmp, path)
