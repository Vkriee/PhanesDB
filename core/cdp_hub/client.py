"""插件子进程 CDP Hub 客户端建连辅助 (core/cdp_hub/client.py)。

@role: core.cdp_hub.client

职责：
- 优先检测 `PHANES_CDP_HUB_URL` + `PHANES_CDP_HUB_TOKEN`，通过主后端 `CDPHub` 复用上游 Chrome 连接；
- 显式传 `proxy=None` 严格绕过系统代理，遵守 127.0.0.1 回环直连红线；
- 在未注入环境变量（如独立脚本调试/离线测试）时平滑回退直连 Chrome。
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from websockets.asyncio.client import ClientConnection, connect as ws_connect

from ..cookie_sync.cdp import resolve_browser_ws_url_sync

_HUB_CONNECT_METHOD = "PhanesHub.connect"


def _default_client_label() -> str:
    pid = os.environ.get("PHANES_PLUGIN_ID", "").strip()
    iid = os.environ.get("PHANES_INSTANCE_ID", "").strip()
    if pid and iid:
        return f"plugin:{pid}:{iid}"
    if pid:
        return f"plugin:{pid}"
    return "cdp_client"


async def open_cdp_connection(
    addr: str,
    *,
    user_data_dir: str = "",
    open_timeout: float = 60.0,
    client_label: str = "",
    hub_url: str | None = None,
    hub_token: str | None = None,
) -> tuple[ClientConnection, str, bool]:
    """建立 CDP WebSocket 连接，返回 `(ws, real_upstream_ws_url, reused)`。"""
    eff_hub_url = (hub_url if hub_url is not None else os.environ.get("PHANES_CDP_HUB_URL", "")).strip()
    eff_hub_token = (hub_token if hub_token is not None else os.environ.get("PHANES_CDP_HUB_TOKEN", "")).strip()

    if eff_hub_url and eff_hub_token:
        label = (client_label or "").strip() or _default_client_label()
        ws = await ws_connect(
            eff_hub_url,
            additional_headers={"X-Phanes-Token": eff_hub_token},
            max_size=None,
            max_queue=1024,
            open_timeout=10.0,
            ping_interval=None,
            proxy=None,
        )
        try:
            hello = {
                "id": 0,
                "method": _HUB_CONNECT_METHOD,
                "params": {
                    "addr": addr,
                    "user_data_dir": user_data_dir,
                    "client": label,
                    "open_timeout": float(open_timeout),
                },
            }
            await ws.send(json.dumps(hello, separators=(",", ":")))
            raw = await asyncio.wait_for(ws.recv(), timeout=float(open_timeout) + 5.0)
            resp: dict[str, Any] = json.loads(raw)
            if "error" in resp:
                err = resp["error"]
                msg = str(err.get("message") if isinstance(err, dict) else err)
                raise ConnectionError(msg or "CDP Hub 上游建连失败")
            result = resp.get("result") or {}
            real_ws_url = str(result.get("ws_url") or "")
            reused = bool(result.get("reused"))
            return ws, real_ws_url, reused
        except Exception:
            try:
                await ws.close()
            except Exception:
                pass
            raise

    ws_url = await asyncio.to_thread(resolve_browser_ws_url_sync, addr, user_data_dir)
    ws = await ws_connect(
        ws_url,
        max_size=None,
        max_queue=1024,
        open_timeout=float(open_timeout),
        ping_interval=None,
        proxy=None,
    )
    return ws, ws_url, False
