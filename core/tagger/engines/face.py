# @role: SCRFD det_10g 人脸检测与 NMS 推理引擎
"""SCRFD det_10g 人脸边界框与 5 点关键点检测引擎。"""

from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Any, Sequence

import numpy as np
from PIL import Image, ImageOps

from ..models import ModelProfile
from .runtime import create_ort_session

SCRFD_STRIDES: tuple[int, ...] = (8, 16, 32)
SCRFD_NUM_ANCHORS: int = 2


@dataclass(frozen=True)
class FaceDetection:
    """SCRFD 检测出的单张人脸边界框与 5 点关键点（原图坐标系）。"""

    bbox: tuple[float, float, float, float]
    score: float
    landmarks: np.ndarray  # shape (5, 2), float32


def nms_boxes(boxes: np.ndarray, scores: np.ndarray, iou_threshold: float = 0.4) -> list[int]:
    """纯 NumPy 2D 边界框非极大值抑制（NMS），返回保留索引列表。"""
    if boxes.size == 0 or scores.size == 0:
        return []
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1 + 1.0) * np.maximum(0.0, y2 - y1 + 1.0)
    order = scores.argsort()[::-1]

    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        rest = order[1:]
        inter = (
            np.maximum(0.0, np.minimum(x2[i], x2[rest]) - np.maximum(x1[i], x1[rest]) + 1.0)
            * np.maximum(0.0, np.minimum(y2[i], y2[rest]) - np.maximum(y1[i], y1[rest]) + 1.0)
        )
        iou = inter / np.maximum(areas[i] + areas[rest] - inter, 1e-6)
        order = rest[iou <= iou_threshold]
    return keep


def _prepare_detector_input(image: Image.Image, input_size: tuple[int, int]) -> tuple[np.ndarray, float]:
    tw, th = int(input_size[0]), int(input_size[1])
    rgb = ImageOps.exif_transpose(image).convert("RGB")
    w, h = rgb.size
    scale = min(tw / float(w), th / float(h))
    resized = rgb.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.Resampling.BICUBIC)
    canvas = Image.new("RGB", (tw, th), (0, 0, 0))
    canvas.paste(resized, (0, 0))
    arr = (np.asarray(canvas, dtype=np.float32) - np.float32(127.5)) / np.float32(128.0)
    return np.ascontiguousarray(np.transpose(arr, (2, 0, 1))[None, ...], dtype=np.float32), scale


def decode_scrfd_outputs(
    outputs: Sequence[np.ndarray],
    *,
    input_size: tuple[int, int] = (640, 640),
    scale: float = 1.0,
    score_thresh: float = 0.5,
    iou_thresh: float = 0.4,
    max_faces: int = 16,
) -> list[FaceDetection]:
    """解码 SCRFD det_10g 9 路输出（stride 8/16/32 的 scores、bbox、5 点关键点）并执行 NMS。"""
    if len(outputs) < 9:
        raise ValueError(f"Expected 9 SCRFD outputs (scores/bboxes/kps x 3 strides), got {len(outputs)}")
    fmc = len(SCRFD_STRIDES)
    in_w, in_h = int(input_size[0]), int(input_size[1])
    inv_scale = 1.0 / max(float(scale), 1e-6)

    all_scores: list[np.ndarray] = []
    all_boxes: list[np.ndarray] = []
    all_kps: list[np.ndarray] = []

    for idx, stride in enumerate(SCRFD_STRIDES):
        scores = np.asarray(outputs[idx], dtype=np.float32).reshape(-1)
        bbox_preds = np.asarray(outputs[idx + fmc], dtype=np.float32).reshape(-1, 4) * float(stride)
        kps_preds = np.asarray(outputs[idx + fmc * 2], dtype=np.float32).reshape(-1, 10) * float(stride)

        grid_y, grid_x = np.mgrid[: in_h // stride, : in_w // stride]
        centers = np.repeat(
            np.stack((grid_x, grid_y), axis=-1).reshape(-1, 2).astype(np.float32) * float(stride),
            SCRFD_NUM_ANCHORS,
            axis=0,
        )
        n = min(scores.shape[0], bbox_preds.shape[0], kps_preds.shape[0], centers.shape[0])
        scores = scores[:n]
        mask = scores >= float(score_thresh)
        if not np.any(mask):
            continue

        c, bp, kp = centers[:n][mask], bbox_preds[:n][mask], kps_preds[:n][mask]
        boxes = np.stack((c[:, 0] - bp[:, 0], c[:, 1] - bp[:, 1], c[:, 0] + bp[:, 2], c[:, 1] + bp[:, 3]), axis=-1) * inv_scale
        kps = (kp.reshape(-1, 5, 2) + c[:, None, :]) * inv_scale
        all_scores.append(scores[mask])
        all_boxes.append(boxes)
        all_kps.append(kps)

    if not all_scores:
        return []

    cat_scores = np.concatenate(all_scores, axis=0)
    cat_boxes = np.concatenate(all_boxes, axis=0)
    cat_kps = np.concatenate(all_kps, axis=0)
    keep = nms_boxes(cat_boxes, cat_scores, iou_threshold=iou_thresh)[: max(1, int(max_faces))]
    return [
        FaceDetection(
            bbox=(float(cat_boxes[i, 0]), float(cat_boxes[i, 1]), float(cat_boxes[i, 2]), float(cat_boxes[i, 3])),
            score=float(cat_scores[i]),
            landmarks=cat_kps[i].astype(np.float32, copy=True),
        )
        for i in keep
    ]


class OnnxFaceEngine:
    """SCRFD det_10g 人脸边界框检测推理引擎。"""

    def __init__(
        self,
        profile: ModelProfile,
        *,
        models_root: str | None = None,
        detector_session: Any | None = None,
        provider: str = "CPUExecutionProvider",
        device_id: int = 0,
        ort_module: Any | None = None,
        strict_gpu: bool = False,
    ) -> None:
        self.profile = profile
        self.detector_meta: dict[str, Any] = {}
        self.detector_session = detector_session

        if self.detector_session is None and models_root:
            dpath = profile.resolve_file_path(models_root, "detector")
            if not dpath or not os.path.isfile(dpath):
                raise FileNotFoundError(f"SCRFD detector ONNX missing: {dpath}")
            self.detector_session, self.detector_meta = create_ort_session(
                dpath, provider=provider, device_id=device_id, ort_module=ort_module, strict_gpu=strict_gpu,
            )

    def detect_faces(
        self,
        image: Image.Image,
        *,
        score_thresh: float = 0.5,
        iou_thresh: float = 0.4,
        max_faces: int = 16,
    ) -> list[FaceDetection]:
        """运行 SCRFD det_10g 人脸检测并返回 NMS 后的检测结果。"""
        if self.detector_session is None:
            raise RuntimeError("Face detector ONNX session is not loaded")
        inp, scale = _prepare_detector_input(image, self.profile.detector_input_size)
        in_name = str(self.detector_session.get_inputs()[0].name)
        outputs = self.detector_session.run(None, {in_name: inp})
        return decode_scrfd_outputs(
            outputs, input_size=self.profile.detector_input_size, scale=scale,
            score_thresh=score_thresh, iou_thresh=iou_thresh, max_faces=max_faces,
        )
