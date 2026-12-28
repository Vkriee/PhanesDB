# @role: 文件夹级异步自动关联任务调度器、互斥锁与 WS 进度广播
"""文件夹级多话系列 LLM 自动关联异步任务调度器。

职责与不变量：
1. 维护内存任务表（按 `job_id` 索引，LRU 上限 50 条历史状态）与 `(source, creator_id)` 活跃互斥集合，
   同文件夹并发重复触发抛出 `SeriesAutoLinkConflictError`（携带在途 `job_id`）。
2. 有界并发（`asyncio.Semaphore(2)`）逐桶调用 LLM，每完成一个有效桶即在 SQLite 单事务内二次校验
   并原子落库，绝不写半成品。
3. 支持 `cancel(job_id)` 快速收口：通过 `asyncio.Event` + 取消在途桶协程，保留已落库的已完成桶。
4. 通过 `broadcast_cb` 广播 `series_autolink_progress`、`series_autolink_done` 与 `series_updated`，
   所有错误摘要均经脱敏处理，绝不泄露密钥。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import time
import uuid
from typing import Any, Callable

import httpx

from ..db.database import MediaDatabase
from ..llm import (
    AsyncLlmClient,
    LlmAuthError,
    LlmConfig,
    LlmConfigError,
    redact_llm_secrets,
    resolve_llm_config,
)
from .bucketer import (
    BucketingResult,
    CandidateBucket,
    ExistingSeriesSummary,
    WorkTextProfile,
    build_candidate_buckets,
    build_existing_series_summary,
    build_work_text_profile,
)
from .llm_linker import ValidatedBucketPlan, link_bucket

MAX_HISTORY_JOBS = 50
BUCKET_CONCURRENCY = 2
VALID_MODES = ("incremental", "full")


class SeriesAutoLinkConflictError(RuntimeError):
    """同一文件夹已有在途自动关联任务时抛出的互斥冲突异常。"""

    def __init__(self, *, source: str, creator_id: int, active_job_id: str) -> None:
        self.source = str(source)
        self.creator_id = int(creator_id)
        self.active_job_id = str(active_job_id)
        super().__init__(
            f"文件夹 ({self.source}, {self.creator_id}) 已有进行中的自动关联任务：{self.active_job_id}"
        )


@dataclass
class SeriesAutoLinkJobState:
    """单个自动关联任务的实时状态快照。"""

    job_id: str
    source: str
    creator_id: int
    mode: str
    status: str = "running"  # running | completed | cancelled | failed
    total_candidate_works: int = 0
    skipped_isolated_works: int = 0
    total_buckets: int = 0
    completed_buckets: int = 0
    skipped_buckets: int = 0
    created_series_count: int = 0
    updated_series_count: int = 0
    linked_works_count: int = 0
    affected_series_ids: list[int] = field(default_factory=list)
    bucket_errors: list[str] = field(default_factory=list)
    error: str = ""
    started_at: int = field(default_factory=lambda: int(time.time()))
    finished_at: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "source": self.source,
            "creator_id": self.creator_id,
            "mode": self.mode,
            "status": self.status,
            "total_candidate_works": self.total_candidate_works,
            "skipped_isolated_works": self.skipped_isolated_works,
            "total_buckets": self.total_buckets,
            "completed_buckets": self.completed_buckets,
            "skipped_buckets": self.skipped_buckets,
            "created_series_count": self.created_series_count,
            "updated_series_count": self.updated_series_count,
            "linked_works_count": self.linked_works_count,
            "affected_series_ids": list(self.affected_series_ids),
            "bucket_errors": list(self.bucket_errors[:10]),
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


@dataclass
class _JobRuntime:
    state: SeriesAutoLinkJobState
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    in_flight_bucket_tasks: set[asyncio.Task[Any]] = field(default_factory=set)


def _norm_pair(a: int, b: int) -> tuple[int, int]:
    ia, ib = int(a), int(b)
    return (ia, ib) if ia < ib else (ib, ia)


def _load_folder_works(db: MediaDatabase, creator_id: int) -> list[dict[str, Any]]:
    conn = db._get_conn()
    rows = conn.execute(
        """
        SELECT
            id, source, work_id, creator_id, author_handle, author_name,
            title, media_count, published_at, tags_json, extra_metadata_json
        FROM works
        WHERE creator_id = ? AND trashed_at = 0
        ORDER BY published_at ASC, id ASC
        """,
        (int(creator_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def _dissolve_unlocked_series_for_full_mode(db: MediaDatabase, creator_id: int) -> int:
    """全量重算前，在同一事务内清空该文件夹所有未锁定旧系列（不写入用户负样本表）。"""
    with db._write_lock:
        conn = db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            rows = conn.execute(
                "SELECT id FROM work_series WHERE creator_id = ? AND is_locked = 0",
                (int(creator_id),),
            ).fetchall()
            if not rows:
                conn.rollback()
                return 0
            sids = [int(r[0]) for r in rows]
            ph = ",".join("?" for _ in sids)
            conn.execute(f"DELETE FROM work_series_items WHERE series_id IN ({ph})", sids)
            conn.execute(f"DELETE FROM work_series WHERE id IN ({ph})", sids)
            conn.commit()
            return len(sids)
        except Exception:
            conn.rollback()
            raise


def _apply_bucket_plan_atomic(
    db: MediaDatabase,
    *,
    source: str,
    creator_id: int,
    plan: ValidatedBucketPlan,
) -> dict[str, Any]:
    """在单事务内二次校验并原子落库单个桶的关联结果。"""
    if plan.is_empty:
        return {
            "created_series_count": 0,
            "updated_series_count": 0,
            "linked_works_count": 0,
            "affected_series_ids": [],
        }

    now = int(time.time())
    created_count = 0
    updated_count = 0
    linked_works = 0
    affected_ids: list[int] = []

    with db._write_lock:
        conn = db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            excl_rows = conn.execute(
                "SELECT work_id_a, work_id_b FROM work_series_exclusions WHERE creator_id = ?",
                (int(creator_id),),
            ).fetchall()
            exclusions: set[tuple[int, int]] = {(int(r[0]), int(r[1])) for r in excl_rows}

            # 1. 处理新建系列
            for dec in plan.new_series:
                cand_ids = [int(w) for w in dec.work_ids if int(w) > 0]
                if len(cand_ids) < 2:
                    continue
                ph = ",".join("?" for _ in cand_ids)
                w_rows = conn.execute(
                    f"SELECT id, creator_id, trashed_at FROM works WHERE id IN ({ph})",
                    cand_ids,
                ).fetchall()
                valid_set = {
                    int(r["id"])
                    for r in w_rows
                    if int(r["creator_id"]) == int(creator_id) and int(r["trashed_at"] or 0) == 0
                }
                used_rows = conn.execute(
                    f"SELECT work_id FROM work_series_items WHERE work_id IN ({ph})",
                    cand_ids,
                ).fetchall()
                used_set = {int(r[0]) for r in used_rows}
                final_ids = [wid for wid in cand_ids if wid in valid_set and wid not in used_set]
                if len(final_ids) < 2:
                    continue

                # 事务内二次负样本守卫
                has_conflict = False
                for i in range(len(final_ids)):
                    for j in range(i + 1, len(final_ids)):
                        if _norm_pair(final_ids[i], final_ids[j]) in exclusions:
                            has_conflict = True
                            break
                    if has_conflict:
                        break
                if has_conflict:
                    continue

                cur = conn.execute(
                    """
                    INSERT INTO work_series (source, creator_id, title, origin, is_locked, created_at, updated_at)
                    VALUES (?, ?, ?, 'llm', 0, ?, ?)
                    """,
                    (str(source), int(creator_id), dec.title[:120], now, now),
                )
                sid = int(cur.lastrowid)
                conn.executemany(
                    """
                    INSERT INTO work_series_items (series_id, work_id, sort_order, chapter_label, added_at)
                    VALUES (?, ?, ?, '', ?)
                    """,
                    [(sid, wid, idx, now) for idx, wid in enumerate(final_ids)],
                )
                created_count += 1
                linked_works += len(final_ids)
                affected_ids.append(sid)

            # 2. 处理追加至已有未锁定系列
            for dec in plan.append_to_series:
                s_row = conn.execute(
                    "SELECT id, creator_id, is_locked FROM work_series WHERE id = ?",
                    (int(dec.series_id),),
                ).fetchone()
                if s_row is None:
                    continue
                if int(s_row["creator_id"]) != int(creator_id):
                    continue
                if int(s_row["is_locked"] or 0) != 0:
                    continue

                cur_rows = conn.execute(
                    "SELECT work_id FROM work_series_items WHERE series_id = ? ORDER BY sort_order ASC, work_id ASC",
                    (int(dec.series_id),),
                ).fetchall()
                cur_ids = [int(r[0]) for r in cur_rows]
                cur_set = set(cur_ids)

                cand_ids = [int(w) for w in dec.work_ids if int(w) > 0 and int(w) not in cur_set]
                if not cand_ids:
                    continue
                ph = ",".join("?" for _ in cand_ids)
                w_rows = conn.execute(
                    f"SELECT id, creator_id, trashed_at FROM works WHERE id IN ({ph})",
                    cand_ids,
                ).fetchall()
                valid_set = {
                    int(r["id"])
                    for r in w_rows
                    if int(r["creator_id"]) == int(creator_id) and int(r["trashed_at"] or 0) == 0
                }
                used_rows = conn.execute(
                    f"SELECT work_id FROM work_series_items WHERE work_id IN ({ph})",
                    cand_ids,
                ).fetchall()
                used_set = {int(r[0]) for r in used_rows}
                add_ids = [wid for wid in cand_ids if wid in valid_set and wid not in used_set]
                if not add_ids:
                    continue

                # 事务内二次负样本守卫
                has_conflict = False
                for i in range(len(add_ids)):
                    for j in range(i + 1, len(add_ids)):
                        if _norm_pair(add_ids[i], add_ids[j]) in exclusions:
                            has_conflict = True
                            break
                    if has_conflict:
                        break
                    for ew in cur_ids:
                        if _norm_pair(add_ids[i], ew) in exclusions:
                            has_conflict = True
                            break
                    if has_conflict:
                        break
                if has_conflict:
                    continue

                final_ids = list(cur_ids) + add_ids
                if dec.ordered_work_ids:
                    all_set = set(final_ids)
                    reordered: list[int] = []
                    seen: set[int] = set()
                    for wid in dec.ordered_work_ids:
                        if wid in all_set and wid not in seen:
                            seen.add(wid)
                            reordered.append(wid)
                    for wid in final_ids:
                        if wid not in seen:
                            reordered.append(wid)
                    final_ids = reordered

                conn.executemany(
                    """
                    INSERT INTO work_series_items (series_id, work_id, sort_order, chapter_label, added_at)
                    VALUES (?, ?, 0, '', ?)
                    """,
                    [(int(dec.series_id), wid, now) for wid in add_ids],
                )
                conn.executemany(
                    "UPDATE work_series_items SET sort_order = ? WHERE series_id = ? AND work_id = ?",
                    [(idx, int(dec.series_id), wid) for idx, wid in enumerate(final_ids)],
                )
                conn.execute(
                    "UPDATE work_series SET updated_at = ? WHERE id = ?",
                    (now, int(dec.series_id)),
                )
                updated_count += 1
                linked_works += len(add_ids)
                affected_ids.append(int(dec.series_id))

            conn.commit()
            return {
                "created_series_count": created_count,
                "updated_series_count": updated_count,
                "linked_works_count": linked_works,
                "affected_series_ids": affected_ids,
            }
        except Exception:
            conn.rollback()
            raise


class SeriesAutoLinkJobManager:
    """文件夹级多话系列 LLM 自动关联后台任务管理器。"""

    def __init__(
        self,
        *,
        db_provider: Callable[[str], MediaDatabase],
        broadcast_cb: Callable[[dict[str, Any]], None] | None = None,
        settings_provider: Callable[[], dict[str, Any]] | None = None,
        client_factory: Callable[[LlmConfig], AsyncLlmClient] | None = None,
        on_library_changed: Callable[[], None] | None = None,
        max_history: int = MAX_HISTORY_JOBS,
        bucket_concurrency: int = BUCKET_CONCURRENCY,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._db_provider = db_provider
        self._broadcast_cb = broadcast_cb
        self._settings_provider = settings_provider
        self._client_factory = client_factory
        self._on_library_changed = on_library_changed
        self._max_history = max(1, int(max_history))
        self._bucket_concurrency = max(1, int(bucket_concurrency))
        self._transport = transport

        self._jobs: OrderedDict[str, _JobRuntime] = OrderedDict()
        self._active_folders: dict[tuple[str, int], str] = {}

    def _emit(self, event_type: str, data: dict[str, Any]) -> None:
        if self._broadcast_cb is None:
            return
        try:
            self._broadcast_cb({"type": event_type, "data": data})
        except Exception:
            pass

    def _prune_history(self) -> None:
        while len(self._jobs) > self._max_history:
            evicted = False
            for jid, rt in list(self._jobs.items()):
                if rt.state.status != "running":
                    del self._jobs[jid]
                    evicted = True
                    break
            if not evicted:
                break

    def _record_job(self, rt: _JobRuntime) -> None:
        self._jobs[rt.state.job_id] = rt
        self._jobs.move_to_end(rt.state.job_id)
        self._prune_history()

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        rt = self._jobs.get(str(job_id))
        return rt.state.to_dict() if rt else None

    def get_active_job_for_folder(self, source: str, creator_id: int) -> dict[str, Any] | None:
        jid = self._active_folders.get((str(source), int(creator_id)))
        return self.get_job(jid) if jid else None

    def _prepare_buckets(
        self,
        db: MediaDatabase,
        *,
        creator_id: int,
        mode: str,
    ) -> tuple[BucketingResult, dict[int, ExistingSeriesSummary], set[tuple[int, int]]]:
        work_rows = _load_folder_works(db, creator_id)
        profiles_by_id: dict[int, WorkTextProfile] = {
            int(row["id"]): build_work_text_profile(row) for row in work_rows
        }
        existing_rows = db.list_folder_series_summary(creator_id)
        exclusions = db.list_folder_exclusions(creator_id)

        all_series_by_id: dict[int, ExistingSeriesSummary] = {}
        locked_work_ids: set[int] = set()
        all_assigned_work_ids: set[int] = set()
        unlocked_summaries: list[ExistingSeriesSummary] = []

        for sr in existing_rows:
            summary = build_existing_series_summary(sr, profiles_by_id)
            all_series_by_id[summary.series_id] = summary
            all_assigned_work_ids.update(summary.work_ids)
            if summary.is_locked:
                locked_work_ids.update(summary.work_ids)
            else:
                unlocked_summaries.append(summary)

        if mode == "full":
            candidate_works = [
                prof for wid, prof in profiles_by_id.items() if wid not in locked_work_ids
            ]
            bucketing = build_candidate_buckets(candidate_works, existing_series=[])
        else:
            candidate_works = [
                prof for wid, prof in profiles_by_id.items() if wid not in all_assigned_work_ids
            ]
            bucketing = build_candidate_buckets(candidate_works, existing_series=unlocked_summaries)

        return bucketing, all_series_by_id, exclusions

    async def start_job(
        self,
        *,
        source: str,
        creator_id: int,
        mode: str = "incremental",
        llm_config: LlmConfig | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """校验配置与互斥锁，预分桶并启动文件夹级异步自动关联任务。"""
        norm_source = str(source or "").strip()
        cid = int(creator_id)
        norm_mode = str(mode or "incremental").strip().lower()
        if norm_mode not in VALID_MODES:
            raise ValueError(f"不支持的关联模式：{mode!r}（仅支持 incremental / full）")

        folder_key = (norm_source, cid)
        existing_jid = self._active_folders.get(folder_key)
        if existing_jid:
            existing_rt = self._jobs.get(existing_jid)
            # 既拦截已启动的 running 任务，也拦截正在 _prepare_buckets 占位中的同夹并发请求（防 TOCTOU 竞态）
            if existing_rt is None or existing_rt.state.status == "running":
                raise SeriesAutoLinkConflictError(
                    source=norm_source,
                    creator_id=cid,
                    active_job_id=existing_jid,
                )

        settings = self._settings_provider() if self._settings_provider else None
        resolved_cfg = resolve_llm_config(llm_config, settings=settings)

        db = self._db_provider(norm_source)
        job_id = uuid.uuid4().hex[:12]
        self._active_folders[folder_key] = job_id
        try:
            bucketing, all_series_by_id, exclusions = await asyncio.to_thread(
                self._prepare_buckets,
                db,
                creator_id=cid,
                mode=norm_mode,
            )
        except Exception:
            if self._active_folders.get(folder_key) == job_id:
                self._active_folders.pop(folder_key, None)
            raise

        state = SeriesAutoLinkJobState(
            job_id=job_id,
            source=norm_source,
            creator_id=cid,
            mode=norm_mode,
            status="running",
            total_candidate_works=bucketing.total_candidate_works,
            skipped_isolated_works=len(bucketing.skipped_isolated_work_ids),
            total_buckets=len(bucketing.buckets),
        )
        rt = _JobRuntime(state=state)
        self._record_job(rt)

        # 无候选桶时直接 0 消耗完成，不启动后台协程，并释放占位
        if not bucketing.buckets:
            dissolved_count = 0
            try:
                if norm_mode == "full":
                    dissolved_count = await asyncio.to_thread(
                        _dissolve_unlocked_series_for_full_mode,
                        db,
                        cid,
                    )
            finally:
                if self._active_folders.get(folder_key) == job_id:
                    self._active_folders.pop(folder_key, None)
            state.status = "completed"
            state.finished_at = int(time.time())
            snap = state.to_dict()
            self._emit("series_autolink_done", snap)
            if dissolved_count > 0:
                self._emit(
                    "series_updated",
                    {
                        "source": norm_source,
                        "creator_id": cid,
                        "action": "auto_link_full_cleared",
                        "dissolved_count": dissolved_count,
                    },
                )
            return snap

        rt.task = asyncio.create_task(
            self._run_job(
                rt,
                db=db,
                llm_config=resolved_cfg,
                bucketing=bucketing,
                all_series_by_id=all_series_by_id,
                exclusions=exclusions,
            ),
            name=f"series-autolink-{job_id}",
        )
        return state.to_dict()

    async def cancel_job(self, job_id: str) -> dict[str, Any] | None:
        """请求取消指定任务，快速中止在途请求并保留已完成桶。"""
        rt = self._jobs.get(str(job_id))
        if rt is None:
            return None
        if rt.state.status != "running":
            return rt.state.to_dict()
        rt.cancel_event.set()
        for t in list(rt.in_flight_bucket_tasks):
            if not t.done():
                t.cancel()
        return rt.state.to_dict()

    async def wait_job(self, job_id: str) -> dict[str, Any] | None:
        """等待后台任务结束（供测试与优雅停机使用）。"""
        rt = self._jobs.get(str(job_id))
        if rt is None:
            return None
        if rt.task is not None:
            try:
                await rt.task
            except asyncio.CancelledError:
                pass
        return rt.state.to_dict()

    async def cancel_all(self) -> None:
        """取消全部运行中任务并等待收口（供服务停机调用）。"""
        active_ids = list(self._active_folders.values())
        for jid in active_ids:
            await self.cancel_job(jid)
        for jid in active_ids:
            await self.wait_job(jid)

    def _create_client(self, cfg: LlmConfig) -> AsyncLlmClient:
        if self._client_factory is not None:
            return self._client_factory(cfg)
        return AsyncLlmClient(cfg, transport=self._transport)

    async def _run_job(
        self,
        rt: _JobRuntime,
        *,
        db: MediaDatabase,
        llm_config: LlmConfig,
        bucketing: BucketingResult,
        all_series_by_id: dict[int, ExistingSeriesSummary],
        exclusions: set[tuple[int, int]],
    ) -> None:
        state = rt.state
        folder_key = (state.source, state.creator_id)
        secrets = (llm_config.api_key,) if llm_config.api_key else ()
        mutated = False
        fatal_error: str = ""
        sem = asyncio.Semaphore(self._bucket_concurrency)

        try:
            if state.mode == "full":
                dissolved = await asyncio.to_thread(
                    _dissolve_unlocked_series_for_full_mode,
                    db,
                    state.creator_id,
                )
                if dissolved > 0:
                    mutated = True
                # 全量模式已清空所有未锁定旧系列，校验器仅保留锁定系列信息用于防越权护栏
                series_guard_map = {
                    sid: es for sid, es in all_series_by_id.items() if es.is_locked
                }
            else:
                series_guard_map = all_series_by_id

            async with self._create_client(llm_config) as client:

                async def _process_one(bucket: CandidateBucket) -> None:
                    nonlocal mutated, fatal_error
                    if rt.cancel_event.is_set() or fatal_error:
                        return
                    async with sem:
                        if rt.cancel_event.is_set() or fatal_error:
                            return
                        try:
                            res = await link_bucket(
                                client,
                                bucket,
                                excluded_pairs=exclusions,
                                all_existing_series_by_id=series_guard_map,
                                cancel_event=rt.cancel_event,
                            )
                        except asyncio.CancelledError:
                            return
                        except (LlmAuthError, LlmConfigError) as exc:
                            fatal_error = redact_llm_secrets(str(exc), secrets=secrets)
                            rt.cancel_event.set()
                            return

                        if rt.cancel_event.is_set():
                            return

                        if res.ok and not res.plan.is_empty:
                            applied = await asyncio.to_thread(
                                _apply_bucket_plan_atomic,
                                db,
                                source=state.source,
                                creator_id=state.creator_id,
                                plan=res.plan,
                            )
                            state.created_series_count += int(applied["created_series_count"])
                            state.updated_series_count += int(applied["updated_series_count"])
                            state.linked_works_count += int(applied["linked_works_count"])
                            if applied["affected_series_ids"]:
                                state.affected_series_ids.extend(applied["affected_series_ids"])
                                mutated = True
                        elif res.skipped:
                            state.skipped_buckets += 1
                            if res.error:
                                state.bucket_errors.append(
                                    redact_llm_secrets(
                                        f"桶 #{bucket.bucket_index + 1}: {res.error}",
                                        secrets=secrets,
                                    )
                                )

                        state.completed_buckets += 1
                        self._emit("series_autolink_progress", state.to_dict())

                tasks: list[asyncio.Task[None]] = []
                for bucket in bucketing.buckets:
                    if rt.cancel_event.is_set() or fatal_error:
                        break
                    t = asyncio.create_task(_process_one(bucket))
                    rt.in_flight_bucket_tasks.add(t)
                    t.add_done_callback(rt.in_flight_bucket_tasks.discard)
                    tasks.append(t)

                if tasks:
                    results = await asyncio.gather(*tasks, return_exceptions=True)
                    for item in results:
                        if isinstance(item, Exception) and not isinstance(item, asyncio.CancelledError):
                            if not fatal_error:
                                fatal_error = redact_llm_secrets(str(item), secrets=secrets)

            if fatal_error:
                state.status = "failed"
                state.error = fatal_error
            elif rt.cancel_event.is_set():
                state.status = "cancelled"
            else:
                state.status = "completed"
        except asyncio.CancelledError:
            state.status = "cancelled"
        except Exception as exc:
            state.status = "failed"
            state.error = redact_llm_secrets(str(exc), secrets=secrets)
        finally:
            state.finished_at = int(time.time())
            if self._active_folders.get(folder_key) == state.job_id:
                del self._active_folders[folder_key]
            snap = state.to_dict()
            self._emit("series_autolink_done", snap)
            if mutated:
                self._emit(
                    "series_updated",
                    {
                        "source": state.source,
                        "creator_id": state.creator_id,
                        "series_ids": list(state.affected_series_ids),
                        "job_id": state.job_id,
                        "action": "auto_link",
                        "reason": "auto_link",
                    },
                )
                if self._on_library_changed is not None:
                    try:
                        self._on_library_changed()
                    except Exception:
                        pass
