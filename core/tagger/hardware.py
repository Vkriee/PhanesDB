# @role: 跨厂商 GPU 探测、虚拟显示器黑名单过滤与显存分层推荐
"""跨厂商 GPU 硬件探测、虚拟显示器过滤与显存分层模型推荐模块。"""

from __future__ import annotations

from dataclasses import dataclass
import os
import re
import struct
import subprocess
import sys
from typing import Any, Callable, Iterable, Sequence

QUALITY_TIER_MIN_VRAM_GB: float = 8.0

VIRTUAL_DISPLAY_BLACKLIST: tuple[str, ...] = (
    "orayidddriver",
    "mumu",
    "virtual",
    "microsoft basic",
    "parsec",
    "todesk",
    "iddsample",
    "spacedesk",
    "citrix",
    "vmware",
    "luminoncore",
)

_WINDOWS_DISPLAY_CLASS_KEY = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
_SUBKEY_INDEX_RE = re.compile(r"^\d{4}$")


@dataclass(frozen=True)
class GpuAdapterInfo:
    """单个物理 GPU 适配器描述。"""

    name: str
    vendor: str
    vram_bytes: int
    source: str
    device_index: int = 0
    is_discrete: bool = True

    @property
    def vram_gb(self) -> float:
        if self.vram_bytes <= 0:
            return 0.0
        return round(self.vram_bytes / (1024.0 ** 3), 2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "vendor": self.vendor,
            "vram_bytes": int(self.vram_bytes),
            "vram_gb": self.vram_gb,
            "source": self.source,
            "device_index": int(self.device_index),
            "is_discrete": bool(self.is_discrete),
        }


@dataclass(frozen=True)
class HardwareRecommendation:
    """硬件探测结论与推荐推理配置。"""

    selected_gpu: GpuAdapterInfo | None
    gpus: tuple[GpuAdapterInfo, ...]
    filtered_adapters: tuple[str, ...]
    provider: str
    provider_order: tuple[str, ...]
    tier: str
    safe_batch_size: int
    recommended_wd_model: str
    recommended_face_model: str
    vram_gb: float
    cpu_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "selected_gpu": self.selected_gpu.to_dict() if self.selected_gpu else None,
            "gpus": [g.to_dict() for g in self.gpus],
            "filtered_adapters": list(self.filtered_adapters),
            "provider": self.provider,
            "provider_order": list(self.provider_order),
            "tier": self.tier,
            "safe_batch_size": int(self.safe_batch_size),
            "recommended_wd_model": self.recommended_wd_model,
            "recommended_face_model": self.recommended_face_model,
            "vram_gb": float(self.vram_gb),
            "cpu_count": int(self.cpu_count),
        }


def is_virtual_display_adapter(name: str) -> bool:
    """判断显卡名称是否命中虚拟显示器/远程桌面驱动黑名单。"""
    low = str(name or "").strip().lower()
    if not low:
        return True
    return any(token in low for token in VIRTUAL_DISPLAY_BLACKLIST)


def infer_gpu_vendor(name: str) -> str:
    """根据显卡名称推断硬件厂商。"""
    low = str(name or "").strip().lower()
    if any(k in low for k in ("nvidia", "geforce", "rtx", "gtx", "quadro", "tesla")):
        return "nvidia"
    if any(k in low for k in ("amd", "radeon", "rx ", "firepro", "instinct")):
        return "amd"
    if any(k in low for k in ("intel", "arc", "uhd", "iris", "hd graphics")):
        return "intel"
    return "unknown"


def _is_likely_discrete(name: str, vendor: str, vram_bytes: int) -> bool:
    low = str(name or "").strip().lower()
    if vendor == "nvidia":
        return True
    if vendor == "intel":
        return "arc" in low and "graphics" not in low.replace("arc graphics", "")
    if vendor == "amd":
        if any(k in low for k in ("rx ", "radeon pro", "vega ", "r9 ", "r7 ", "xt", "xtx")):
            return True
        if "(tm) graphics" in low or "radeon graphics" in low:
            return vram_bytes >= int(4 * (1024 ** 3))
        return vram_bytes >= int(2 * (1024 ** 3))
    return vram_bytes >= int(2 * (1024 ** 3))


def _decode_reg_vram_bytes(value: Any) -> int:
    """解析注册表 qwMemorySize / MemorySize（兼容 REG_QWORD、REG_DWORD 与小端 REG_BINARY）。"""
    if value is None:
        return 0
    if isinstance(value, int):
        return max(0, int(value))
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if len(raw) >= 8:
            return int(struct.unpack("<Q", raw[:8])[0])
        if len(raw) >= 4:
            return int(struct.unpack("<I", raw[:4])[0])
    return 0


def _decode_reg_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip("\x00 ").strip()
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        for enc in ("utf-16-le", "utf-8", "mbcs"):
            try:
                text = raw.decode(enc, errors="ignore").strip("\x00 ").strip()
                if text:
                    return text
            except Exception:
                continue
    return str(value).strip()


def parse_nvidia_smi_output(stdout: str) -> tuple[list[GpuAdapterInfo], list[str]]:
    """解析 nvidia-smi CSV 输出（index, name, memory.total MiB）。"""
    gpus: list[GpuAdapterInfo] = []
    filtered: list[str] = []
    for raw_line in str(stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            idx = int(parts[0])
            name = parts[1]
            mib = float(parts[2].split()[0])
        except (ValueError, IndexError):
            continue
        if is_virtual_display_adapter(name):
            filtered.append(name)
            continue
        vram_bytes = max(0, int(round(mib * 1024 * 1024)))
        gpus.append(
            GpuAdapterInfo(
                name=name,
                vendor="nvidia",
                vram_bytes=vram_bytes,
                source="nvidia-smi",
                device_index=idx,
                is_discrete=True,
            )
        )
    return gpus, filtered


def detect_nvidia_smi_gpus(
    *,
    runner: Callable[..., Any] | None = None,
    timeout: float = 3.0,
) -> tuple[list[GpuAdapterInfo], list[str]]:
    """调用 nvidia-smi 精确探测 NVIDIA GPU 及 64 位显存容量。"""
    cmd = [
        "nvidia-smi",
        "--query-gpu=index,name,memory.total",
        "--format=csv,noheader,nounits",
    ]
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "check": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    run_fn = runner or subprocess.run
    try:
        proc = run_fn(cmd, **kwargs)
    except (OSError, subprocess.SubprocessError):
        return [], []
    if getattr(proc, "returncode", 1) != 0:
        return [], []
    return parse_nvidia_smi_output(getattr(proc, "stdout", ""))


def parse_winreg_adapter_entries(
    entries: Iterable[dict[str, Any]],
) -> tuple[list[GpuAdapterInfo], list[str]]:
    """将注册表显示适配器字典列表转为 GpuAdapterInfo（优先读取 64 位 qwMemorySize）。"""
    gpus: list[GpuAdapterInfo] = []
    filtered: list[str] = []
    idx = 0
    for item in entries:
        if not isinstance(item, dict):
            continue
        name = _decode_reg_text(
            item.get("DriverDesc")
            or item.get("HardwareInformation.AdapterString")
            or item.get("AdapterString")
        )
        if not name:
            continue
        if is_virtual_display_adapter(name):
            filtered.append(name)
            continue
        vram_bytes = _decode_reg_vram_bytes(item.get("HardwareInformation.qwMemorySize"))
        if vram_bytes <= 0:
            vram_bytes = _decode_reg_vram_bytes(item.get("HardwareInformation.MemorySize"))
        vendor = infer_gpu_vendor(name)
        gpus.append(
            GpuAdapterInfo(
                name=name,
                vendor=vendor,
                vram_bytes=vram_bytes,
                source="winreg",
                device_index=idx,
                is_discrete=_is_likely_discrete(name, vendor, vram_bytes),
            )
        )
        idx += 1
    return gpus, filtered


def detect_winreg_gpus() -> tuple[list[GpuAdapterInfo], list[str]]:
    """通过 Windows 注册表枚举显示适配器并读取 64 位 qwMemorySize（规避 WMI 4 GB 截断）。"""
    if sys.platform != "win32":
        return [], []
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return [], []

    entries: list[dict[str, Any]] = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _WINDOWS_DISPLAY_CLASS_KEY) as root:
            sub_idx = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(root, sub_idx)
                    sub_idx += 1
                except OSError:
                    break
                if not _SUBKEY_INDEX_RE.match(sub_name):
                    continue
                try:
                    with winreg.OpenKey(root, sub_name) as sub:
                        row: dict[str, Any] = {}
                        for val_name in (
                            "DriverDesc",
                            "HardwareInformation.AdapterString",
                            "HardwareInformation.qwMemorySize",
                            "HardwareInformation.MemorySize",
                        ):
                            try:
                                val, _ = winreg.QueryValueEx(sub, val_name)
                                row[val_name] = val
                            except OSError:
                                pass
                        if row:
                            entries.append(row)
                except OSError:
                    continue
    except OSError:
        return [], []

    return parse_winreg_adapter_entries(entries)


def _gpu_sort_key(gpu: GpuAdapterInfo) -> tuple[int, int, int, int]:
    vendor_rank = {"nvidia": 3, "amd": 2, "intel": 1}.get(gpu.vendor, 0)
    source_rank = 1 if gpu.source == "nvidia-smi" else 0
    return (
        1 if gpu.is_discrete else 0,
        int(gpu.vram_bytes),
        vendor_rank,
        source_rank,
    )


def merge_detected_gpus(
    nvidia_gpus: Sequence[GpuAdapterInfo],
    winreg_gpus: Sequence[GpuAdapterInfo],
) -> list[GpuAdapterInfo]:
    """合并 nvidia-smi 与 winreg 探测结果，以 nvidia-smi 为 NVIDIA 真相源并按算力降序排列。"""
    merged: list[GpuAdapterInfo] = list(nvidia_gpus)
    has_nvidia_smi = len(nvidia_gpus) > 0
    seen_names: set[str] = {g.name.strip().lower() for g in merged}

    for g in winreg_gpus:
        low = g.name.strip().lower()
        if has_nvidia_smi and g.vendor == "nvidia":
            continue
        if low in seen_names:
            continue
        seen_names.add(low)
        merged.append(g)

    merged.sort(key=_gpu_sort_key, reverse=True)
    return merged


def _safe_batch_for_hardware(provider: str, vram_gb: float) -> int:
    if provider == "CPUExecutionProvider" or vram_gb <= 0.0:
        return 1
    if vram_gb >= 12.0:
        return 8
    if vram_gb >= QUALITY_TIER_MIN_VRAM_GB:
        return 4
    if vram_gb >= 4.0:
        return 2
    return 1


def _choose_provider(
    selected_gpu: GpuAdapterInfo | None,
    available_providers: Sequence[str] | None,
) -> tuple[str, tuple[str, ...]]:
    avail_set = set(available_providers) if available_providers is not None else None

    if selected_gpu is None:
        return "CPUExecutionProvider", ("CPUExecutionProvider",)

    if selected_gpu.vendor == "nvidia":
        preferred = ("CUDAExecutionProvider", "DmlExecutionProvider", "CPUExecutionProvider")
    elif sys.platform == "win32":
        preferred = ("DmlExecutionProvider", "CPUExecutionProvider")
    else:
        preferred = ("CUDAExecutionProvider", "CPUExecutionProvider")

    if avail_set is None:
        return preferred[0], preferred

    filtered = tuple(p for p in preferred if p in avail_set)
    if not filtered:
        return "CPUExecutionProvider", ("CPUExecutionProvider",)
    return filtered[0], filtered


def recommend_hardware(
    gpus: Sequence[GpuAdapterInfo],
    *,
    filtered_adapters: Sequence[str] = (),
    available_providers: Sequence[str] | None = None,
    cpu_count: int | None = None,
) -> HardwareRecommendation:
    """根据已探测 GPU 与可用 ORT Provider 计算显存分层与推荐默认模型。"""
    ordered = sorted(gpus, key=_gpu_sort_key, reverse=True)
    selected = ordered[0] if ordered else None
    provider, provider_order = _choose_provider(selected, available_providers)
    vram_gb = selected.vram_gb if (selected is not None and provider != "CPUExecutionProvider") else 0.0

    if provider != "CPUExecutionProvider" and vram_gb >= QUALITY_TIER_MIN_VRAM_GB:
        tier = "quality"
        wd_model = "wd-eva02-large-v3"
    else:
        tier = "lite"
        wd_model = "wd-swinv2-tagger-v3"

    return HardwareRecommendation(
        selected_gpu=selected,
        gpus=tuple(ordered),
        filtered_adapters=tuple(filtered_adapters),
        provider=provider,
        provider_order=provider_order,
        tier=tier,
        safe_batch_size=_safe_batch_for_hardware(provider, vram_gb),
        recommended_wd_model=wd_model,
        recommended_face_model="buffalo_l",
        vram_gb=vram_gb,
        cpu_count=max(1, int(cpu_count if cpu_count is not None else (os.cpu_count() or 1))),
    )


def detect_hardware(
    *,
    available_providers: Sequence[str] | None = None,
    nvidia_runner: Callable[..., Any] | None = None,
) -> HardwareRecommendation:
    """执行完整跨厂商 GPU 探测并返回分层推荐结果。"""
    nv_gpus, nv_filtered = detect_nvidia_smi_gpus(runner=nvidia_runner)
    reg_gpus, reg_filtered = detect_winreg_gpus()
    merged = merge_detected_gpus(nv_gpus, reg_gpus)
    filtered = list(dict.fromkeys([*nv_filtered, *reg_filtered]))
    return recommend_hardware(
        merged,
        filtered_adapters=filtered,
        available_providers=available_providers,
    )
