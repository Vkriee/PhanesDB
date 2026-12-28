"""跨子进程域名限速协调客户端（由 core/creeper/_downloader.py 按需启用）。"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import httpx


class RemoteRateLimitClient:
    """
    通过本机直连（trust_env=False 绕过系统代理）访问父进程限速协调接口：
    - 仅同步域名发车间隔、并发租约与 429 冷却，不中转任何实际下载流量
    - 网络异常时返回 None，调用方自动无缝回退至本进程内存 Slot
    """

    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._clients: dict[int, httpx.AsyncClient] = {}

    def _get_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        lid = id(loop)
        client = self._clients.get(lid)
        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                trust_env=False,
                timeout=httpx.Timeout(connect=1.5, read=2.5, write=2.0, pool=2.0),
                headers={"X-Phanes-Token": self.token},
            )
            self._clients[lid] = client
        return client

    async def acquire(
        self,
        hostname: str,
        *,
        delay: float = 0.0,
        concurrency: int = 0,
        lease_ttl: float = 120.0,
    ) -> dict[str, Any] | None:
        try:
            client = self._get_client()
            resp = await client.post(
                f"{self.base_url}/acquire",
                json={
                    "hostname": hostname,
                    "delay": float(delay or 0.0),
                    "concurrency": int(concurrency or 0),
                    "lease_ttl": float(lease_ttl or 120.0),
                },
            )
            if resp.status_code == 200:
                return resp.json()
        except Exception:
            return None
        return None

    async def release(self, hostname: str, lease_id: str | None) -> None:
        if not lease_id:
            return
        try:
            client = self._get_client()
            await client.post(
                f"{self.base_url}/release",
                json={"hostname": hostname, "lease_id": str(lease_id)},
            )
        except Exception:
            pass

    async def report_backoff(self, hostname: str, seconds: float) -> None:
        if seconds <= 0:
            return
        try:
            client = self._get_client()
            await client.post(
                f"{self.base_url}/backoff",
                json={"hostname": hostname, "seconds": float(seconds)},
            )
        except Exception:
            pass

    def report_backoff_soon(self, hostname: str, seconds: float) -> None:
        if seconds <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.report_backoff(hostname, seconds))
        except RuntimeError:
            pass


_cached_pair: tuple[str, str] | None = None
_cached_client: RemoteRateLimitClient | None = None


def get_remote_ratelimit_client() -> RemoteRateLimitClient | None:
    """按环境变量 PHANES_RATELIMIT_URL / PHANES_RATELIMIT_TOKEN 惰性获取协调客户端。"""
    global _cached_pair, _cached_client
    url = os.environ.get("PHANES_RATELIMIT_URL", "").strip()
    token = os.environ.get("PHANES_RATELIMIT_TOKEN", "").strip()
    if not url or not token:
        return None
    pair = (url, token)
    if _cached_client is None or _cached_pair != pair:
        _cached_pair = pair
        _cached_client = RemoteRateLimitClient(url, token)
    return _cached_client
