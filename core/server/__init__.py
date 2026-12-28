"""
Python 3.14 Async 本地高速核心服务子包 (core/server)。

向后兼容原有 `from core.server import PhanesDBCoreServer, MAX_REQUEST_BODY_BYTES` 导入，
并在包加载时注册静态资产与 `.wasm` MIME 类型。
"""

import mimetypes

mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/svg+xml", ".svg")
mimetypes.add_type("image/x-icon", ".ico")
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("audio/mpeg", ".mp3")
mimetypes.add_type("audio/mp4", ".m4a")
mimetypes.add_type("application/wasm", ".wasm")

from .app import PhanesDBCoreServer
from .http_protocol import MAX_REQUEST_BODY_BYTES, _is_allowed_origin
from .prewarm import BOOTSTRAP_SNAPSHOT_PATH

__all__ = [
    "BOOTSTRAP_SNAPSHOT_PATH",
    "MAX_REQUEST_BODY_BYTES",
    "PhanesDBCoreServer",
    "_is_allowed_origin",
]
