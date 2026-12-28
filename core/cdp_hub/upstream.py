"""CDP Hub 上游长连接与多租约会话隔离 (core/cdp_hub/upstream.py)。

@role: core.cdp_hub.upstream

职责：
- 维护单条上游 Chrome Browser 级 WebSocket 连接的 JSON-RPC `id` 重写与多路复用；
- 按 `ClientLease` 追踪 `owned_sessions` 与 `created_targets`，隔离 `sessionId` 级事件分发；
- 客户端异常断连/退出时自动执行 `Target.detachFromTarget` 与仅限本租约创建页签的 `Target.closeTarget`，
  同时保持上游 Chrome 连接持续保活。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import time
import uuid
from typing import Any, Callable

from websockets.asyncio.client import ClientConnection


class CDPRemoteError(RuntimeError):
    """上游 Chrome 返回的标准 CDP JSON-RPC 错误，保留原始 error 载荷以便原样透传给下游。"""

    def __init__(self, error: dict[str, Any] | str):
        if isinstance(error, dict):
            self.error: dict[str, Any] = dict(error)
            msg = str(error.get("message") or error)
        else:
            self.error = {"code": -32000, "message": str(error)}
            msg = str(error)
        super().__init__(msg)


@dataclass
class ClientLease:
    """单个下游消费者（进程内调用或子进程 WS 客户端）在某上游连接上的隔离租约。"""

    client_label: str
    lease_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    started_at: float = field(default_factory=time.time)
    owned_sessions: set[str] = field(default_factory=set)
    created_targets: set[str] = field(default_factory=set)
    on_event: Callable[[dict[str, Any]], None] | None = None
    on_upstream_closed: Callable[[str], None] | None = None
    closed: bool = False


class InProcessCDPLease:
    """供主进程内调用方（Cookie 同步、收藏夹同步等）使用的异步上下文租约。"""

    def __init__(
        self,
        upstream: "UpstreamConnection",
        lease: ClientLease,
        *,
        reused: bool,
        on_released: Callable[[], None] | None = None,
    ):
        self._upstream = upstream
        self._lease = lease
        self._reused = reused
        self._on_released = on_released
        self._released = False

    @property
    def ws_url(self) -> str:
        return self._upstream.ws_url

    @property
    def addr(self) -> str:
        return self._upstream.addr

    @property
    def reused(self) -> bool:
        return self._reused

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = 30.0,
    ) -> dict[str, Any]:
        eff_timeout = 30.0 if timeout is None else float(timeout)
        return await self._upstream.send_for_lease(
            self._lease,
            method,
            params,
            session_id=session_id,
            timeout=eff_timeout,
        )

    async def close(self) -> None:
        if self._released:
            return
        self._released = True
        try:
            await self._upstream.release_lease(self._lease)
        finally:
            if self._on_released is not None:
                try:
                    self._on_released()
                except Exception:
                    pass

    async def __aenter__(self) -> "InProcessCDPLease":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()


class UpstreamConnection:
    """管理单条上游 Chrome 浏览器级 CDP WebSocket 的多路复用器。"""

    def __init__(
        self,
        *,
        bucket_key: tuple[str, str],
        addr: str,
        ws_url: str,
        ws: ClientConnection,
        on_closed: Callable[["UpstreamConnection"], None] | None = None,
    ):
        self.bucket_key = bucket_key
        self.addr = addr
        self.ws_url = ws_url
        self._ws = ws
        self._on_closed = on_closed
        now = time.time()
        self.connected_at = now
        self.last_used_at = now

        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._leases: dict[str, ClientLease] = {}
        self._session_owners: dict[str, ClientLease] = {}
        self._closed = False
        self._closing = False
        self._cleanup_tasks: set[asyncio.Task[Any]] = set()
        self._reader_task = asyncio.create_task(self._reader_loop())

    @property
    def is_alive(self) -> bool:
        return not self._closed and not self._closing and not self._reader_task.done()

    @property
    def active_lease_count(self) -> int:
        return len(self._leases)

    def snapshot_info(self) -> dict[str, Any]:
        clients: list[dict[str, Any]] = []
        for lease in list(self._leases.values()):
            if lease.closed:
                continue
            clients.append(
                {
                    "client": lease.client_label,
                    "started_at": round(lease.started_at, 3),
                    "tabs_count": len(lease.created_targets),
                    "sessions_count": len(lease.owned_sessions),
                }
            )
        return {
            "addr": self.addr,
            "connected_at": round(self.connected_at, 3),
            "last_used_at": round(self.last_used_at, 3),
            "active_clients": clients,
        }

    def register_lease(self, lease: ClientLease) -> None:
        if self._closed or self._closing:
            raise ConnectionError("上游 CDP 连接已关闭")
        self._leases[lease.lease_id] = lease

    def _spawn_cleanup(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    async def send_for_lease(
        self,
        lease: ClientLease | None,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        if self._closed:
            raise ConnectionError("上游 CDP 连接已关闭")
        if lease is not None and lease.closed:
            raise ConnectionError("CDP 客户端租约已关闭")

        self._next_id += 1
        uid = self._next_id
        payload: dict[str, Any] = {"id": uid, "method": method}
        if params:
            payload["params"] = params
        if session_id:
            payload["sessionId"] = session_id

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[uid] = fut
        try:
            await self._ws.send(json.dumps(payload, separators=(",", ":")))
            result = await asyncio.wait_for(fut, timeout=timeout)
        except Exception:
            self._pending.pop(uid, None)
            raise

        self.last_used_at = time.time()
        if lease is not None:
            self._track_lease_mutation(lease, method, params, result)
        return result

    def _track_lease_mutation(
        self,
        lease: ClientLease,
        method: str,
        params: dict[str, Any] | None,
        result: dict[str, Any],
    ) -> None:
        if method == "Target.attachToTarget":
            sid = str((result or {}).get("sessionId") or "")
            if sid:
                if lease.closed:
                    self._spawn_cleanup(self._best_effort_detach(sid, timeout=2.0))
                else:
                    lease.owned_sessions.add(sid)
                    self._session_owners[sid] = lease
        elif method == "Target.detachFromTarget":
            sid = str((params or {}).get("sessionId") or "")
            if sid:
                lease.owned_sessions.discard(sid)
                if self._session_owners.get(sid) is lease:
                    self._session_owners.pop(sid, None)
        elif method == "Target.createTarget":
            tid = str((result or {}).get("targetId") or "")
            if tid:
                if lease.closed:
                    self._spawn_cleanup(self._best_effort_close_target(tid, timeout=2.0))
                else:
                    lease.created_targets.add(tid)
        elif method == "Target.closeTarget":
            tid = str((params or {}).get("targetId") or "")
            if tid:
                lease.created_targets.discard(tid)

    async def _best_effort_detach(self, session_id: str, *, timeout: float = 2.0) -> None:
        if not session_id or self._closed:
            return
        try:
            await self.send_for_lease(
                None,
                "Target.detachFromTarget",
                {"sessionId": session_id},
                timeout=timeout,
            )
        except Exception:
            pass

    async def _best_effort_close_target(self, target_id: str, *, timeout: float = 2.0) -> None:
        if not target_id or self._closed:
            return
        try:
            await self.send_for_lease(
                None,
                "Target.closeTarget",
                {"targetId": target_id},
                timeout=timeout,
            )
        except Exception:
            pass

    async def probe_alive(self, *, timeout: float = 3.0) -> bool:
        if not self.is_alive:
            return False
        try:
            await self.send_for_lease(None, "Browser.getVersion", timeout=timeout)
            return True
        except Exception:
            return False

    async def release_lease(self, lease: ClientLease, *, cleanup_timeout: float = 2.0) -> None:
        lease.closed = True
        self._leases.pop(lease.lease_id, None)

        remaining_sessions = list(lease.owned_sessions)
        remaining_targets = list(lease.created_targets)
        lease.owned_sessions.clear()
        lease.created_targets.clear()
        for sid in remaining_sessions:
            if self._session_owners.get(sid) is lease:
                self._session_owners.pop(sid, None)

        if self._closed or (not remaining_sessions and not remaining_targets):
            return

        ops = [self._best_effort_detach(sid, timeout=cleanup_timeout) for sid in remaining_sessions]
        ops.extend(self._best_effort_close_target(tid, timeout=cleanup_timeout) for tid in remaining_targets)
        try:
            await asyncio.wait_for(asyncio.gather(*ops, return_exceptions=True), timeout=cleanup_timeout + 0.5)
        except Exception:
            pass

    async def _reader_loop(self) -> None:
        try:
            async for raw in self._ws:
                if not isinstance(raw, (str, bytes)):
                    continue
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue

                self.last_used_at = time.time()
                if "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut is not None and not fut.done():
                        if "error" in msg:
                            fut.set_exception(CDPRemoteError(msg["error"]))
                        else:
                            fut.set_result(msg.get("result") or {})
                    continue

                method = str(msg.get("method") or "")
                sid = msg.get("sessionId")
                if method == "Target.detachedFromTarget":
                    detached_sid = str((msg.get("params") or {}).get("sessionId") or "")
                    owner = self._session_owners.pop(detached_sid, None) if detached_sid else None
                    if owner is not None:
                        owner.owned_sessions.discard(detached_sid)
                    target_lease = self._session_owners.get(sid) if isinstance(sid, str) and sid else owner
                    if target_lease is not None and not target_lease.closed and target_lease.on_event is not None:
                        try:
                            target_lease.on_event(msg)
                        except Exception:
                            pass
                    continue

                if isinstance(sid, str) and sid:
                    owner = self._session_owners.get(sid)
                    if owner is not None and not owner.closed and owner.on_event is not None:
                        try:
                            owner.on_event(msg)
                        except Exception:
                            pass
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        finally:
            self._finalize_closed("upstream_disconnected")

    def _finalize_closed(self, reason: str) -> None:
        if self._closed:
            return
        self._closed = True
        self._closing = True

        err = ConnectionError(f"上游 CDP 连接已断开 ({reason})")
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(err)
        self._pending.clear()

        leases = list(self._leases.values())
        self._leases.clear()
        self._session_owners.clear()
        for lease in leases:
            lease.closed = True
            lease.owned_sessions.clear()
            lease.created_targets.clear()
            if lease.on_upstream_closed is not None:
                try:
                    lease.on_upstream_closed(reason)
                except Exception:
                    pass

        if self._on_closed is not None:
            cb = self._on_closed
            self._on_closed = None
            try:
                cb(self)
            except Exception:
                pass

    async def close(self, *, reason: str = "closed", cleanup_timeout: float = 1.5) -> None:
        if self._closed or self._closing:
            return
        self._closing = True

        # 先尽力回收活跃租约在本连接上新建的临时页签与会话，避免强断后浏览器残留僵尸标签页
        leases = list(self._leases.values())
        sessions_to_detach: list[str] = []
        targets_to_close: list[str] = []
        for lease in leases:
            lease.closed = True
            sessions_to_detach.extend(lease.owned_sessions)
            targets_to_close.extend(lease.created_targets)
            lease.owned_sessions.clear()
            lease.created_targets.clear()
        self._session_owners.clear()

        if (sessions_to_detach or targets_to_close) and not self._reader_task.done():
            ops = [self._best_effort_detach(sid, timeout=cleanup_timeout) for sid in sessions_to_detach]
            ops.extend(self._best_effort_close_target(tid, timeout=cleanup_timeout) for tid in targets_to_close)
            try:
                await asyncio.wait_for(asyncio.gather(*ops, return_exceptions=True), timeout=cleanup_timeout + 0.3)
            except Exception:
                pass

        for task in list(self._cleanup_tasks):
            if not task.done():
                task.cancel()

        self._finalize_closed(reason)

        current = asyncio.current_task()
        if not self._reader_task.done() and self._reader_task is not current:
            self._reader_task.cancel()
            try:
                await asyncio.wait_for(self._reader_task, timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

        try:
            await asyncio.wait_for(self._ws.close(), timeout=1.5)
        except Exception:
            pass
