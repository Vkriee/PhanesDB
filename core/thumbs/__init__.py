"""
异步保比例 WebP 缩略图与画师头像单文件 SQLite 缓存子包 (core/thumbs)。

向后兼容原有 `from core.thumbs import ThumbnailService, FFMPEG_BIN` 导入。
"""

from .blob_cache import _CACHE_SCHEMA_SQL, _SqliteBlobCache
from .encoders import (
    FFMPEG_BIN,
    _encode_image_thumb_bytes_sync,
    _encode_square_avatar_bytes_sync,
    _encode_video_fallback_poster_bytes,
    _encode_video_thumb_bytes_sync,
    _thumb_cache_key,
)
from .service import ThumbnailService

__all__ = [
    "FFMPEG_BIN",
    "ThumbnailService",
    "_CACHE_SCHEMA_SQL",
    "_SqliteBlobCache",
    "_encode_image_thumb_bytes_sync",
    "_encode_square_avatar_bytes_sync",
    "_encode_video_fallback_poster_bytes",
    "_encode_video_thumb_bytes_sync",
    "_thumb_cache_key",
]
