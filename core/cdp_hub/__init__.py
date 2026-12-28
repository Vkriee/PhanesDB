"""Core 统一浏览器 CDP 连接复用中心 (core/cdp_hub)。

职责：
- 托管单一上游 Chrome 浏览器级 CDP 长连接（按 `(addr, user_data_dir)` 分桶，严格懒建连，建连后保活）；
- 暴露带一次性 Token 鉴权的本机回环 WebSocket 多路复用代理，供各插件独立子进程共享连接；
- 提供进程内 Lease 接口供 `core/cookie_sync`、`plugins/*/collects_sync` 等轻操作复用；
- 严守 Chrome 158+ 空闲零打扰红线与本机回环直连红线（`proxy=None`）。
"""

from .client import open_cdp_connection
from .hub import (
    CDPHub,
    get_active_cdp_hub,
    normalize_cdp_addr,
    normalize_user_data_dir,
    set_active_cdp_hub,
)
from .upstream import CDPRemoteError, ClientLease, InProcessCDPLease, UpstreamConnection

__all__ = [
    "CDPHub",
    "CDPRemoteError",
    "ClientLease",
    "InProcessCDPLease",
    "UpstreamConnection",
    "get_active_cdp_hub",
    "normalize_cdp_addr",
    "normalize_user_data_dir",
    "open_cdp_connection",
    "set_active_cdp_hub",
]
