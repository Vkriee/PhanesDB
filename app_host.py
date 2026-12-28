"""
「PhanesDB」一体化桌面应用启动宿主 (app_host.py)。

职责：
1. 拉起本地 Python 3.14 Async 核心服务 (SQLite WAL + FTS5 + WebP 缩略图 + Cats 插件引擎)
2. 拉起编译好的原生 Windows 10 无边框 DWM/WebView2 宿主窗口 (host/PhanesDBHost.exe)
3. 恢复上次退出时的窗口坐标、尺寸与最大化状态；关闭窗口时收入系统托盘，从托盘彻底退出时平滑终止所有爬虫子进程并持久化最新窗口几何状态
4. 支持 `--server-only` 模式以便离线测试或浏览器联调
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING
import urllib.request

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.app_config import DATA_DIR
from core.host_lifecycle import (
    SingleInstanceMutex,
    build_instance_mutex_name,
    graceful_shutdown_host,
)

if TYPE_CHECKING:
    from core.server import PhanesDBCoreServer

RUNTIME_FILE = os.path.join(DATA_DIR, "runtime.json")
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5


def parse_args():
    parser = argparse.ArgumentParser(description="PhanesDB — 桌面应用宿主")
    parser.add_argument("--server-only", action="store_true", help="仅启动本地 HTTP + WebSocket 核心服务，不拉起桌面窗口")
    parser.add_argument("--standalone", action="store_true", help="强制独立实例启动，不复用已运行的 PhanesDB 后端")
    parser.add_argument("--autostart", action="store_true", help="由 Windows 开机自启动拉起")
    parser.add_argument("--silent", action="store_true", help="静默启动至系统托盘并在后台预热")
    parser.add_argument("--port", type=int, default=0, help="指定 HTTP 监听端口 (0 为自动分配空闲端口)")
    parser.add_argument("--ws-port", type=int, default=0, help="指定 WebSocket 监听端口 (0 为自动分配空闲端口)")
    parser.add_argument("--no-auto-scan", action="store_true", help="启动时不自动后台扫描本地媒体库")
    return parser.parse_args()


def _is_pid_alive(pid: int) -> bool:
    """检查指定 PID 进程是否仍存活，避免向残留 runtime.json 的死端口发探测请求白等超时。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.GetExitCodeProcess.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.DWORD),
            ]
            k32.GetExitCodeProcess.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL

            ctypes.set_last_error(0)
            handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
            try:
                exit_code = wintypes.DWORD(0)
                if not k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return int(exit_code.value) == _STILL_ACTIVE
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _probe_running_server() -> dict | None:
    """探测本机是否已有存活的 PhanesDB 核心后端（绕过系统代理）。"""
    if not os.path.isfile(RUNTIME_FILE):
        return None
    try:
        with open(RUNTIME_FILE, "r", encoding="utf-8") as f:
            info = json.load(f)
        raw_pid = info.get("pid")
        if raw_pid is not None:
            try:
                pid = int(raw_pid)
            except (TypeError, ValueError):
                return None
            if pid <= 0 or not _is_pid_alive(pid):
                return None
        base_url = str(info.get("base_url") or "").rstrip("/")
        if not base_url:
            return None
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(f"{base_url}/api/health", method="GET")
        with opener.open(req, timeout=0.6) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, dict) and data.get("ok"):
                    return data
    except Exception:
        pass
    return None


def _request_new_window_from_running(base_url: str, *, prefer_restore_hidden: bool = True) -> bool:
    """通知已运行的 PhanesDB 核心后端唤醒隐藏主窗口或拉起新的数据互通桌面窗口。"""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        body = json.dumps({"prefer_restore_hidden": prefer_restore_hidden}).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url.rstrip('/')}/api/window/new",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return bool(isinstance(data, dict) and data.get("ok"))
    except Exception:
        return False


def _write_runtime_info(server: PhanesDBCoreServer) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = f"{RUNTIME_FILE}.tmp"
    payload = {
        "pid": os.getpid(),
        "base_url": server.base_url,
        "ws_url": server.ws_url,
    }
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, RUNTIME_FILE)


_exit_watchdog_lock = threading.Lock()
_exit_watchdog_gen = 0


def _arm_exit_watchdog(delay_sec: float = 3.0) -> None:
    """启动或重置退出看门狗：优先让 Python 自然退出，仅在关闭或 atexit 线程池卡死时兜底释放进程。"""
    global _exit_watchdog_gen
    with _exit_watchdog_lock:
        _exit_watchdog_gen += 1
        gen = _exit_watchdog_gen

    def _watch() -> None:
        time.sleep(max(0.5, float(delay_sec)))
        with _exit_watchdog_lock:
            if gen != _exit_watchdog_gen:
                return
        os._exit(0)

    threading.Thread(target=_watch, name="PhanesDB-ExitWatchdog", daemon=True).start()


def _cleanup_runtime_info() -> None:
    if not os.path.isfile(RUNTIME_FILE):
        return
    try:
        with open(RUNTIME_FILE, "r", encoding="utf-8") as f:
            info = json.load(f)
        if int(info.get("pid") or 0) == os.getpid():
            os.remove(RUNTIME_FILE)
    except Exception:
        pass


def _ensure_host_executable() -> str:
    from tools.bootstrap import compile_host_executable

    return compile_host_executable(PROJECT_ROOT, force=False, hide_window=True)


def _run_startup_migrations() -> None:
    """在拉起核心服务与桌面界面前，检查并增量执行未应用的数据迁移脚本。"""
    try:
        from tools.migrations.runner import ensure_fresh_install_state, run_pending_migrations

        ensure_fresh_install_state(PROJECT_ROOT)
        run_pending_migrations(
            PROJECT_ROOT,
            progress_cb=lambda msg: print(f"[Migration] {msg}", flush=True),
        )
    except Exception as ex:
        print(f"[Migration] 启动前数据迁移检查失败: {ex}", file=sys.stderr, flush=True)


async def _delegate_to_running_instance(prefer_restore_hidden: bool) -> bool:
    existing = await asyncio.to_thread(_probe_running_server)
    if existing and existing.get("base_url"):
        return await asyncio.to_thread(
            _request_new_window_from_running,
            existing["base_url"],
            prefer_restore_hidden=prefer_restore_hidden,
        )
    return False


async def amain() -> None:
    args = parse_args()

    instance_lock: SingleInstanceMutex | None = None
    # 非独立/纯服务模式下，通过跨进程单实例互斥锁串行化启动，避免并发拉起多个主宿主与托盘图标
    if not args.server_only and not args.standalone:
        instance_lock = SingleInstanceMutex(build_instance_mutex_name(PROJECT_ROOT))
        acquired = instance_lock.acquire()
        if not acquired:
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                if await _delegate_to_running_instance(prefer_restore_hidden=(not args.autostart)):
                    instance_lock.release()
                    return
                if instance_lock.try_claim(0):
                    acquired = True
                    break
                await asyncio.sleep(0.15)
            if not acquired:
                # 已有另一实例正处于初始化或运行中，直接退出避免重复托盘图标闪现
                instance_lock.release()
                return

        # 拿到锁后仍探测一次已有后端（兼容 --server-only 等外部已启动的服务）
        if await _delegate_to_running_instance(prefer_restore_hidden=(not args.autostart)):
            instance_lock.release()
            return

    try:
        await _run_host_lifecycle(args)
    finally:
        if instance_lock is not None:
            instance_lock.release()


async def _run_host_lifecycle(args) -> None:
    # 将重模块导入后移至获取单实例互斥锁之后，避免重复启动实例白白加载整棵依赖树
    from core.app_config import load_app_settings, update_app_settings
    from core.server import PhanesDBCoreServer
    from core.theme_config import THEME_CONFIG_PATH

    await asyncio.to_thread(_run_startup_migrations)

    server = PhanesDBCoreServer(
        host="127.0.0.1",
        http_port=args.port,
        ws_port=args.ws_port,
        auto_scan_on_start=(not args.no_auto_scan),
    )
    await server.start()
    _write_runtime_info(server)

    if args.server_only:
        print(f"PhanesDB Core Server listening at {server.base_url} (WS: {server.ws_url})", flush=True)
        stop_ev = asyncio.Event()
        try:
            await stop_ev.wait()
        except asyncio.CancelledError:
            pass
        finally:
            _cleanup_runtime_info()
            _arm_exit_watchdog(delay_sec=30.0)
            try:
                await asyncio.wait_for(server.stop(), timeout=25.0)
            except Exception:
                try:
                    server.thumbs.close()
                except Exception:
                    pass
                try:
                    server.db.close_all()
                except Exception:
                    pass
            _arm_exit_watchdog(delay_sec=3.0)
        return

    exe_path = _ensure_host_executable()
    settings = load_app_settings()
    prefs = settings.get("preferences", {}) if isinstance(settings, dict) else {}
    restore = bool(prefs.get("restore_last_session", True))
    start_silent = bool(args.silent or (args.autostart and bool(prefs.get("silent_start", False))))
    win_cfg = settings.get("ui_state", {}).get("window", {})

    wv_data_dir = os.path.join(DATA_DIR, "webview2_profile")
    bounds_out = os.path.join(DATA_DIR, "window_bounds.json")
    ico_path = os.path.join(PROJECT_ROOT, "host", "phanesdb.ico")

    secondary_procs: set[asyncio.subprocess.Process] = set()
    window_spawn_seq = 0
    primary_state: dict[str, object] = {"visible": not start_silent, "proc": None}

    async def spawn_secondary_window(prefer_restore_hidden: bool = False) -> bool:
        nonlocal window_spawn_seq
        p_proc = primary_state.get("proc")
        if (
            prefer_restore_hidden
            and not bool(primary_state.get("visible"))
            and isinstance(p_proc, asyncio.subprocess.Process)
            and p_proc.returncode is None
            and p_proc.stdin is not None
        ):
            try:
                p_proc.stdin.write(b"RESTORE\n")
                await p_proc.stdin.drain()
                primary_state["visible"] = True
                return True
            except Exception:
                pass

        window_spawn_seq += 1
        offset = ((window_spawn_seq % 6) + 1) * 34

        cur_win = dict(load_app_settings().get("ui_state", {}).get("window", {}) or {})
        if os.path.isfile(bounds_out):
            try:
                with open(bounds_out, "r", encoding="utf-8") as bf:
                    latest_b = json.load(bf)
                if isinstance(latest_b, dict):
                    cur_win.update(latest_b)
            except Exception:
                pass

        base_x = int(cur_win["x"]) if cur_win.get("x") is not None else 120
        base_y = int(cur_win["y"]) if cur_win.get("y") is not None else 80
        base_w = max(980, int(cur_win.get("width") or 1520))
        base_h = max(640, int(cur_win.get("height") or 960))

        sec_cmd = [
            exe_path,
            "--url",
            f"{server.base_url}/?secondary=1",
            "--data-dir",
            wv_data_dir,
            "--icon",
            ico_path,
            "--theme-config",
            THEME_CONFIG_PATH,
            "--secondary",
            "--x",
            str(base_x + offset),
            "--y",
            str(base_y + offset),
            "--width",
            str(base_w),
            "--height",
            str(base_h),
        ]
        sec_prefs = server.settings.get("preferences") or {}
        if str(sec_prefs.get("ui_layout") or "spatial").strip() == "spatial":
            sec_cmd.append("--lock-maximized")
        proc = await asyncio.create_subprocess_exec(*sec_cmd, cwd=os.path.dirname(exe_path))
        secondary_procs.add(proc)

        async def _reap(p: asyncio.subprocess.Process):
            try:
                await p.wait()
            finally:
                secondary_procs.discard(p)

        asyncio.create_task(_reap(proc))
        return True

    server._on_new_window = spawn_secondary_window

    async def request_app_shutdown() -> None:
        await graceful_shutdown_host(primary_state.get("proc"), timeout_sec=4.0)

    server._on_request_shutdown = request_app_shutdown

    cmd = [
        exe_path,
        "--url",
        server.base_url + "/",
        "--data-dir",
        wv_data_dir,
        "--bounds-out",
        bounds_out,
        "--icon",
        ico_path,
        "--theme-config",
        THEME_CONFIG_PATH,
    ]
    if restore and isinstance(win_cfg, dict):
        if win_cfg.get("x") is not None and win_cfg.get("y") is not None:
            cmd.extend(["--x", str(int(win_cfg["x"])), "--y", str(int(win_cfg["y"]))])
        if win_cfg.get("width"):
            cmd.extend(["--width", str(int(win_cfg["width"]))])
        if win_cfg.get("height"):
            cmd.extend(["--height", str(int(win_cfg["height"]))])
        if win_cfg.get("maximized"):
            cmd.append("--maximized")
    if start_silent:
        cmd.append("--silent")
    cur_prefs = server.settings.get("preferences") or {}
    if str(cur_prefs.get("ui_layout") or "spatial").strip() == "spatial":
        cmd.append("--lock-maximized")

    if args.autostart or start_silent:
        server.start_background_prewarm(delay_sec=8.0)

    async def _watch_primary_stdout(stream: asyncio.StreamReader | None) -> None:
        if stream is None:
            return
        try:
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if line == "@@VISIBLE:0@@":
                    primary_state["visible"] = False
                elif line == "@@VISIBLE:1@@":
                    primary_state["visible"] = True
        except Exception:
            pass

    stdout_task: asyncio.Task | None = None
    try:
        host_proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=os.path.dirname(exe_path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        primary_state["proc"] = host_proc
        stdout_task = asyncio.create_task(_watch_primary_stdout(host_proc.stdout))
        await host_proc.wait()
    finally:
        p_proc = primary_state.get("proc")
        if isinstance(p_proc, asyncio.subprocess.Process) and p_proc.returncode is None:
            await graceful_shutdown_host(p_proc, timeout_sec=2.5)
        if isinstance(p_proc, asyncio.subprocess.Process) and p_proc.stdin is not None:
            try:
                p_proc.stdin.close()
            except Exception:
                pass
        if stdout_task is not None and not stdout_task.done():
            stdout_task.cancel()
            try:
                await asyncio.wait_for(stdout_task, timeout=1.5)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        for sp in list(secondary_procs):
            if sp.returncode is None:
                try:
                    sp.terminate()
                except Exception:
                    pass
        if secondary_procs:
            await asyncio.sleep(0.35)
            for sp in list(secondary_procs):
                if sp.returncode is None:
                    try:
                        sp.kill()
                    except Exception:
                        pass

        # 合并持久化退出时的窗口几何尺寸与最大化状态
        if os.path.isfile(bounds_out):
            try:
                with open(bounds_out, "r", encoding="utf-8") as f:
                    bdata = json.load(f)
                if isinstance(bdata, dict):
                    update_app_settings({"ui_state": {"window": bdata}})
            except Exception:
                pass
        _cleanup_runtime_info()
        # 关停前先挂 30s 兜底看门狗，防止极端 C 层不可中断阻塞令进程无法退出；收尾完成后收紧至 3s
        _arm_exit_watchdog(delay_sec=30.0)
        try:
            await asyncio.wait_for(server.stop(), timeout=25.0)
        except Exception:
            try:
                server.thumbs.close()
            except Exception:
                pass
            try:
                server.db.close_all()
            except Exception:
                pass
        # 全部优雅收尾与关库完成后再收紧看门狗：正常情况 3 秒内自然退出，仅在线程池卡死 atexit 时兜底强退
        _arm_exit_watchdog(delay_sec=3.0)


if __name__ == "__main__":
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass
