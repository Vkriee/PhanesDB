# @role: 全库一键 AI 打标管理器、方案 A 统计与实时速度 WS 广播器
"""全库一键 AI 打标任务管理器（方案 A 精确统计、分库分片、断点续跑与实时速度）。

职责与不变量：
1. 统计口径（方案 A）：
   - 遍历 `hub.all_dbs()` 每个分库，仅统计 `trashed_at = 0 AND cover_rel_path != ''` 的作品。
   - 非图集作品计全部非视频图片；图集作品计 `select_work_media_for_tagging(..., gallery_sampling="sample_k")` 抽样张数。
   - `tagged_images` 为目标图片中 `wd_done = 1 AND wd_model == active_wd_model` 的数量。
2. 并发互斥：同一时刻最多 1 个活跃全库任务，重复触发抛出 `AiLibraryTagConflictError`（409）。
3. 实时速度：基于最近 12 秒滑动窗口 `(mono_ts, delta_count)` 计算 `speed_ips`。
4. WS 节流广播：运行中以 >=250ms 间隔发送 `ai_library_tag_progress`，起止必发，终态发送 `ai_library_tag_done`。
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import json
import time
from typing import Any, Callable
import uuid

from ..app_config import load_app_settings
from ..db.ai_tag_failures import count_failed_ai_works_sync, query_failed_ai_works_sync
from ..db.capabilities import load_manifest_capabilities
from .pipeline import (
    PipelineProgress,
    PipelineResult,
    TaggingJobOptions,
    run_folder_tagging_pipeline,
    select_work_media_for_tagging,
)

ACTIVE_STATUSES = frozenset({"queued", "running"})
DEFAULT_ACTIVE_WD_MODEL = "wd-eva02-large-v3"
DEFAULT_CHUNK_SIZE = 64
MAX_MODE_CHUNK_SIZE = 256
DEFAULT_WS_THROTTLE_S = 0.25
DEFAULT_SPEED_WINDOW_S = 12.0


class AiLibraryTagConflictError(RuntimeError):
    """已有活跃全库 AI 打标任务时抛出的 409 互斥异常。"""

    status_code: int = 409

    def __init__(self, *, active_job_id: str) -> None:
        self.active_job_id = str(active_job_id)
        super().__init__(f"全库 AI 打标任务已在运行中：{self.active_job_id}")


@dataclass
class _LibraryJobState:
    job_id: str = ""
    status: str = "idle"  # idle | queued | running | completed | cancelled | failed
    total_images: int = 0
    tagged_images: int = 0
    pending_images: int = 0
    processed_in_run: int = 0
    failed_in_run: int = 0
    percent: float = 0.0
    speed_ips: float = 0.0
    current_source: str = ""
    started_at: int = 0
    updated_at: int = 0
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "total_images": int(self.total_images),
            "tagged_images": int(self.tagged_images),
            "pending_images": int(self.pending_images),
            "processed_in_run": int(self.processed_in_run),
            "failed_in_run": int(self.failed_in_run),
            "percent": float(self.percent),
            "speed_ips": float(self.speed_ips),
            "current_source": self.current_source,
            "started_at": int(self.started_at),
            "updated_at": int(self.updated_at),
            "error": self.error,
        }


def _sanitize_error_text(exc: BaseException | str) -> str:
    text = str(exc or "").strip().replace("\r", " ").replace("\n", " ")
    if len(text) > 300:
        return text[:297] + "..."
    return text


def _calc_percent(tagged: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round(min(max(tagged, 0), total) * 100.0 / total, 2)


def _extract_ai_cfg(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    if isinstance(raw.get("ai_tagging"), dict):
        return dict(raw["ai_tagging"])
    return dict(raw)


def _resolve_active_wd_model(ai_cfg: dict[str, Any] | None) -> str:
    cfg = _extract_ai_cfg(ai_cfg)
    return str(cfg.get("active_wd_model") or DEFAULT_ACTIVE_WD_MODEL).strip() or DEFAULT_ACTIVE_WD_MODEL


def _resolve_is_gallery(db: Any, source: str) -> bool:
    getter = getattr(db, "get_capabilities", None)
    if callable(getter):
        try:
            caps = getter(source or None)
            if caps is not None and hasattr(caps, "work_as_folder"):
                return bool(caps.work_as_folder)
        except Exception:
            pass
    caps_attr = getattr(db, "capabilities", None)
    if caps_attr is not None and hasattr(caps_attr, "work_as_folder"):
        return bool(caps_attr.work_as_folder)
    if source:
        return bool(load_manifest_capabilities(source).work_as_folder)
    return False


def _iter_hub_databases(hub: Any) -> list[tuple[str, Any]]:
    fn = getattr(hub, "all_dbs", None)
    if callable(fn):
        return list(fn())
    fn_alt = getattr(hub, "all_databases", None)
    if callable(fn_alt):
        return list(fn_alt())
    return []


def _scan_db_targets_sync(
    db: Any,
    source: str,
    active_wd_model: str,
) -> tuple[list[int], int, int]:
    """扫描单个分库按方案 A 口径计算目标图片数、已打标数与待打标作品列表。"""
    conn = db._get_conn()
    work_rows = conn.execute(
        "SELECT id FROM works WHERE trashed_at = 0 AND cover_rel_path != '' ORDER BY id ASC"
    ).fetchall()
    if not work_rows:
        return [], 0, 0

    work_ids = [int(r["id"]) for r in work_rows]
    media_rows = conn.execute(
        "SELECT id, work_id, media_index, rel_path, media_type FROM media_files "
        "WHERE work_id IN (SELECT value FROM json_each(?)) "
        "ORDER BY work_id ASC, media_index ASC, id ASC",
        (json.dumps(work_ids),),
    ).fetchall()

    by_work: dict[int, list[dict[str, Any]]] = {}
    for mr in media_rows:
        by_work.setdefault(int(mr["work_id"]), []).append(dict(mr))

    is_gallery = _resolve_is_gallery(db, source)
    sampled_rows: list[dict[str, Any]] = []
    for wid in work_ids:
        w_media = by_work.get(wid) or []
        if not w_media:
            continue
        sampled_rows.extend(
            select_work_media_for_tagging(
                w_media,
                is_gallery=is_gallery,
                gallery_sampling="adaptive",
            )
        )

    if not sampled_rows:
        return [], 0, 0

    sampled_mids = [int(r["id"]) for r in sampled_rows]
    done_mids: set[int] = set()
    errored_mids: set[int] = set()
    for st in conn.execute(
        "SELECT media_id, wd_done, wd_model, wd_error FROM media_ai_state "
        "WHERE media_id IN (SELECT value FROM json_each(?))",
        (json.dumps(sampled_mids),),
    ).fetchall():
        mid = int(st["media_id"])
        if int(st["wd_done"] or 0) == 1 and str(st["wd_model"] or "").strip() == active_wd_model:
            done_mids.add(mid)
        if str(st["wd_error"] or "").strip() != "":
            errored_mids.add(mid)

    total_images = len(sampled_rows)
    tagged_images = len(done_mids)
    healthy_wids: set[int] = set()
    failed_retry_wids: set[int] = set()
    for r in sampled_rows:
        mid = int(r["id"])
        if mid in done_mids:
            continue
        wid = int(r["work_id"])
        if mid in errored_mids:
            failed_retry_wids.add(wid)
            healthy_wids.discard(wid)
        elif wid not in failed_retry_wids:
            healthy_wids.add(wid)
    return sorted(healthy_wids) + sorted(failed_retry_wids), total_images, tagged_images


def compute_library_stats_sync(
    hub: Any,
    ai_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """同步计算全库方案 A 目标图片数、已打标数、待打标数与百分比。"""
    active_wd_model = _resolve_active_wd_model(ai_cfg)
    total_images = 0
    tagged_images = 0
    for source, db in _iter_hub_databases(hub):
        _, db_total, db_tagged = _scan_db_targets_sync(db, source, active_wd_model)
        total_images += db_total
        tagged_images += db_tagged

    pending_images = max(0, total_images - tagged_images)
    return {
        "total_images": total_images,
        "tagged_images": tagged_images,
        "pending_images": pending_images,
        "percent": _calc_percent(tagged_images, total_images),
        "active_wd_model": active_wd_model,
        "failed_works_count": count_failed_ai_works_sync(hub),
    }


class AiLibraryTaggingManager:
    """全库一键 AI 打标异步调度与实时进度管理器。"""

    def __init__(
        self,
        *,
        hub: Any,
        worker_client: Any,
        settings_provider: Callable[[], dict[str, Any]] | None = None,
        broadcast_cb: Callable[[dict[str, Any]], None] | None = None,
        on_library_changed: Callable[[], None] | None = None,
        job_manager: Any | None = None,
        pipeline_runner: Callable[..., Any] | None = None,
        chunk_size: int | None = None,
        ws_throttle_s: float = DEFAULT_WS_THROTTLE_S,
        speed_window_s: float = DEFAULT_SPEED_WINDOW_S,
    ) -> None:
        self._hub = hub
        self._worker_client = worker_client
        self._settings_provider = settings_provider or load_app_settings
        self._broadcast_cb = broadcast_cb
        self._on_library_changed = on_library_changed
        self._job_manager = job_manager
        self._pipeline_runner = pipeline_runner or run_folder_tagging_pipeline
        if chunk_size is None:
            self._custom_chunk_size = False
            self._chunk_size = DEFAULT_CHUNK_SIZE
        else:
            self._custom_chunk_size = True
            self._chunk_size = max(1, int(chunk_size))
        self._ws_throttle_s = max(0.25, float(ws_throttle_s))
        self._speed_window_s = max(1.0, float(speed_window_s))

        self._state = _LibraryJobState()
        self._cancel_event: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._last_ws_emit_mono: float = 0.0
        self._run_start_mono: float = 0.0
        self._speed_samples: deque[tuple[float, int]] = deque()
        self._active_wd_model: str = DEFAULT_ACTIVE_WD_MODEL
        self._cached_stats: dict[str, Any] | None = None

    def _resolve_ai_cfg(self, override: dict[str, Any] | None = None) -> dict[str, Any]:
        if override is not None:
            return _extract_ai_cfg(override)
        try:
            raw = self._settings_provider() or {}
        except Exception:
            raw = {}
        return _extract_ai_cfg(raw)

    def _resolve_chunk_size(self, fallback_cfg: dict[str, Any] | None = None) -> int:
        if self._custom_chunk_size:
            return self._chunk_size
        latest_cfg = self._resolve_ai_cfg()
        mode = latest_cfg.get("pacing_mode")
        if not mode and fallback_cfg:
            mode = fallback_cfg.get("pacing_mode")
        if str(mode or "").strip().lower() == "max":
            return MAX_MODE_CHUNK_SIZE
        return DEFAULT_CHUNK_SIZE

    def _emit_ws(self, event_type: str, data: dict[str, Any]) -> None:
        if self._broadcast_cb is None:
            return
        try:
            self._broadcast_cb({"type": event_type, "data": data})
        except Exception:
            pass

    def _notify_library_changed(self) -> None:
        if self._on_library_changed is None:
            return
        try:
            self._on_library_changed()
        except Exception:
            pass

    def _record_speed_delta(self, delta: int) -> None:
        if delta <= 0:
            return
        now = time.monotonic()
        self._speed_samples.append((now, int(delta)))
        self._prune_speed_window(now)

    def _prune_speed_window(self, now: float) -> None:
        cutoff = now - self._speed_window_s
        while self._speed_samples and self._speed_samples[0][0] < cutoff:
            self._speed_samples.popleft()

    def _compute_speed_ips(self) -> float:
        if self._state.processed_in_run <= 0:
            return 0.0
        now = time.monotonic()
        self._prune_speed_window(now)
        if not self._speed_samples:
            return 0.0
        window_processed = sum(d for _, d in self._speed_samples)
        if window_processed <= 0:
            return 0.0
        oldest_ts = self._speed_samples[0][0]
        span = min(self._speed_window_s, max(now - self._run_start_mono, now - oldest_ts))
        return round(window_processed / max(span, 0.25), 2)

    def _sync_derived_fields(self) -> None:
        self._state.pending_images = max(0, self._state.total_images - self._state.tagged_images)
        self._state.percent = _calc_percent(self._state.tagged_images, self._state.total_images)
        self._state.speed_ips = self._compute_speed_ips()
        self._state.updated_at = int(time.time())

    def _emit_progress(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and self._last_ws_emit_mono > 0.0 and (now - self._last_ws_emit_mono) < self._ws_throttle_s:
            return
        self._sync_derived_fields()
        self._last_ws_emit_mono = now
        self._emit_ws("ai_library_tag_progress", self._state.to_dict())

    def _get_job_manager_semaphore(self) -> asyncio.Semaphore | None:
        jm = self._job_manager
        if jm is None:
            return None
        getter = getattr(jm, "_get_semaphore", None)
        if callable(getter):
            try:
                return getter()
            except Exception:
                return None
        return None

    def is_busy(self) -> bool:
        return self._state.status in ACTIVE_STATUSES

    def get_job_snapshot(self) -> dict[str, Any]:
        if self.is_busy():
            self._state.speed_ips = self._compute_speed_ips()
        return self._state.to_dict()

    def start_library_job(
        self,
        *,
        ai_settings: dict[str, Any] | None = None,
        initial_stats: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """启动全库一键打标异步任务；已有活跃任务时抛出 `AiLibraryTagConflictError`。"""
        if self.is_busy():
            raise AiLibraryTagConflictError(active_job_id=self._state.job_id)

        ai_cfg = self._resolve_ai_cfg(ai_settings)
        active_wd = _resolve_active_wd_model(ai_cfg)
        self._active_wd_model = active_wd

        now_ts = int(time.time())
        self._run_start_mono = time.monotonic()
        self._last_ws_emit_mono = 0.0
        self._speed_samples.clear()

        init_total = int(initial_stats.get("total_images") or 0) if initial_stats else 0
        init_tagged = int(initial_stats.get("tagged_images") or 0) if initial_stats else 0
        init_pending = max(0, init_total - init_tagged)

        self._state = _LibraryJobState(
            job_id=f"ailib_{uuid.uuid4().hex[:12]}",
            status="queued",
            total_images=init_total,
            tagged_images=init_tagged,
            pending_images=init_pending,
            processed_in_run=0,
            failed_in_run=0,
            percent=_calc_percent(init_tagged, init_total),
            speed_ips=0.0,
            current_source="",
            started_at=now_ts,
            updated_at=now_ts,
            error="",
        )
        self._cancel_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        self._task = loop.create_task(
            self._run_job(ai_cfg=ai_cfg, active_wd_model=active_wd, cancel_event=self._cancel_event),
            name=f"ai-lib-tag-{self._state.job_id}",
        )
        return self._state.to_dict()

    async def _run_job(
        self,
        *,
        ai_cfg: dict[str, Any],
        active_wd_model: str,
        cancel_event: asyncio.Event,
    ) -> None:
        any_updated = False
        enable_face = bool(ai_cfg.get("enable_face_extract", False))
        try:
            self._state.status = "running"
            # 先执行一次精确扫描并得到每个分库的待打标作品列表
            db_plans: list[tuple[str, Any, list[int]]] = []
            total_images = 0
            tagged_images = 0
            for source, db in _iter_hub_databases(self._hub):
                if cancel_event.is_set():
                    break
                pending_wids, db_total, db_tagged = await asyncio.to_thread(
                    _scan_db_targets_sync, db, source, active_wd_model
                )
                total_images += db_total
                tagged_images += db_tagged
                if pending_wids:
                    db_plans.append((source, db, pending_wids))

            self._state.total_images = total_images
            self._state.tagged_images = tagged_images
            self._state.pending_images = max(0, total_images - tagged_images)
            self._state.percent = _calc_percent(tagged_images, total_images)
            self._cached_stats = {
                "total_images": total_images,
                "tagged_images": tagged_images,
                "pending_images": self._state.pending_images,
                "percent": self._state.percent,
                "active_wd_model": active_wd_model,
            }
            self._emit_progress(force=True)

            if cancel_event.is_set():
                self._state.status = "cancelled"
                return

            sem = self._get_job_manager_semaphore()
            for source, db, pending_wids in db_plans:
                if cancel_event.is_set():
                    self._state.status = "cancelled"
                    return
                self._state.current_source = source
                idx = 0
                while idx < len(pending_wids):
                    if cancel_event.is_set():
                        self._state.status = "cancelled"
                        return
                    step = self._resolve_chunk_size(ai_cfg)
                    chunk_wids = pending_wids[idx : idx + step]
                    idx += step
                    chunk_prev_processed = 0
                    chunk_prev_failed = 0

                    def _on_progress(prog: PipelineProgress) -> None:
                        nonlocal chunk_prev_processed, chunk_prev_failed
                        cur_p = int(prog.processed_media)
                        cur_f = int(prog.failed_media)
                        delta_p = max(0, cur_p - chunk_prev_processed)
                        delta_f = max(0, cur_f - chunk_prev_failed)
                        chunk_prev_processed = max(chunk_prev_processed, cur_p)
                        chunk_prev_failed = max(chunk_prev_failed, cur_f)
                        if delta_p > 0:
                            self._state.processed_in_run += delta_p
                            self._state.tagged_images = min(
                                self._state.total_images,
                                self._state.tagged_images + delta_p,
                            )
                            self._record_speed_delta(delta_p)
                        if delta_f > 0:
                            self._state.failed_in_run += delta_f
                        self._emit_progress(force=False)

                    opts = TaggingJobOptions(
                        source=source,
                        creator_id=None,
                        work_ids=chunk_wids,
                        enable_wd14=True,
                        enable_face_extract=enable_face,
                        gallery_sampling="adaptive",
                        include_video_keyframes=True,
                    )

                    def _build_chunk_ai_cfg() -> dict[str, Any]:
                        latest_cfg = self._resolve_ai_cfg()
                        chunk_ai_cfg = dict(ai_cfg)
                        latest_pacing = latest_cfg.get("pacing_mode")
                        if latest_pacing:
                            chunk_ai_cfg["pacing_mode"] = latest_pacing
                        chunk_ai_cfg["allow_live_pacing_switch"] = True
                        return chunk_ai_cfg

                    if sem is not None:
                        async with sem:
                            if cancel_event.is_set():
                                self._state.status = "cancelled"
                                return
                            result: PipelineResult = await self._pipeline_runner(
                                db=db,
                                worker_client=self._worker_client,
                                options=opts,
                                ai_settings=_build_chunk_ai_cfg(),
                                cancel_event=cancel_event,
                                progress_cb=_on_progress,
                            )
                    else:
                        result = await self._pipeline_runner(
                            db=db,
                            worker_client=self._worker_client,
                            options=opts,
                            ai_settings=_build_chunk_ai_cfg(),
                            cancel_event=cancel_event,
                            progress_cb=_on_progress,
                        )

                    # 兼容未通过 progress_cb 上报全部增量的 pipeline_runner 实现
                    rem_p = max(0, int(result.processed_media) - chunk_prev_processed)
                    rem_f = max(0, int(result.failed_media) - chunk_prev_failed)
                    if rem_p > 0:
                        self._state.processed_in_run += rem_p
                        self._state.tagged_images = min(
                            self._state.total_images,
                            self._state.tagged_images + rem_p,
                        )
                        self._record_speed_delta(rem_p)
                    if rem_f > 0:
                        self._state.failed_in_run += rem_f

                    if result.updated_work_ids:
                        any_updated = True

                    self._emit_progress(force=False)
                    if result.cancelled or cancel_event.is_set():
                        self._state.status = "cancelled"
                        return

            self._state.status = "completed"
        except asyncio.CancelledError:
            self._state.status = "cancelled"
        except Exception as exc:
            self._state.status = "failed"
            self._state.error = _sanitize_error_text(exc)
        finally:
            self._state.current_source = ""
            self._sync_derived_fields()
            self._cached_stats = {
                "total_images": self._state.total_images,
                "tagged_images": self._state.tagged_images,
                "pending_images": self._state.pending_images,
                "percent": self._state.percent,
                "active_wd_model": active_wd_model,
            }
            if any_updated:
                self._notify_library_changed()
            self._emit_ws("ai_library_tag_done", self._state.to_dict())

    def cancel_library_job(self) -> dict[str, Any]:
        """协作取消当前全库打标任务并返回最新状态快照。"""
        if self._cancel_event is not None:
            self._cancel_event.set()
        if self._state.status == "queued" and self._task is not None and not self._task.done():
            self._task.cancel()
        return self.get_job_snapshot()

    async def get_stats_async(self) -> dict[str, Any]:
        ai_cfg = self._resolve_ai_cfg()
        if self.is_busy():
            failed_count = await asyncio.to_thread(count_failed_ai_works_sync, self._hub)
            return {
                "total_images": int(self._state.total_images),
                "tagged_images": int(self._state.tagged_images),
                "pending_images": max(0, int(self._state.total_images) - int(self._state.tagged_images)),
                "percent": _calc_percent(self._state.tagged_images, self._state.total_images),
                "active_wd_model": _resolve_active_wd_model(ai_cfg),
                "failed_works_count": failed_count,
            }
        stats = await asyncio.to_thread(compute_library_stats_sync, self._hub, ai_cfg)
        self._cached_stats = dict(stats)
        return stats

    async def get_failed_works_async(
        self,
        *,
        limit: int = 60,
        offset: int = 0,
        source: str | None = None,
    ) -> dict[str, Any]:
        """跨分库分页查询当前存在 WD14 失败记录且未入回收站的作品。"""
        return await asyncio.to_thread(
            query_failed_ai_works_sync,
            self._hub,
            limit=limit,
            offset=offset,
            source=source,
        )

    async def get_status_async(self) -> dict[str, Any]:
        """返回全库统计与当前/最近全库任务快照（运行中免全表扫描）。"""
        stats = await self.get_stats_async()
        return {
            "stats": stats,
            "job": self.get_job_snapshot(),
        }

    async def shutdown(self) -> None:
        """优雅取消活跃全库任务并等待完全退出。"""
        if self._cancel_event is not None:
            self._cancel_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
            except asyncio.TimeoutError:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            except (asyncio.CancelledError, Exception):
                pass
