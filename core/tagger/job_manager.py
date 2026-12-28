# @role: 文件夹级 AI 打标任务队列、互斥锁与 500ms~1s 节流 WS 广播器
"""文件夹级本地 AI 打标异步任务调度器（对齐 `core/series/job_manager.py`）。

职责与不变量：
1. 维护内存 LRU 任务表（上限 50 条，绝不淘汰活跃任务）与 `(source, creator_id)` 活跃互斥索引，
   同文件夹并发重复触发同步抛出 `AiTaggingConflictError`（409 Conflict + 在途 `active_job_id`）。
2. GPU 批打标经 `asyncio.Semaphore(1)` 串行排队，杜绝多文件夹并发抢显存卡顿桌面。
3. 经 `broadcast_cb`（对接 `server.broadcast_sync`）以 `500ms~1s` 窗口节流合并广播
   `ai_tag_progress` 与 `work_tags_updated`，终态立刻推送 `ai_tag_done`。
4. 提供 `restore()` 支持前端页面切走切回后无缝恢复在途/近期任务状态，提供 `cancel_all()` 供停机清理。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import time
import uuid
from typing import Any, Callable

from ..app_config import load_app_settings
from ..db.database import MediaDatabase
from .pipeline import (
    PipelineProgress,
    PipelineResult,
    TaggingJobOptions,
    run_folder_tagging_pipeline,
)
from .worker_client import TaggerWorkerClient

MAX_HISTORY_JOBS = 50
DEFAULT_WS_THROTTLE_S = 0.6  # 600ms，位于 500ms~1s 节流合并区间
ACTIVE_STATUSES = frozenset({"queued", "running"})


class AiTaggingConflictError(RuntimeError):
    """同一 `(source, creator_id)` 文件夹已有在途打标任务时抛出的 409 互斥异常。"""

    status_code: int = 409

    def __init__(self, *, source: str, creator_id: int, active_job_id: str) -> None:
        self.source = str(source)
        self.creator_id = int(creator_id)
        self.active_job_id = str(active_job_id)
        super().__init__(
            f"文件夹 ({self.source}, {self.creator_id}) 已有进行中的 AI 打标任务：{self.active_job_id}"
        )


@dataclass
class AiTaggingJobState:
    """单个文件夹 AI 打标任务的实时状态快照。"""

    job_id: str
    source: str
    creator_id: int
    status: str = "queued"  # queued | running | completed | cancelled | failed
    options: dict[str, Any] = field(default_factory=dict)
    total_works: int = 0
    processed_works: int = 0
    total_media: int = 0
    processed_media: int = 0
    skipped_media: int = 0
    failed_media: int = 0
    active_wd_model: str = ""
    active_face_model: str = ""
    updated_works_count: int = 0
    errors: list[str] = field(default_factory=list)
    error: str = ""
    started_at: int = field(default_factory=lambda: int(time.time()))
    updated_at: int = field(default_factory=lambda: int(time.time()))
    finished_at: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "source": self.source,
            "creator_id": self.creator_id,
            "status": self.status,
            "options": dict(self.options),
            "total_works": self.total_works,
            "processed_works": self.processed_works,
            "total_media": self.total_media,
            "processed_media": self.processed_media,
            "skipped_media": self.skipped_media,
            "failed_media": self.failed_media,
            "active_wd_model": self.active_wd_model,
            "active_face_model": self.active_face_model,
            "updated_works_count": self.updated_works_count,
            "errors": list(self.errors[:10]),
            "error": self.error,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
        }


@dataclass
class _JobRuntime:
    state: AiTaggingJobState
    options: TaggingJobOptions
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    last_ws_emit_mono: float = 0.0
    pending_work_ids: set[int] = field(default_factory=set)
    progress_dirty: bool = False
    flush_handle: asyncio.TimerHandle | None = None


def _sanitize_error_text(exc: BaseException | str) -> str:
    text = str(exc or "").strip().replace("\r", " ").replace("\n", " ")
    if len(text) > 300:
        return text[:297] + "..."
    return text


class AiTaggingJobManager:
    """文件夹级 AI 打标任务队列、互斥锁与节流 WS 广播管理器。"""

    def __init__(
        self,
        *,
        db_provider: Callable[[str], MediaDatabase],
        worker_client: TaggerWorkerClient,
        broadcast_cb: Callable[[dict[str, Any]], None] | None = None,
        settings_provider: Callable[[], dict[str, Any]] | None = None,
        on_library_changed: Callable[[], None] | None = None,
        pipeline_runner: Callable[..., Any] | None = None,
        max_history: int = MAX_HISTORY_JOBS,
        ws_throttle_s: float = DEFAULT_WS_THROTTLE_S,
        max_concurrent_jobs: int = 1,
    ) -> None:
        self._db_provider = db_provider
        self._worker_client = worker_client
        self._broadcast_cb = broadcast_cb
        self._settings_provider = settings_provider or load_app_settings
        self._on_library_changed = on_library_changed
        self._pipeline_runner = pipeline_runner or run_folder_tagging_pipeline
        self._max_history = max(1, int(max_history))
        self._ws_throttle_s = max(0.05, float(ws_throttle_s))
        self._max_concurrent_jobs = max(1, int(max_concurrent_jobs))

        self._jobs: OrderedDict[str, _JobRuntime] = OrderedDict()
        self._active_folders: dict[tuple[str, int], str] = {}
        self._run_sem: asyncio.Semaphore | None = None
        self._bound_loop: asyncio.AbstractEventLoop | None = None

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._run_sem is None or self._bound_loop is not loop:
            self._run_sem = asyncio.Semaphore(self._max_concurrent_jobs)
            self._bound_loop = loop
        return self._run_sem

    def _emit_ws(self, event_type: str, data: dict[str, Any]) -> None:
        if self._broadcast_cb is None:
            return
        try:
            self._broadcast_cb({"type": event_type, "data": data})
        except Exception:
            pass

    def _evict_history(self) -> None:
        while len(self._jobs) > self._max_history:
            evict_id = next(
                (jid for jid, rt in self._jobs.items() if rt.state.status not in ACTIVE_STATUSES),
                None,
            )
            if evict_id is None:
                break
            self._jobs.pop(evict_id, None)

    def _flush_throttled_events(self, rt: _JobRuntime, *, include_progress: bool = True) -> None:
        if rt.flush_handle is not None:
            rt.flush_handle.cancel()
            rt.flush_handle = None
        rt.last_ws_emit_mono = time.monotonic()
        if include_progress and rt.progress_dirty:
            rt.progress_dirty = False
            self._emit_ws("ai_tag_progress", rt.state.to_dict())
        if rt.pending_work_ids:
            wids = sorted(rt.pending_work_ids)
            rt.pending_work_ids.clear()
            self._emit_ws(
                "work_tags_updated",
                {
                    "source": rt.state.source,
                    "creator_id": rt.state.creator_id,
                    "job_id": rt.state.job_id,
                    "work_ids": wids,
                },
            )

    def _schedule_throttled_flush(self, rt: _JobRuntime) -> None:
        now = time.monotonic()
        elapsed = now - rt.last_ws_emit_mono
        if rt.last_ws_emit_mono == 0.0 or elapsed >= self._ws_throttle_s:
            self._flush_throttled_events(rt, include_progress=True)
            return
        if rt.flush_handle is None:
            delay = max(0.01, self._ws_throttle_s - elapsed)
            try:
                loop = asyncio.get_running_loop()
                rt.flush_handle = loop.call_later(delay, self._flush_throttled_events, rt)
            except RuntimeError:
                self._flush_throttled_events(rt, include_progress=True)

    def _resolve_ai_settings(self) -> dict[str, Any]:
        try:
            raw = self._settings_provider() or {}
        except Exception:
            raw = {}
        if isinstance(raw, dict) and isinstance(raw.get("ai_tagging"), dict):
            return dict(raw["ai_tagging"])
        return dict(raw) if isinstance(raw, dict) else {}

    def start_job(self, options: TaggingJobOptions) -> AiTaggingJobState:
        """同步占位互斥并启动文件夹级异步打标任务；同文件夹冲突抛出 `AiTaggingConflictError`。"""
        if not isinstance(options, TaggingJobOptions):
            raise TypeError("options 必须为 TaggingJobOptions 实例")
        folder_key = (options.source, int(options.creator_id))
        active_id = self._active_folders.get(folder_key)
        if active_id is not None:
            existing = self._jobs.get(active_id)
            if existing is not None and existing.state.status in ACTIVE_STATUSES:
                raise AiTaggingConflictError(
                    source=options.source,
                    creator_id=options.creator_id,
                    active_job_id=active_id,
                )
            self._active_folders.pop(folder_key, None)

        ai_cfg = self._resolve_ai_settings()
        job_id = f"aitag_{uuid.uuid4().hex[:12]}"
        now = int(time.time())
        state = AiTaggingJobState(
            job_id=job_id,
            source=options.source,
            creator_id=options.creator_id,
            status="queued",
            options=options.to_dict(),
            active_wd_model=str(ai_cfg.get("active_wd_model") or "wd-eva02-large-v3"),
            active_face_model=str(ai_cfg.get("active_face_model") or "buffalo_l"),
            started_at=now,
            updated_at=now,
        )
        rt = _JobRuntime(state=state, options=options)
        self._active_folders[folder_key] = job_id
        self._jobs[job_id] = rt
        self._jobs.move_to_end(job_id)
        self._evict_history()

        loop = asyncio.get_running_loop()
        rt.task = loop.create_task(self._run_job(rt, ai_cfg), name=f"ai-tag-job-{job_id}")
        return state

    async def _run_job(self, rt: _JobRuntime, ai_cfg: dict[str, Any]) -> None:
        state = rt.state
        folder_key = (state.source, state.creator_id)
        sem = self._get_semaphore()
        try:
            async with sem:
                if rt.cancel_event.is_set():
                    state.status = "cancelled"
                    return
                state.status = "running"
                state.updated_at = int(time.time())
                rt.progress_dirty = True
                self._schedule_throttled_flush(rt)

                db = self._db_provider(state.source)
                if db is None:
                    raise RuntimeError(f"找不到数据源 {state.source} 对应的数据库实例")

                def _on_progress(prog: PipelineProgress) -> None:
                    state.total_works = int(prog.total_works)
                    state.processed_works = int(prog.processed_works)
                    state.total_media = int(prog.total_media)
                    state.processed_media = int(prog.processed_media)
                    state.skipped_media = int(prog.skipped_media)
                    state.failed_media = int(prog.failed_media)
                    state.updated_at = int(time.time())
                    if prog.batch_updated_work_ids:
                        rt.pending_work_ids.update(int(w) for w in prog.batch_updated_work_ids)
                        state.updated_works_count += len(prog.batch_updated_work_ids)
                    rt.progress_dirty = True
                    self._schedule_throttled_flush(rt)

                latest_cfg = self._resolve_ai_settings()
                run_ai_cfg = dict(ai_cfg)
                latest_pacing = latest_cfg.get("pacing_mode")
                if latest_pacing:
                    run_ai_cfg["pacing_mode"] = latest_pacing

                result: PipelineResult = await self._pipeline_runner(
                    db=db,
                    worker_client=self._worker_client,
                    options=rt.options,
                    ai_settings=run_ai_cfg,
                    cancel_event=rt.cancel_event,
                    progress_cb=_on_progress,
                )
                state.total_works = int(result.total_works)
                state.processed_works = int(result.processed_works)
                state.total_media = int(result.total_media)
                state.processed_media = int(result.processed_media)
                state.skipped_media = int(result.skipped_media)
                state.failed_media = int(result.failed_media)
                state.updated_works_count = len(result.updated_work_ids)
                state.errors = [_sanitize_error_text(e) for e in result.errors[:10]]
                state.status = "cancelled" if (result.cancelled or rt.cancel_event.is_set()) else "completed"
        except asyncio.CancelledError:
            state.status = "cancelled"
        except Exception as exc:
            state.status = "failed"
            state.error = _sanitize_error_text(exc)
        finally:
            now = int(time.time())
            state.updated_at = now
            state.finished_at = now
            if self._active_folders.get(folder_key) == state.job_id:
                self._active_folders.pop(folder_key, None)
            # 先刷出剩余合并的 work_tags_updated，再发终态 ai_tag_done
            self._flush_throttled_events(rt, include_progress=False)
            self._emit_ws("ai_tag_done", state.to_dict())
            if state.updated_works_count > 0 and self._on_library_changed is not None:
                try:
                    self._on_library_changed()
                except Exception:
                    pass
            self._evict_history()

    def cancel_job(self, job_id: str) -> AiTaggingJobState | None:
        rt = self._jobs.get(str(job_id or "").strip())
        if rt is None:
            return None
        rt.cancel_event.set()
        # 若仍在排队尚未开始，立即取消任务加快收口
        if rt.state.status == "queued" and rt.task is not None and not rt.task.done():
            rt.task.cancel()
        return rt.state

    async def wait_job(self, job_id: str, *, timeout: float | None = None) -> AiTaggingJobState | None:
        rt = self._jobs.get(str(job_id or "").strip())
        if rt is None:
            return None
        if rt.task is not None:
            if timeout is not None:
                await asyncio.wait_for(asyncio.shield(rt.task), timeout=timeout)
            else:
                await rt.task
        return rt.state

    async def cancel_all(self) -> None:
        """停机或关闭时取消全部在途任务并等待收口。"""
        tasks: list[asyncio.Task[None]] = []
        for rt in list(self._jobs.values()):
            if rt.state.status in ACTIVE_STATUSES:
                rt.cancel_event.set()
                if rt.task is not None and not rt.task.done():
                    tasks.append(rt.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        rt = self._jobs.get(str(job_id or "").strip())
        return rt.state.to_dict() if rt is not None else None

    def get_active_job_for_folder(self, source: str, creator_id: int) -> dict[str, Any] | None:
        key = (str(source or "").strip().lower(), int(creator_id))
        jid = self._active_folders.get(key)
        if not jid:
            return None
        rt = self._jobs.get(jid)
        if rt is None or rt.state.status not in ACTIVE_STATUSES:
            return None
        return rt.state.to_dict()

    def list_jobs(
        self,
        *,
        source: str | None = None,
        creator_id: int | None = None,
        limit: int = MAX_HISTORY_JOBS,
    ) -> list[dict[str, Any]]:
        src_filter = str(source).strip().lower() if source else None
        cid_filter = int(creator_id) if creator_id is not None else None
        out: list[dict[str, Any]] = []
        for rt in reversed(self._jobs.values()):
            if src_filter is not None and rt.state.source != src_filter:
                continue
            if cid_filter is not None and rt.state.creator_id != cid_filter:
                continue
            out.append(rt.state.to_dict())
            if len(out) >= limit:
                break
        return out

    def restore(
        self,
        *,
        source: str | None = None,
        creator_id: int | None = None,
    ) -> dict[str, Any]:
        """前端切换视图返回时恢复当前活跃任务与近期历史任务快照。"""
        jobs = self.list_jobs(source=source, creator_id=creator_id)
        active = [j for j in jobs if j["status"] in ACTIVE_STATUSES]
        recent = [j for j in jobs if j["status"] not in ACTIVE_STATUSES]
        return {
            "active_jobs": active,
            "recent_jobs": recent,
            "total_tracked": len(self._jobs),
        }

    def notify_ui_busy(self, duration_s: float | None = None) -> None:
        """将前端滚动/交互忙碌心跳透传至推理子进程客户端，动态放慢批间 pacing（无活跃任务/跨线程安全、零阻塞）。"""
        worker = self._worker_client
        if worker is None:
            return
        fn = getattr(worker, "notify_ui_busy_nowait", None)
        if not callable(fn):
            return
        bound_loop = getattr(worker, "_bound_loop", None)
        if bound_loop is not None and getattr(worker, "is_running", False):
            try:
                cur_loop = asyncio.get_running_loop()
            except RuntimeError:
                cur_loop = None
            if cur_loop is not bound_loop:
                if not bound_loop.is_closed():
                    try:
                        bound_loop.call_soon_threadsafe(fn, duration_s)
                    except RuntimeError:
                        pass
                return
        try:
            fn(duration_s=duration_s)
        except Exception:
            pass
