"""桌面宿主单实例互斥与优雅退出辅助模块 (core/host_lifecycle.py)。"""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import hashlib
import os

_ERROR_ALREADY_EXISTS = 183
_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080


def build_instance_mutex_name(project_root: str) -> str:
    """按标准化项目根目录生成当前用户会话内唯一的单实例互斥锁名称。"""
    norm = os.path.normcase(os.path.abspath(project_root))
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]
    return f"Local\\PhanesDB_App_{digest}"


class SingleInstanceMutex:
    """Windows 跨进程单实例命名互斥锁，防止并发启动竞态拉起多个主窗口与托盘图标。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self._handle: int | None = None
        self._owned = False
        self._kernel32 = None
        if os.name == "nt":
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            k32.CreateMutexW.restype = wintypes.HANDLE
            k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            k32.WaitForSingleObject.restype = wintypes.DWORD
            k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
            k32.ReleaseMutex.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            self._kernel32 = k32

    def acquire(self) -> bool:
        if self._kernel32 is None:
            self._owned = True
            return True
        ctypes.set_last_error(0)
        handle = self._kernel32.CreateMutexW(None, True, self.name)
        err = ctypes.get_last_error()
        if not handle:
            self._owned = True
            return True
        self._handle = int(handle)
        if err == _ERROR_ALREADY_EXISTS:
            self._owned = False
            return False
        self._owned = True
        return True

    def try_claim(self, timeout_ms: int = 0) -> bool:
        if self._owned:
            return True
        if self._kernel32 is None or not self._handle:
            self._owned = True
            return True
        res = int(self._kernel32.WaitForSingleObject(self._handle, max(0, int(timeout_ms))))
        if res in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
            self._owned = True
            return True
        return False

    def release(self) -> None:
        if self._kernel32 is None or not self._handle:
            self._owned = False
            self._handle = None
            return
        handle = self._handle
        self._handle = None
        if self._owned:
            self._owned = False
            try:
                self._kernel32.ReleaseMutex(handle)
            except Exception:
                pass
        try:
            self._kernel32.CloseHandle(handle)
        except Exception:
            pass


async def graceful_shutdown_host(proc: object, timeout_sec: float = 4.0) -> None:
    """优先向主宿主发送 EXIT 指令正常释放托盘图标，超时后再兜底强杀。"""
    if proc is None or getattr(proc, "returncode", None) is not None:
        return
    stdin = getattr(proc, "stdin", None)
    if stdin is not None:
        try:
            stdin.write(b"EXIT\n")
            drain = getattr(stdin, "drain", None)
            if drain is not None:
                await drain()
        except Exception:
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=max(0.2, float(timeout_sec)))
        return
    except (asyncio.TimeoutError, Exception):
        pass
    if getattr(proc, "returncode", None) is None:
        try:
            proc.terminate()
        except Exception:
            pass
