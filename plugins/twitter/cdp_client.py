from __future__ import annotations
import asyncio
import json
import os
import re
from typing import Any, Callable
from websockets.asyncio.client import ClientConnection
import config
from core.cdp_hub import open_cdp_connection
from core.creeper import logger

class CDPError(RuntimeError):
    """Chrome DevTools Protocol 调用返回错误"""


_EVENT_EMITTER: Callable[[str, dict[str, Any]], None] | None = None


def set_event_emitter(fn: Callable[[str, dict[str, Any]], None] | None) -> None:
    global _EVENT_EMITTER
    _EVENT_EMITTER = fn


def _emit(event_type: str, payload: dict[str, Any]) -> None:
    if _EVENT_EMITTER is not None:
        try:
            _EVENT_EMITTER(event_type, payload)
        except Exception:
            pass


class CDPClient:
    """
    轻量纯异步 CDP 客户端（优先经 Core CDP Hub 复用单一上游连接）：
    - 零线程切换、零轮询延迟
    - 原生支持 Chrome 136~158+ 的 chrome://inspect/#remote-debugging 与传统调试端口
    - 跨插件复用主后端保活连接（免重复授权），独立脚本模式下自动回退直连
    """

    def __init__(self, ws: ClientConnection, ws_url: str = ""):
        self._ws = ws
        self._ws_url = ws_url
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._session_handlers: dict[str, Callable[[str, dict], None]] = {}
        self._closed = False
        self._reader_task = asyncio.create_task(self._reader_loop())

    @classmethod
    async def connect(cls, addr: str, open_timeout: float = 60.0) -> "CDPClient":
        udir = str(getattr(config, "chrome_user_path", "") or "")
        using_hub = bool(
            os.environ.get("PHANES_CDP_HUB_URL", "").strip()
            and os.environ.get("PHANES_CDP_HUB_TOKEN", "").strip()
        )
        if not using_hub:
            logger.info(
                "Chrome",
                "connect",
                f"正在连接浏览器 CDP ({addr})，首次连接若弹出远程调试授权提示请点击【允许】...",
            )
        try:
            ws, ws_url, reused = await open_cdp_connection(
                addr,
                user_data_dir=udir,
                open_timeout=open_timeout,
            )
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            _emit(
                "auth_error",
                {
                    "kind": "browser",
                    "reason": "cdp_connect_failed",
                    "message": f"无法连接 Chrome 调试浏览器 ({type(ex).__name__})",
                },
            )
            raise
        if reused:
            logger.info("Chrome", "connect", f"已复用核心浏览器连接 ({addr})，免重复授权")
        return cls(ws, ws_url=ws_url)

    @property
    def ws_url(self) -> str:
        return self._ws_url

    @property
    def is_closed(self) -> bool:
        return self._closed

    def register_session(self, session_id: str, handler: Callable[[str, dict], None]) -> None:
        self._session_handlers[session_id] = handler

    def unregister_session(self, session_id: str) -> None:
        self._session_handlers.pop(session_id, None)

    async def send(
        self,
        method: str,
        params: dict | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 30.0,
    ) -> dict:
        if self._closed:
            raise ConnectionError("CDP 连接已关闭")

        self._next_id += 1
        cmd_id = self._next_id
        payload: dict[str, Any] = {"id": cmd_id, "method": method}
        if params:
            payload["params"] = params
        if session_id:
            payload["sessionId"] = session_id

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending[cmd_id] = fut
        try:
            await self._ws.send(json.dumps(payload, separators=(",", ":")))
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(cmd_id, None)

    async def _reader_loop(self) -> None:
        was_cancelled = False
        try:
            async for raw in self._ws:
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue

                if "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut is not None and not fut.done():
                        if "error" in msg:
                            err = msg["error"]
                            fut.set_exception(CDPError(f"{err.get('code')}: {err.get('message')}"))
                        else:
                            fut.set_result(msg.get("result") or {})
                elif "method" in msg:
                    sid = msg.get("sessionId")
                    if sid:
                        handler = self._session_handlers.get(sid)
                        if handler is not None:
                            try:
                                handler(msg["method"], msg.get("params") or {})
                            except Exception as ex:
                                logger.debug("CDP", "event", f"事件处理异常: {ex}")
        except asyncio.CancelledError:
            was_cancelled = True
        except Exception as ex:
            if not self._closed:
                logger.warning("CDP", "reader", f"CDP 连接中断: <{ex.__class__.__name__}:{ex}>")
        finally:
            unexpected_disconnect = not self._closed and not was_cancelled
            self._closed = True
            if unexpected_disconnect:
                _emit(
                    "auth_error",
                    {
                        "kind": "browser",
                        "reason": "cdp_disconnected",
                        "message": "Twitter 调试浏览器 CDP WebSocket 已断开",
                    },
                )
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(ConnectionError("CDP WebSocket 已断开"))
            self._pending.clear()

    async def aclose(self) -> None:
        self._closed = True
        self._session_handlers.clear()
        if not self._reader_task.done():
            self._reader_task.cancel()
        try:
            await self._ws.close()
        except Exception:
            pass
        try:
            await self._reader_task
        except Exception:
            pass


class _TabHandle:
    """内部标签页句柄（包含 target_id 与 flattened session_id）"""

    def __init__(self, target_id: str, session_id: str):
        self.target_id = target_id
        self.session_id = session_id


_USER_BY_SCREEN_NAME_RE = re.compile(
    r"https://(?:api\.)?(?:x|twitter)\.com/(?:i/api/)?graphql/[^/]+/(?:UserByScreenName|userByScreenName\w*)",
    re.IGNORECASE,
)


