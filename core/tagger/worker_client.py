# @role: 主后端异步推理子进程客户端、空闲卸载与强清理管理器
"""主后端异步管理本地 AI 隔离推理子进程（默认复用 `.venv`）的 NDJSON-RPC 客户端。

核心护栏：
1. **懒启动**：首次 RPC 才拉起子进程，应用冷启动零开销。
2. **空闲自动释放显存**：连续空闲超过 `idle_timeout_s` 后自动发送 `shutdown` 卸载模型与进程。
3. **异常崩溃自动拉起**：子进程意外退出时立即回收句柄，不留僵尸进程，并支持按需自动重启重试。
4. **主进程退出强清理**：`atexit` 钩子 + 进程注册表确保主进程退出时强杀残留子进程，杜绝孤儿。
5. **前台交互忙碌心跳**：`notify_ui_busy()` 仅在子进程活跃时动态延长批间 pacing 至 60ms，绝不误唤醒。
"""

from __future__ import annotations

import asyncio
import atexit
from collections import deque
import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
import weakref
from typing import Any, Callable

from .worker_ipc import DEFAULT_BACKOFF_SCHEDULE_S, AsyncStdoutDispatcher, WorkerRestartPolicy
from .worker_proc import DEFAULT_UI_BUSY_PACING_MS

_log = logging.getLogger(__name__)

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_LIVE_CLIENTS_LOCK = threading.Lock()
_LIVE_CLIENTS: "weakref.WeakSet[TaggerWorkerClient]" = weakref.WeakSet()
_LIVE_PIDS: set[int] = set()
_ATEXIT_REGISTERED = False


class WorkerProcessError(RuntimeError):
    """推理子进程崩溃、超时或返回 RPC 错误时抛出的异常。"""

    def __init__(self, message: str, *, code: str = "WorkerError", crashed: bool = False) -> None:
        self.code = str(code)
        self.crashed = bool(crashed)
        super().__init__(message)


def resolve_ai_python_executable(
    ai_venv_path: str | None = None,
    *,
    project_root: str | None = None,
) -> str:
    """解析本地 AI 推理子进程使用的 Python 可执行文件路径（默认复用项目 `.venv`）。"""
    root = os.path.abspath(project_root or _PROJECT_ROOT)
    raw = str(ai_venv_path or "").strip()
    is_default = not raw or raw == ".venv"
    if raw == ".ai_venv":
        legacy_cand = os.path.join(root, ".ai_venv")
        if not os.path.exists(legacy_cand):
            raw = ".venv"
            is_default = True
    if not raw:
        raw = ".venv"
    cand = raw if os.path.isabs(raw) else os.path.join(root, raw)
    if os.path.isfile(cand):
        return cand
    win_py = os.path.join(cand, "Scripts", "python.exe")
    if os.path.isfile(win_py):
        return win_py
    posix_py = os.path.join(cand, "bin", "python")
    if os.path.isfile(posix_py):
        return posix_py
    # 默认 .venv 不存在（如开发机/单测以系统 Python 直接运行）时，安全回退到当前解释器
    if is_default and sys.executable and os.path.isfile(sys.executable):
        return sys.executable
    # 自定义路径缺失时返回标准预期路径，便于调用方在错误提示中明确指出缺失位置
    return win_py if os.name == "nt" else posix_py


def _force_kill_process_sync(proc: Any) -> None:
    if proc is None:
        return
    try:
        if proc.returncode is None:
            proc.terminate()
            if hasattr(proc, "kill"):
                proc.kill()
    except Exception:
        pass


def _cleanup_all_workers() -> None:
    with _LIVE_CLIENTS_LOCK:
        clients = list(_LIVE_CLIENTS)
    for cli in clients:
        try:
            cli._force_kill_sync()
        except Exception:
            pass


def _ensure_atexit_hook() -> None:
    global _ATEXIT_REGISTERED
    if not _ATEXIT_REGISTERED:
        atexit.register(_cleanup_all_workers)
        _ATEXIT_REGISTERED = True


class TaggerWorkerClient:
    """隔离推理子进程异步客户端（单实例串行 RPC 通道，线程安全触发忙碌心跳）。"""

    def __init__(
        self,
        *,
        python_executable: str | None = None,
        ai_venv_path: str | None = None,
        project_root: str | None = None,
        models_root: str | None = None,
        worker_module: str = "core.tagger.worker_proc",
        worker_args: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
        idle_timeout_s: float = 300.0,
        request_timeout_s: float = 120.0,
        pacing_mode: str = "balanced",
        fp16_enabled: bool = False,
        ui_busy_pacing_ms: float = DEFAULT_UI_BUSY_PACING_MS,
        ui_busy_ttl_s: float = 2.5,
        on_restart: Callable[[int, str], None] | None = None,
        max_restart_retries: int = 2,
        restart_backoff_s: tuple[float, ...] | list[float] = DEFAULT_BACKOFF_SCHEDULE_S,
        max_consecutive_crashes: int = 5,
        max_collateral_retries: int = 3,
        stderr_drain_timeout_s: float = 1.0,
        cold_load_timeout_s: float = 180.0,
    ) -> None:
        self._project_root = os.path.abspath(project_root or _PROJECT_ROOT)
        self._python_executable = python_executable
        self._ai_venv_path = ai_venv_path or ".venv"
        self._models_root = models_root or os.path.join(self._project_root, "data", "ai_models")
        self._worker_module = worker_module
        self._worker_args = list(worker_args) if worker_args is not None else None
        self._extra_env = dict(extra_env or {})
        self.idle_timeout_s = max(0.0, float(idle_timeout_s))
        self.request_timeout_s = max(1.0, float(request_timeout_s))
        self._pacing_mode = str(pacing_mode or "balanced").strip().lower() or "balanced"
        self._pacing_seq: int = 0
        self._fp16_enabled: bool = bool(fp16_enabled)
        self._fp16_warmup_pending: bool = bool(fp16_enabled)
        self._cold_load_grace_pending: bool = False
        self._stderr_drain_timeout_s: float = max(0.05, float(stderr_drain_timeout_s))
        self._ui_busy_pacing_ms = float(ui_busy_pacing_ms)
        self._ui_busy_ttl_s = max(0.2, float(ui_busy_ttl_s))
        self._on_restart = on_restart
        self._restart_policy = WorkerRestartPolicy(
            max_retries_per_call=max_restart_retries, backoff_schedule_s=restart_backoff_s,
            max_consecutive_crashes=max_consecutive_crashes, max_collateral_retries=max_collateral_retries,
            cold_load_timeout_s=cold_load_timeout_s, fp16_warmup_timeout_s=240.0,
        )

        self._proc: asyncio.subprocess.Process | None = None
        self._proc_epoch: int = 0
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._dispatcher: AsyncStdoutDispatcher | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._idle_task: asyncio.Task[None] | None = None
        self._stderr_tail: deque[str] = deque(maxlen=40)
        self._spawn_lock: asyncio.Lock | None = None
        self._write_lock: asyncio.Lock | None = None
        self._bound_loop: asyncio.AbstractEventLoop | None = None
        self._in_flight: int = 0
        self._last_activity_mono: float = 0.0
        self._last_ui_busy_sent_mono: float = 0.0
        self._pending_ui_busy_until: float = 0.0
        self._restart_count: int = 0
        self._start_count: int = 0
        self._closed: bool = False

        _ensure_atexit_hook()
        with _LIVE_CLIENTS_LOCK:
            _LIVE_CLIENTS.add(self)

    @property
    def pid(self) -> int | None:
        if self._proc is not None and self._proc.returncode is None:
            return self._proc.pid
        return None

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def restart_count(self) -> int:
        return self._restart_count

    @property
    def start_count(self) -> int:
        return self._start_count

    @property
    def pacing_mode(self) -> str:
        return self._pacing_mode

    @property
    def fp16_enabled(self) -> bool:
        return self._fp16_enabled

    @staticmethod
    def _make_error(message: str, code: str = "WorkerError", crashed: bool = False) -> WorkerProcessError:
        return WorkerProcessError(message, code=code, crashed=crashed)

    def _get_locks(self) -> tuple[asyncio.Lock, asyncio.Lock]:
        loop = asyncio.get_running_loop()
        if self._spawn_lock is None or self._write_lock is None or self._bound_loop is not loop:
            self._spawn_lock = asyncio.Lock()
            self._write_lock = asyncio.Lock()
            self._bound_loop = loop
            self._pending.clear()
            self._dispatcher = None
        return self._spawn_lock, self._write_lock

    def _resolve_command(self) -> list[str]:
        py = self._python_executable or resolve_ai_python_executable(
            self._ai_venv_path, project_root=self._project_root
        )
        if not os.path.isfile(py):
            raise WorkerProcessError(
                f"未找到推理环境 Python 可执行文件: {py}", code="VenvNotFound"
            )
        if self._worker_args is not None:
            return [py, *self._worker_args]
        return [py, "-u", "-m", self._worker_module]

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    self._stderr_tail.append(text[:400])
        except asyncio.CancelledError:
            return
        except Exception:
            return

    def _ensure_idle_watchdog(self) -> None:
        if self.idle_timeout_s <= 0:
            return
        if self._idle_task is not None and not self._idle_task.done():
            return
        loop = asyncio.get_running_loop()
        self._idle_task = loop.create_task(self._idle_watchdog_loop(), name="ai-worker-idle-watchdog")

    async def _idle_watchdog_loop(self) -> None:
        try:
            while not self._closed and self.is_running:
                poll_interval = min(max(0.05, self.idle_timeout_s / 3.0), 5.0)
                await asyncio.sleep(poll_interval)
                if not self.is_running or self._in_flight > 0:
                    continue
                if time.monotonic() - self._last_activity_mono >= self.idle_timeout_s:
                    await self.shutdown()
                    return
        except asyncio.CancelledError:
            return
        except Exception:
            return

    async def _spawn_locked(self) -> tuple[asyncio.subprocess.Process, int, float]:
        if self._closed:
            raise WorkerProcessError("TaggerWorkerClient 已关闭", code="ClientClosed")
        if self._proc is not None and self._proc.returncode is None and self._dispatcher is not None:
            return self._proc, self._proc_epoch, 0.0
        await self._reap_proc_locked()

        cmd = self._resolve_command()
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PHANES_AI_MODELS_ROOT"] = self._models_root
        env["PHANES_AI_PACING_MODE"] = self._pacing_mode
        env["PHANES_AI_FP16"] = "1" if self._fp16_enabled else "0"
        existing_pp = env.get("PYTHONPATH", "")
        if self._project_root not in existing_pp.split(os.pathsep):
            env["PYTHONPATH"] = f"{self._project_root}{os.pathsep}{existing_pp}" if existing_pp else self._project_root
        env.update(self._extra_env)

        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": self._project_root,
            "env": env,
            "limit": 64 * 1024 * 1024,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        self._stderr_tail.clear()
        proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        if proc.stdout is None:
            _force_kill_process_sync(proc)
            raise WorkerProcessError("推理子进程 stdout 管道不可用", code="PipeBroken", crashed=True)
        self._proc = proc
        self._proc_epoch += 1
        epoch = self._proc_epoch
        self._start_count += 1
        if self._fp16_enabled: self._fp16_warmup_pending = True
        if self._start_count > 1: self._cold_load_grace_pending = True
        self._last_activity_mono = time.monotonic()
        if proc.pid:
            with _LIVE_CLIENTS_LOCK:
                _LIVE_PIDS.add(proc.pid)
        loop = asyncio.get_running_loop()
        self._stderr_task = loop.create_task(self._drain_stderr(proc), name="ai-worker-stderr")
        self._dispatcher = AsyncStdoutDispatcher(
            proc.stdout,
            self._pending,
            on_fatal=lambda exc, ep=epoch, p=proc: self._on_dispatcher_fatal(ep, p, exc),
            error_factory=self._make_error,
        )
        self._dispatcher.start()
        self._ensure_idle_watchdog()
        now = time.monotonic()
        busy_ttl = max(0.2, self._pending_ui_busy_until - now) if now < self._pending_ui_busy_until else 0.0
        return proc, epoch, busy_ttl

    def _on_dispatcher_fatal(self, epoch: int, proc: Any, exc: Exception) -> None:
        if self._proc_epoch != epoch or self._proc is not proc:
            return
        try:
            asyncio.get_running_loop().create_task(self._reap_for_epoch(epoch, proc, exc), name="ai-worker-reap")
        except RuntimeError:
            self._force_kill_sync()

    async def _reap_for_epoch(self, epoch: int, proc: Any, exc: Exception | None = None, *, initiator_req_id: str | None = None) -> None:
        spawn_lock, _ = self._get_locks()
        async with spawn_lock:
            await self._reap_proc_locked(expected_proc=proc, expected_epoch=epoch, exc=exc, initiator_req_id=initiator_req_id)

    async def _reap_proc_locked(self, *, expected_proc: Any = None, expected_epoch: int | None = None, exc: Exception | None = None, initiator_req_id: str | None = None) -> None:
        if (expected_epoch is not None and self._proc_epoch != expected_epoch) or (expected_proc is not None and self._proc is not expected_proc):
            return
        proc, disp, st_task, ep_now = self._proc, self._dispatcher, self._stderr_task, self._proc_epoch
        self._proc = self._dispatcher = self._stderr_task = None
        fail_exc = exc or WorkerProcessError("推理子进程已终止", code="ProcessCrashed", crashed=True)
        if ep_now > 0:
            self._restart_policy.mark_epoch_reaped(ep_now, fail_exc, initiator_req_id=initiator_req_id)
        if disp is not None:
            disp.fail_all(fail_exc, notify=False)
            await disp.stop()
        elif self._pending:
            for fut in list(self._pending.values()):
                if not fut.done(): fut.set_exception(fail_exc)
            self._pending.clear()
        if st_task is not None:
            st_task.cancel()
            try: await asyncio.wait_for(st_task, timeout=self._stderr_drain_timeout_s)
            except asyncio.TimeoutError: _log.warning("推理子进程 stderr 排空超时（>%.1fs），已忽略以防挂死", self._stderr_drain_timeout_s)
            except BaseException: pass
        if proc is None:
            return
        pid = proc.pid
        try:
            if proc.stdin is not None and not proc.stdin.is_closing(): proc.stdin.close()
        except Exception: pass
        if proc.returncode is None:
            try: proc.terminate(); await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                try: proc.kill(); await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception: pass
        else:
            try: await proc.wait()
            except Exception: pass
        if pid:
            with _LIVE_CLIENTS_LOCK: _LIVE_PIDS.discard(pid)

    def _force_kill_sync(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            pid = proc.pid
            _force_kill_process_sync(proc)
            if pid:
                with _LIVE_CLIENTS_LOCK:
                    _LIVE_PIDS.discard(pid)

    async def _send_on_proc(
        self,
        proc: asyncio.subprocess.Process,
        epoch: int,
        cmd: str,
        params: dict[str, Any] | None,
        *,
        timeout: float,
        reap_on_cancel: bool = True,
        req_id: str | None = None,
    ) -> dict[str, Any]:
        if proc.stdin is None or proc.stdout is None or self._proc is not proc or self._proc_epoch != epoch:
            raise WorkerProcessError("推理子进程 stdio 管道不可用", code="PipeBroken", crashed=True)
        if (
            cmd == "run_batch_tagger"
            and isinstance(params, dict)
            and not bool(params.get("lock_pacing"))
            and params.get("pacing_seq") is not None
        ):
            try:
                if int(params["pacing_seq"]) < self._pacing_seq:
                    params = {**params, "pacing_mode": self._pacing_mode, "pacing_seq": self._pacing_seq}
            except (TypeError, ValueError):
                pass

        _, write_lock = self._get_locks()
        req_id = req_id or uuid.uuid4().hex[:12]
        payload = json.dumps({"id": req_id, "cmd": cmd, "params": params or {}}, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut

        async def _safe_reap(reason: Exception, *, initiator_req_id: str | None = None) -> None:
            try:
                if reap_on_cancel: await self._reap_for_epoch(epoch, proc, reason, initiator_req_id=initiator_req_id)
                else: await self._reap_proc_locked(expected_proc=proc, expected_epoch=epoch, exc=reason, initiator_req_id=initiator_req_id)
            except BaseException:
                if self._proc is proc: self._force_kill_sync()

        try:
            async with write_lock:
                if self._proc is not proc or self._proc_epoch != epoch:
                    raise WorkerProcessError("推理子进程已退出", code="PipeBroken", crashed=True)
                proc.stdin.write(payload)
                await asyncio.wait_for(proc.stdin.drain(), timeout=min(timeout, 15.0))
            resp = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.CancelledError:
            self._pending.pop(req_id, None)
            await _safe_reap(WorkerProcessError(f"RPC {cmd} 已取消，子进程回收", code="Cancelled", crashed=True), initiator_req_id=req_id)
            raise
        except asyncio.TimeoutError as exc:
            self._pending.pop(req_id, None)
            err = WorkerProcessError(f"推理子进程命令 {cmd} 超时（>{timeout:.1f}s）", code="Timeout", crashed=True)
            await _safe_reap(err, initiator_req_id=req_id)
            raise err from exc
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            self._pending.pop(req_id, None)
            err = WorkerProcessError(f"推理子进程管道中断（{cmd}）: {exc}", code="PipeBroken", crashed=True)
            await _safe_reap(err, initiator_req_id=req_id)
            raise err from exc
        except WorkerProcessError as exc:
            self._pending.pop(req_id, None)
            if exc.crashed and not self._restart_policy.is_collateral_exc(epoch, exc, req_id=req_id):
                await _safe_reap(exc)
            raise

        if not isinstance(resp, dict):
            raise WorkerProcessError("推理子进程响应不是 JSON 对象", code="BadProtocol")
        if not resp.get("ok"):
            err = resp.get("error") if isinstance(resp.get("error"), dict) else {}
            raise WorkerProcessError(str(err.get("message") or f"命令 {cmd} 执行失败"), code=str(err.get("code") or "RemoteError"), crashed=False)
        self._last_activity_mono = time.monotonic()
        res = resp.get("result")
        return res if isinstance(res, dict) else {"value": res}

    async def call(
        self,
        cmd: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        retry_on_crash: bool = True,
    ) -> dict[str, Any]:
        """执行一次 RPC（支持 2 深度并发与快车道零阻塞）；崩溃时按退避/熔断/epoch 隔离策略重启重试。"""
        spawn_lock, _ = self._get_locks()
        self._in_flight += 1
        primary_attempts = collateral_attempts = 0
        try:
            while True:
                if self._closed: raise WorkerProcessError("TaggerWorkerClient 已关闭", code="ClientClosed")
                if not self.is_running and self._restart_policy.circuit_open:
                    raise WorkerProcessError(f"推理子进程连续崩溃已达熔断上限（{self._restart_policy.consecutive_crashes}/{self._restart_policy.max_consecutive_crashes}）", code="CircuitOpen", crashed=True)
                wait_s = 0.0 if self.is_running else self._restart_policy.remaining_backoff()
                if wait_s > 0.0:
                    await asyncio.sleep(wait_s)
                    if self._closed: raise WorkerProcessError("TaggerWorkerClient 已关闭", code="ClientClosed")
                async with spawn_lock: proc, epoch, busy_ttl = await self._spawn_locked()
                if busy_ttl > 0.0:
                    try: await self._send_on_proc(proc, epoch, "set_pacing", {"pacing_mode": self._pacing_mode, "ui_busy_ms": self._ui_busy_pacing_ms, "ui_busy_ttl_s": busy_ttl, "fp16_enabled": self._fp16_enabled, "pacing_seq": self._pacing_seq}, timeout=5.0)
                    except Exception: pass
                eff_timeout = self._restart_policy.resolve_timeout(cmd, timeout=timeout, base_timeout_s=self.request_timeout_s, fp16_warmup_pending=self._fp16_warmup_pending, cold_load_grace_pending=self._cold_load_grace_pending)
                cmd_req_id = uuid.uuid4().hex[:12]
                try: res = await self._send_on_proc(proc, epoch, cmd, params, timeout=eff_timeout, req_id=cmd_req_id)
                except WorkerProcessError as exc:
                    if not (retry_on_crash and exc.crashed) or self._closed or cmd == "shutdown" or exc.code == "Cancelled": raise
                    is_col = self._restart_policy.is_collateral_exc(epoch, exc, req_id=cmd_req_id)
                    async with spawn_lock:
                        if not is_col: await self._reap_proc_locked(expected_proc=proc, expected_epoch=epoch, exc=exc)
                        dec = self._restart_policy.plan_retry(epoch, primary_attempts=primary_attempts, collateral_attempts=collateral_attempts, is_collateral=is_col)
                        if dec.count_restart:
                            self._restart_count += 1
                            if self._on_restart is not None:
                                try: self._on_restart(self._restart_count, str(exc))
                                except Exception: pass
                    if dec.action == "circuit_open": raise WorkerProcessError(f"{dec.reason}: {exc}", code="CircuitOpen", crashed=True) from exc
                    if dec.action == "exhausted": raise
                    collateral_attempts += (1 if dec.action == "retry_collateral" else 0)
                    primary_attempts += (0 if dec.action == "retry_collateral" else 1)
                    if dec.delay_s > 0.0: await asyncio.sleep(dec.delay_s)
                    continue
                if cmd != "shutdown": self._restart_policy.record_success()
                if cmd in ("run_batch_tagger", "run_batch_face"):
                    self._cold_load_grace_pending = False
                    if cmd == "run_batch_tagger" and self._fp16_warmup_pending and (timeout is None or eff_timeout >= self._restart_policy.fp16_warmup_timeout_s):
                        self._fp16_warmup_pending = False
                return res
        finally:
            self._in_flight -= 1
            self._last_activity_mono = time.monotonic()

    async def health(self) -> dict[str, Any]:
        return await self.call("health", timeout=10.0)

    async def capabilities(self) -> dict[str, Any]:
        return await self.call("capabilities", timeout=20.0)

    async def load_profile(self, model_id: str, **kwargs: Any) -> dict[str, Any]:
        params = {"model_id": model_id, "models_root": self._models_root, **kwargs}
        return await self.call("load_profile", params)

    async def run_batch_tagger(
        self, *, model_id: str, items: list[dict[str, Any]],
        store_thresholds: dict[str, float] | None = None, top_k: int = 60,
        max_slices: int = 5, max_keyframes: int = 3, provider: str | None = None,
        pacing_mode: str | None = None, gpu_batch_size: int | None = None,
        lock_pacing: bool = False,
        timeout: float | None = None, retry_on_crash: bool = True,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model_id": model_id, "models_root": self._models_root, "items": items,
            "store_thresholds": store_thresholds, "top_k": top_k,
            "max_slices": max_slices, "max_keyframes": max_keyframes, "provider": provider,
        }
        if lock_pacing:
            params["lock_pacing"] = True
            params["pacing_mode"] = str(pacing_mode or "balanced").strip().lower() or "balanced"
        elif pacing_mode is not None:
            params["pacing_mode"], params["pacing_seq"] = str(pacing_mode).strip().lower(), self._pacing_seq
        if gpu_batch_size is not None:
            params["gpu_batch_size"] = max(1, min(32, int(gpu_batch_size)))
        use_grace = timeout is None and self._fp16_warmup_pending
        eff_timeout = max(self.request_timeout_s, 240.0) if use_grace else timeout
        res = await self.call("run_batch_tagger", params, timeout=eff_timeout, retry_on_crash=retry_on_crash)
        if use_grace: self._fp16_warmup_pending = False
        return res

    async def run_batch_face(
        self, *, model_id: str, items: list[dict[str, Any]],
        score_thresh: float = 0.5, iou_thresh: float = 0.4, max_faces: int = 16,
        provider: str | None = None, retry_on_crash: bool = True,
    ) -> dict[str, Any]:
        return await self.call(
            "run_batch_face",
            {"model_id": model_id, "models_root": self._models_root, "items": items,
             "score_thresh": score_thresh, "iou_thresh": iou_thresh, "max_faces": max_faces, "provider": provider},
            retry_on_crash=retry_on_crash,
        )

    async def set_pacing(
        self, *, pacing_mode: str | None = None, pacing_ms: float | None = None,
        ui_busy_ms: float | None = None, ui_busy_ttl_s: float | None = None, fp16_enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        if pacing_mode is not None:
            new_pm = str(pacing_mode).strip().lower()
            if new_pm: self._pacing_mode, self._pacing_seq = new_pm, self._pacing_seq + 1
        if fp16_enabled is not None:
            self._fp16_enabled = bool(fp16_enabled)
        if not self.is_running:
            return None
        params: dict[str, Any] = {}
        if pacing_mode is not None: params["pacing_mode"], params["pacing_seq"] = self._pacing_mode, self._pacing_seq
        if pacing_ms is not None: params["pacing_ms"] = float(pacing_ms)
        if ui_busy_ms is not None: params["ui_busy_ms"] = float(ui_busy_ms)
        if ui_busy_ttl_s is not None: params["ui_busy_ttl_s"] = float(ui_busy_ttl_s)
        if fp16_enabled is not None: params["fp16_enabled"] = self._fp16_enabled
        return await self.call("set_pacing", params, timeout=5.0, retry_on_crash=False)

    async def notify_ui_busy(self, duration_s: float | None = None) -> bool:
        """前台滚动/交互心跳：动态将子进程 pacing 延长至 60ms（子进程未启动时零开销不拉起）。"""
        ttl = float(duration_s if duration_s is not None else self._ui_busy_ttl_s)
        now = time.monotonic()
        self._pending_ui_busy_until = max(self._pending_ui_busy_until, now + ttl)
        if not self.is_running:
            return False
        # 节流避免前端每帧滚动重复发包
        if now - self._last_ui_busy_sent_mono < min(0.5, ttl * 0.4):
            return False
        self._last_ui_busy_sent_mono = now
        try:
            await self.set_pacing(ui_busy_ms=self._ui_busy_pacing_ms, ui_busy_ttl_s=ttl)
            return True
        except Exception:
            return False

    def notify_ui_busy_nowait(self, duration_s: float | None = None) -> None:
        """同步非阻塞版本的前台交互忙碌心跳。"""
        ttl = float(duration_s if duration_s is not None else self._ui_busy_ttl_s)
        self._pending_ui_busy_until = max(self._pending_ui_busy_until, time.monotonic() + ttl)
        if not self.is_running:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.notify_ui_busy(ttl), name="ai-worker-ui-busy")
        except RuntimeError:
            return

    async def unload_models(self, family: str | None = None) -> dict[str, Any] | None:
        if not self.is_running:
            return None
        return await self.call("unload_models", {"family": family} if family else {}, timeout=15.0, retry_on_crash=False)

    async def update_runtime_config(
        self,
        *,
        ai_venv_path: str | None = None,
        models_root: str | None = None,
        pacing_mode: str | None = None,
        fp16_enabled: bool | None = None,
    ) -> bool:
        """热更新子进程配置（环境/目录变更或 worker 不支持热切 fp16 时安全重启）。"""
        need_restart = False
        if ai_venv_path is not None:
            new_venv = str(ai_venv_path or ".venv").strip() or ".venv"
            if new_venv != self._ai_venv_path:
                self._ai_venv_path, need_restart = new_venv, True
        if models_root is not None:
            new_root = str(models_root).strip()
            if new_root and new_root != self._models_root:
                self._models_root, need_restart = new_root, True
        pm_changed = None
        if pacing_mode is not None:
            new_pm = str(pacing_mode or "balanced").strip().lower() or "balanced"
            if new_pm != self._pacing_mode:
                self._pacing_mode, self._pacing_seq, pm_changed = new_pm, self._pacing_seq + 1, new_pm
        fp16_changed = None
        if fp16_enabled is not None and bool(fp16_enabled) != self._fp16_enabled:
            self._fp16_enabled = fp16_changed = bool(fp16_enabled)
            self._fp16_warmup_pending = fp16_changed
        if self.is_running and not need_restart and (pm_changed is not None or fp16_changed is not None):
            try:
                p: dict[str, Any] = {}
                if pm_changed is not None: p.update(pacing_mode=pm_changed, pacing_seq=self._pacing_seq)
                if fp16_changed is not None: p["fp16_enabled"] = fp16_changed
                resp = await self.call("set_pacing", p, timeout=5.0, retry_on_crash=False)
                if fp16_changed is not None and (not isinstance(resp, dict) or "fp16_enabled" not in resp or bool(resp.get("fp16_enabled")) != fp16_changed):
                    need_restart = True
            except Exception:
                if fp16_changed is not None: need_restart = True
        if need_restart or fp16_changed is not None:
            self._restart_policy.reset()
        if need_restart and self.is_running:
            await self.shutdown()
            return True
        return need_restart

    async def shutdown(self) -> None:
        """优雅关闭子进程释放显存；超时或失败则强杀回收。"""
        spawn_lock, _ = self._get_locks()
        async with spawn_lock:
            proc, epoch = self._proc, self._proc_epoch
            if proc is None: return
            try:
                if proc.returncode is None:
                    await self._send_on_proc(proc, epoch, "shutdown", {}, timeout=5.0, reap_on_cancel=False)
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception: pass
            finally:
                await self._reap_proc_locked(expected_proc=proc, expected_epoch=epoch)

    async def close(self) -> None:
        self._closed = True
        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()
            try:
                await self._idle_task
            except BaseException:
                pass
            self._idle_task = None
        await self.shutdown()
