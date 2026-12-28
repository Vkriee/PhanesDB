# @role: 声明式 ModelProfile 注册表、hf-mirror 断点下载与 SHA256 原子校验
"""声明式 ModelProfile 注册表、镜像断点续传下载与 SHA256 原子校验模块。"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import logging
import os

_logger = logging.getLogger(__name__)
from typing import Any, Callable, Mapping
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener

DEFAULT_HF_MIRROR_BASE = "https://hf-mirror.com"
DEFAULT_HF_OFFICIAL_BASE = "https://huggingface.co"

VALID_MODEL_FAMILIES: frozenset[str] = frozenset(
    {"tagger_danbooru", "face_detector"}
)
VALID_MODEL_TIERS: frozenset[str] = frozenset({"quality", "balanced", "lite"})
VALID_COLOR_ORDERS: frozenset[str] = frozenset({"RGB", "BGR"})
VALID_TENSOR_LAYOUTS: frozenset[str] = frozenset({"NHWC", "NCHW"})
VALID_LETTERBOX_MODES: frozenset[str] = frozenset(
    {"pad_white", "pad_zero", "resize_stretch", "center_crop"}
)


class ModelChecksumError(ValueError):
    """模型文件 SHA256 校验不匹配异常（拒绝原子替换，保护已有模型）。"""


class ModelDownloadCancelled(RuntimeError):
    """模型下载被用户取消。"""


@dataclass(frozen=True)
class ModelFileSpec:
    """单个模型资产文件的镜像来源、落盘路径与 SHA256 摘要规格。"""

    filename: str
    url: str
    sha256: str = ""
    role: str = "model"
    fallback_urls: tuple[str, ...] = ()
    quantized: bool = False
    expected_size_bytes: int | None = None

    def candidate_urls(self) -> tuple[str, ...]:
        urls = [self.url, *self.fallback_urls]
        return tuple(dict.fromkeys(u.strip() for u in urls if str(u or "").strip()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "url": self.url,
            "fallback_urls": list(self.fallback_urls),
            "sha256": self.sha256,
            "role": self.role,
            "quantized": bool(self.quantized),
            "expected_size_bytes": self.expected_size_bytes,
        }


@dataclass(frozen=True)
class ModelProfile:
    """声明式模型配置档：换模型零改引擎代码。"""

    model_id: str
    display_name: str
    family: str
    tier: str
    min_vram_gb: float
    input_size: tuple[int, int]
    color_order: str
    tensor_layout: str
    letterbox_mode: str
    norm_mean: tuple[float, float, float]
    norm_std: tuple[float, float, float]
    pixel_scale: float = 1.0 / 255.0
    apply_sigmoid: bool = False
    store_thresholds: Mapping[str, float] = field(default_factory=dict)
    default_thresholds: Mapping[str, float] = field(default_factory=dict)
    detector_input_size: tuple[int, int] = (640, 640)
    files: tuple[ModelFileSpec, ...] = ()

    def __post_init__(self) -> None:
        if self.family not in VALID_MODEL_FAMILIES:
            raise ValueError(f"Unsupported model family: {self.family}")
        if self.tier not in VALID_MODEL_TIERS:
            raise ValueError(f"Unsupported model tier: {self.tier}")
        if self.color_order not in VALID_COLOR_ORDERS:
            raise ValueError(f"Unsupported color_order: {self.color_order}")
        if self.tensor_layout not in VALID_TENSOR_LAYOUTS:
            raise ValueError(f"Unsupported tensor_layout: {self.tensor_layout}")
        if self.letterbox_mode not in VALID_LETTERBOX_MODES:
            raise ValueError(f"Unsupported letterbox_mode: {self.letterbox_mode}")

    def model_dir(self, models_root: str) -> str:
        return os.path.join(os.path.abspath(models_root), self.model_id)

    def get_file(self, role: str) -> ModelFileSpec | None:
        for spec in self.files:
            if spec.role == role:
                return spec
        return None

    def resolve_file_path(self, models_root: str, role: str) -> str | None:
        spec = self.get_file(role)
        if spec is None:
            return None
        return os.path.join(self.model_dir(models_root), spec.filename)

    def is_installed(self, models_root: str) -> bool:
        if not self.files:
            return False
        base = self.model_dir(models_root)
        return all(os.path.isfile(os.path.join(base, spec.filename)) for spec in self.files)

    def to_dict(self, models_root: str | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "model_id": self.model_id,
            "display_name": self.display_name,
            "family": self.family,
            "tier": self.tier,
            "min_vram_gb": float(self.min_vram_gb),
            "input_size": list(self.input_size),
            "color_order": self.color_order,
            "tensor_layout": self.tensor_layout,
            "letterbox_mode": self.letterbox_mode,
            "pixel_scale": float(self.pixel_scale),
            "norm_mean": list(self.norm_mean),
            "norm_std": list(self.norm_std),
            "apply_sigmoid": bool(self.apply_sigmoid),
            "store_thresholds": dict(self.store_thresholds),
            "default_thresholds": dict(self.default_thresholds),
            "files": [f.to_dict() for f in self.files],
        }
        if models_root is not None:
            out["installed"] = self.is_installed(models_root)
        return out


def _hf_urls(repo_id: str, rel_path: str) -> tuple[str, tuple[str, ...]]:
    mirror = f"{DEFAULT_HF_MIRROR_BASE}/{repo_id}/resolve/main/{rel_path}"
    official = f"{DEFAULT_HF_OFFICIAL_BASE}/{repo_id}/resolve/main/{rel_path}"
    return mirror, (official,)


def _build_preset_profiles() -> dict[str, ModelProfile]:
    wd_eva_model, wd_eva_model_fb = _hf_urls("SmilingWolf/wd-eva02-large-tagger-v3", "model.onnx")
    wd_eva_csv, wd_eva_csv_fb = _hf_urls("SmilingWolf/wd-eva02-large-tagger-v3", "selected_tags.csv")

    wd_swin_model, wd_swin_model_fb = _hf_urls("SmilingWolf/wd-swinv2-tagger-v3", "model.onnx")
    wd_swin_csv, wd_swin_csv_fb = _hf_urls("SmilingWolf/wd-swinv2-tagger-v3", "selected_tags.csv")

    det_url, det_fb = _hf_urls("public-data/insightface", "models/buffalo_l/det_10g.onnx")

    profiles = (
        ModelProfile(
            model_id="wd-eva02-large-v3",
            display_name="WD EVA02-Large v3 (高质量)",
            family="tagger_danbooru",
            tier="quality",
            min_vram_gb=8.0,
            input_size=(448, 448),
            color_order="BGR",
            tensor_layout="NHWC",
            letterbox_mode="pad_white",
            pixel_scale=1.0,
            norm_mean=(0.0, 0.0, 0.0),
            norm_std=(1.0, 1.0, 1.0),
            apply_sigmoid=False,
            store_thresholds={"general": 0.35, "character": 0.70},
            default_thresholds={"general": 0.45, "character": 0.85},
            files=(
                ModelFileSpec("model.onnx", wd_eva_model, role="model", fallback_urls=wd_eva_model_fb),
                ModelFileSpec("selected_tags.csv", wd_eva_csv, role="labels", fallback_urls=wd_eva_csv_fb),
            ),
        ),
        ModelProfile(
            model_id="wd-swinv2-tagger-v3",
            display_name="WD SwinV2 v3 (轻量均衡)",
            family="tagger_danbooru",
            tier="lite",
            min_vram_gb=4.0,
            input_size=(448, 448),
            color_order="BGR",
            tensor_layout="NHWC",
            letterbox_mode="pad_white",
            pixel_scale=1.0,
            norm_mean=(0.0, 0.0, 0.0),
            norm_std=(1.0, 1.0, 1.0),
            apply_sigmoid=False,
            store_thresholds={"general": 0.35, "character": 0.70},
            default_thresholds={"general": 0.45, "character": 0.85},
            files=(
                ModelFileSpec("model.onnx", wd_swin_model, role="model", fallback_urls=wd_swin_model_fb),
                ModelFileSpec("selected_tags.csv", wd_swin_csv, role="labels", fallback_urls=wd_swin_csv_fb),
            ),
        ),
        ModelProfile(
            model_id="buffalo_l",
            display_name="InsightFace Buffalo_L (SCRFD 人脸检测)",
            family="face_detector",
            tier="balanced",
            min_vram_gb=2.0,
            input_size=(640, 640),
            color_order="RGB",
            tensor_layout="NCHW",
            letterbox_mode="pad_zero",
            pixel_scale=1.0 / 255.0,
            norm_mean=(0.5, 0.5, 0.5),
            norm_std=(0.5, 0.5, 0.5),
            apply_sigmoid=False,
            detector_input_size=(640, 640),
            files=(
                ModelFileSpec("det_10g.onnx", det_url, role="detector", fallback_urls=det_fb),
            ),
        ),
    )
    return {p.model_id: p for p in profiles}


MODEL_PROFILES: dict[str, ModelProfile] = _build_preset_profiles()


def register_model_profile(profile: ModelProfile) -> ModelProfile:
    """动态注册或覆盖自定义 ModelProfile（供社区模型扩展）。"""
    MODEL_PROFILES[profile.model_id] = profile
    return profile


def get_model_profile(model_id: str) -> ModelProfile:
    """按 model_id 获取已注册的 ModelProfile，不存在则抛出 KeyError。"""
    key = str(model_id or "").strip()
    if key not in MODEL_PROFILES:
        raise KeyError(f"Unknown model profile: {key!r}")
    return MODEL_PROFILES[key]


def list_model_profiles(family: str | None = None) -> list[ModelProfile]:
    """列出所有已注册 ModelProfile，可按 family 过滤。"""
    profiles = list(MODEL_PROFILES.values())
    if family:
        fam = str(family).strip().lower()
        profiles = [p for p in profiles if p.family == fam]
    return profiles


def compute_file_sha256(path: str, chunk_size: int = 1024 * 1024) -> str:
    """流式计算本地文件 SHA256（小写十六进制）。"""
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(chunk_size)
            if not buf:
                break
            hasher.update(buf)
    return hasher.hexdigest().lower()


def verify_model_files(
    profile_or_id: ModelProfile | str,
    models_root: str,
    *,
    verify_sha256: bool = True,
) -> tuple[bool, list[str]]:
    """校验模型目录文件完整性，返回 (ok, errors)。"""
    profile = profile_or_id if isinstance(profile_or_id, ModelProfile) else get_model_profile(profile_or_id)
    base = profile.model_dir(models_root)
    errors: list[str] = []
    for spec in profile.files:
        fpath = os.path.join(base, spec.filename)
        if not os.path.isfile(fpath):
            errors.append(f"missing:{spec.filename}")
            continue
        if verify_sha256 and spec.sha256:
            actual = compute_file_sha256(fpath)
            if actual != spec.sha256.strip().lower():
                errors.append(f"checksum_mismatch:{spec.filename}")
    return (len(errors) == 0), errors


def _is_loopback_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").strip().lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _open_url(req: Request, timeout: float, opener: Callable[..., Any] | None) -> Any:
    if opener is not None:
        return opener(req, timeout=timeout)
    if _is_loopback_url(req.full_url):
        return build_opener(ProxyHandler({})).open(req, timeout=timeout)
    return build_opener().open(req, timeout=timeout)


def _download_single_url(
    url: str,
    part_path: str,
    *,
    timeout: float,
    chunk_size: int,
    opener: Callable[..., Any] | None,
    progress_cb: Callable[[int, int | None], None] | None,
    cancel_check: Callable[[], bool] | None,
) -> None:
    existing = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
    headers = {"User-Agent": "PhanesDB-ModelDownloader/1.0"}
    if existing > 0:
        headers["Range"] = f"bytes={existing}-"

    req = Request(url, headers=headers)
    try:
        resp = _open_url(req, timeout=timeout, opener=opener)
    except HTTPError as exc:
        if exc.code == 416 and existing > 0:
            # 本地 .part 字节数已等于或超出远端长度：直接交由上层 SHA256 核验
            return
        raise

    with resp:
        status = getattr(resp, "status", None) or getattr(resp, "code", 200)
        resumed = (int(status) == 206) and existing > 0
        mode = "ab" if resumed else "wb"
        downloaded = existing if resumed else 0
        clen = resp.headers.get("Content-Length") if hasattr(resp, "headers") else None
        total: int | None = None
        if clen is not None:
            try:
                total = downloaded + int(clen)
            except (TypeError, ValueError):
                total = None

        with open(part_path, mode) as out_f:
            while True:
                if cancel_check is not None and cancel_check():
                    raise ModelDownloadCancelled("Download cancelled")
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                out_f.write(chunk)
                downloaded += len(chunk)
                if progress_cb is not None:
                    progress_cb(downloaded, total)


def download_model_file(
    spec: ModelFileSpec,
    dest_dir: str,
    *,
    progress_cb: Callable[[str, int, int | None], None] | None = None,
    timeout: float = 60.0,
    chunk_size: int = 256 * 1024,
    opener: Callable[..., Any] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    force: bool = False,
) -> str:
    """下载单个模型文件：断点续传写 .part，严格 SHA256 校验后原子 os.replace。"""
    dest_path = os.path.join(os.path.abspath(dest_dir), spec.filename)
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    expected_sha = spec.sha256.strip().lower()

    if not force and os.path.isfile(dest_path):
        if not expected_sha or compute_file_sha256(dest_path) == expected_sha:
            size = os.path.getsize(dest_path)
            if progress_cb is not None:
                progress_cb(spec.filename, size, size)
            return dest_path

    part_path = f"{dest_path}.part"
    urls = spec.candidate_urls()
    if not urls:
        raise ValueError(f"No download URL configured for {spec.filename}")

    last_err: Exception | None = None
    for url in urls:
        try:
            _download_single_url(
                url,
                part_path,
                timeout=timeout,
                chunk_size=chunk_size,
                opener=opener,
                progress_cb=(
                    (lambda done, total: progress_cb(spec.filename, done, total))
                    if progress_cb is not None
                    else None
                ),
                cancel_check=cancel_check,
            )
            last_err = None
            break
        except ModelDownloadCancelled:
            raise
        except Exception as exc:
            last_err = exc
            continue

    if last_err is not None:
        raise last_err

    if expected_sha:
        actual_sha = compute_file_sha256(part_path)
        if actual_sha != expected_sha:
            try:
                os.remove(part_path)
            except OSError:
                pass
            raise ModelChecksumError(
                f"SHA256 mismatch for {spec.filename}: expected {expected_sha}, got {actual_sha}"
            )
    else:
        _logger.warning(
            "模型文件 %s 未配置 SHA256 摘要，已跳过完整性校验（仅按镜像下载落盘）",
            spec.filename,
        )

    os.replace(part_path, dest_path)
    return dest_path


def download_model_profile(
    profile_or_id: ModelProfile | str,
    models_root: str,
    *,
    progress_cb: Callable[[str, int, int | None], None] | None = None,
    timeout: float = 60.0,
    opener: Callable[..., Any] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    force: bool = False,
) -> dict[str, str]:
    """下载指定 ModelProfile 的全部资产文件并返回 {role: local_path}。"""
    profile = profile_or_id if isinstance(profile_or_id, ModelProfile) else get_model_profile(profile_or_id)
    dest_dir = profile.model_dir(models_root)
    os.makedirs(dest_dir, exist_ok=True)
    result: dict[str, str] = {}
    for spec in profile.files:
        path = download_model_file(
            spec,
            dest_dir,
            progress_cb=progress_cb,
            timeout=timeout,
            opener=opener,
            cancel_check=cancel_check,
            force=force,
        )
        result[spec.role] = path
    return result
