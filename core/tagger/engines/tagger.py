# @role: Profile 驱动的通用多标签 ONNX 推理器（支持 WD14 v3 及社区 Tagger）
"""Profile 驱动的通用多标签 ONNX 推理引擎（WD14 v3 / 社区 ONNX Tagger）。"""

from __future__ import annotations

import csv
from dataclasses import dataclass
import gc
import logging
import os
from typing import Any, Mapping, Sequence

import numpy as np

from ..models import ModelProfile
from .fp16_convert import prepare_fp16_session
from .preprocess import PreparedMedia
from .runtime import create_ort_session

logger = logging.getLogger(__name__)

RATING_LABEL_NAMES: tuple[str, ...] = ("general", "sensitive", "questionable", "explicit")


@dataclass(frozen=True)
class TagLabelSpec:
    """词表中的单条标签元信息。"""

    name: str
    category: str  # "rating" | "general" | "character"


@dataclass(frozen=True)
class TagPrediction:
    """单条预测标签及概率分值。"""

    name: str
    namespace: str
    score: float

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "namespace": self.namespace, "score": round(float(self.score), 6)}


@dataclass
class TaggerResult:
    """单条媒体的多标签与 4 类评分推理输出（存宽上限 50 标签）。"""

    model_id: str
    tags: list[TagPrediction]
    rating_probs: dict[str, float]
    slice_count: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "tags": [t.to_dict() for t in self.tags],
            "rating_probs": {k: round(float(v), 6) for k, v in self.rating_probs.items()},
            "slice_count": int(self.slice_count),
        }


def _normalize_category(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if text in ("9", "rating"):
        return "rating"
    if text in ("4", "character"):
        return "character"
    return "general"


def load_tag_labels(csv_path: str) -> list[TagLabelSpec]:
    """读取 selected_tags.csv，按索引顺序返回标签名与类别。"""
    labels: list[TagLabelSpec] = []
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            name = str(row.get("name") or "").strip()
            if not name:
                continue
            cat = _normalize_category(row.get("category"))
            labels.append(TagLabelSpec(name=name, category=cat))
    if not labels:
        raise ValueError(f"Empty tag label CSV: {csv_path}")
    return labels


def _sigmoid(x: np.ndarray) -> np.ndarray:
    clipped = np.clip(x.astype(np.float32, copy=False), -60.0, 60.0)
    return 1.0 / (1.0 + np.exp(-clipped))


def _is_shape_error(exc: Exception) -> bool:
    if isinstance(exc, ValueError):
        return True
    msg = str(exc).lower()
    return "shape" in msg or "dimension" in msg or ("expected" in msg and "got" in msg)


def _detect_input_dtype(session: Any) -> np.dtype[Any]:
    try:
        inp0 = session.get_inputs()[0]
        raw_type = str(getattr(inp0, "type", "")).lower()
    except Exception:
        return np.dtype(np.float32)
    return np.dtype(np.float16) if "float16" in raw_type else np.dtype(np.float32)


class OnnxTaggerEngine:
    """纯 ONNX 多标签打标引擎：所有预处理/阈值/激活规则均由 ModelProfile 驱动。"""

    def __init__(
        self,
        profile: ModelProfile,
        *,
        models_root: str | None = None,
        session: Any | None = None,
        labels: Sequence[TagLabelSpec] | None = None,
        provider: str = "CPUExecutionProvider",
        device_id: int = 0,
        ort_module: Any | None = None,
        strict_gpu: bool = False,
        fp16_enabled: bool = False,
    ) -> None:
        if profile.family != "tagger_danbooru":
            raise ValueError(f"Expected tagger_danbooru profile, got {profile.family!r}")
        self.profile = profile
        self.session_meta: dict[str, Any] = {}
        self._provider = str(provider or "CPUExecutionProvider").strip()
        self._device_id = int(device_id)
        self._ort_module = ort_module
        self._strict_gpu = bool(strict_gpu)
        self._fp16_enabled = bool(fp16_enabled)
        self._actual_precision = "fp32"
        self._model_path: str | None = None

        if session is not None:
            self.session = session
            if models_root:
                self._model_path = profile.resolve_file_path(models_root, "model")
            self._input_dtype = _detect_input_dtype(self.session)
            if self._fp16_enabled and self._input_dtype == np.float16:
                self._actual_precision = "fp16"
        else:
            if not models_root:
                raise ValueError("models_root is required when session is not provided")
            model_path = profile.resolve_file_path(models_root, "model")
            if not model_path or not os.path.isfile(model_path):
                raise FileNotFoundError(f"Tagger ONNX model missing: {model_path}")
            self._model_path = model_path
            self.session, self.session_meta, self._actual_precision = self._load_initial_session(model_path)
            self._input_dtype = _detect_input_dtype(self.session)

        self.session_meta.setdefault("actual_precision", self._actual_precision)

        if labels is not None:
            self.labels = list(labels)
        else:
            if not models_root:
                raise ValueError("models_root is required when labels are not provided")
            csv_path = profile.resolve_file_path(models_root, "labels")
            if not csv_path or not os.path.isfile(csv_path):
                raise FileNotFoundError(f"Tagger labels CSV missing: {csv_path}")
            self.labels = load_tag_labels(csv_path)

        self._rating_indices: tuple[int, ...] = tuple(
            idx for idx, spec in enumerate(self.labels) if spec.category == "rating"
        )
        self.input_name = str(self.session.get_inputs()[0].name)

    @property
    def fp16_enabled(self) -> bool:
        """是否请求启用 FP16 混合精度推理。"""
        return self._fp16_enabled

    @property
    def actual_precision(self) -> str:
        """当前实际生效的推理精度（'fp16' 或 'fp32'）。"""
        return self._actual_precision

    def _load_initial_session(self, model_path: str) -> tuple[Any, dict[str, Any], str]:
        is_non_cpu = bool(self._provider) and self._provider != "CPUExecutionProvider"
        if self._fp16_enabled and is_non_cpu:
            w, h = int(self.profile.input_size[0]), int(self.profile.input_size[1])
            fallback_shape = (1, 3, h, w) if self.profile.tensor_layout == "NCHW" else (1, h, w, 3)
            captured_meta: dict[str, Any] = {}

            def sess_factory(path: str) -> Any:
                s, m = create_ort_session(
                    path,
                    provider=self._provider,
                    device_id=self._device_id,
                    ort_module=self._ort_module,
                    strict_gpu=self._strict_gpu,
                )
                captured_meta.clear()
                captured_meta.update(m)
                return s

            def ref_factory(path: str) -> Any:
                s, _m = create_ort_session(
                    path,
                    provider="CPUExecutionProvider",
                    device_id=0,
                    ort_module=self._ort_module,
                    strict_gpu=False,
                )
                return s

            try:
                prepared = prepare_fp16_session(
                    model_path,
                    providers=[self._provider, "CPUExecutionProvider"],
                    session_factory=sess_factory,
                    ref_session_factory=ref_factory,
                    input_shape_fallback=fallback_shape,
                )
            except Exception as exc:
                logger.warning("prepare_fp16_session failed for %s (%s); loading FP32", model_path, exc)
                prepared = None
            if prepared is not None:
                fp16_path, reused_sess = prepared
                if reused_sess is not None:
                    fp16_meta = dict(captured_meta)
                    if not fp16_meta:
                        try:
                            provs = [str(p) for p in reused_sess.get_providers()]
                        except Exception:
                            provs = []
                        fp16_meta = {
                            "requested_provider": self._provider,
                            "effective_provider": provs[0] if provs else self._provider,
                            "active_providers": provs,
                        }
                    if str(fp16_meta.get("effective_provider") or "") == "CPUExecutionProvider":
                        logger.warning("Effective provider is CPUExecutionProvider; discarding FP16 for %s", model_path)
                        del reused_sess
                        gc.collect()
                    else:
                        fp16_meta["actual_precision"] = "fp16"
                        fp16_meta["fp16_reused_session"] = True
                        return reused_sess, fp16_meta, "fp16"
                else:
                    try:
                        fp16_sess, fp16_meta = create_ort_session(
                            str(fp16_path),
                            provider=self._provider,
                            device_id=self._device_id,
                            ort_module=self._ort_module,
                            strict_gpu=self._strict_gpu,
                        )
                        if str(fp16_meta.get("effective_provider") or "") == "CPUExecutionProvider":
                            logger.warning("Effective provider is CPUExecutionProvider; discarding FP16 for %s", model_path)
                            del fp16_sess
                            gc.collect()
                        else:
                            fp16_meta["actual_precision"] = "fp16"
                            return fp16_sess, fp16_meta, "fp16"
                    except Exception as exc:
                        logger.warning("Failed to load FP16 model %s (%s); falling back to FP32", fp16_path, exc)

        sess, meta = create_ort_session(
            model_path,
            provider=self._provider,
            device_id=self._device_id,
            ort_module=self._ort_module,
            strict_gpu=self._strict_gpu,
        )
        meta["actual_precision"] = "fp32"
        return sess, meta, "fp32"

    def _reload_fp32_session(self, reason: str) -> None:
        logger.warning(
            "Runtime FP16 failure for %s (%s); reloading original FP32 model and retrying batch",
            self.profile.model_id,
            reason,
        )
        if not self._model_path or not os.path.isfile(self._model_path):
            raise RuntimeError(f"Original FP32 model unavailable for runtime fallback: {self._model_path}")
        old = self.session
        self.session = None
        del old
        gc.collect()
        new_sess, new_meta = create_ort_session(
            self._model_path,
            provider=self._provider,
            device_id=self._device_id,
            ort_module=self._ort_module,
            strict_gpu=self._strict_gpu,
        )
        self.session = new_sess
        self.session_meta = new_meta
        self.input_name = str(self.session.get_inputs()[0].name)
        self._input_dtype = _detect_input_dtype(self.session)
        self._actual_precision = "fp32"
        self.session_meta["actual_precision"] = "fp32"
        self.session_meta["fp16_runtime_fallback"] = True

    def _execute_batch(self, tensors: Sequence[np.ndarray]) -> np.ndarray:
        batch = np.stack([np.asarray(t, dtype=self._input_dtype) for t in tensors], axis=0)
        outputs = self.session.run(None, {self.input_name: batch})
        raw = np.asarray(outputs[0], dtype=np.float32)
        if raw.ndim == 1:
            raw = raw[None, :]
        return raw

    def _run_raw_batch(self, tensors: Sequence[np.ndarray]) -> np.ndarray:
        if not tensors:
            return np.empty((0, len(self.labels)), dtype=np.float32)
        try:
            probs = self._execute_batch(tensors)
        except Exception as exc:
            if self._actual_precision == "fp16" and not _is_shape_error(exc):
                self._reload_fp32_session(f"{type(exc).__name__}: {exc}")
                probs = self._execute_batch(tensors)
            else:
                raise
        if self._actual_precision == "fp16" and not np.all(np.isfinite(probs)):
            self._reload_fp32_session("non-finite output detected")
            probs = self._execute_batch(tensors)
        if self.profile.apply_sigmoid:
            probs = _sigmoid(probs)
        return probs

    def _decode_probs(
        self,
        reduced_probs: np.ndarray,
        *,
        slice_count: int,
        top_k: int = 50,
        store_thresholds: Mapping[str, float] | None = None,
    ) -> TaggerResult:
        eff_th = dict(self.profile.store_thresholds)
        if store_thresholds:
            for k, v in store_thresholds.items():
                eff_th[str(k).strip().lower()] = float(v)
        gen_th = float(eff_th.get("general", 0.35))
        char_th = float(eff_th.get("character", 0.70))

        rating_probs: dict[str, float] = {}
        tags: list[TagPrediction] = []
        limit = min(len(self.labels), int(reduced_probs.shape[0]))
        probs_slice = reduced_probs[:limit]

        for idx in self._rating_indices:
            if idx < limit:
                spec = self.labels[idx]
                rating_probs[spec.name.lower()] = float(probs_slice[idx])

        min_th = min(gen_th, char_th)
        candidate_indices = np.flatnonzero(probs_slice >= min_th)
        for idx in candidate_indices.tolist():
            spec = self.labels[idx]
            if spec.category == "rating":
                continue
            score = float(probs_slice[idx])
            threshold = char_th if spec.category == "character" else gen_th
            if score >= threshold:
                tags.append(TagPrediction(name=spec.name, namespace=spec.category, score=score))

        tags.sort(key=lambda t: (-t.score, t.name))
        if top_k > 0:
            tags = tags[: int(top_k)]

        for rname in RATING_LABEL_NAMES:
            rating_probs.setdefault(rname, 0.0)

        return TaggerResult(
            model_id=self.profile.model_id,
            tags=tags,
            rating_probs=rating_probs,
            slice_count=slice_count,
        )

    def predict_tensors(
        self,
        tensors: Sequence[np.ndarray],
        *,
        top_k: int = 50,
        store_thresholds: Mapping[str, float] | None = None,
    ) -> TaggerResult:
        """对单条媒体的 1..N 个切片张量执行推理，跨切片取 max(prob)。"""
        if not tensors:
            raise ValueError("predict_tensors requires at least one tensor")
        probs = self._run_raw_batch(tensors)
        reduced = np.max(probs, axis=0)
        return self._decode_probs(
            reduced,
            slice_count=len(tensors),
            top_k=top_k,
            store_thresholds=store_thresholds,
        )

    def predict_media(
        self,
        prepared: PreparedMedia,
        *,
        top_k: int = 50,
        store_thresholds: Mapping[str, float] | None = None,
    ) -> TaggerResult:
        """对 PreparedMedia 执行推理。"""
        return self.predict_tensors(
            prepared.tensors,
            top_k=top_k,
            store_thresholds=store_thresholds,
        )

    def predict_batch(
        self,
        prepared_list: Sequence[PreparedMedia],
        *,
        top_k: int = 50,
        store_thresholds: Mapping[str, float] | None = None,
    ) -> list[TaggerResult]:
        """将多条媒体的所有切片拼成单次 GPU 前向，再按媒体还原并做切片间 max(prob)。"""
        if not prepared_list:
            return []
        flat_tensors: list[np.ndarray] = []
        counts: list[int] = []
        for item in prepared_list:
            flat_tensors.extend(item.tensors)
            counts.append(len(item.tensors))

        all_probs = self._run_raw_batch(flat_tensors)
        if all_probs.shape[0] != len(flat_tensors):
            raise RuntimeError(
                f"Batch output shape mismatch: expected {len(flat_tensors)} rows, got {all_probs.shape[0]}"
            )
        results: list[TaggerResult] = []
        cursor = 0
        for cnt in counts:
            if cnt <= 0:
                results.append(
                    TaggerResult(
                        model_id=self.profile.model_id,
                        tags=[],
                        rating_probs={k: 0.0 for k in RATING_LABEL_NAMES},
                        slice_count=0,
                    )
                )
                continue
            chunk = all_probs[cursor : cursor + cnt]
            cursor += cnt
            reduced = np.max(chunk, axis=0)
            results.append(
                self._decode_probs(
                    reduced,
                    slice_count=cnt,
                    top_k=top_k,
                    store_thresholds=store_thresholds,
                )
            )
        return results
