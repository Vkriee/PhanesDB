# @role: 纯 ONNX 推理引擎包导出入口（WD14 打标、分级与 SCRFD 人脸检测）
"""PhanesDB 本地纯 ONNX 推理引擎子包（零 PyTorch 依赖）。"""

from .face import (
    FaceDetection,
    OnnxFaceEngine,
    decode_scrfd_outputs,
    nms_boxes,
)
from .preprocess import (
    LONG_STRIP_ASPECT_RATIO,
    LONG_STRIP_MAX_SLICES,
    LONG_STRIP_OVERLAP,
    VIDEO_MAX_KEYFRAMES,
    PrefetchItem,
    PreparedMedia,
    compute_long_strip_boxes,
    extract_animated_image_frames,
    extract_video_keyframes,
    format_image_for_profile,
    iter_prefetched_media,
    prepare_media_inputs,
)
from .rating import (
    RATING_CLASSES,
    RatingDecision,
    decide_rating,
    map_rating_class_to_level,
)
from .runtime import (
    SilentCpuFallbackError,
    build_provider_specs,
    create_ort_session,
    get_available_providers,
    lower_current_thread_priority,
    lower_process_priority,
    ort_session_options,
)
from .tagger import (
    RATING_LABEL_NAMES,
    OnnxTaggerEngine,
    TagLabelSpec,
    TagPrediction,
    TaggerResult,
    load_tag_labels,
)

__all__ = [
    "LONG_STRIP_ASPECT_RATIO",
    "LONG_STRIP_MAX_SLICES",
    "LONG_STRIP_OVERLAP",
    "RATING_CLASSES",
    "RATING_LABEL_NAMES",
    "VIDEO_MAX_KEYFRAMES",
    "FaceDetection",
    "OnnxFaceEngine",
    "OnnxTaggerEngine",
    "PrefetchItem",
    "PreparedMedia",
    "RatingDecision",
    "SilentCpuFallbackError",
    "TagLabelSpec",
    "TagPrediction",
    "TaggerResult",
    "build_provider_specs",
    "compute_long_strip_boxes",
    "create_ort_session",
    "decide_rating",
    "decode_scrfd_outputs",
    "extract_animated_image_frames",
    "extract_video_keyframes",
    "format_image_for_profile",
    "get_available_providers",
    "iter_prefetched_media",
    "load_tag_labels",
    "lower_current_thread_priority",
    "lower_process_priority",
    "map_rating_class_to_level",
    "nms_boxes",
    "ort_session_options",
    "prepare_media_inputs",
]
