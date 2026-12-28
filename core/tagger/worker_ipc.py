"""NDJSON-RPC 跨 RPC 预取与异步分发原语（供 worker_proc 与 worker_client 解耦复用）。"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import json
import queue
import threading
import time
from typing import Any, Callable, TextIO

_COLD_LOAD_CMDS: frozenset[str] = frozenset({"run_batch_tagger", "load_profile", "run_batch_face"})
DEFAULT_BACKOFF_SCHEDULE_S: tuple[float, ...] = (0.3, 0.8)


@dataclass(frozen=True)
class RetryDecision:
    """单次 RPC 失败后的重启/重试决策。"""

    action: str  # "retry_primary" | "retry_collateral" | "exhausted" | "circuit_open"
    count_restart: bool = False
    delay_s: float = 0.0
    consecutive_crashes: int = 0
    reason: str = ""


class WorkerRestartPolicy:
    """推理子进程重启退避、跨请求连续崩溃熔断与 2 深度并发 epoch 隔离状态机。"""

    def __init__(
        self,
        *,
        max_retries_per_call: int = 2,
        backoff_schedule_s: tuple[float, ...] | list[float] = DEFAULT_BACKOFF_SCHEDULE_S,
        max_consecutive_crashes: int = 5,
        max_collateral_retries: int = 3,
        cold_load_timeout_s: float = 180.0,
        fp16_warmup_timeout_s: float = 240.0,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_retries_per_call = max(0, int(max_retries_per_call))
        sched = tuple(max(0.0, float(x)) for x in (backoff_schedule_s or ()))
        self.backoff_schedule_s = sched if sched else (0.0,)
        self.max_consecutive_crashes = max(1, int(max_consecutive_crashes))
        self.max_collateral_retries = max(0, int(max_collateral_retries))
        self.cold_load_timeout_s = max(1.0, float(cold_load_timeout_s))
        self.fp16_warmup_timeout_s = max(1.0, float(fp16_warmup_timeout_s))
        self._clock = clock_fn

        self._consecutive_crashes: int = 0
        self._circuit_open: bool = False
        self._backoff_until_mono: float = 0.0
        self._restarted_epochs: deque[int] = deque(maxlen=64)
        self._counted_epochs: deque[int] = deque(maxlen=64)
        self._reaped_primary_exc: dict[int, tuple[BaseException, str]] = {}
        self._reaped_order: deque[int] = deque(maxlen=64)

    @property
    def consecutive_crashes(self) -> int:
        return self._consecutive_crashes

    @property
    def circuit_open(self) -> bool:
        return self._circuit_open

    def reset(self) -> None:
        """重置连续崩溃计数、熔断与退避状态（不清空历史 epoch 记录）。"""
        self._consecutive_crashes = 0
        self._circuit_open = False
        self._backoff_until_mono = 0.0

    def record_success(self) -> None:
        """任一 RPC 成功立即清零连续崩溃计数与退避/熔断状态。"""
        self._consecutive_crashes = 0
        self._circuit_open = False
        self._backoff_until_mono = 0.0

    def remaining_backoff(self) -> float:
        return max(0.0, self._backoff_until_mono - self._clock())

    def mark_epoch_reaped(
        self,
        epoch: int,
        primary_exc: BaseException | None,
        *,
        initiator_req_id: str | None = None,
    ) -> None:
        """记录触发主动回收的 (epoch, primary_exc, initiator_req_id)，供同 epoch 被连带唤醒的同伴识别。"""
        if primary_exc is None:
            return
        prev = self._reaped_primary_exc.get(epoch)
        if prev is not None and (prev[1] or not initiator_req_id):
            return
        self._reaped_primary_exc[epoch] = (primary_exc, str(initiator_req_id or ""))
        if prev is None:
            self._reaped_order.append(epoch)
        while len(self._reaped_primary_exc) > 64 and self._reaped_order:
            old_ep = self._reaped_order.popleft()
            if old_ep != epoch:
                self._reaped_primary_exc.pop(old_ep, None)

    def is_collateral_exc(self, epoch: int, exc: BaseException, *, req_id: str = "") -> bool:
        """判断当前 RPC 捕获的异常是否由同一 epoch 的其他调用主动回收连带产生。"""
        entry = self._reaped_primary_exc.get(epoch)
        if entry is None:
            return False
        reaped_exc, initiator_id = entry
        if reaped_exc is not exc or not initiator_id:
            return False
        return not req_id or req_id != initiator_id

    def _backoff_for_retry(self, retry_index: int) -> float:
        idx = min(max(0, retry_index), len(self.backoff_schedule_s) - 1)
        return self.backoff_schedule_s[idx]

    def resolve_timeout(
        self,
        cmd: str,
        *,
        timeout: float | None,
        base_timeout_s: float,
        fp16_warmup_pending: bool = False,
        cold_load_grace_pending: bool = False,
    ) -> float:
        """按当前调用与冷加载/FP16 首包状态动态计算本次迭代的生效超时时间。"""
        if timeout is not None:
            return float(timeout)
        eff = float(base_timeout_s)
        if cmd in _COLD_LOAD_CMDS:
            if fp16_warmup_pending:
                eff = max(eff, self.fp16_warmup_timeout_s)
            elif cold_load_grace_pending:
                eff = max(eff, self.cold_load_timeout_s)
        return eff

    def plan_retry(
        self,
        epoch: int,
        *,
        primary_attempts: int,
        collateral_attempts: int,
        is_collateral: bool,
    ) -> RetryDecision:
        """根据 epoch 归属与计数状态决定本次失败应主重启、同伴跟随重试、耗尽还是熔断。"""
        if self._circuit_open:
            return RetryDecision(
                action="circuit_open",
                consecutive_crashes=self._consecutive_crashes,
                reason=f"推理子进程连续崩溃已达熔断上限（{self._consecutive_crashes}/{self.max_consecutive_crashes}）",
            )
        if epoch in self._restarted_epochs:
            if collateral_attempts >= self.max_collateral_retries:
                return RetryDecision(
                    action="exhausted",
                    consecutive_crashes=self._consecutive_crashes,
                    reason=f"同伴等待重启重试次数耗尽（>{self.max_collateral_retries}）",
                )
            return RetryDecision(
                action="retry_collateral",
                count_restart=False,
                delay_s=self.remaining_backoff(),
                consecutive_crashes=self._consecutive_crashes,
            )

        # 计入连续崩溃（每个 epoch 仅计 1 次，即使单次调用重试耗尽也计数）
        if epoch not in self._counted_epochs:
            self._counted_epochs.append(epoch)
            self._consecutive_crashes += 1
        if self._consecutive_crashes >= self.max_consecutive_crashes:
            self._circuit_open = True
            return RetryDecision(
                action="circuit_open",
                count_restart=False,
                consecutive_crashes=self._consecutive_crashes,
                reason=f"推理子进程连续崩溃达到熔断上限（{self._consecutive_crashes}/{self.max_consecutive_crashes}）",
            )

        # 当前 epoch 尚未有人申报重启：若为连带同伴（如主动方 retry_on_crash=False）则用同伴预算拉起，不白耗主重试额度。
        if is_collateral:
            if collateral_attempts >= self.max_collateral_retries:
                return RetryDecision(
                    action="exhausted",
                    consecutive_crashes=self._consecutive_crashes,
                    reason=f"同伴等待重启重试次数耗尽（>{self.max_collateral_retries}）",
                )
        elif primary_attempts >= self.max_retries_per_call:
            return RetryDecision(
                action="exhausted",
                consecutive_crashes=self._consecutive_crashes,
                reason=f"单次调用重启重试次数耗尽（>{self.max_retries_per_call}）",
            )

        self._restarted_epochs.append(epoch)
        delay = self._backoff_for_retry(primary_attempts)
        self._backoff_until_mono = max(self._backoff_until_mono, self._clock() + delay)
        return RetryDecision(
            action="retry_collateral" if is_collateral else "retry_primary",
            count_restart=True,
            delay_s=self.remaining_backoff(),
            consecutive_crashes=self._consecutive_crashes,
        )


@dataclass
class QueuedCommand:
    """Worker stdin 读线程投递给主推理线程的命令项。"""

    raw_line: str
    req: dict[str, Any] | None = None
    parse_error: Exception | None = None
    prefetched: Any | None = None
    eof: bool = False

    def close_prefetched(self) -> None:
        """安全关闭挂载的未消费预取句柄，确保无孤儿线程与内存泄漏。"""
        handle = self.prefetched
        self.prefetched = None
        close_fn = getattr(handle, "close", None) if handle is not None else None
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


class WorkerCommandIntake:
    """Worker 侧独立 stdin 读线程：控制面快车道、跨 RPC 预取提前启动与线程安全响应写回。"""

    def __init__(
        self,
        in_stream: TextIO,
        out_stream: TextIO,
        *,
        fast_cmds: frozenset[str] = frozenset({"set_pacing", "health"}),
        on_fast_cmd: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        prefetch_cmds: frozenset[str] = frozenset({"run_batch_tagger"}),
        prefetch_starter: Callable[[dict[str, Any]], Any] | None = None,
        on_shutdown: Callable[[], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        max_queue_size: int = 0,
        thread_name: str = "ai-worker-stdin",
    ) -> None:
        self._in_stream = in_stream
        self._out_stream = out_stream
        self._fast_cmds = frozenset(fast_cmds)
        self._on_fast_cmd = on_fast_cmd
        self._prefetch_cmds = frozenset(prefetch_cmds)
        self._prefetch_starter = prefetch_starter
        self._on_shutdown = on_shutdown
        self._on_error = on_error
        self._thread_name = str(thread_name or "ai-worker-stdin")
        self._queue: "queue.Queue[QueuedCommand]" = queue.Queue(maxsize=max(0, int(max_queue_size)))
        self._write_lock = threading.Lock()
        self._fast_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._eof = False
        self._shutdown_seen = False

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def eof(self) -> bool:
        return self._eof

    @property
    def shutdown_seen(self) -> bool:
        return self._shutdown_seen

    def start(self) -> None:
        """幂等启动命名后台 stdin 读线程。"""
        with self._state_lock:
            if self._closed or (self._thread is not None and self._thread.is_alive()):
                return
            self._thread = threading.Thread(target=self._reader_loop, name=self._thread_name, daemon=True)
            self._thread.start()

    def write_response(self, payload: dict[str, Any]) -> None:
        """线程安全地向协议 stdout 写入单行 NDJSON 响应。"""
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            self._out_stream.write(line)
            self._out_stream.flush()

    def write_error(self, req_id: Any, exc: BaseException) -> None:
        """线程安全地向协议 stdout 写入标准化 RPC 错误响应。"""
        self.write_response({"id": req_id, "ok": False, "error": {"code": type(exc).__name__, "message": str(exc)}})

    def _report_error(self, message: str) -> None:
        if self._on_error is not None:
            try:
                self._on_error(message)
            except Exception:
                pass

    def _enqueue(self, item: QueuedCommand) -> None:
        if self._closed:
            item.close_prefetched(); return
        try: self._queue.put(item)
        except Exception: item.close_prefetched(); return
        if self._closed: self._drain_prefetched()

    def _push_eof_sentinel(self) -> None:
        try: self._queue.put_nowait(QueuedCommand(raw_line="", eof=True))
        except queue.Full: pass

    def _drain_prefetched(self) -> None:
        while True:
            try: self._queue.get_nowait().close_prefetched()
            except queue.Empty: break

    def _reader_loop(self) -> None:
        try:
            while not self._closed:
                try:
                    raw_line = self._in_stream.readline()
                except Exception as exc:
                    self._report_error(f"stdin read failed: {type(exc).__name__}: {exc}")
                    break
                if not raw_line:
                    break
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                    if not isinstance(req, dict):
                        raise ValueError("RPC 请求必须为 JSON 对象")
                except Exception as exc:
                    self._enqueue(QueuedCommand(raw_line=line, parse_error=exc))
                    continue

                req_id = req.get("id")
                cmd = str(req.get("cmd") or "").strip()
                params = req.get("params") if isinstance(req.get("params"), dict) else {}
                if cmd in self._fast_cmds and self._on_fast_cmd is not None:
                    self._handle_fast_cmd(req_id, cmd, params)
                    continue
                if cmd == "shutdown":
                    self._shutdown_seen = True
                    if self._on_shutdown is not None:
                        try:
                            self._on_shutdown()
                        except Exception as exc:
                            self._report_error(f"on_shutdown hook failed: {type(exc).__name__}: {exc}")
                    self._enqueue(QueuedCommand(raw_line=line, req=req))
                    continue
                prefetched = self._maybe_start_prefetch(cmd, req)
                self._enqueue(QueuedCommand(raw_line=line, req=req, prefetched=prefetched))
        finally:
            self._eof = True
            self._push_eof_sentinel()

    def _handle_fast_cmd(self, req_id: Any, cmd: str, params: dict[str, Any]) -> None:
        try:
            with self._fast_lock:
                result = self._on_fast_cmd(cmd, params)  # type: ignore[misc]
            self.write_response({"id": req_id, "ok": True, "result": result})
        except Exception as exc:
            self._report_error(f"fast cmd {cmd!r} failed: {type(exc).__name__}: {exc}")
            try:
                self.write_error(req_id, exc)
            except Exception:
                pass

    def _maybe_start_prefetch(self, cmd: str, req: dict[str, Any]) -> Any | None:
        if cmd not in self._prefetch_cmds or self._prefetch_starter is None or self._closed or self._shutdown_seen:
            return None
        try:
            return self._prefetch_starter(req)
        except Exception as exc:
            self._report_error(f"prefetch_starter failed for {cmd!r}: {type(exc).__name__}: {exc}")
            return None

    def get(self, timeout: float | None = None) -> QueuedCommand | None:
        """从队列取出下一条待执行命令；超时或已关闭且队列为空时返回 None。"""
        if self._closed and self._queue.empty():
            return None
        try:
            item = self._queue.get(timeout=timeout)
        except queue.Empty:
            return None
        if self._closed and not item.eof:
            item.close_prefetched()
            return None
        return item

    def close(self, *, join_timeout: float = 0.1) -> None:
        """停止接收并清理全部未消费预取句柄，唤醒阻塞在 get() 的消费线程。"""
        with self._state_lock:
            self._closed = True
            thread = self._thread
        self._drain_prefetched()
        self._push_eof_sentinel()
        if join_timeout > 0.0 and thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=join_timeout)
        self._drain_prefetched()


class AsyncStdoutDispatcher:
    """Client 侧异步 stdout NDJSON 分发器，按响应 id 路由并在 EOF/协议错误时收口全部 pending futures。"""

    def __init__(
        self,
        stdout: asyncio.StreamReader,
        pending: dict[Any, asyncio.Future[dict[str, Any]]],
        *,
        on_fatal: Callable[[Exception], None] | None = None,
        error_factory: Callable[[str, str, bool], Exception] | None = None,
        task_name: str = "ai-worker-stdout",
    ) -> None:
        self._stdout = stdout
        self._pending = pending
        self._on_fatal = on_fatal
        self._error_factory = error_factory
        self._task_name = str(task_name or "ai-worker-stdout")
        self._task: asyncio.Task[None] | None = None
        self._fatal_notified = False

    @property
    def task(self) -> asyncio.Task[None] | None:
        return self._task

    def _make_error(self, message: str, code: str, crashed: bool) -> Exception:
        if self._error_factory is not None:
            return self._error_factory(message, code, crashed)
        return RuntimeError(f"[{code}] {message}")

    def start(self) -> asyncio.Task[None]:
        """幂等启动后台异步 stdout 分发协程。"""
        if self._task is not None and not self._task.done():
            return self._task
        self._task = asyncio.get_running_loop().create_task(self._read_loop(), name=self._task_name)
        return self._task

    def fail_all(self, exc: Exception, *, notify: bool = True) -> None:
        """统一以 exc 失败唤醒并清理全部在途 pending futures，并按需触发一次 on_fatal。"""
        items = list(self._pending.values())
        self._pending.clear()
        for fut in items:
            if not fut.done():
                fut.set_exception(exc)
        if notify and not self._fatal_notified and self._on_fatal is not None:
            self._fatal_notified = True
            try:
                self._on_fatal(exc)
            except Exception:
                pass

    async def stop(self) -> None:
        """取消后台读任务并等待安全退出（不触发 on_fatal）。"""
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _read_loop(self) -> None:
        try:
            while True:
                raw_line = await self._stdout.readline()
                if not raw_line:
                    return self.fail_all(self._make_error("推理子进程意外退出（stdout EOF）", "ProcessCrashed", True))
                try:
                    resp = json.loads(raw_line.decode("utf-8", errors="replace"))
                except Exception as exc:
                    return self.fail_all(self._make_error(f"推理子进程返回非法 JSON: {exc}", "BadProtocol", True))
                if not isinstance(resp, dict):
                    return self.fail_all(self._make_error("推理子进程响应不是 JSON 对象", "BadProtocol", True))
                if "id" not in resp or resp.get("id") is None:
                    return self.fail_all(self._make_error("推理子进程响应缺少 id 字段", "IdMismatch", True))
                req_id = resp["id"]
                fut = self._pending.pop(req_id, None)
                if fut is None:
                    return self.fail_all(self._make_error(f"推理子进程响应 id 不匹配或未知: got={req_id!r}", "IdMismatch", True))
                if not fut.done():
                    fut.set_result(resp)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            self.fail_all(self._make_error(f"推理子进程 stdout 读取失败: {exc}", "PipeBroken", True))
