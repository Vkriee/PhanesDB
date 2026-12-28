import asyncio
from contextlib import asynccontextmanager
import importlib.util
import random
import time

import httpx

from . import settings
from ._log import logger
from ._ratelimit_client import get_remote_ratelimit_client


class IncompleteDownloadError(httpx.StreamError):
    """流式下载不完整或空响应异常"""


_RETRYABLE_EXCEPTIONS = (
    httpx.TimeoutException,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
    httpx.ProxyError,
    httpx.PoolTimeout,
    httpx.NetworkError,
    IncompleteDownloadError,
)


def _has_h2() -> bool:
    return importlib.util.find_spec("h2") is not None


class Slot:
    """按域名隔离的并发控制与速率限制槽（支持单域名策略覆盖）"""

    def __init__(
        self,
        hostname: str,
        *,
        concurrency_override: int | None = None,
        delay_override: float | None = None,
        delay_range: tuple[float, float] | None = None,
    ):
        self.hostname = hostname
        self._concurrency_override = concurrency_override
        self._delay_override = delay_override
        self._delay_range = delay_range
        self._active: int = 0
        self._waiting: int = 0
        self._cond = asyncio.Condition()
        self._delay_lock = asyncio.Lock()
        self.lastseen: float = 0.0
        self._backoff_until: float = 0.0

        if self.concurrency <= 0:
            logger.fatal("Slot", "init", "concurrency_per_host 必须大于 0")

    def set_backoff(self, seconds: float) -> None:
        """为当前域名设置限流冷却时间（如收到 429 时），并同步通知父进程跨子进程广播"""
        if seconds <= 0:
            return
        until = time.monotonic() + seconds
        if until > self._backoff_until:
            self._backoff_until = until
        remote = get_remote_ratelimit_client()
        if remote is not None:
            remote.report_backoff_soon(self.hostname, seconds)

    async def release_remote_lease(self, lease_id: str | None) -> None:
        if not lease_id:
            return
        remote = get_remote_ratelimit_client()
        if remote is not None:
            await remote.release(self.hostname, lease_id)

    async def wait_for_turn(self) -> str | None:
        remote = get_remote_ratelimit_client()
        if remote is not None:
            delay_val = self.download_delay()
            while True:
                res = await remote.acquire(
                    self.hostname,
                    delay=delay_val,
                    concurrency=self.concurrency,
                )
                if res is None:
                    break  # 协调器不可达时自动降级回本地 Slot
                if res.get("granted"):
                    self.lastseen = time.monotonic()
                    lid = res.get("lease_id")
                    return str(lid) if lid else None
                wait_sec = max(0.05, float(res.get("wait_sec") or 0.15))
                await asyncio.sleep(wait_sec)

        now = time.monotonic()
        # 优先检查域名级限流冷却
        if self._backoff_until > now:
            await asyncio.sleep(self._backoff_until - now)

        has_delay = self._delay_range is not None or self.delay > 0
        if not has_delay:
            self.lastseen = time.monotonic()
            return None

        async with self._delay_lock:
            now = time.monotonic()
            if self._backoff_until > now:
                await asyncio.sleep(self._backoff_until - now)
                now = time.monotonic()
            if self.lastseen > 0:
                penalty = self.lastseen + self.download_delay() - now
                if penalty > 0:
                    await asyncio.sleep(penalty)
            self.lastseen = time.monotonic()
            logger.debug("Downloader", "wait_for_turn", f"{self.hostname} lastseen:{self.lastseen:.3f}")
        return None

    @asynccontextmanager
    async def acquire(self):
        """基于 Condition 的并发控制，异常或取消时必然释放，杜绝死锁与轮询空转"""
        async with self._cond:
            self._waiting += 1
            try:
                await self._cond.wait_for(lambda: self._active < max(1, self.concurrency))
                self._active += 1
            finally:
                self._waiting -= 1
        try:
            yield
        finally:
            async with self._cond:
                self._active -= 1
                self._cond.notify()

    # 兼容旧方法名
    with_open = acquire

    def is_idle(self, idle_seconds: float = 60.0) -> bool:
        if self._active == 0 and self._waiting == 0 and self.lastseen > 0:
            return (time.monotonic() - self.lastseen) > idle_seconds
        return False

    def download_delay(self) -> float:
        if self._delay_range is not None:
            lo, hi = self._delay_range
            lo_f = max(0.0, float(lo))
            hi_f = max(lo_f, float(hi))
            return random.uniform(lo_f, hi_f)
        delay = self.delay
        if delay <= 0:
            return 0.0
        if self.randomize_delay:
            return random.uniform(0.5 * delay, 1.5 * delay)
        return float(delay)

    @property
    def concurrency(self) -> int:
        if self._concurrency_override is not None:
            return max(1, int(self._concurrency_override))
        return settings.concurrency_per_host

    @property
    def delay(self) -> float:
        if self._delay_override is not None:
            return max(0.0, float(self._delay_override))
        return settings.delay

    @property
    def randomize_delay(self) -> bool:
        return settings.randomize_delay
