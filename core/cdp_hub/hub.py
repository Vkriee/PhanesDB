"""Core 统一浏览器 CDP Hub 服务端与进程内注册器 (core/cdp_hub/hub.py)。

@role: core.cdp_hub.hub

职责：
- 在 127.0.0.1 随机空闲端口托管本机回环 WS 多路复用代理（`X-Phanes-Token` 鉴权）；
- 严守 Chrome 158+ 空闲零打扰红线：`start()` 与 `get_status_snapshot()` 零出站握手；
- 按 `(addr, user_data_dir)` 分桶管理上游 Chrome 长连接，单飞锁防并发重复弹窗；
- 连接一旦建立持续保活，直到用户手动 `disconnect()`、应用退出或 Chrome 自身断连。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hmac
from http import HTTPStatus
import json
import os
import re
import secrets
import time
from typing import Any, AsyncIterator, Awaitable, Callable

from websockets.asyncio.client import ClientConnection, connect as ws_connect
from websockets.asyncio.server import Server, ServerConnection, serve as ws_serve
from websockets.http11 import Request, Response

from ..chrome_profiles import invalidate_profile_cache
from ..cookie_sync.cdp import resolve_browser_ws_url_sync
from .upstream import CDPRemoteError, ClientLease, InProcessCDPLease, UpstreamConnection

_ACTIVE_HUB: "CDPHub | None" = None
_HUB_CONNECT_METHOD = "PhanesHub.connect"
_CLIENT_SEND_QUEUE_MAX = 4096
_CLIENT_EVENT_BACKPRESSURE_WATERMARK = 2048


def get_active_cdp_hub() -> "CDPHub | None":
    return _ACTIVE_HUB


def set_active_cdp_hub(hub: "CDPHub | None") -> None:
    global _ACTIVE_HUB
    _ACTIVE_HUB = hub


def normalize_cdp_addr(addr: str = "127.0.0.1:9222") -> str:
    raw = str(addr or "").strip() or "127.0.0.1:9222"
    if raw.startswith(("ws://", "wss://")):
        return raw
    clean = re.sub(r"^https?://", "", raw).rstrip("/")
    clean = clean.replace("localhost", "127.0.0.1")
    host, _, port_str = clean.partition(":")
    if not port_str:
        port_str = "9222"
        clean = f"{host}:{port_str}"
    return clean


def normalize_user_data_dir(user_data_dir: str = "") -> str:
    raw = str(user_data_dir or "").strip()
    if not raw:
        return ""
    return os.path.normcase(os.path.abspath(raw))


async def _default_upstream_connector(ws_url: str, open_timeout: float) -> ClientConnection:
    return await ws_connect(
        ws_url,
        max_size=None,
        max_queue=1024,
        open_timeout=open_timeout,
        ping_interval=None,
        proxy=None,
    )


class CDPHub:
    """主进程统一托管的浏览器 CDP 连接复用中心。"""

    def __init__(
        self,
        *,
        on_status_changed: Callable[[dict[str, Any]], None] | None = None,
        ws_url_resolver: Callable[[str, str], str] | None = None,
        upstream_connector: Callable[[str, float], Awaitable[ClientConnection]] | None = None,
        idle_probe_sec: float = 15.0,
    ):
        self._on_status_changed = on_status_changed
        self._ws_url_resolver = ws_url_resolver or resolve_browser_ws_url_sync
        self._upstream_connector = upstream_connector or _default_upstream_connector
        self._idle_probe_sec = max(0.0, float(idle_probe_sec))

        self.host = "127.0.0.1"
        self.port = 0
        self.token = secrets.token_urlsafe(32)

        self._server: Server | None = None
        self._ws_clients: set[ServerConnection] = set()
        self._upstreams: dict[tuple[str, str], UpstreamConnection] = {}
        self._connect_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._stopped = False

    @property
    def ws_url(self) -> str:
        if self.port <= 0:
            return ""
        return f"ws://{self.host}:{self.port}/cdp"

    def _emit_status_changed(self) -> None:
        cb = self._on_status_changed
        if cb is None:
            return
        try:
            cb(self.get_status_snapshot())
        except Exception:
            pass

    def get_status_snapshot(self) -> dict[str, Any]:
        """纯内存只读状态快照（严禁触发任何 Chrome 9222 探测或握手）。"""
        connections: list[dict[str, Any]] = []
        active_clients_count = 0
        for upstream in list(self._upstreams.values()):
            if not upstream.is_alive:
                continue
            info = upstream.snapshot_info()
            active_clients_count += len(info["active_clients"])
            connections.append(info)
        connections.sort(key=lambda item: item["connected_at"])
        return {
            "connected": len(connections) > 0,
            "connection_count": len(connections),
            "active_clients_count": active_clients_count,
            "connections": connections,
        }

    def _auth_process_request(self, connection: ServerConnection, request: Request) -> Response | None:
        if self._stopped:
            return connection.respond(HTTPStatus.SERVICE_UNAVAILABLE, "CDP Hub stopping\n")
        provided = str(request.headers.get("X-Phanes-Token") or "")
        if not provided or not hmac.compare_digest(provided, self.token):
            return connection.respond(HTTPStatus.FORBIDDEN, "Forbidden\n")
        return None

    async def start(self) -> None:
        if self._server is not None:
            return
        self._stopped = False
        self._server = await ws_serve(
            self._handle_ws_client,
            self.host,
            0,
            process_request=self._auth_process_request,
            max_size=None,
            max_queue=1024,
            ping_interval=None,
        )
        for sock in self._server.sockets:
            self.port = sock.getsockname()[1]
            break

    async def stop(self) -> None:
        self._stopped = True
        for ws in list(self._ws_clients):
            try:
                await asyncio.wait_for(ws.close(1001, "hub_shutdown"), timeout=1.0)
            except Exception:
                pass
        self._ws_clients.clear()

        await self.disconnect(notify=False)

        if self._server is not None:
            srv = self._server
            self._server = None
            try:
                srv.close()
                await asyncio.wait_for(srv.wait_closed(), timeout=2.0)
            except Exception:
                pass
        self.port = 0

    def _get_connect_lock(self, bucket_key: tuple[str, str]) -> asyncio.Lock:
        lock = self._connect_locks.get(bucket_key)
        if lock is None:
            lock = asyncio.Lock()
            self._connect_locks[bucket_key] = lock
        return lock

    def _on_upstream_closed(self, upstream: UpstreamConnection) -> None:
        removed = False
        if self._upstreams.get(upstream.bucket_key) is upstream:
            self._upstreams.pop(upstream.bucket_key, None)
            removed = True
        invalidate_profile_cache(upstream.ws_url)
        if removed:
            self._emit_status_changed()

    def _find_connected_upstream(
        self,
        norm_addr: str,
        norm_dir: str,
    ) -> UpstreamConnection | None:
        exact = self._upstreams.get((norm_addr, norm_dir))
        if exact is not None and exact.is_alive:
            return exact
        # 同一 127.0.0.1:<port> 仅可能对应同一个运行中 Chrome 实例；
        # 若任一方未填 user_data_dir，允许按相同调试地址复用已保活上游，避免重复授权弹窗
        for (u_addr, u_dir), upstream in list(self._upstreams.items()):
            if u_addr == norm_addr and upstream.is_alive and (not norm_dir or not u_dir):
                return upstream
        return None

    def has_connected_upstream(
        self,
        addr: str = "127.0.0.1:9222",
        user_data_dir: str = "",
    ) -> bool:
        """纯内存判断目标调试浏览器当前是否已连接且保活（严禁触发任何出站探测或握手）。"""
        if self._stopped:
            return False
        norm_addr = normalize_cdp_addr(addr)
        norm_dir = normalize_user_data_dir(user_data_dir)
        return self._find_connected_upstream(norm_addr, norm_dir) is not None

    async def acquire_upstream(
        self,
        addr: str = "127.0.0.1:9222",
        user_data_dir: str = "",
        *,
        open_timeout: float = 60.0,
    ) -> tuple[UpstreamConnection, bool]:
        """按 `(addr, user_data_dir)` 单飞懒建连或复用已有保活上游连接。"""
        if self._stopped:
            raise ConnectionError("CDP Hub 正在关闭")

        norm_addr = normalize_cdp_addr(addr)
        norm_dir = normalize_user_data_dir(user_data_dir)
        bucket_key = (norm_addr, norm_dir)
        lock = self._get_connect_lock(bucket_key)

        async with lock:
            if self._stopped:
                raise ConnectionError("CDP Hub 正在关闭")

            existing = self._find_connected_upstream(norm_addr, norm_dir)
            if existing is not None and existing.is_alive:
                idle_sec = time.time() - existing.last_used_at
                if existing.active_lease_count == 0 and idle_sec >= self._idle_probe_sec:
                    alive = await existing.probe_alive(timeout=3.0)
                    if alive:
                        return existing, True
                    await existing.close(reason="stale_probe_failed")
                else:
                    return existing, True

            if norm_addr.startswith(("ws://", "wss://")):
                ws_url = norm_addr
            else:
                ws_url = await asyncio.to_thread(self._ws_url_resolver, norm_addr, user_data_dir)

            ws = await self._upstream_connector(ws_url, float(open_timeout))
            upstream = UpstreamConnection(
                bucket_key=bucket_key,
                addr=norm_addr,
                ws_url=ws_url,
                ws=ws,
                on_closed=self._on_upstream_closed,
            )
            self._upstreams[bucket_key] = upstream
            self._emit_status_changed()
            return upstream, False

    @asynccontextmanager
    async def open_existing_lease(
        self,
        addr: str = "127.0.0.1:9222",
        user_data_dir: str = "",
        *,
        client_label: str = "inproc",
    ) -> AsyncIterator[InProcessCDPLease]:
        """仅借用已保活的上游连接，绝不触发新 Chrome 建连（未连接或探活失效直接抛 ConnectionError）。"""
        if self._stopped:
            raise ConnectionError("CDP Hub 正在关闭")
        norm_addr = normalize_cdp_addr(addr)
        norm_dir = normalize_user_data_dir(user_data_dir)
        existing = self._find_connected_upstream(norm_addr, norm_dir)
        if existing is None or not existing.is_alive:
            raise ConnectionError("CDP Hub 当前未连接浏览器")

        idle_sec = time.time() - existing.last_used_at
        if existing.active_lease_count == 0 and idle_sec >= self._idle_probe_sec:
            alive = await existing.probe_alive(timeout=3.0)
            if not alive:
                await existing.close(reason="stale_probe_failed")
                raise ConnectionError("上游浏览器连接已失效")

        lease = ClientLease(client_label=client_label)
        existing.register_lease(lease)
        self._emit_status_changed()
        handle = InProcessCDPLease(
            existing,
            lease,
            reused=True,
            on_released=self._emit_status_changed,
        )
        try:
            yield handle
        finally:
            await handle.close()

    @asynccontextmanager
    async def open_lease(
        self,
        addr: str = "127.0.0.1:9222",
        user_data_dir: str = "",
        *,
        client_label: str = "inproc",
        open_timeout: float = 45.0,
    ) -> AsyncIterator[InProcessCDPLease]:
        upstream, reused = await self.acquire_upstream(
            addr,
            user_data_dir,
            open_timeout=open_timeout,
        )
        lease = ClientLease(client_label=client_label)
        upstream.register_lease(lease)
        self._emit_status_changed()
        handle = InProcessCDPLease(
            upstream,
            lease,
            reused=reused,
            on_released=self._emit_status_changed,
        )
        try:
            yield handle
        finally:
            await handle.close()

    async def disconnect(self, addr: str | None = None, *, notify: bool = True) -> int:
        """手动断开指定地址或全部上游 Chrome 连接，并清理活跃租约残留标签页。"""
        target_norm = normalize_cdp_addr(addr) if addr and str(addr).strip() else None
        targets: list[UpstreamConnection] = []
        for key, upstream in list(self._upstreams.items()):
            if target_norm is None or key[0] == target_norm:
                targets.append(upstream)

        if not targets:
            if notify:
                self._emit_status_changed()
            return 0

        for upstream in targets:
            if self._upstreams.get(upstream.bucket_key) is upstream:
                self._upstreams.pop(upstream.bucket_key, None)

        await asyncio.gather(
            *(u.close(reason="manual_disconnect", cleanup_timeout=1.5) for u in targets),
            return_exceptions=True,
        )
        for u in targets:
            invalidate_profile_cache(u.ws_url)

        if notify:
            self._emit_status_changed()
        return len(targets)

    async def _handle_ws_client(self, ws: ServerConnection) -> None:
        self._ws_clients.add(ws)
        upstream: UpstreamConnection | None = None
        lease: ClientLease | None = None
        send_queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=_CLIENT_SEND_QUEUE_MAX)
        in_flight: set[asyncio.Task[Any]] = set()
        writer_task: asyncio.Task[Any] | None = None
        loop = asyncio.get_running_loop()

        def _enqueue_response(payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, separators=(",", ":"))
            try:
                send_queue.put_nowait(raw)
            except asyncio.QueueFull:
                loop.create_task(ws.close(4002, "slow_consumer"))

        def _enqueue_event(msg: dict[str, Any]) -> None:
            if send_queue.qsize() >= _CLIENT_EVENT_BACKPRESSURE_WATERMARK:
                loop.create_task(ws.close(4002, "slow_consumer"))
                return
            try:
                send_queue.put_nowait(json.dumps(msg, separators=(",", ":")))
            except asyncio.QueueFull:
                loop.create_task(ws.close(4002, "slow_consumer"))

        def _on_upstream_dropped(reason: str) -> None:
            code = 4001 if reason == "manual_disconnect" else 1011
            loop.create_task(ws.close(code, reason[:100]))

        async def _writer_loop() -> None:
            try:
                while True:
                    item = await send_queue.get()
                    if item is None:
                        break
                    await ws.send(item)
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        try:
            # 1. 首包必须为 PhanesHub.connect 握手
            raw_hello = await asyncio.wait_for(ws.recv(), timeout=15.0)
            hello = json.loads(raw_hello)
            if not isinstance(hello, dict) or hello.get("method") != _HUB_CONNECT_METHOD:
                await ws.send(
                    json.dumps(
                        {
                            "id": hello.get("id") if isinstance(hello, dict) else 0,
                            "error": {"code": -32600, "message": f"首包必须为 {_HUB_CONNECT_METHOD}"},
                        },
                        separators=(",", ":"),
                    )
                )
                return

            req_id = hello.get("id", 0)
            params = hello.get("params") if isinstance(hello.get("params"), dict) else {}
            addr = str(params.get("addr") or "127.0.0.1:9222")
            user_data_dir = str(params.get("user_data_dir") or "")
            client_label = str(params.get("client") or "ws_client").strip() or "ws_client"
            open_timeout = float(params.get("open_timeout") or 60.0)

            try:
                upstream, reused = await self.acquire_upstream(
                    addr,
                    user_data_dir,
                    open_timeout=open_timeout,
                )
            except Exception as exc:
                await ws.send(
                    json.dumps(
                        {
                            "id": req_id,
                            "error": {"code": -32000, "message": str(exc)},
                        },
                        separators=(",", ":"),
                    )
                )
                return

            lease = ClientLease(
                client_label=client_label,
                on_event=_enqueue_event,
                on_upstream_closed=_on_upstream_dropped,
            )
            upstream.register_lease(lease)
            writer_task = asyncio.create_task(_writer_loop())
            self._emit_status_changed()

            _enqueue_response(
                {
                    "id": req_id,
                    "result": {
                        "ws_url": upstream.ws_url,
                        "reused": reused,
                        "addr": upstream.addr,
                    },
                }
            )

            # 2. 透明转发该客户端的 CDP JSON-RPC 请求
            async def _forward_request(msg: dict[str, Any]) -> None:
                cid = msg.get("id")
                method = str(msg.get("method") or "")
                req_params = msg.get("params") if isinstance(msg.get("params"), dict) else None
                sid = msg.get("sessionId") if isinstance(msg.get("sessionId"), str) else None
                assert upstream is not None and lease is not None
                try:
                    res = await upstream.send_for_lease(
                        lease,
                        method,
                        req_params,
                        session_id=sid,
                        timeout=60.0,
                    )
                    if cid is not None:
                        _enqueue_response({"id": cid, "result": res})
                except CDPRemoteError as exc:
                    if cid is not None:
                        _enqueue_response({"id": cid, "error": exc.error})
                except Exception as exc:
                    if cid is not None:
                        _enqueue_response(
                            {
                                "id": cid,
                                "error": {"code": -32000, "message": str(exc)},
                            }
                        )

            async for raw in ws:
                if not isinstance(raw, (str, bytes)):
                    continue
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(msg, dict) or not msg.get("method"):
                    continue
                task = asyncio.create_task(_forward_request(msg))
                in_flight.add(task)
                task.add_done_callback(in_flight.discard)
        except Exception:
            pass
        finally:
            for task in list(in_flight):
                if not task.done():
                    task.cancel()
            if in_flight:
                await asyncio.gather(*in_flight, return_exceptions=True)

            if writer_task is not None:
                try:
                    send_queue.put_nowait(None)
                except asyncio.QueueFull:
                    writer_task.cancel()
                try:
                    await asyncio.wait_for(writer_task, timeout=1.0)
                except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                    writer_task.cancel()

            if upstream is not None and lease is not None:
                try:
                    await upstream.release_lease(lease)
                except Exception:
                    pass
                self._emit_status_changed()

            self._ws_clients.discard(ws)
