# @role: 全库 0-GPU 内容分级微批异步重算管理器与 WS 进度广播器
"""全库 0-GPU 内容分级微批异步重算服务。

职责与不变量：
- 基于已落库的 WD14 四类概率与标签置信度，在零 GPU 推理前提下按微批重算 media_ai_state 与 work_ai_summary 分级。
- 严格保护：rating_locked=1 永不覆盖（计入 locked_skipped）、r18g 永不降级、遗留空概率且未命中裸露标签的行保持原值。
- 仅写 diff-only 变更；整批无变化时不获取 db._write_lock。
- 纯计算与 SQL 读写均在 asyncio.to_thread 中执行，批间让出事件循环并支持协作取消。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import math
import time
from typing import Any, Callable
import uuid

from ..app_config import load_app_settings
from ..db.ai_rating_recompute import (
    RatingRecomputeBatch,
    apply_rating_recompute_updates,
    count_recomputable_works,
    fetch_rating_recompute_batch,
)
from ..db.ai_tag_ops import resolve_ai_tag_thresholds
from ..db.capabilities import load_manifest_capabilities
from ..tag_dict import default_tag_dict
from .engines.rating import RATING_CLASSES, RATING_SEVERITY, decide_rating
from .gallery_strategy import apply_rating_floor, evaluate_work_rating_floor

DEFAULT_BATCH_SIZE = 200
DEFAULT_PAUSE_S = 0.015
DEFAULT_WS_THROTTLE_S = 0.25


class AiRatingRecomputeConflictError(RuntimeError):
    """已有活跃重算任务或其他 AI 流水线任务时抛出的 409 互斥异常。"""

    status_code: int = 409

    def __init__(self, message: str = "", *, active_job_id: str = "") -> None:
        self.active_job_id = str(active_job_id or "")
        super().__init__(message or f"内容分级重算任务冲突：{self.active_job_id or 'busy'}")


@dataclass
class _AiRatingRecomputeState:
    job_id: str = ""
    status: str = "idle"  # idle | running | done | cancelled | failed
    total_works: int = 0
    processed_works: int = 0
    updated_works: int = 0
    updated_media: int = 0
    locked_skipped: int = 0
    current_source: str = ""
    percent: float = 0.0
    started_at: int = 0
    finished_at: int = 0
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "total_works": int(self.total_works),
            "processed_works": int(self.processed_works),
            "updated_works": int(self.updated_works),
            "updated_media": int(self.updated_media),
            "locked_skipped": int(self.locked_skipped),
            "current_source": self.current_source,
            "percent": float(self.percent),
            "started_at": int(self.started_at),
            "finished_at": int(self.finished_at),
            "error": self.error,
        }


def _sanitize_error_text(exc: BaseException | str) -> str:
    text = str(exc or "").strip().replace("\r", " ").replace("\n", " ")
    if len(text) > 300:
        return text[:297] + "..."
    return text


def _calc_percent(processed: int, total: int, *, finished_done: bool = False) -> float:
    if total <= 0:
        return 100.0 if finished_done else 0.0
    return round(min(max(processed, 0), total) * 100.0 / total, 2)


def _extract_ai_cfg(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    if isinstance(raw.get("ai_tagging"), dict):
        return dict(raw["ai_tagging"])
    return dict(raw)


def _parse_rating_probs(raw: Any) -> dict[str, float] | None:
    """解析 WD14 四类概率 JSON；若缺失、损坏或无有效数值键则返回 None。"""
    obj: Any = raw
    if isinstance(raw, (str, bytes)):
        text = raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else raw
        text = text.strip()
        if not text:
            return None
        try:
            obj = json.loads(text)
        except (ValueError, TypeError):
            return None
    if not isinstance(obj, dict) or not obj:
        return None

    lower_map = {str(k).strip().lower(): v for k, v in obj.items()}
    cleaned: dict[str, float] = {}
    has_valid = False
    for cls in RATING_CLASSES:
        val = lower_map.get(cls)
        if val is None or isinstance(val, bool):
            continue
        try:
            fv = float(val)
        except (TypeError, ValueError):
            continue
        if math.isfinite(fv):
            cleaned[cls] = max(0.0, min(1.0, fv))
            has_valid = True
    return cleaned if has_valid else None


def _make_zh_resolver(zh_cache: dict[str, str]) -> Callable[[str, str], str]:
    """构建带每轮共享缓存的中文译名解析器（容错隔离词典异常）。"""
    try:
        tdict = default_tag_dict()
    except Exception:
        tdict = None

    def _resolve(name: str, _namespace: str = "general") -> str:
        key = str(name or "").strip().lower()
        if not key:
            return ""
        cached = zh_cache.get(key)
        if cached is not None:
            return cached
        if tdict is None:
            zh_cache[key] = ""
            return ""
        try:
            tr = str(tdict.format_translated_name(name) or "").strip()
        except Exception:
            tr = ""
        zh_cache[key] = tr
        return tr

    return _resolve


def _resolve_source_caps(db: Any, source: str) -> Any:
    getter = getattr(db, "get_capabilities", None)
    if callable(getter):
        try:
            caps = getter(source or None)
            if caps is not None:
                return caps
        except Exception:
            pass
    caps_attr = getattr(db, "capabilities", None)
    if caps_attr is not None:
        return caps_attr
    if source:
        return load_manifest_capabilities(source)
    return None


def _compute_batch_updates(
    batch: RatingRecomputeBatch,
    *,
    questionable_as_r18: bool,
    tag_thresholds: dict[str, float],
    zh_resolver: Callable[[str, str], str],
    source_caps: Any = None,
) -> tuple[list[tuple[str, int]], list[tuple[str, int]], int]:
    """纯内存计算单批 diff-only 媒体与作品分级变更（严禁持锁调用）。"""
    media_updates: list[tuple[str, int]] = []
    work_updates: list[tuple[str, int]] = []
    locked_skipped = 0
    effective_by_work: dict[int, list[str]] = {}

    for ms in batch.media_states:
        mid = int(ms["media_id"])
        wid = int(ms["work_id"])
        old_lv = str(ms.get("rating_level") or "").strip().lower()
        effective_lv = old_lv

        if int(ms.get("wd_done") or 0) == 1:
            if old_lv == "r18g":
                # 保护规则 1：r18g 永不降级
                effective_lv = "r18g"
            else:
                wd_probs = _parse_rating_probs(ms.get("wd14_rating_json"))
                if wd_probs is None:
                    wd_probs = _parse_rating_probs(ms.get("rating_scores_json"))

                wt_meta = batch.work_tags_by_work.get(wid) or {}
                enriched_tags: list[dict[str, Any]] = []
                for mt in batch.media_tags_by_media.get(mid) or ():
                    tname = str(mt.get("tag_name") or "").strip()
                    if not tname:
                        continue
                    ns, tr = wt_meta.get(tname.lower(), ("general", ""))
                    enriched_tags.append(
                        {
                            "tag_name": tname,
                            "score": mt.get("score"),
                            "namespace": ns or "general",
                            "translated_name": tr,
                        }
                    )

                decision = decide_rating(
                    wd_probs or None,
                    questionable_as_r18=questionable_as_r18,
                    tags=enriched_tags,
                    tag_thresholds=tag_thresholds,
                    tag_zh_resolver=zh_resolver,
                )
                # 保护规则 2：遗留空概率且未命中裸露规则时保留既有分级
                if decision.rating_level:
                    effective_lv = str(decision.rating_level).strip().lower()

            # 保护规则 3：diff-only 写入
            if effective_lv != old_lv:
                media_updates.append((effective_lv, mid))

        effective_by_work.setdefault(wid, []).append(effective_lv)

    for wid in batch.work_ids:
        summary = batch.work_summaries.get(wid)
        if summary is None:
            continue
        if int(summary.get("rating_locked") or 0) == 1:
            locked_skipped += 1
            continue

        best_lv = ""
        best_sev = -1
        for lv in effective_by_work.get(wid) or ():
            sev = RATING_SEVERITY.get(lv, -1)
            if sev > best_sev:
                best_lv = lv
                best_sev = sev

        floor_lv = evaluate_work_rating_floor(
            source_caps,
            batch.origin_tags_by_work.get(wid),
            batch.extra_meta_by_work.get(wid),
            tag_zh_resolver=zh_resolver,
        )
        if floor_lv:
            best_lv = apply_rating_floor(best_lv, floor_lv)

        old_work_lv = str(summary.get("rating_level") or "").strip().lower()
        if best_lv and best_lv != old_work_lv:
            work_updates.append((best_lv, wid))

    return media_updates, work_updates, locked_skipped


def _process_batch_sync(
    db: Any,
    after_work_id: int,
    *,
    limit_works: int,
    questionable_as_r18: bool,
    tag_thresholds: dict[str, float],
    zh_resolver: Callable[[str, str], str],
    source_caps: Any = None,
) -> tuple[int, int, int, int, int, bool]:
    """在工作线程中执行单批「无锁读 → 纯内存计算 → diff-only 事务写」。"""
    batch = fetch_rating_recompute_batch(db, after_work_id, limit_works=limit_works)
    if not batch.work_ids:
        return after_work_id, 0, 0, 0, 0, True

    media_updates, work_updates, locked_skipped = _compute_batch_updates(
        batch,
        questionable_as_r18=questionable_as_r18,
        tag_thresholds=tag_thresholds,
        zh_resolver=zh_resolver,
        source_caps=source_caps,
    )
    updated_media, updated_works = apply_rating_recompute_updates(db, media_updates, work_updates)
    return (
        batch.last_work_id,
        len(batch.work_ids),
        updated_media,
        updated_works,
        locked_skipped,
        False,
    )


class AiRatingRecomputeManager:
    """全库 0-GPU 内容分级重算任务管理器（单并发互斥 + 微批协作取消 + WS 节流）。"""

    def __init__(
        self,
        *,
        db_getter: Callable[[], Any],
        ws_broadcaster: Callable[[dict[str, Any]], None] | None = None,
        busy_checker: Callable[[], bool | str] | None = None,
        on_snapshot_dirty: Callable[[], None] | None = None,
        settings_provider: Callable[[], dict[str, Any]] | None = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        pause_s: float = DEFAULT_PAUSE_S,
        ws_throttle_s: float = DEFAULT_WS_THROTTLE_S,
    ) -> None:
        self._db_getter = db_getter
        self._ws_broadcaster = ws_broadcaster
        self._busy_checker = busy_checker
        self._on_snapshot_dirty = on_snapshot_dirty
        self._settings_provider = settings_provider or load_app_settings
        self._batch_size = max(1, int(batch_size or DEFAULT_BATCH_SIZE))
        self._pause_s = max(0.0, float(pause_s))
        self._ws_throttle_s = max(0.25, float(ws_throttle_s))

        self._state = _AiRatingRecomputeState()
        self._task: asyncio.Task[None] | None = None
        self._cancel_event: asyncio.Event | None = None
        self._last_ws_emit_mono: float = 0.0

    def _iter_dbs(self) -> list[tuple[str, Any]]:
        hub = self._db_getter() if callable(self._db_getter) else None
        if hub is None:
            return []
        fn = getattr(hub, "all_dbs", None)
        if callable(fn):
            return list(fn())
        if isinstance(hub, dict):
            return list(hub.items())
        return []

    def _emit_ws(self, event_type: str) -> None:
        if self._ws_broadcaster is None:
            return
        try:
            self._ws_broadcaster({"type": event_type, **self._state.to_dict()})
        except Exception:
            pass

    def _emit_progress(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and self._last_ws_emit_mono > 0.0 and (now - self._last_ws_emit_mono) < self._ws_throttle_s:
            return
        self._last_ws_emit_mono = now
        self._emit_ws("ai_rating_recompute_progress")

    def _notify_snapshot_dirty(self) -> None:
        if self._on_snapshot_dirty is None:
            return
        try:
            self._on_snapshot_dirty()
        except Exception:
            pass

    def is_busy(self) -> bool:
        return self._state.status == "running" or (self._task is not None and not self._task.done())

    def get_state(self) -> dict[str, Any]:
        return self._state.to_dict()

    def start(self) -> dict[str, Any]:
        """启动 0-GPU 内容分级重算任务；存在活跃任务时抛出 AiRatingRecomputeConflictError。"""
        if self.is_busy():
            raise AiRatingRecomputeConflictError(
                f"内容分级重算任务已在运行中：{self._state.job_id}",
                active_job_id=self._state.job_id,
            )
        if self._busy_checker is not None:
            busy_info = self._busy_checker()
            if busy_info:
                active_id = busy_info if isinstance(busy_info, str) else ""
                raise AiRatingRecomputeConflictError(
                    "当前有其他 AI 打标或阈值刷新任务正在运行，请稍后再试",
                    active_job_id=active_id,
                )

        now_ts = int(time.time())
        self._last_ws_emit_mono = 0.0
        self._state = _AiRatingRecomputeState(
            job_id=f"airate_{uuid.uuid4().hex[:12]}",
            status="running",
            started_at=now_ts,
        )
        self._cancel_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        self._task = loop.create_task(
            self._run_job(self._cancel_event),
            name=f"ai-rating-recompute-{self._state.job_id}",
        )
        self._emit_progress(force=True)
        return self.get_state()

    def cancel(self) -> dict[str, Any]:
        """请求协作式取消当前重算任务并返回当前状态快照。"""
        if self._cancel_event is not None:
            self._cancel_event.set()
        return self.get_state()

    async def stop(self) -> None:
        """优雅停止当前重算任务并等待退出（供服务关停调用）。"""
        if self._cancel_event is not None:
            self._cancel_event.set()
        task = self._task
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
        self._task = None
        self._cancel_event = None

    async def _run_job(self, cancel_event: asyncio.Event) -> None:
        try:
            try:
                raw_settings = self._settings_provider() or {}
            except Exception:
                raw_settings = {}
            ai_cfg = _extract_ai_cfg(raw_settings)
            questionable_as_r18 = bool(ai_cfg.get("questionable_as_r18", False))
            raw_thresholds = ai_cfg.get("tag_thresholds") if isinstance(ai_cfg.get("tag_thresholds"), dict) else None

            zh_cache: dict[str, str] = {}
            zh_resolver = _make_zh_resolver(zh_cache)

            dbs = self._iter_dbs()
            total_works = 0
            for _source, db in dbs:
                if cancel_event.is_set():
                    self._state.status = "cancelled"
                    return
                total_works += await asyncio.to_thread(count_recomputable_works, db)

            self._state.total_works = total_works
            self._state.percent = _calc_percent(0, total_works)
            self._emit_progress(force=True)

            if total_works == 0:
                self._state.status = "done"
                self._state.percent = 100.0
                return

            for source, db in dbs:
                if cancel_event.is_set():
                    self._state.status = "cancelled"
                    return
                src_name = str(source or "")
                if self._state.current_source != src_name:
                    self._state.current_source = src_name
                    self._emit_progress(force=True)

                eff_thresholds = resolve_ai_tag_thresholds(db, raw_thresholds)
                src_caps = _resolve_source_caps(db, src_name)
                after_wid = 0
                while True:
                    if cancel_event.is_set():
                        self._state.status = "cancelled"
                        return
                    (
                        next_wid,
                        processed,
                        upd_media,
                        upd_works,
                        locked_skip,
                        is_empty,
                    ) = await asyncio.to_thread(
                        _process_batch_sync,
                        db,
                        after_wid,
                        limit_works=self._batch_size,
                        questionable_as_r18=questionable_as_r18,
                        tag_thresholds=eff_thresholds,
                        zh_resolver=zh_resolver,
                        source_caps=src_caps,
                    )
                    if is_empty:
                        break
                    after_wid = next_wid
                    self._state.processed_works += processed
                    self._state.updated_media += upd_media
                    self._state.updated_works += upd_works
                    self._state.locked_skipped += locked_skip
                    self._state.percent = _calc_percent(self._state.processed_works, self._state.total_works)
                    self._emit_progress(force=False)
                    if self._pause_s > 0:
                        await asyncio.sleep(self._pause_s)

            if cancel_event.is_set():
                self._state.status = "cancelled"
            else:
                self._state.status = "done"
                self._state.percent = _calc_percent(
                    self._state.processed_works,
                    self._state.total_works,
                    finished_done=True,
                )
        except asyncio.CancelledError:
            self._state.status = "cancelled"
        except Exception as exc:
            self._state.status = "failed"
            self._state.error = _sanitize_error_text(exc)
        finally:
            if self._state.status not in ("done", "cancelled", "failed"):
                self._state.status = "cancelled" if cancel_event.is_set() else "done"
            self._state.current_source = ""
            self._state.finished_at = int(time.time())
            self._task = None
            self._cancel_event = None
            self._emit_ws("ai_rating_recompute_done")
            if self._state.updated_works > 0:
                self._notify_snapshot_dirty()
