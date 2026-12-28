# @role: 已入库本子标题批量 LLM 翻译异步任务管理器、微批事务落库与 WS 进度广播
"""通用的 Schema 驱动已入库作品标题批量 LLM 翻译后台任务管理器。

职责与不变量：
1. 零站点硬编码：`prefer_jp_content_text` 与 `jp_tag_namespace` 均来自请求 `action_params`
   或插件 `config_schema.json` 中的 `action_job` 字段配置。
2. 单插件互斥：运行中重复启动抛出 `PluginJobConflictError`（409），先占位后扫描防 TOCTOU。
3. 启动前快检（Fail-Fast）：还原脱敏 `config_override` 并调用 `resolve_llm_config` 校验（400）。
4. 多副本去重：按 `(source, work_id)` 分组；同本多副本只调用 1 次 LLM 并同步全部活跃副本行。
5. 零持锁网络 I/O：每积累微批（默认 10 本）开短事务 `BEGIN IMMEDIATE` 更新 `works.title`、
   `extra_metadata_json`、`tags_json`/`tags`/`work_tags`，同事务调 `sync_works_fts_in_conn`。
6. 本地目录零改动：严禁重命名、移动或删除任何本地文件夹与媒体文件。
7. 容错与脱敏：空译名/解析失败/网络异常计入 `failed_works` 不覆写原标题；
   遇 `LlmAuthError`（401/403）立即熔断；所有报错经 `redact_llm_secrets` 脱敏。
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
import json
import logging
import os
import threading
import time
from typing import Any, Callable
import uuid

import httpx

from ..db.fts_batch import resolve_fts_ai_thresholds, sync_works_fts_in_conn
from ..db.ingest_helpers import _merge_work_tags_json, _normalize_item_tags, _upsert_work_tags
from ..plugin_manager.helpers import _deep_merge, restore_masked_secrets
from ..plugin_sdk import apply_global_plugin_fallback, normalize_bool
from .client import AsyncLlmClient, LlmAuthError, LlmClientError, LlmConfig, redact_llm_secrets, resolve_llm_config
from .title_translator import (
    DEFAULT_CACHE_MAX_ENTRIES, DEFAULT_TITLE_TIMEOUT_SEC, PROMPT_VERSION,
    _CACHE_LOCK, _SYSTEM_PROMPT, _build_cache_key, _clean_llm_override,
    _clean_single_line, _load_cache_entries, contains_japanese, strip_doujin_title_affixes,
)

_LOG = logging.getLogger(__name__)
JOB_TYPE_TRANSLATE_TITLES = "translate_existing_titles"
SUPPORTED_JOB_TYPES = (JOB_TYPE_TRANSLATE_TITLES,)
DEFAULT_CONCURRENCY = 3
DEFAULT_BATCH_COMMIT_SIZE = 10
DEFAULT_WS_THROTTLE_S = 0.25
DEFAULT_JP_TAG_NAMESPACE = "hashtag"
CACHE_FILENAME = "title_translation_cache.json"


class PluginJobConflictError(RuntimeError):
    """同一插件已有进行中的后台任务时抛出的 409 互斥异常。"""
    status_code: int = 409

    def __init__(self, *, plugin_id: str, job_type: str, active_job_id: str) -> None:
        self.plugin_id, self.job_type, self.active_job_id = str(plugin_id), str(job_type), str(active_job_id)
        super().__init__(f"插件 {self.plugin_id} 已有进行中的 {self.job_type} 任务：{self.active_job_id}")


class PluginJobNotFoundError(KeyError):
    """未知的插件后台任务类型时抛出的 404 异常。"""
    status_code: int = 404


@dataclass
class _TitleJobState:
    job_id: str = ""
    plugin_id: str = ""
    source: str = ""
    job_type: str = JOB_TYPE_TRANSLATE_TITLES
    status: str = "idle"  # idle | running | completed | cancelled | failed
    total_works: int = 0
    translated_works: int = 0
    pending_works: int = 0
    processed_works: int = 0
    updated_works: int = 0
    updated_rows: int = 0
    skipped_works: int = 0
    failed_works: int = 0
    percent: float = 0.0
    model: str = ""
    error: str = ""
    started_at: int = 0
    finished_at: int = 0
    def to_dict(self) -> dict[str, Any]: return asdict(self)


@dataclass(frozen=True)
class _WorkGroupItem:
    work_id: str
    source_text: str


@dataclass(frozen=True)
class _ScanSummary:
    total_works: int
    translated_works: int
    pending_groups: list[_WorkGroupItem]


@dataclass(frozen=True)
class _TranslatedGroupUpdate:
    work_id: str
    source_text: str
    zh_title: str
    jp_tag: str


@dataclass
class _JobRuntime:
    state: _TitleJobState
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    workers: set[asyncio.Task[Any]] = field(default_factory=set)
    last_ws_emit_ts: float = 0.0


def resolve_schema_action_params(schema: dict[str, Any] | None, job_type: str) -> dict[str, Any]:
    """从插件 config_schema.json 的 action_job 字段中读取对应 job_type 的 action_params。"""
    target = str(job_type or "").strip()
    if not isinstance(schema, dict) or not target:
        return {}
    for page in schema.get("pages") or []:
        if not isinstance(page, dict):
            continue
        for section in page.get("sections") or []:
            if not isinstance(section, dict):
                continue
            for fld in section.get("fields") or []:
                if (
                    isinstance(fld, dict)
                    and str(fld.get("type") or "").strip() == "action_job"
                    and str(fld.get("job_type") or "").strip() == target
                    and isinstance(fld.get("action_params"), dict)
                ):
                    return dict(fld["action_params"])
    return {}


def normalize_translate_action_params(
    request_params: dict[str, Any] | None,
    *,
    schema: dict[str, Any] | None = None,
    job_type: str = JOB_TYPE_TRANSLATE_TITLES,
) -> tuple[bool, str]:
    """合并 Schema 默认值与请求显式参数，返回 (prefer_jp_content_text, jp_tag_namespace)。"""
    merged = resolve_schema_action_params(schema, job_type)
    if isinstance(request_params, dict):
        merged.update({k: v for k, v in request_params.items() if v is not None})
    prefer_jp = normalize_bool(merged.get("prefer_jp_content_text"), False)
    namespace = str(merged.get("jp_tag_namespace") or "").strip() or DEFAULT_JP_TAG_NAMESPACE
    return prefer_jp, namespace


def _build_effective_plugin_config(
    plugin: Any,
    config_override: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """构造只读生效配置（不落盘）：合并覆盖项前强制还原脱敏哨兵，再回退全局配置。"""
    schema = plugin.load_schema()
    if isinstance(config_override, dict) and config_override:
        current = plugin.load_raw_config()
        sanitized = restore_masked_secrets(config_override, current, schema)
        effective_cfg = apply_global_plugin_fallback(
            _deep_merge(current, sanitized), project_root=plugin.project_root
        )
    else:
        effective_cfg = plugin.load_config(resolve_global=True)
    return (effective_cfg if isinstance(effective_cfg, dict) else {}), schema


def _parse_extra_meta(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _calc_percent(processed: int, total: int, *, completed_empty: bool = False) -> float:
    if total <= 0:
        return 100.0 if completed_empty else 0.0
    return round(min(max(processed, 0), total) * 100.0 / total, 2)


def _select_source_text(rows: list[Any], *, prefer_jp_content_text: bool) -> str:
    """按配置提取待译源文本；prefer_jp_content_text=False 时严格忽略 content_text。"""
    if prefer_jp_content_text:
        for row in rows:
            if (txt := _clean_single_line(row["content_text"])):
                return txt
    for row in rows:
        if (txt := _clean_single_line(row["title"])):
            return txt
    return ""


def _scan_works_for_translate(db: Any, *, source: str, prefer_jp_content_text: bool) -> _ScanSummary:
    """扫描分库中所有活跃作品并按 work_id 分组，统计总计/已翻/待翻队列。"""
    rows = db._get_conn().execute(
        "SELECT id, work_id, title, content_text, extra_metadata_json "
        "FROM works WHERE source = ? AND trashed_at = 0 ORDER BY id ASC",
        (str(source),),
    ).fetchall()
    grouped: dict[str, list[Any]] = {}
    for row in rows:
        wid_key = str(row["work_id"] or "").strip()
        if wid_key:
            grouped.setdefault(wid_key, []).append(row)

    translated_works = 0
    pending_groups: list[_WorkGroupItem] = []
    for wid_key, g_rows in grouped.items():
        if all(bool(_parse_extra_meta(r["extra_metadata_json"]).get("title_translated")) for r in g_rows):
            translated_works += 1
            continue
        pending_groups.append(_WorkGroupItem(
            wid_key, _select_source_text(g_rows, prefer_jp_content_text=prefer_jp_content_text)
        ))
    return _ScanSummary(len(grouped), translated_works, pending_groups)


def _count_translation_stats(db: Any, *, source: str) -> tuple[int, int, int]:
    """空闲态轻量统计 (total_works, translated_works, pending_works)。"""
    rows = db._get_conn().execute(
        "SELECT work_id, extra_metadata_json FROM works WHERE source = ? AND trashed_at = 0",
        (str(source),),
    ).fetchall()
    grouped_done: dict[str, bool] = {}
    for row in rows:
        wid_key = str(row["work_id"] or "").strip()
        if not wid_key:
            continue
        is_done = bool(_parse_extra_meta(row["extra_metadata_json"]).get("title_translated"))
        grouped_done[wid_key] = grouped_done.get(wid_key, True) and is_done
    total = len(grouped_done)
    translated = sum(1 for done in grouped_done.values() if done)
    return total, translated, total - translated


def _load_cache_snapshot(cache_path: str) -> dict[str, dict[str, Any]]:
    with _CACHE_LOCK:
        return _load_cache_entries(cache_path)


def _flush_cache_atomic(
    cache_path: str,
    pending_updates: dict[str, dict[str, Any]],
    *,
    max_entries: int = DEFAULT_CACHE_MAX_ENTRIES,
) -> None:
    """将本次批处理的增量缓存原子合并写入 JSON（.tmp + os.replace）。"""
    if not cache_path or not pending_updates:
        return
    limit = max(1, int(max_entries or DEFAULT_CACHE_MAX_ENTRIES))
    with _CACHE_LOCK:
        entries = _load_cache_entries(cache_path)
        for key, item in pending_updates.items():
            if isinstance(key, str) and isinstance(item, dict):
                entries.pop(key, None)
                entries[key] = dict(item)
        if len(entries) > limit:
            ordered = sorted(entries.items(), key=lambda kv: float(kv[1].get("updated_at") or 0.0))
            entries = dict(ordered[-limit:])
        os.makedirs(os.path.dirname(os.path.abspath(cache_path)), exist_ok=True)
        tmp_path = f"{cache_path}.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump({"version": PROMPT_VERSION, "entries": entries}, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, cache_path)
        except Exception as exc:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            _LOG.warning("批量写入标题翻译缓存失败: %s", exc)


def _commit_translation_batch(
    db: Any,
    batch: list[_TranslatedGroupUpdate],
    *,
    source: str,
    model_name: str,
    jp_tag_namespace: str,
) -> tuple[int, int]:
    """在单次短事务内落库微批译名、元标记、原名标签与 FTS5 索引（返回 updated_groups, updated_rows）。"""
    if not batch:
        return 0, 0
    now_ts = int(time.time())
    ai_thresholds = resolve_fts_ai_thresholds(db)
    batch_row_ids: list[int] = []
    updated_groups = 0

    with db._write_lock:
        conn = db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            for item in batch:
                rows = conn.execute(
                    "SELECT id, title, tags_json, extra_metadata_json FROM works "
                    "WHERE source = ? AND work_id = ? AND trashed_at = 0 ORDER BY id ASC",
                    (str(source), item.work_id),
                ).fetchall()
                if not rows:
                    continue
                norm_tags = (
                    _normalize_item_tags([{"name": item.jp_tag, "namespace": jp_tag_namespace}])
                    if item.jp_tag else []
                )
                group_row_ids: list[int] = []
                for row in rows:
                    row_id = int(row["id"])
                    old_title = str(row["title"] or "").strip()
                    meta = _parse_extra_meta(row["extra_metadata_json"])
                    if not str(meta.get("original_title") or "").strip():
                        meta["original_title"] = old_title or item.source_text
                    meta["title_translated"] = True
                    meta["title_translated_model"] = model_name
                    meta["title_translated_at"] = now_ts
                    meta_str = json.dumps(meta, ensure_ascii=False)
                    tags_val = (
                        _merge_work_tags_json(conn, row_id, norm_tags, json.dumps(norm_tags, ensure_ascii=False))
                        if norm_tags else str(row["tags_json"] or "[]")
                    )
                    conn.execute(
                        "UPDATE works SET title = ?, tags_json = ?, extra_metadata_json = ? WHERE id = ?",
                        (item.zh_title, tags_val, meta_str, row_id),
                    )
                    group_row_ids.append(row_id)
                    batch_row_ids.append(row_id)
                if norm_tags and group_row_ids:
                    _upsert_work_tags(conn, group_row_ids, norm_tags)
                if group_row_ids:
                    updated_groups += 1
            if batch_row_ids:
                sync_works_fts_in_conn(conn, batch_row_ids, ai_thresholds=ai_thresholds)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return updated_groups, len(batch_row_ids)


class TitleTranslateJobManager:
    """已入库本子标题批量 LLM 翻译后台任务调度器（按 plugin_id 单并发互斥）。"""

    def __init__(
        self,
        *,
        db_provider: Callable[[str], Any],
        broadcast_cb: Callable[[dict[str, Any]], None] | None = None,
        settings_provider: Callable[[], dict[str, Any]] | None = None,
        on_library_changed: Callable[[], None] | None = None,
        concurrency: int = DEFAULT_CONCURRENCY,
        batch_commit_size: int = DEFAULT_BATCH_COMMIT_SIZE,
        ws_throttle_s: float = DEFAULT_WS_THROTTLE_S,
        max_cache_entries: int = DEFAULT_CACHE_MAX_ENTRIES,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._db_provider = db_provider
        self._broadcast_cb = broadcast_cb
        self._settings_provider = settings_provider
        self._on_library_changed = on_library_changed
        self._concurrency = max(1, min(8, int(concurrency or DEFAULT_CONCURRENCY)))
        self._batch_commit_size = max(1, int(batch_commit_size or DEFAULT_BATCH_COMMIT_SIZE))
        self._ws_throttle_s = max(0.0, float(ws_throttle_s))
        self._max_cache_entries = max(1, int(max_cache_entries or DEFAULT_CACHE_MAX_ENTRIES))
        self._transport = transport
        self._active_by_plugin: dict[str, str] = {}
        self._jobs_by_plugin: dict[str, _JobRuntime] = {}

    def _validate_job_type(self, job_type: str) -> str:
        norm = str(job_type or "").strip()
        if norm not in SUPPORTED_JOB_TYPES:
            raise PluginJobNotFoundError(f"不支持的任务类型：{norm or '(empty)'}")
        return norm

    def _emit(self, event_type: str, state: _TitleJobState) -> None:
        if self._broadcast_cb is not None:
            try:
                self._broadcast_cb({"type": event_type, "data": state.to_dict()})
            except Exception:
                pass

    def _emit_progress(self, rt: _JobRuntime, *, force: bool = False) -> None:
        now_m = time.monotonic()
        if force or (now_m - rt.last_ws_emit_ts) >= self._ws_throttle_s:
            rt.last_ws_emit_ts = now_m
            self._emit("plugin_title_translate_progress", rt.state)

    def _notify_library_changed(self) -> None:
        if self._on_library_changed is not None:
            try:
                self._on_library_changed()
            except Exception:
                pass

    async def get_status(self, plugin: Any, job_type: str) -> dict[str, Any]:
        """查询插件任务实时状态；空闲态同时异步统计 total_works / translated_works / pending_works。"""
        norm_type = self._validate_job_type(job_type)
        plugin_id, source = str(plugin.id), str(plugin.source)
        rt = self._jobs_by_plugin.get(plugin_id)
        if rt is not None and rt.state.status == "running":
            return rt.state.to_dict()
        total, translated, pending = await asyncio.to_thread(
            _count_translation_stats, self._db_provider(source), source=source
        )
        if rt is not None:
            data = rt.state.to_dict()
            data.update({"total_works": total, "translated_works": translated, "pending_works": pending})
            return data
        return _TitleJobState(
            plugin_id=plugin_id, source=source, job_type=norm_type, status="idle",
            total_works=total, translated_works=translated, pending_works=pending,
        ).to_dict()

    async def start_job(
        self,
        plugin: Any,
        job_type: str,
        *,
        payload: dict[str, Any] | None = None,
        config_override: dict[str, Any] | None = None,
        action_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """校验互斥与 LLM 配置，扫描待译作品并启动异步后台批量翻译任务。"""
        norm_type = self._validate_job_type(job_type)
        plugin_id, source = str(plugin.id), str(plugin.source)
        existing_jid = self._active_by_plugin.get(plugin_id)
        if existing_jid:
            existing_rt = self._jobs_by_plugin.get(plugin_id)
            if existing_rt is None or existing_rt.state.status == "running":
                raise PluginJobConflictError(plugin_id=plugin_id, job_type=norm_type, active_job_id=existing_jid)

        job_id = uuid.uuid4().hex[:12]
        self._active_by_plugin[plugin_id] = job_id
        try:
            effective_cfg, schema = await asyncio.to_thread(_build_effective_plugin_config, plugin, config_override)
            req_params = action_params
            if req_params is None and isinstance(payload, dict) and isinstance(payload.get("action_params"), dict):
                req_params = payload["action_params"]
            prefer_jp, jp_tag_ns = normalize_translate_action_params(req_params, schema=schema, job_type=norm_type)
            settings = self._settings_provider() if self._settings_provider else None
            resolved_cfg = resolve_llm_config(_clean_llm_override(effective_cfg.get("llm")), settings=settings)
            db = self._db_provider(source)
            scan = await asyncio.to_thread(
                _scan_works_for_translate, db, source=source, prefer_jp_content_text=prefer_jp
            )
        except Exception:
            if self._active_by_plugin.get(plugin_id) == job_id:
                self._active_by_plugin.pop(plugin_id, None)
            raise

        pending_count = len(scan.pending_groups)
        state = _TitleJobState(
            job_id=job_id, plugin_id=plugin_id, source=source, job_type=norm_type, status="running",
            total_works=scan.total_works, translated_works=scan.translated_works, pending_works=pending_count,
            processed_works=scan.translated_works, skipped_works=scan.translated_works,
            percent=_calc_percent(scan.translated_works, scan.total_works),
            model=resolved_cfg.model, started_at=int(time.time()),
        )
        rt = _JobRuntime(state=state)
        self._jobs_by_plugin[plugin_id] = rt

        if pending_count == 0:
            self._active_by_plugin.pop(plugin_id, None)
            state.status = "completed"
            state.percent = _calc_percent(state.processed_works, state.total_works, completed_empty=True)
            state.finished_at = int(time.time())
            self._emit("plugin_title_translate_done", state)
            return state.to_dict()

        cache_path = os.path.join(plugin.plugin_dir, "data", CACHE_FILENAME)
        rt.task = asyncio.create_task(
            self._run_job(
                rt, db=db, source=source, llm_cfg=resolved_cfg,
                pending_groups=scan.pending_groups, jp_tag_namespace=jp_tag_ns, cache_path=cache_path,
            ),
            name=f"title-translate-{plugin_id}-{job_id}",
        )
        self._emit_progress(rt, force=True)
        return state.to_dict()

    async def cancel_job(self, plugin_id: str, job_type: str) -> dict[str, Any]:
        """协作取消指定插件正在运行的标题翻译任务，保留已完成并落库的微批。"""
        norm_type = self._validate_job_type(job_type)
        pid = str(plugin_id)
        rt = self._jobs_by_plugin.get(pid)
        if rt is None:
            return _TitleJobState(plugin_id=pid, job_type=norm_type, status="idle").to_dict()
        if rt.state.status != "running":
            return rt.state.to_dict()
        rt.cancel_event.set()
        rt.stop_event.set()
        for w in list(rt.workers):
            if not w.done():
                w.cancel()
        if rt.task is not None and not rt.task.done():
            try:
                await asyncio.wait_for(asyncio.shield(rt.task), timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                rt.task.cancel()
                await asyncio.gather(rt.task, return_exceptions=True)
        return rt.state.to_dict()

    async def cancel_all(self) -> None:
        """服务退出时优雅取消全部在途批量翻译任务。"""
        active = [rt for rt in list(self._jobs_by_plugin.values()) if rt.state.status == "running"]
        tasks = []
        for rt in active:
            rt.cancel_event.set()
            rt.stop_event.set()
            for w in list(rt.workers):
                if not w.done():
                    w.cancel()
            if rt.task is not None and not rt.task.done():
                rt.task.cancel()
                tasks.append(rt.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_job(
        self,
        rt: _JobRuntime,
        *,
        db: Any,
        source: str,
        llm_cfg: LlmConfig,
        pending_groups: list[_WorkGroupItem],
        jp_tag_namespace: str,
        cache_path: str,
    ) -> None:
        state = rt.state
        secrets = (llm_cfg.api_key,) if llm_cfg.api_key else ()
        timeout_sec = min(float(llm_cfg.timeout_sec or DEFAULT_TITLE_TIMEOUT_SEC), 60.0)
        cache_entries = await asyncio.to_thread(_load_cache_snapshot, cache_path)
        pending_cache: dict[str, dict[str, Any]] = {}
        pending_batch: list[_TranslatedGroupUpdate] = []
        flush_lock = asyncio.Lock()
        auth_error_msg = ""
        fatal_error_msg = ""

        async def _flush_pending(*, force: bool = False) -> None:
            nonlocal pending_batch, pending_cache
            async with flush_lock:
                if (not pending_batch and not pending_cache) or (not force and len(pending_batch) < self._batch_commit_size):
                    return
                to_commit, cache_delta = pending_batch, pending_cache
                pending_batch, pending_cache = [], {}
                if to_commit:
                    upd_groups, upd_rows = await asyncio.to_thread(
                        _commit_translation_batch, db, to_commit,
                        source=source, model_name=llm_cfg.model, jp_tag_namespace=jp_tag_namespace,
                    )
                    state.updated_works += upd_groups
                    state.updated_rows += upd_rows
                    state.translated_works += upd_groups
                    state.pending_works = max(0, state.total_works - state.translated_works)
                if cache_delta:
                    await asyncio.to_thread(
                        _flush_cache_atomic, cache_path, cache_delta, max_entries=self._max_cache_entries
                    )

        def _mark_failed() -> None:
            state.failed_works += 1
            state.processed_works += 1
            state.percent = _calc_percent(state.processed_works, state.total_works)
            self._emit_progress(rt)

        queue: asyncio.Queue[_WorkGroupItem] = asyncio.Queue()
        for item in pending_groups:
            queue.put_nowait(item)
        sem = asyncio.Semaphore(self._concurrency)

        async def _record_success(
            item: _WorkGroupItem, clean_raw: str, zh_title: str, jp_tag: str,
            cache_key: str | None = None,
        ) -> None:
            async with flush_lock:
                if cache_key is not None:
                    entry = {"zh_title": zh_title, "original_jp_title": jp_tag, "updated_at": time.time()}
                    cache_entries[cache_key] = entry
                    pending_cache[cache_key] = entry
                pending_batch.append(_TranslatedGroupUpdate(item.work_id, clean_raw, zh_title, jp_tag))
                should_flush = len(pending_batch) >= self._batch_commit_size
            if should_flush:
                await _flush_pending(force=False)
            state.processed_works += 1
            state.percent = _calc_percent(state.processed_works, state.total_works)
            self._emit_progress(rt)

        async def _worker(client: AsyncLlmClient) -> None:
            nonlocal auth_error_msg
            while not rt.stop_event.is_set():
                try:
                    item = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                clean_raw = _clean_single_line(item.source_text)
                if not clean_raw:
                    _mark_failed()
                    continue
                cache_key = _build_cache_key(llm_cfg.model, clean_raw)
                cached = cache_entries.get(cache_key)
                if isinstance(cached, dict) and _clean_single_line(cached.get("zh_title")):
                    cached_jp_raw = _clean_single_line(cached.get("original_jp_title"))
                    await _record_success(
                        item, clean_raw, _clean_single_line(cached.get("zh_title")),
                        strip_doujin_title_affixes(cached_jp_raw) if cached_jp_raw else "",
                    )
                    continue

                async with sem:
                    if rt.stop_event.is_set():
                        return
                    try:
                        resp = await client.chat_completion(
                            [{"role": "system", "content": _SYSTEM_PROMPT},
                             {"role": "user", "content": f"原标题：{clean_raw}"}],
                            json_mode=True, temperature=0.1, timeout_sec=timeout_sec, cancel_event=rt.stop_event,
                        )
                    except asyncio.CancelledError:
                        return
                    except LlmAuthError as exc:
                        if not auth_error_msg:
                            auth_error_msg = redact_llm_secrets(str(exc), secrets=secrets)
                        rt.stop_event.set()
                        return
                    except (LlmClientError, asyncio.TimeoutError, OSError, ValueError, RuntimeError, TypeError) as exc:
                        _LOG.warning("批量标题翻译单条失败 (source=%s work_id=%s): %s",
                                     source, item.work_id, redact_llm_secrets(str(exc), secrets=secrets))
                        _mark_failed()
                        continue

                parsed = getattr(resp, "parsed_json", None)
                zh_title = _clean_single_line(parsed.get("zh_title")) if isinstance(parsed, dict) else ""
                if not zh_title:
                    _mark_failed()
                    continue
                raw_jp = _clean_single_line(parsed.get("original_jp_title")) if isinstance(parsed, dict) else ""
                jp_tag = strip_doujin_title_affixes(raw_jp) if raw_jp else ""
                rule_jp_tag = strip_doujin_title_affixes(clean_raw)
                if not jp_tag and contains_japanese(rule_jp_tag):
                    jp_tag = rule_jp_tag
                await _record_success(item, clean_raw, zh_title, jp_tag, cache_key=cache_key)

        try:
            async with AsyncLlmClient(llm_cfg, transport=self._transport) as client:
                workers = [asyncio.create_task(_worker(client)) for _ in range(self._concurrency)]
                rt.workers.update(workers)
                try:
                    await asyncio.gather(*workers, return_exceptions=False)
                except asyncio.CancelledError:
                    for w in workers:
                        if not w.done():
                            w.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
                finally:
                    rt.workers.clear()
        except Exception as exc:
            fatal_error_msg = redact_llm_secrets(str(exc), secrets=secrets)
        finally:
            try:
                await _flush_pending(force=True)
            except Exception as exc:
                if not fatal_error_msg:
                    fatal_error_msg = redact_llm_secrets(str(exc), secrets=secrets)
            if self._active_by_plugin.get(state.plugin_id) == state.job_id:
                self._active_by_plugin.pop(state.plugin_id, None)
            if auth_error_msg:
                state.status, state.error = "failed", auth_error_msg
            elif fatal_error_msg:
                state.status, state.error = "failed", fatal_error_msg
            elif rt.cancel_event.is_set():
                state.status = "cancelled"
            else:
                state.status = "completed"
                state.percent = _calc_percent(state.processed_works, state.total_works, completed_empty=True)
            state.pending_works = max(0, state.total_works - state.translated_works)
            state.finished_at = int(time.time())
            self._emit("plugin_title_translate_done", state)
            if state.updated_works > 0:
                self._notify_library_changed()


__all__ = [
    "CACHE_FILENAME", "DEFAULT_BATCH_COMMIT_SIZE", "DEFAULT_CONCURRENCY",
    "DEFAULT_JP_TAG_NAMESPACE", "JOB_TYPE_TRANSLATE_TITLES", "PluginJobConflictError",
    "PluginJobNotFoundError", "SUPPORTED_JOB_TYPES", "TitleTranslateJobManager",
    "normalize_translate_action_params", "resolve_schema_action_params",
]
