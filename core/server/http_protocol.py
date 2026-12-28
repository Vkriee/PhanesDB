"""HTTP/1.1 Keep-Alive 协议、206 Range 流式直出与路由分发 (core/server/http_protocol.py)。"""

from __future__ import annotations

import asyncio
import ctypes
import json
import mimetypes
import os
import re
import sys
import traceback
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse
import webbrowser

from ..routes import RequestContext, dispatch_api_request


_HTTP_STATUS_TEXT = {
    200: "OK",
    204: "No Content",
    206: "Partial Content",
    304: "Not Modified",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    416: "Range Not Satisfiable",
    500: "Internal Server Error",
}

_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")
_LOCAL_ORIGIN_RE = re.compile(r"^https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?$", re.IGNORECASE)
MAX_REQUEST_BODY_BYTES = 16 * 1024 * 1024


def _is_allowed_origin(origin: str) -> bool:
    """仅允许本机回环来源（WebView2 宿主或本地 Vite 开发服务器）跨域访问。"""
    return bool(_LOCAL_ORIGIN_RE.match(origin.strip()))


def _open_fallback_dir(abs_p: str) -> None:
    """Shell 定位 API 失败时的安全降级：直接打开目录本身或父目录，绝不回退打开「文档」。"""
    fallback_dir = abs_p if os.path.isdir(abs_p) else os.path.dirname(abs_p)
    if fallback_dir and os.path.isdir(fallback_dir):
        os.startfile(fallback_dir)


def _select_in_explorer_windows(abs_p: str) -> None:
    """使用 Win32 Shell API 在资源管理器中定位并高亮文件或文件夹。

    避免 `explorer.exe /select,...` 在路径含空格、英文逗号或特殊字符时
    因命令行解析失败而回退打开本机「文档」目录。
    """
    parent_dir = os.path.dirname(abs_p)
    if not parent_dir or os.path.normcase(parent_dir) == os.path.normcase(abs_p):
        os.startfile(abs_p)
        return

    if os.name != "nt":
        return

    COINIT_APARTMENTTHREADED = 0x2
    COINIT_DISABLE_OLE1DDE = 0x4
    S_OK = 0
    S_FALSE = 1

    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32

    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None

    shell32.ILCreateFromPathW.argtypes = [ctypes.c_wchar_p]
    shell32.ILCreateFromPathW.restype = ctypes.c_void_p
    shell32.ILClone.argtypes = [ctypes.c_void_p]
    shell32.ILClone.restype = ctypes.c_void_p
    shell32.ILRemoveLastID.argtypes = [ctypes.c_void_p]
    shell32.ILRemoveLastID.restype = ctypes.c_int
    shell32.ILFindLastID.argtypes = [ctypes.c_void_p]
    shell32.ILFindLastID.restype = ctypes.c_void_p
    shell32.ILFree.argtypes = [ctypes.c_void_p]
    shell32.ILFree.restype = None
    shell32.SHOpenFolderAndSelectItems.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long

    hr_com = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE)
    full_pidl = None
    parent_pidl = None
    try:
        full_pidl = shell32.ILCreateFromPathW(abs_p)
        if not full_pidl:
            _open_fallback_dir(abs_p)
            return

        parent_pidl = shell32.ILClone(full_pidl)
        if parent_pidl and shell32.ILRemoveLastID(parent_pidl):
            child_pidl = shell32.ILFindLastID(full_pidl)
            if child_pidl:
                child_arr = (ctypes.c_void_p * 1)(child_pidl)
                hr = shell32.SHOpenFolderAndSelectItems(parent_pidl, 1, child_arr, 0)
            else:
                hr = shell32.SHOpenFolderAndSelectItems(full_pidl, 0, None, 0)
        else:
            hr = shell32.SHOpenFolderAndSelectItems(full_pidl, 0, None, 0)

        if hr < 0:
            _open_fallback_dir(abs_p)
    except OSError:
        _open_fallback_dir(abs_p)
    finally:
        if parent_pidl:
            shell32.ILFree(parent_pidl)
        if full_pidl:
            shell32.ILFree(full_pidl)
        if hr_com in (S_OK, S_FALSE):
            ole32.CoUninitialize()


class _HttpProtocolMixin:
    async def _handle_http_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._http_writers.add(writer)
        try:
            while not self._stop_event.is_set():
                try:
                    req_line = await asyncio.wait_for(reader.readline(), timeout=30.0)
                except asyncio.TimeoutError:
                    break
                if not req_line:
                    break

                parts = req_line.decode("latin-1", errors="replace").strip().split(" ")
                if len(parts) < 2:
                    break
                method = parts[0].upper()
                raw_target = parts[1]

                headers: dict[str, str] = {}
                while True:
                    hline = await reader.readline()
                    if not hline or hline in (b"\r\n", b"\n"):
                        break
                    decoded = hline.decode("latin-1", errors="replace").strip()
                    if ":" in decoded:
                        k, v = decoded.split(":", 1)
                        headers[k.strip().lower()] = v.strip()

                raw_cl = headers.get("content-length")
                if raw_cl is not None and raw_cl != "":
                    try:
                        content_len = int(raw_cl)
                        if content_len < 0:
                            raise ValueError("negative content-length")
                    except ValueError:
                        await self._send_json(
                            writer,
                            {"error": "无效的 Content-Length 请求头"},
                            status=400,
                            keep_alive=False,
                        )
                        break
                    if content_len > MAX_REQUEST_BODY_BYTES:
                        await self._send_json(
                            writer,
                            {"error": f"请求体超出限制 ({MAX_REQUEST_BODY_BYTES} bytes)"},
                            status=413,
                            keep_alive=False,
                        )
                        break
                else:
                    content_len = 0

                body_bytes = await reader.readexactly(content_len) if content_len > 0 else b""

                keep_alive = headers.get("connection", "").lower() != "close"
                await self._dispatch_request(
                    method, raw_target, headers, body_bytes, writer, keep_alive, reader=reader
                )
                if not keep_alive:
                    break
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            traceback.print_exc(file=sys.stderr)
        finally:
            self._http_writers.discard(writer)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _send_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        body: bytes,
        *,
        content_type: str = "application/json; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
        keep_alive: bool = True,
        head_only: bool = False,
        cors_origin: str | None = None,
    ) -> None:
        reason = _HTTP_STATUS_TEXT.get(status, "OK")
        hdrs = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            f"Connection: {'keep-alive' if keep_alive else 'close'}",
        ]
        if cors_origin:
            hdrs.extend(
                [
                    f"Access-Control-Allow-Origin: {cors_origin}",
                    "Access-Control-Allow-Methods: GET, POST, PUT, DELETE, OPTIONS",
                    "Access-Control-Allow-Headers: Content-Type, Range",
                    "Vary: Origin",
                ]
            )
        if extra_headers:
            for k, v in extra_headers.items():
                hdrs.append(f"{k}: {v}")
        hdrs.append("\r\n")
        writer.write("\r\n".join(hdrs).encode("latin-1"))
        if not head_only and body:
            writer.write(body)
        await writer.drain()

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        payload: Any,
        *,
        status: int = 200,
        keep_alive: bool = True,
        cors_origin: str | None = None,
    ) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        await self._send_response(
            writer,
            status,
            raw,
            keep_alive=keep_alive,
            cors_origin=cors_origin,
        )

    async def _stream_file_with_range(
        self,
        writer: asyncio.StreamWriter,
        file_path: str,
        headers: dict[str, str],
        *,
        keep_alive: bool = True,
        head_only: bool = False,
        cache_control: str = "public, max-age=86400",
        cors_origin: str | None = None,
    ) -> None:
        if not file_path or not os.path.isfile(file_path):
            await self._send_json(
                writer,
                {"error": "文件不存在"},
                status=404,
                keep_alive=keep_alive,
                cors_origin=cors_origin,
            )
            return

        file_size = os.path.getsize(file_path)
        ctype = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
        range_hdr = headers.get("range", "")

        start = 0
        end = max(0, file_size - 1)
        status = 200
        extra_hdrs = {
            "Accept-Ranges": "bytes",
            "Cache-Control": cache_control,
        }

        if range_hdr and file_size > 0:
            m = _RANGE_RE.match(range_hdr.strip())
            if m:
                s_str, e_str = m.group(1), m.group(2)
                if s_str == "" and e_str != "":
                    suffix = int(e_str)
                    start = max(0, file_size - suffix)
                    end = file_size - 1
                else:
                    start = int(s_str) if s_str else 0
                    end = int(e_str) if e_str else (file_size - 1)
                if start >= file_size or start > end:
                    extra_hdrs["Content-Range"] = f"bytes */{file_size}"
                    await self._send_response(
                        writer,
                        416,
                        b"",
                        content_type=ctype,
                        extra_headers=extra_hdrs,
                        keep_alive=keep_alive,
                        cors_origin=cors_origin,
                    )
                    return
                end = min(end, file_size - 1)
                status = 206
                extra_hdrs["Content-Range"] = f"bytes {start}-{end}/{file_size}"

        length = (end - start + 1) if file_size > 0 else 0
        reason = _HTTP_STATUS_TEXT.get(status, "OK")
        resp_lines = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Type: {ctype}",
            f"Content-Length: {length}",
            f"Connection: {'keep-alive' if keep_alive else 'close'}",
        ]
        if cors_origin:
            resp_lines.append(f"Access-Control-Allow-Origin: {cors_origin}")
            resp_lines.append("Vary: Origin")
        for k, v in extra_hdrs.items():
            resp_lines.append(f"{k}: {v}")
        resp_lines.append("\r\n")
        writer.write("\r\n".join(resp_lines).encode("latin-1"))

        if not head_only and length > 0:
            chunk_size = 256 * 1024
            with open(file_path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(chunk_size, remaining))
                    if not chunk:
                        break
                    writer.write(chunk)
                    remaining -= len(chunk)
                    await writer.drain()
        else:
            await writer.drain()

    async def _dispatch_request(
        self,
        method: str,
        raw_target: str,
        headers: dict[str, str],
        body_bytes: bytes,
        writer: asyncio.StreamWriter,
        keep_alive: bool,
        *,
        reader: asyncio.StreamReader | None = None,
    ) -> None:
        origin = headers.get("origin", "").strip()
        cors_origin: str | None = None
        if origin:
            if not _is_allowed_origin(origin):
                await self._send_json(
                    writer,
                    {"error": "不允许的跨域来源"},
                    status=403,
                    keep_alive=keep_alive,
                )
                return
            cors_origin = origin

        if method == "OPTIONS":
            await self._send_response(
                writer,
                204,
                b"",
                keep_alive=keep_alive,
                cors_origin=cors_origin,
            )
            return

        parsed = urlparse(raw_target)
        path = unquote(parsed.path)
        qs = parse_qs(parsed.query)

        try:
            # ---------------- API 路由 ----------------
            if path.startswith("/api/"):
                ctx = RequestContext(
                    server=self,
                    method=method,
                    path=path,
                    qs=qs,
                    headers=headers,
                    body_bytes=body_bytes,
                    writer=writer,
                    keep_alive=keep_alive,
                    cors_origin=cors_origin,
                    reader=reader,
                )
                handled = await dispatch_api_request(ctx)
                if not handled:
                    await self._send_json(
                        writer,
                        {"error": f"未知 API 路径: {path}"},
                        status=404,
                        keep_alive=keep_alive,
                        cors_origin=cors_origin,
                    )
                return

            # ---------------- 前端静态资源托管 (ui/dist) ----------------
            rel = path.lstrip("/") or "index.html"
            candidate = os.path.abspath(os.path.join(self.ui_dist_dir, rel))
            if not candidate.startswith(self.ui_dist_dir) or not os.path.isfile(candidate):
                candidate = os.path.join(self.ui_dist_dir, "index.html")
            if os.path.isfile(candidate):
                cache_ctrl = "no-cache" if candidate.endswith("index.html") else "public, max-age=31536000"
                await self._stream_file_with_range(
                    writer,
                    candidate,
                    headers,
                    keep_alive=keep_alive,
                    head_only=(method == "HEAD"),
                    cache_control=cache_ctrl,
                    cors_origin=cors_origin,
                )
            else:
                await self._send_response(
                    writer,
                    200,
                    b"<!doctype html><html><body style='background:#191919;color:#eee;font-family:Segoe UI'>PhanesDB Core API Running. UI dist not built yet.</body></html>",
                    content_type="text/html; charset=utf-8",
                    keep_alive=keep_alive,
                    cors_origin=cors_origin,
                )
        except json.JSONDecodeError as ex:
            await self._send_json(
                writer,
                {"error": f"无效的 JSON 请求体: {ex}"},
                status=400,
                keep_alive=keep_alive,
                cors_origin=cors_origin,
            )
        except (KeyError, FileNotFoundError) as ex:
            await self._send_json(
                writer,
                {"error": str(ex)},
                status=404,
                keep_alive=keep_alive,
                cors_origin=cors_origin,
            )
        except Exception as ex:
            traceback.print_exc(file=sys.stderr)
            await self._send_json(
                writer,
                {"error": str(ex)},
                status=500,
                keep_alive=keep_alive,
                cors_origin=cors_origin,
            )

    def _handle_system_open(self, action: str, target: str) -> None:
        if action == "url" and target.startswith(("http://", "https://")):
            webbrowser.open(target)
            return
        if action == "plugins_dir":
            os.startfile(self.plugin_manager.plugins_root)
            return
        if action == "select_file" and target:
            abs_p = os.path.normpath(os.path.abspath(target))
            if not os.path.exists(abs_p):
                raise FileNotFoundError(f"本地路径不存在: {abs_p}")
            _select_in_explorer_windows(abs_p)
            return
        if action == "folder" and target:
            abs_p = os.path.normpath(os.path.abspath(target))
            if not os.path.isdir(abs_p):
                raise FileNotFoundError(f"本地目录不存在: {abs_p}")
            os.startfile(abs_p)
            return
