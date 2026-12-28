# @role: 新入库作品下载完成校验与防抖自动 AI 打标调度器
"""新入库作品自动 AI 打标调度器（硬约束：必须等单个作品全部媒体落盘完成后再打标）。

职责与不变量：
1. 关闭态零开销：`ai_tagging.auto_tag_on_ingest` 为 `False` 时，`notify_work_event` 立即 O(1) 返回。
2. 严守多库隔离：所有待检项均以 `(source, int(work_id))` 键维护，禁止跨库混查。
3. 完整性门禁 `is_work_download_complete`：
   - 作品不存在或已进回收站 -> 直接丢弃；
   - `extra_metadata_json.download_completed` 显式为 `False` -> 暂缓重试；
   - `media_files` 为空或数量 `< works.media_count` -> 暂缓重试；
   - 任一媒体文件缺失、字节为 0、或存在 `.part`/`.tmp` 临时文件 -> 暂缓重试。
4. 有界防泄漏队列：上限 `max_pending`、最大重试 `max_retries`、存活上限 `ttl_sec`。
5. 全库任务忙碌时自动退避，绝不与全库一键打标抢 GPU。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import json
import os
import threading
import time
from typing import Any, Callable, Iterable

from ..app_config import load_app_settings
from .pipeline import PipelineResult, TaggingJobOptions, run_folder_tagging_pipeline


@dataclass
class _PendingEntry:
    first_seen: float
    retries: int = 0


@dataclass
class _RawWorkRef:
    source: str
    external_work_ids: tuple[str, ...]
    rel_path: str | None


def _extract_ai_cfg(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    if isinstance(raw.get("ai_tagging"), dict):
        return dict(raw["ai_tagging"])
    return dict(raw)


def _resolve_media_abs_path(db: Any, rel_path: str) -> str:
    clean_rel = str(rel_path or "").replace("\\", "/").lstrip("/")
    if not clean_rel:
        return ""
    if os.path.isabs(clean_rel):
        return clean_rel
    resolver = getattr(db, "resolve_media_path", None)
    if callable(resolver):
        try:
            resolved = str(resolver(clean_rel) or "")
            if resolved:
                return resolved
        except Exception:
            pass
    root = ""
    get_root = getattr(db, "get_library_root", None)
    if callable(get_root):
        try:
            root = str(get_root() or "")
        except Exception:
            root = ""
    if not root:
        root = str(getattr(db, "library_root", "") or "")
    if root:
        return os.path.join(root, clean_rel.replace("/", os.sep))
    return clean_rel


def _parse_extra_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def is_work_download_complete(db: Any, work_id: int) -> tuple[bool, str]:
    """检查单个作品的全部媒体文件是否已完整下载落盘。"""
    conn = db._get_conn()
    wrow = conn.execute(
        "SELECT id, media_count, extra_metadata_json, trashed_at, cover_rel_path "
        "FROM works WHERE id = ?",
        (int(work_id),),
    ).fetchone()
    if wrow is None or int(wrow["trashed_at"] or 0) != 0:
        return False, "missing_or_trashed"

    extra = _parse_extra_dict(wrow["extra_metadata_json"])
    if "download_completed" in extra and bool(extra["download_completed"]) is False:
        return False, "download_incomplete"

    media_rows = conn.execute(
        "SELECT id, rel_path, media_type FROM media_files "
        "WHERE work_id = ? ORDER BY media_index ASC, id ASC",
        (int(work_id),),
    ).fetchall()
    if not media_rows:
        return False, "no_media_files"

    expected_count = int(wrow["media_count"] or 0)
    if expected_count > 0 and len(media_rows) < expected_count:
        return False, "media_count_mismatch"

    for mr in media_rows:
        rel_path = str(mr["rel_path"] or "").strip()
        abs_path = _resolve_media_abs_path(db, rel_path)
        if not abs_path:
            return False, "file_not_ready"
        if os.path.exists(abs_path + ".part") or os.path.exists(abs_path + ".tmp"):
            return False, "file_not_ready"
        if not os.path.isfile(abs_path):
            return False, "file_not_ready"
        try:
            if os.path.getsize(abs_path) <= 0:
                return False, "file_not_ready"
        except OSError:
            return False, "file_not_ready"

    return True, "ready"


class AutoIngestTagger:
    """监听新入库与落盘事件，在作品全部媒体完成后防抖自动打标。"""

    def __init__(
        self,
        *,
        hub: Any,
        worker_client: Any,
        settings_getter: Callable[[], dict[str, Any]] | None = None,
        emit_ws: Callable[[dict[str, Any]], None] | None = None,
        on_library_changed: Callable[[], None] | None = None,
        is_library_busy: Callable[[], bool] | None = None,
        pipeline_runner: Callable[..., Any] | None = None,
        debounce_sec: float = 2.5,
        retry_delay_sec: float = 5.0,
        max_pending: int = 2000,
        max_retries: int = 12,
        ttl_sec: float = 1800.0,
    ) -> None:
        self._hub = hub
        self._worker_client = worker_client
        self._settings_getter = settings_getter or load_app_settings
        self._emit_ws_cb = emit_ws
        self._on_library_changed = on_library_changed
        self._is_library_busy = is_library_busy
        self._pipeline_runner = pipeline_runner or run_folder_tagging_pipeline
        self._debounce_sec = max(0.01, float(debounce_sec))
        self._retry_delay_sec = max(0.02, float(retry_delay_sec))
        self._max_pending = max(1, int(max_pending))
        self._max_retries = max(1, int(max_retries))
        self._ttl_sec = max(1.0, float(ttl_sec))

        self._lock = threading.Lock()
        self._pending: OrderedDict[tuple[str, int], _PendingEntry] = OrderedDict()
        self._pending_refs: list[_RawWorkRef] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._timer_handle: asyncio.TimerHandle | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._cancel_event: asyncio.Event | None = None
        self._shutting_down = False

    def bind_loop(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        if loop is not None:
            self._loop = loop
            return
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass

    def _get_ai_cfg(self) -> dict[str, Any]:
        try:
            return _extract_ai_cfg(self._settings_getter())
        except Exception:
            return {}

    def _is_enabled(self) -> bool:
        return bool(self._get_ai_cfg().get("auto_tag_on_ingest", False))

    def _emit_ws(self, event_type: str, data: dict[str, Any]) -> None:
        if self._emit_ws_cb is None:
            return
        try:
            self._emit_ws_cb({"type": event_type, "data": data})
        except Exception:
            pass

    def _notify_library_changed(self) -> None:
        if self._on_library_changed is None:
            return
        try:
            self._on_library_changed()
        except Exception:
            pass

    def _enqueue_pending_locked(self, key: tuple[str, int], now: float) -> None:
        if key in self._pending:
            self._pending.move_to_end(key)
            return
        while len(self._pending) >= self._max_pending:
            self._pending.popitem(last=False)
        self._pending[key] = _PendingEntry(first_seen=now, retries=0)

    def _schedule_timer_on_loop(self, delay_sec: float) -> None:
        if self._shutting_down:
            return
        if self._timer_handle is not None:
            self._timer_handle.cancel()
            self._timer_handle = None
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        self._timer_handle = loop.call_later(delay_sec, self._on_timer_fired)

    def _schedule_timer(self, delay_sec: float) -> None:
        if self._shutting_down:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None:
            self._loop = running
            self._schedule_timer_on_loop(delay_sec)
            return
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._schedule_timer_on_loop, delay_sec)
            except RuntimeError:
                pass

    def _on_timer_fired(self) -> None:
        self._timer_handle = None
        if self._shutting_down:
            return
        if self._flush_task is not None and not self._flush_task.done():
            # 若已有 flush 正在运行，稍后补检新到达的事件
            self._schedule_timer_on_loop(self._retry_delay_sec)
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        if self._cancel_event is None:
            self._cancel_event = asyncio.Event()
        self._flush_task = loop.create_task(self._flush_once(), name="ai-auto-tag-flush")

    def notify_work_event(
        self,
        source: str,
        work_ids: Iterable[int] | None = None,
        external_work_ids: Iterable[str] | None = None,
        rel_path: str | None = None,
    ) -> None:
        """线程/协程安全的 O(1) 入库通知入口；关闭态零开销直接返回。"""
        if self._shutting_down or not self._is_enabled():
            return
        src = str(source or "").strip().lower()
        if not src:
            return

        now = time.monotonic()
        direct_ids: list[int] = []
        if work_ids is not None:
            for raw_wid in work_ids:
                try:
                    wid = int(raw_wid)
                    if wid > 0:
                        direct_ids.append(wid)
                except (TypeError, ValueError):
                    continue

        ext_ids: tuple[str, ...] = ()
        if external_work_ids is not None:
            cleaned: list[str] = []
            for raw_ext in external_work_ids:
                s = str(raw_ext or "").strip()
                if s:
                    cleaned.append(s)
            ext_ids = tuple(cleaned)

        clean_rel = str(rel_path or "").strip() or None
        if not direct_ids and not ext_ids and not clean_rel:
            return

        with self._lock:
            for wid in direct_ids:
                self._enqueue_pending_locked((src, wid), now)
            if ext_ids or clean_rel:
                if len(self._pending_refs) >= self._max_pending:
                    del self._pending_refs[0]
                self._pending_refs.append(
                    _RawWorkRef(source=src, external_work_ids=ext_ids, rel_path=clean_rel)
                )

        self._schedule_timer(self._debounce_sec)

    def _resolve_and_check_sync(self) -> tuple[dict[str, list[int]], bool]:
        """在工作线程解析待定引用并校验所有待检作品是否已完成下载。"""
        with self._lock:
            refs = list(self._pending_refs)
            self._pending_refs.clear()
            pending_items = list(self._pending.items())
            self._pending.clear()

        now = time.monotonic()
        merged: OrderedDict[tuple[str, int], _PendingEntry] = OrderedDict(pending_items)

        # 解析 external_work_ids / rel_path -> (source, work_id)
        for ref in refs:
            try:
                db = self._hub.get_db(ref.source)
            except Exception:
                continue
            conn = db._get_conn()
            if ref.external_work_ids:
                rows = conn.execute(
                    "SELECT id FROM works WHERE source = ? AND work_id IN (SELECT value FROM json_each(?))",
                    (ref.source, json.dumps(list(ref.external_work_ids))),
                ).fetchall()
                for r in rows:
                    key = (ref.source, int(r["id"]))
                    if key not in merged:
                        while len(merged) >= self._max_pending:
                            merged.popitem(last=False)
                        merged[key] = _PendingEntry(first_seen=now, retries=0)
            if ref.rel_path:
                norm_rel = ref.rel_path.replace("\\", "/")
                rows = conn.execute(
                    "SELECT work_id FROM media_files WHERE rel_path = ? OR rel_path = ?",
                    (ref.rel_path, norm_rel),
                ).fetchall()
                for r in rows:
                    key = (ref.source, int(r["work_id"]))
                    if key not in merged:
                        while len(merged) >= self._max_pending:
                            merged.popitem(last=False)
                        merged[key] = _PendingEntry(first_seen=now, retries=0)

        ready_by_source: dict[str, list[int]] = {}
        keep_pending: list[tuple[tuple[str, int], _PendingEntry]] = []

        for (src, wid), entry in merged.items():
            if (now - entry.first_seen) >= self._ttl_sec or entry.retries >= self._max_retries:
                continue
            try:
                db = self._hub.get_db(src)
            except Exception:
                continue
            complete, reason = is_work_download_complete(db, wid)
            if complete:
                ready_by_source.setdefault(src, []).append(wid)
            elif reason == "missing_or_trashed":
                continue
            else:
                entry.retries += 1
                if entry.retries < self._max_retries:
                    keep_pending.append(((src, wid), entry))

        with self._lock:
            for key, entry in keep_pending:
                if key not in self._pending:
                    while len(self._pending) >= self._max_pending:
                        self._pending.popitem(last=False)
                    self._pending[key] = entry
            has_remaining = bool(self._pending or self._pending_refs)

        return ready_by_source, has_remaining

    def _requeue_ready_items(self, ready_by_source: dict[str, list[int]]) -> None:
        now = time.monotonic()
        with self._lock:
            for src, wids in ready_by_source.items():
                for wid in wids:
                    self._enqueue_pending_locked((src, wid), now)

    async def _flush_once(self) -> None:
        if self._shutting_down:
            return
        if not self._is_enabled():
            with self._lock:
                self._pending.clear()
                self._pending_refs.clear()
            return

        ai_cfg = self._get_ai_cfg()
        enable_face = bool(ai_cfg.get("enable_face_extract", False))
        run_ai_cfg = dict(ai_cfg)
        run_ai_cfg["pacing_mode"] = "balanced"
        run_ai_cfg["allow_live_pacing_switch"] = False
        cancel_event = self._cancel_event or asyncio.Event()

        try:
            ready_by_source, has_remaining = await asyncio.to_thread(self._resolve_and_check_sync)
            if self._shutting_down:
                return

            if ready_by_source:
                if callable(self._is_library_busy) and self._is_library_busy():
                    self._requeue_ready_items(ready_by_source)
                    has_remaining = True
                else:
                    for src, wids in ready_by_source.items():
                        if self._shutting_down or cancel_event.is_set():
                            break
                        try:
                            db = self._hub.get_db(src)
                        except Exception:
                            continue
                        opts = TaggingJobOptions(
                            source=src,
                            creator_id=None,
                            work_ids=sorted(set(wids)),
                            enable_wd14=True,
                            enable_face_extract=enable_face,
                            gallery_sampling="adaptive",
                            include_video_keyframes=True,
                        )
                        result: PipelineResult = await self._pipeline_runner(
                            db=db,
                            worker_client=self._worker_client,
                            options=opts,
                            ai_settings=run_ai_cfg,
                            cancel_event=cancel_event,
                        )
                        if result.updated_work_ids:
                            self._emit_ws(
                                "work_ai_updated",
                                {"source": src, "work_ids": list(result.updated_work_ids)},
                            )
                            self._notify_library_changed()

            if has_remaining and not self._shutting_down:
                self._schedule_timer(self._retry_delay_sec)
        except asyncio.CancelledError:
            pass
        except Exception:
            with self._lock:
                has_more = bool(self._pending or self._pending_refs)
            if has_more and not self._shutting_down:
                self._schedule_timer(self._retry_delay_sec)

    async def shutdown(self) -> None:
        """取消防抖/重试定时器与活跃任务，确保无悬挂协程或线程。"""
        self._shutting_down = True
        if self._cancel_event is not None:
            self._cancel_event.set()
        if self._timer_handle is not None:
            self._timer_handle.cancel()
            self._timer_handle = None
        task = self._flush_task
        self._flush_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=3.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        with self._lock:
            self._pending.clear()
            self._pending_refs.clear()
