"""跨子进程按域名限速与 429 冷却协调器 (core/ratelimit.py)。"""

from __future__ import annotations

from dataclasses import dataclass, field
import hmac
import secrets
import threading
import time
from typing import Any


@dataclass
class _CoordSlot:
    hostname: str
    lastseen: float = 0.0
    backoff_until: float = 0.0
    active_leases: dict[str, float] = field(default_factory=dict)

    def purge_expired_leases(self, now: float) -> None:
        if not self.active_leases:
            return
        expired = [lid for lid, exp in self.active_leases.items() if exp <= now]
        for lid in expired:
            self.active_leases.pop(lid, None)


class HostRateLimitCoordinator:
    """
    父进程内按域名共享的轻量级限速协调器：
    - 仅协调发车间隔、并发租约与 429 冷却时间，不代理任何实际下载流量
    - 采用非阻塞返回 `wait_sec` 模式，子进程在本地 asyncio 睡眠，绝不占满父进程连接
    - 并发租约自带 TTL 自动回收，防止子进程异常崩溃导致槽位永久泄漏
    """

    def __init__(self, token: str | None = None):
        self.token: str = token or secrets.token_urlsafe(24)
        self._lock = threading.Lock()
        self._slots: dict[str, _CoordSlot] = {}

    def verify_token(self, provided: str | None) -> bool:
        if not provided:
            return False
        return hmac.compare_digest(self.token, str(provided))

    def _get_slot(self, hostname: str) -> _CoordSlot:
        key = (hostname or "__default__").strip().lower() or "__default__"
        slot = self._slots.get(key)
        if slot is None:
            slot = _CoordSlot(hostname=key)
            self._slots[key] = slot
        return slot

    def acquire(
        self,
        hostname: str,
        *,
        delay: float = 0.0,
        concurrency: int = 0,
        lease_ttl: float = 120.0,
    ) -> dict[str, Any]:
        now = time.monotonic()
        delay_f = max(0.0, float(delay or 0.0))
        conc_i = max(0, int(concurrency or 0))
        ttl_f = max(5.0, min(float(lease_ttl or 120.0), 600.0))

        with self._lock:
            slot = self._get_slot(hostname)
            slot.purge_expired_leases(now)

            # 1. 优先服从域名级 429 冷却
            if slot.backoff_until > now:
                rem = round(slot.backoff_until - now, 3)
                return {
                    "ok": True,
                    "granted": False,
                    "wait_sec": rem,
                    "backoff_remaining": rem,
                    "lease_id": None,
                }

            # 2. 检查跨进程并发上限
            if conc_i > 0 and len(slot.active_leases) >= conc_i:
                return {
                    "ok": True,
                    "granted": False,
                    "wait_sec": 0.15,
                    "backoff_remaining": 0.0,
                    "lease_id": None,
                }

            # 3. 检查同域名最小请求间隔
            if delay_f > 0.0 and slot.lastseen > 0.0:
                penalty = slot.lastseen + delay_f - now
                if penalty > 0.001:
                    return {
                        "ok": True,
                        "granted": False,
                        "wait_sec": round(penalty, 3),
                        "backoff_remaining": 0.0,
                        "lease_id": None,
                    }

            # 放行并登记发车时间与并发租约
            slot.lastseen = now
            lease_id: str | None = None
            if conc_i > 0:
                lease_id = secrets.token_hex(8)
                slot.active_leases[lease_id] = now + ttl_f

            return {
                "ok": True,
                "granted": True,
                "wait_sec": 0.0,
                "backoff_remaining": 0.0,
                "lease_id": lease_id,
            }

    def release(self, hostname: str, lease_id: str | None) -> dict[str, Any]:
        if not lease_id:
            return {"ok": True, "released": False}
        with self._lock:
            slot = self._slots.get((hostname or "__default__").strip().lower() or "__default__")
            if slot is None:
                return {"ok": True, "released": False}
            removed = slot.active_leases.pop(str(lease_id), None) is not None
            return {"ok": True, "released": removed}

    def report_backoff(self, hostname: str, seconds: float) -> dict[str, Any]:
        sec = max(0.0, min(float(seconds or 0.0), 600.0))
        now = time.monotonic()
        with self._lock:
            slot = self._get_slot(hostname)
            until = now + sec
            if until > slot.backoff_until:
                slot.backoff_until = until
            rem = max(0.0, round(slot.backoff_until - now, 3))
            return {
                "ok": True,
                "hostname": slot.hostname,
                "backoff_remaining": rem,
            }

    def get_status(self, hostname: str | None = None) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            targets = [self._get_slot(hostname)] if hostname else list(self._slots.values())
            hosts: dict[str, Any] = {}
            for s in targets:
                s.purge_expired_leases(now)
                hosts[s.hostname] = {
                    "active": len(s.active_leases),
                    "backoff_remaining": max(0.0, round(s.backoff_until - now, 3)),
                }
            return {"hosts": hosts}
