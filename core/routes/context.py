"""HTTP 路由统一请求上下文对象 (core/routes/context.py)。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..server import PhanesDBCoreServer


@dataclass(slots=True)
class RequestContext:
    server: PhanesDBCoreServer
    method: str
    path: str
    qs: dict[str, list[str]]
    headers: dict[str, str]
    body_bytes: bytes
    writer: asyncio.StreamWriter
    keep_alive: bool
    cors_origin: str | None = None
    reader: asyncio.StreamReader | None = None

    def is_disconnected(self) -> bool:
        """检测客户端连接是否已关闭或半关闭（兼容 Windows ProactorEventLoop 的 FIN/RST）。"""
        if self.writer.is_closing():
            return True
        transport = getattr(self.writer, "transport", None)
        if transport is not None and transport.is_closing():
            return True
        if self.reader is not None and (
            self.reader.at_eof() or getattr(self.reader, "_exception", None) is not None
        ):
            return True
        return False

    def q_str(self, key: str, default: str = "") -> str:
        vals = self.qs.get(key)
        return vals[0] if vals else default

    def q_int(self, key: str, default: int = 0) -> int:
        vals = self.qs.get(key)
        if vals:
            try:
                return int(vals[0])
            except ValueError:
                pass
        return default

    def json_body(self) -> dict[str, Any]:
        if not self.body_bytes:
            return {}
        return json.loads(self.body_bytes.decode("utf-8", errors="replace"))

    async def send_json(self, payload: Any, *, status: int = 200) -> None:
        await self.server._send_json(
            self.writer,
            payload,
            status=status,
            keep_alive=self.keep_alive,
            cors_origin=self.cors_origin,
        )

    async def send_response(
        self,
        status: int,
        body: bytes,
        *,
        content_type: str = "application/json; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        await self.server._send_response(
            self.writer,
            status,
            body,
            content_type=content_type,
            extra_headers=extra_headers,
            keep_alive=self.keep_alive,
            head_only=head_only,
            cors_origin=self.cors_origin,
        )

    async def stream_file(
        self,
        file_path: str,
        *,
        head_only: bool = False,
        cache_control: str = "public, max-age=31536000",
    ) -> None:
        await self.server._stream_file_with_range(
            self.writer,
            file_path,
            self.headers,
            keep_alive=self.keep_alive,
            head_only=head_only,
            cache_control=cache_control,
            cors_origin=self.cors_origin,
        )


__all__ = ["RequestContext"]
