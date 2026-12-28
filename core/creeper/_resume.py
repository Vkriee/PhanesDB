"""流式原子下载的 HTTP Range 断点续传状态与响应体写入辅助 (core/creeper/_resume.py)。"""

from __future__ import annotations

import os
import re

from aiofiles import open as aopen
from httpx import Headers, Request, Response

from ._slot import IncompleteDownloadError

_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
MAX_RESUME_CONTINUATIONS = 8


def parse_content_range(value: str | None) -> tuple[int, int, int | None] | None:
    """解析 Content-Range: bytes start-end/total|*，合法返回 (start, end, total|None)。"""
    if not value:
        return None
    m = _CONTENT_RANGE_RE.match(value.strip())
    if not m:
        return None
    start, end = int(m.group(1)), int(m.group(2))
    total_raw = m.group(3)
    total = int(total_raw) if total_raw != "*" else None
    if end < start or (total is not None and end >= total):
        return None
    return start, end, total


def extract_if_range_validator(headers: Headers) -> str | None:
    """提取可用于 If-Range 校验的强 ETag 或 Last-Modified。"""
    etag = (headers.get("etag") or "").strip()
    if etag and not etag.startswith(("W/", "w/")):
        return etag
    last_mod = (headers.get("last-modified") or "").strip()
    return last_mod or None


async def _stream_to_file(response: Response, tmp_path: str, mode: str, chunk_size: int) -> int:
    """流式接收并按 chunk_size 批量写盘；异常中断时在 finally 中落盘已收缓冲，确保断点续传零丢字节。"""
    written = 0
    buf = bytearray()
    async with aopen(tmp_path, mode) as f:
        try:
            async for chunk in response.aiter_bytes():
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) >= chunk_size:
                    await f.write(bytes(buf))
                    written += len(buf)
                    buf.clear()
        finally:
            if buf:
                await f.write(bytes(buf))
                written += len(buf)
                buf.clear()
    return written


class ResumeDownloadState:
    """管理单次 download_to_file 过程中的 .part 断点续传状态与流式落盘校验。"""

    def __init__(self, request: Request, tmp_path: str, save_path: str, *, chunk_size: int) -> None:
        self.request = request
        self.tmp_path = tmp_path
        self.save_path = save_path
        self.chunk_size = chunk_size
        self.resume_allowed = "range" not in {k.lower() for k in request.headers.keys()}
        self.resumed_bytes = 0
        self.expected_total: int | None = None
        self.if_range_validator: str | None = None

    def cleanup_tmp(self) -> None:
        try:
            if os.path.exists(self.tmp_path):
                os.remove(self.tmp_path)
        except OSError:
            pass

    def reset(self) -> None:
        self.cleanup_tmp()
        self.resumed_bytes = 0
        self.expected_total = None
        self.if_range_validator = None

    def prepare_request(self) -> tuple[Request, bool]:
        """若 .part 有效且允许续传，构造带 Range/If-Range 的请求并返回 (req, is_resuming)。"""
        if not (self.resume_allowed and self.resumed_bytes > 0 and os.path.isfile(self.tmp_path)):
            return self.request, False
        try:
            disk_size = os.path.getsize(self.tmp_path)
        except OSError:
            disk_size = -1
        if disk_size != self.resumed_bytes:
            self.reset()
            return self.request, False

        req_headers = Headers(self.request.headers)
        req_headers["Range"] = f"bytes={self.resumed_bytes}-"
        if self.if_range_validator:
            req_headers["If-Range"] = self.if_range_validator
        send_req = Request(
            self.request.method,
            self.request.url,
            headers=req_headers,
            extensions=self.request.extensions,
        )
        return send_req, True

    def sync_disk_progress(self) -> None:
        """异常中断后以磁盘实际已写入字节数为准同步进度。"""
        if self.resume_allowed and os.path.isfile(self.tmp_path):
            try:
                self.resumed_bytes = os.path.getsize(self.tmp_path)
            except OSError:
                self.reset()
        else:
            self.reset()

    async def write_206_response(self, response: Response) -> int:
        """校验 206 Partial Content 并追加写入 .part，完成后原子替换并归一化状态码为 200。"""
        if response.headers.get("content-encoding"):
            self.resume_allowed = False
            self.reset()
            raise IncompleteDownloadError("压缩流不支持 Range 续传")

        cr = parse_content_range(response.headers.get("content-range"))
        if cr is None or cr[0] != self.resumed_bytes or (
            self.expected_total is not None and cr[2] is not None and cr[2] != self.expected_total
        ):
            self.reset()
            raise IncompleteDownloadError("Range 响应范围不匹配")

        if cr[2] is not None:
            self.expected_total = cr[2]
        if not self.if_range_validator:
            self.if_range_validator = extract_if_range_validator(response.headers)

        part_expected = cr[1] - cr[0] + 1
        part_written = await _stream_to_file(response, self.tmp_path, "ab", self.chunk_size)
        self.resumed_bytes += part_written

        if part_written == 0 and (self.expected_total is None or self.resumed_bytes < self.expected_total):
            raise IncompleteDownloadError("续传响应体为空(0字节)")
        if self.expected_total is not None and self.resumed_bytes > self.expected_total:
            self.reset()
            raise IncompleteDownloadError("续传字节数超出文件总长度")
        if self.expected_total is not None and self.resumed_bytes < self.expected_total:
            raise IncompleteDownloadError(f"下载字节数不完整: {self.resumed_bytes}/{self.expected_total}")
        if self.expected_total is None and part_written != part_expected:
            raise IncompleteDownloadError(f"续传分片字节数不完整: {part_written}/{part_expected}")

        os.replace(self.tmp_path, self.save_path)
        response.status_code = 200
        return self.resumed_bytes

    async def write_200_response(self, response: Response) -> int:
        """写入完整 200 OK 响应体并在完整性校验通过后原子替换。"""
        has_encoding = bool(response.headers.get("content-encoding"))
        if has_encoding:
            self.resume_allowed = False
        raw_len = None if has_encoding else response.headers.get("content-length")
        self.expected_total = int(raw_len) if (raw_len and raw_len.isdigit()) else None
        self.if_range_validator = extract_if_range_validator(response.headers) if self.resume_allowed else None
        self.resumed_bytes = await _stream_to_file(response, self.tmp_path, "wb", self.chunk_size)

        if self.resumed_bytes == 0:
            raise IncompleteDownloadError("响应体为空(0字节)")
        if self.expected_total is not None and self.resumed_bytes != self.expected_total:
            if self.resumed_bytes > self.expected_total:
                self.reset()
            raise IncompleteDownloadError(f"下载字节数不完整: {self.resumed_bytes}/{self.expected_total}")

        os.replace(self.tmp_path, self.save_path)
        return self.resumed_bytes
