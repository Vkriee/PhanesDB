# @role: 本地多引擎自动打标子系统包导出入口
"""本地多引擎自动打标子系统包。"""

from .hardware import (
    GpuAdapterInfo,
    HardwareRecommendation,
    detect_hardware,
    is_virtual_display_adapter,
    recommend_hardware,
)
from .models import (
    MODEL_PROFILES,
    ModelChecksumError,
    ModelDownloadCancelled,
    ModelFileSpec,
    ModelProfile,
    compute_file_sha256,
    download_model_file,
    download_model_profile,
    get_model_profile,
    list_model_profiles,
    register_model_profile,
    verify_model_files,
)

__all__ = [
    "MODEL_PROFILES",
    "GpuAdapterInfo",
    "HardwareRecommendation",
    "ModelChecksumError",
    "ModelDownloadCancelled",
    "ModelFileSpec",
    "ModelProfile",
    "compute_file_sha256",
    "detect_hardware",
    "download_model_file",
    "download_model_profile",
    "get_model_profile",
    "is_virtual_display_adapter",
    "list_model_profiles",
    "recommend_hardware",
    "register_model_profile",
    "verify_model_files",
]
