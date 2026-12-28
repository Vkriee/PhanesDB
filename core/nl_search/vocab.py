# @role: 全库标签词库聚合、结构化 JSON 解析与按热度降序的内存检索索引
"""全库标签数据源聚合、结构化词库解析与 `search_tags` 内存索引。

设计约束：
1. 严格结构化解析 `tag_categories.json`（仅提取分类值列表中的标签字符串，绝不将分类键混入合法词库）。
2. 从全部分库（`tags`+`work_tags` 与按当前活跃阈值过滤的 `ai_work_tags`）并发聚合真实作品频次 `count`。
3. 严守零降级原则：仅将本地真实有作品命中（`count > 0`）的标签纳入可检索与白名单集合。
4. 内存条目预按 `count DESC` 排序，`search_tags(keywords, limit)` 始终先按热度降序再截断。
"""

from __future__ import annotations

from array import array
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import logging
import sqlite3
import threading
import time
from typing import Any

from ..db.ai_tag_ops import build_ai_threshold_sql, resolve_ai_tag_thresholds
from ..tag_dict import default_tag_dict
from ..tag_lexicon import default_ai_tag_lexicon
from .live_probe import (
    ActiveConnGuard, _format_entry, has_ai_vocab_cover_index,
    interrupt_active_conns, is_sqlite_interrupted, select_hub_dbs,
    wait_cold_build_with_budget,
)
from .vocab_snapshot_store import (
    build_bigram_index as _build_bigram_index, compute_db_disk_signature,
    compute_th_sig as _compute_th_sig_helper, default_vocab_json_paths as _default_vocab_json_paths,
    get_file_mtime_ns as _file_mtime_ns, load_structured_tag_categories,
    load_vocab_disk_snapshot, log_vocab_build_timings, merge_vocab_counts as _merge_vocab_counts,
    normalize_search_terms as _normalize_search_terms, resolve_entry_tuples as _resolve_entry_tuples,
    resolve_vocab_json_path as _resolve_vocab_json_path, save_vocab_disk_snapshot,
)

logger = logging.getLogger(__name__)

DEFAULT_SEARCH_LIMIT = 40
MIN_SEARCH_LIMIT = 1
MAX_SEARCH_LIMIT = 100
MAX_KEYWORDS_PER_CALL = 20
DEFAULT_SOFT_REFRESH_INTERVAL_SEC = 30.0
_DISK_HYDRATED_SENTINEL = "__disk_hydrated__"
_VOCAB_POOL_MAX_WORKERS = 6


@dataclass(frozen=True, slots=True)
class TagVocabEntry:
    """单条已归一化且带真实频次的合法词库标签。"""

    name: str
    name_lower: str
    count: int
    translated_name: str = ""
    translated_lower: str = ""
    category: str = ""


class TagVocabSnapshot:
    """不可变内存词库快照，支持毫秒级按热度降序子串检索与 O(1) 白名单校验。"""

    def __init__(self, entries: list[TagVocabEntry], *, fingerprint: Any = None) -> None:
        # 严格过滤 count > 0 并预先按热度降序排列（禁止按字母序截断）
        valid = [e for e in entries if e.count > 0 and e.name]
        valid.sort(key=lambda e: (-e.count, e.name_lower))
        self.entries: tuple[TagVocabEntry, ...] = tuple(valid)
        self.by_lower: dict[str, TagVocabEntry] = {e.name_lower: e for e in valid}
        self.fingerprint = fingerprint
        self._bigram_index: dict[str, array[int]] = self._build_bigram_index(self.entries)
        self._broad_bigram_threshold = max(256, len(self.entries) // 2)

    @staticmethod
    def _build_bigram_index(entries: tuple[TagVocabEntry, ...]) -> dict[str, array[int]]:
        """预构建 2-gram 倒排索引（posting list 天然按热度降序对应的下标升序排列）。"""
        return _build_bigram_index(entries)

    def _rarest_posting(self, needle: str) -> array[int] | None:
        """返回包含 `needle` 的最短 2-gram 倒排列表；返回 None 表示需要回退全量扫描。"""
        if len(needle) < 2:
            return None
        best: array[int] | None = None
        for pos in range(len(needle) - 1):
            posting = self._bigram_index.get(needle[pos : pos + 2])
            if posting is None:
                return array("I")
            if best is None or len(posting) < len(best):
                best = posting
                if len(best) <= 8:
                    break
        return None if (best is not None and len(best) >= self._broad_bigram_threshold) else best

    def __len__(self) -> int:
        return len(self.entries)

    def lookup_exact(self, raw_tag: str) -> TagVocabEntry | None:
        """白名单精确查找（大小写不敏感；仅当精确或 `_`/空格 对应项真实存在于词库时返回）。"""
        cleaned = str(raw_tag or "").strip()
        if cleaned.startswith("#"):
            cleaned = cleaned[1:].strip()
        if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
            cleaned = cleaned[1:-1].strip()
        if not cleaned:
            return None
        low = cleaned.lower()
        hit = self.by_lower.get(low)
        if hit is not None:
            return hit
        if "_" in low:
            hit = self.by_lower.get(low.replace("_", " "))
            if hit is not None:
                return hit
        elif " " in low:
            hit = self.by_lower.get(low.replace(" ", "_"))
            if hit is not None:
                return hit
        return None

    def _entry_matches(self, entry: TagVocabEntry, terms: list[tuple[str, str]]) -> bool:
        name_l = entry.name_lower
        trans_l = entry.translated_lower
        for kw, alt in terms:
            if kw in name_l or (alt != kw and alt in name_l):
                return True
            if trans_l and kw in trans_l:
                return True
        return False

    @staticmethod
    def _format_entry(entry: TagVocabEntry) -> dict[str, Any]:
        return _format_entry(entry)

    def search_tags(self, keywords: list[str], limit: int = DEFAULT_SEARCH_LIMIT) -> list[dict[str, Any]]:
        """本地标签检索工具核心实现：大小写不敏感包含匹配，严格按 `count` 降序截断。"""
        try:
            lim = int(limit)
        except (TypeError, ValueError):
            lim = DEFAULT_SEARCH_LIMIT
        lim = max(MIN_SEARCH_LIMIT, min(MAX_SEARCH_LIMIT, lim))

        terms = _normalize_search_terms(keywords, MAX_KEYWORDS_PER_CALL)
        if not terms or not self.entries:
            return []

        # 通过 2-gram 倒排索引缩小候选超集（零漏召回）；单字或高频泛词回退顺序扫描以便早停
        use_index = len(self.entries) >= 256
        candidates: set[int] = set()
        if use_index:
            for kw, alt in terms:
                for needle in (kw, alt) if alt != kw else (kw,):
                    posting = self._rarest_posting(needle)
                    if posting is None:
                        use_index = False
                        break
                    if posting:
                        candidates.update(posting)
                if not use_index:
                    break

        iter_entries = (self.entries[i] for i in sorted(candidates)) if use_index else self.entries
        if use_index and not candidates:
            return []
        # self.entries 已严格按 count DESC 预排序，顺序/升序下标遍历即保证全局 Top-K 高热度标签
        results: list[dict[str, Any]] = []
        for entry in iter_entries:
            if not self._entry_matches(entry, terms):
                continue
            results.append(self._format_entry(entry))
            if len(results) >= lim:
                break
        return results


def _query_single_db_tag_counts(
    db: Any,
    *,
    ai_thresholds: dict[str, float] | None = None,
    stop_event: threading.Event | None = None,
    active_conns_lock: threading.Lock | None = None,
    active_conns: set[sqlite3.Connection] | None = None,
) -> dict[str, tuple[str, str, int]]:
    """聚合单个分库的原站标签（`work_tags`）与活跃阈值 AI 标签（`ai_work_tags`）频次。"""
    conn = db._get_conn()
    try:
        with ActiveConnGuard(
            conn, active_conns_lock=active_conns_lock, active_conns=active_conns, stop_event=stop_event
        ):
            trashed_ids = [int(r[0]) for r in conn.execute("SELECT id FROM works WHERE trashed_at > 0").fetchall()]
            trashed_json = json.dumps(trashed_ids) if trashed_ids else ""
            counts: dict[str, list[Any]] = {}

            native_rows = conn.execute(
                "SELECT tg.name, tg.translated_name, COUNT(*) AS cnt FROM work_tags wt "
                "JOIN tags tg ON tg.id = wt.tag_id GROUP BY tg.id"
            ).fetchall()
            native_trashed: dict[str, int] = {}
            if trashed_json:
                for trow in conn.execute(
                    "SELECT tg.name, COUNT(*) AS cnt FROM work_tags wt JOIN tags tg ON tg.id = wt.tag_id "
                    "WHERE wt.work_id IN (SELECT value FROM json_each(?)) GROUP BY tg.id",
                    (trashed_json,),
                ).fetchall():
                    tname = str(trow[0] or "").strip().lower()
                    if tname:
                        native_trashed[tname] = native_trashed.get(tname, 0) + int(trow[1] or 0)

            native_agg: dict[str, list[Any]] = {}
            for row in native_rows:
                name, cnt = str(row[0] or "").strip(), int(row[2] or 0)
                if not name or cnt <= 0:
                    continue
                trans, low = str(row[1] or "").strip(), name.lower()
                cur = native_agg.get(low)
                if cur is None:
                    native_agg[low] = [name, trans, cnt]
                else:
                    cur[2] += cnt
                    if not cur[1] and trans:
                        cur[1] = trans
            for low, (name, trans, cnt) in native_agg.items():
                eff_cnt = cnt - native_trashed.get(low, 0)
                if eff_cnt > 0:
                    counts[low] = [name, trans, eff_cnt]

            if conn.execute("SELECT 1 FROM ai_work_tags LIMIT 1").fetchone() is not None:
                eff_th = resolve_ai_tag_thresholds(db, ai_thresholds)
                th_sql, th_params = build_ai_threshold_sql(
                    eff_th, col_score="awt.score", col_namespace="awt.namespace"
                )
                min_th = min((float(v) for v in eff_th.values()), default=0.0)
                # 缺覆盖索引时强制 NOT INDEXED 顺序扫表，避免误选 tag_score 触发大量随机回表
                ai_from = "ai_work_tags awt" if has_ai_vocab_cover_index(conn) else "ai_work_tags AS awt NOT INDEXED"
                ai_rows = conn.execute(
                    f"SELECT MIN(awt.tag_name), COUNT(DISTINCT awt.work_id) AS cnt FROM {ai_from} "
                    f"WHERE awt.score >= ? AND ({th_sql}) GROUP BY awt.tag_name COLLATE NOCASE",
                    [min_th, *th_params],
                ).fetchall()
                ai_trashed: dict[str, int] = {}
                if trashed_json:
                    for trow in conn.execute(
                        "SELECT MIN(awt.tag_name), COUNT(DISTINCT awt.work_id) AS cnt FROM ai_work_tags awt "
                        f"WHERE awt.work_id IN (SELECT value FROM json_each(?)) AND awt.score >= ? AND ({th_sql}) "
                        "GROUP BY awt.tag_name COLLATE NOCASE",
                        [trashed_json, min_th, *th_params],
                    ).fetchall():
                        tname = str(trow[0] or "").strip().lower()
                        if tname:
                            ai_trashed[tname] = ai_trashed.get(tname, 0) + int(trow[1] or 0)
                for row in ai_rows:
                    name = str(row[0] or "").strip()
                    low = name.lower()
                    cnt = int(row[1] or 0) - ai_trashed.get(low, 0)
                    if not name or cnt <= 0:
                        continue
                    cur = counts.get(low)
                    if cur is None:
                        counts[low] = [name, "", cnt]
                    else:
                        cur[2] += cnt
    except sqlite3.OperationalError as exc:
        if is_sqlite_interrupted(exc):
            raise InterruptedError("nl_vocab SQLite query interrupted") from None
        raise
    return {low: (vals[0], vals[1], int(vals[2])) for low, vals in counts.items()}


def _db_version_token(db: Any) -> tuple[int, int]:
    """轻量读取单库写入版本号，用于 O(1) 判定词库缓存是否失效。"""
    epoch = int(getattr(db, "_summary_cache_epoch", 0) or 0)
    try:
        row = db._get_conn().execute("PRAGMA data_version").fetchone()
        return (epoch, int(row[0]) if row else 0)
    except Exception:
        return (epoch, 0)


class _ColdBuildState:
    """并发冷启动 singleflight 同步槽（避免重复扫库与异常死锁）。"""

    __slots__ = ("event", "snapshot", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.snapshot: TagVocabSnapshot | None = None
        self.error: BaseException | None = None


def _compute_th_sig(
    dbs: list[tuple[str, Any]],
    ai_thresholds: dict[str, float] | None,
) -> tuple[tuple[str, float], ...]:
    return _compute_th_sig_helper(dbs, ai_thresholds, resolve_ai_tag_thresholds)


class TagVocabIndex:
    """线程安全的 SWR + Singleflight + 磁盘快照全库标签内存索引。"""

    def __init__(
        self,
        db_hub: Any,
        *,
        vocab_json_path: str | None = None,
        soft_refresh_interval_sec: float = DEFAULT_SOFT_REFRESH_INTERVAL_SEC,
        disk_snapshot_path: str | None = None,
    ) -> None:
        self._hub = db_hub
        self._custom_vocab_path = vocab_json_path
        self._soft_refresh_interval_sec = max(0.0, float(soft_refresh_interval_sec))
        self._disk_snapshot_path = disk_snapshot_path
        self._lock = threading.RLock()
        self._snapshots: dict[str, TagVocabSnapshot] = {}
        self._disk_hydrated_sigs: dict[str, tuple[Any, int]] = {}
        self._hydrating_scopes: set[str] = set()
        self._last_refresh_done_at: dict[str, float] = {}
        self._refreshing_scopes: set[str] = set()
        self._cold_builds: dict[str, _ColdBuildState] = {}
        self._scope_gen: dict[str, int] = {}
        self._executor: ThreadPoolExecutor | None = None
        self._executor_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._active_conns_lock = threading.Lock()
        self._active_conns: set[sqlite3.Connection] = set()
        self._closed = False

    def _get_executor(self) -> ThreadPoolExecutor | None:
        with self._executor_lock:
            if self._closed:
                return None
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=_VOCAB_POOL_MAX_WORKERS, thread_name_prefix="nl-vocab")
            return self._executor

    def close(self) -> None:
        """幂等中止在途 SQLite 查询、唤醒等待线程并关闭词库专属线程池。"""
        self._stop_event.set()
        interrupt_active_conns(self._active_conns_lock, self._active_conns)
        with self._lock:
            pending = list(self._cold_builds.values())
        for st in pending:
            st.event.set()
        with self._executor_lock:
            self._closed = True
            executor = self._executor
            self._executor = None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def invalidate(self) -> None:
        with self._lock:
            for key in list(self._scope_gen.keys()) + list(self._snapshots.keys()):
                self._scope_gen[key] = self._scope_gen.get(key, 0) + 1
            self._snapshots.clear()
            self._disk_hydrated_sigs.clear()
            self._last_refresh_done_at.clear()

    def _select_dbs(self, source: str | None) -> list[tuple[str, Any]]:
        return select_hub_dbs(self._hub, source)

    def _compute_fingerprint(
        self,
        dbs: list[tuple[str, Any]],
        *,
        ai_thresholds: dict[str, float] | None,
        vocab_path: str,
    ) -> tuple[Any, ...]:
        db_sigs = tuple((src, _db_version_token(db)) for src, db in dbs)
        return (db_sigs, _compute_th_sig(dbs, ai_thresholds), vocab_path, _file_mtime_ns(vocab_path))

    def hydrate_from_disk(
        self,
        *,
        source: str | None = None,
        ai_thresholds: dict[str, float] | None = None,
    ) -> bool:
        """纯磁盘水合内存快照（零 SQLite 查询），失败或未配置路径返回 False。"""
        if not self._disk_snapshot_path:
            return False
        scope_key = (source or "").strip().lower()
        with self._lock:
            if scope_key in self._snapshots:
                return True
            if scope_key in self._hydrating_scopes:
                return False
            self._hydrating_scopes.add(scope_key)
        try:
            t0 = time.perf_counter()
            dbs = self._select_dbs(source)
            th_sig = _compute_th_sig(dbs, ai_thresholds)
            vocab_path = _resolve_vocab_json_path(self._custom_vocab_path)
            vocab_mtime = _file_mtime_ns(vocab_path)
            t_load = time.perf_counter()
            payload = load_vocab_disk_snapshot(self._disk_snapshot_path, scope_key=scope_key, expected_th_sig=th_sig)
            load_ms = (time.perf_counter() - t_load) * 1000.0
            if payload is None:
                return False
            t_build = time.perf_counter()
            entries = [TagVocabEntry(n, n.lower(), c, z, z.lower() if z else "", cat) for n, c, z, cat in payload["entries"]]
            snap = TagVocabSnapshot(entries, fingerprint=(_DISK_HYDRATED_SENTINEL, th_sig, vocab_path, vocab_mtime))
            build_ms = (time.perf_counter() - t_build) * 1000.0
            with self._lock:
                inserted = scope_key not in self._snapshots
                if inserted:
                    self._snapshots[scope_key] = snap
                    self._disk_hydrated_sigs[scope_key] = (payload["db_disk_sig"], int(payload["vocab_mtime_ns"]))
                    self._scope_gen[scope_key] = self._scope_gen.get(scope_key, 0) + 1
            if inserted:
                log_vocab_build_timings(
                    logger, scope_key=scope_key, mode="disk_hydrate", entry_count=len(snap),
                    total_ms=(time.perf_counter() - t0) * 1000.0, phases_ms={"load": load_ms, "build": build_ms},
                )
            return True
        finally:
            with self._lock:
                self._hydrating_scopes.discard(scope_key)

    def _query_dbs_parallel(
        self, dbs: list[tuple[str, Any]], ai_thresholds: dict[str, float] | None
    ) -> list[dict[str, tuple[str, str, int]]]:
        kw = dict(ai_thresholds=ai_thresholds, stop_event=self._stop_event, active_conns_lock=self._active_conns_lock, active_conns=self._active_conns)
        if len(dbs) > 1:
            pool = self._get_executor()
            if pool is not None:
                try:
                    return [f.result() for f in [pool.submit(_query_single_db_tag_counts, db, **kw) for _, db in dbs]]
                except RuntimeError:
                    pass
        return [_query_single_db_tag_counts(db, **kw) for _, db in dbs]

    def _build_snapshot_sync(
        self,
        dbs: list[tuple[str, Any]],
        *,
        ai_thresholds: dict[str, float] | None,
        vocab_path: str,
        fingerprint: tuple[Any, ...],
        scope_key: str = "",
        build_mode: str = "cold",
    ) -> TagVocabSnapshot:
        t_total = time.perf_counter()
        # 必须先于 SQLite 查询采集磁盘签名，避免并发写入被误判为跨重启精确命中
        pre_disk_sig = compute_db_disk_signature(dbs) if self._disk_snapshot_path else None
        cat_vocab = load_structured_tag_categories(vocab_path) if vocab_path else {}

        t_sql = time.perf_counter()
        per_db_maps = self._query_dbs_parallel(dbs, ai_thresholds)
        sql_ms = (time.perf_counter() - t_sql) * 1000.0

        merged = _merge_vocab_counts(cat_vocab, per_db_maps)

        t_dict = time.perf_counter()
        tdict = default_tag_dict()
        missing_trans_names = [v[0] for v in merged.values() if v[2] > 0 and not v[1] and v[0]]
        batch_trans = tdict.format_translated_names_batch(missing_trans_names)
        dict_ms = (time.perf_counter() - t_dict) * 1000.0

        t_lex = time.perf_counter()
        lexicon = None
        if any(not batch_trans.get(name.lstrip("#").strip(), "") for name in missing_trans_names):
            try:
                lexicon = default_ai_tag_lexicon()
            except Exception as exc:
                logger.warning("加载 AI 标签词典失败，跳过译名回退: %s", exc)
        entries = [TagVocabEntry(*row) for row in _resolve_entry_tuples(merged, batch_trans, lexicon, logger)]
        lexicon_ms = (time.perf_counter() - t_lex) * 1000.0

        t_build = time.perf_counter()
        snap = TagVocabSnapshot(entries, fingerprint=fingerprint)
        build_ms = (time.perf_counter() - t_build) * 1000.0
        phases_ms = {"sql": sql_ms, "dict": dict_ms, "lexicon": lexicon_ms, "build": build_ms}

        if self._disk_snapshot_path and snap.entries and not self._stop_event.is_set():
            t_save = time.perf_counter()
            save_vocab_disk_snapshot(
                self._disk_snapshot_path, scope_key=scope_key, th_sig=fingerprint[1],
                vocab_mtime_ns=int(fingerprint[3]), db_disk_sig=pre_disk_sig, entries=snap.entries,
            )
            phases_ms["save"] = (time.perf_counter() - t_save) * 1000.0

        log_vocab_build_timings(
            logger, scope_key=scope_key, mode=build_mode, entry_count=len(snap),
            total_ms=(time.perf_counter() - t_total) * 1000.0, phases_ms=phases_ms,
        )
        return snap

    def _maybe_schedule_bg_refresh(
        self,
        scope_key: str,
        *,
        source: str | None,
        ai_thresholds: dict[str, float] | None,
        vocab_path: str,
        bypass_cooldown: bool = False,
    ) -> None:
        now = time.monotonic()
        with self._lock:
            if scope_key in self._refreshing_scopes:
                return
            last_done = self._last_refresh_done_at.get(scope_key)
            if not bypass_cooldown and last_done is not None and (now - last_done) < self._soft_refresh_interval_sec:
                return
            self._refreshing_scopes.add(scope_key)
            start_gen = self._scope_gen.get(scope_key, 0)

        def _worker() -> None:
            try:
                cur_dbs = self._select_dbs(source)
                eff_vocab = _resolve_vocab_json_path(self._custom_vocab_path) or vocab_path
                cur_fp = self._compute_fingerprint(cur_dbs, ai_thresholds=ai_thresholds, vocab_path=eff_vocab)
                snap = self._build_snapshot_sync(
                    cur_dbs, ai_thresholds=ai_thresholds, vocab_path=eff_vocab,
                    fingerprint=cur_fp, scope_key=scope_key, build_mode="swr_refresh",
                )
                with self._lock:
                    if not self._stop_event.is_set() and self._scope_gen.get(scope_key, 0) == start_gen:
                        self._snapshots[scope_key] = snap
                        self._disk_hydrated_sigs.pop(scope_key, None)
                        self._scope_gen[scope_key] = start_gen + 1
            except InterruptedError:
                logger.debug("词库后台 SWR 刷新已随服务关闭中止（scope=%s）", scope_key or "all")
            except Exception as exc:
                logger.warning("词库后台 SWR 刷新失败（保留旧快照，scope=%s）: %s", scope_key or "all", exc)
            finally:
                with self._lock:
                    self._last_refresh_done_at[scope_key] = time.monotonic()
                    self._refreshing_scopes.discard(scope_key)

        threading.Thread(target=_worker, daemon=True, name=f"nl-vocab-swr-{scope_key or 'all'}").start()

    def _store_fresh_snapshot(self, scope_key: str, snap: TagVocabSnapshot) -> None:
        self._snapshots[scope_key] = snap
        self._disk_hydrated_sigs.pop(scope_key, None)
        self._scope_gen[scope_key] = self._scope_gen.get(scope_key, 0) + 1
        self._last_refresh_done_at[scope_key] = time.monotonic()

    def _resolve_snapshot_or_slot(
        self,
        *,
        source: str | None,
        ai_thresholds: dict[str, float] | None,
    ) -> tuple[TagVocabSnapshot | None, _ColdBuildState | None, bool, str, list[tuple[str, Any]], str, tuple[Any, ...]]:
        t0 = time.perf_counter()
        scope_key = (source or "").strip().lower()
        dbs = self._select_dbs(source)
        vocab_path = _resolve_vocab_json_path(self._custom_vocab_path)
        if self._disk_snapshot_path:
            with self._lock:
                has_cached = scope_key in self._snapshots
            if not has_cached:
                self.hydrate_from_disk(source=source, ai_thresholds=ai_thresholds)
        fp = self._compute_fingerprint(dbs, ai_thresholds=ai_thresholds, vocab_path=vocab_path)
        with self._lock:
            need_disk_sig = scope_key in self._disk_hydrated_sigs
        cur_sig = compute_db_disk_signature(dbs) if need_disk_sig else None
        cold_state, is_leader, stale_hit, bypass, promoted = None, False, None, False, None
        with self._lock:
            cached = self._snapshots.get(scope_key)
            if cached is not None:
                if cached.fingerprint == fp:
                    return cached, None, False, scope_key, dbs, vocab_path, fp
                if isinstance(cached.fingerprint, tuple) and cached.fingerprint[1:] == fp[1:]:
                    if cached.fingerprint[0] == _DISK_HYDRATED_SENTINEL:
                        saved = self._disk_hydrated_sigs.pop(scope_key, None)
                        exact = bool(saved and saved[0] and cur_sig is not None and saved[0] == cur_sig and saved[1] == fp[3])
                        if exact:
                            cached.fingerprint = fp
                            self._last_refresh_done_at[scope_key] = time.monotonic()
                            promoted = cached
                        else:
                            stale_hit, bypass = cached, saved is not None
                    else:
                        stale_hit = cached
            if promoted is None and stale_hit is None:
                cold_state = self._cold_builds.get(scope_key)
                if cold_state is None:
                    cold_state, is_leader = _ColdBuildState(), True
                    self._cold_builds[scope_key] = cold_state
        if promoted is not None:
            log_vocab_build_timings(
                logger, scope_key=scope_key, mode="disk_exact",
                entry_count=len(promoted), total_ms=(time.perf_counter() - t0) * 1000.0, phases_ms={},
            )
            return promoted, None, False, scope_key, dbs, vocab_path, fp
        if stale_hit is not None:
            self._maybe_schedule_bg_refresh(
                scope_key, source=source, ai_thresholds=ai_thresholds,
                vocab_path=vocab_path, bypass_cooldown=bypass,
            )
            return stale_hit, None, False, scope_key, dbs, vocab_path, fp
        return None, cold_state, is_leader, scope_key, dbs, vocab_path, fp

    def _run_cold_build(
        self, cold_state: _ColdBuildState, scope_key: str, dbs: list[tuple[str, Any]],
        ai_thresholds: dict[str, float] | None, vocab_path: str, fp: tuple[Any, ...],
    ) -> TagVocabSnapshot:
        try:
            snap = self._build_snapshot_sync(
                dbs, ai_thresholds=ai_thresholds, vocab_path=vocab_path,
                fingerprint=fp, scope_key=scope_key, build_mode="cold",
            )
        except BaseException as exc:
            with self._lock:
                cold_state.error = exc
                if self._cold_builds.get(scope_key) is cold_state:
                    self._cold_builds.pop(scope_key, None)
                cold_state.event.set()
            raise
        with self._lock:
            if not self._stop_event.is_set():
                self._store_fresh_snapshot(scope_key, snap)
                cold_state.snapshot = snap
            if self._cold_builds.get(scope_key) is cold_state:
                self._cold_builds.pop(scope_key, None)
            cold_state.event.set()
        return snap

    def get_snapshot(
        self, *, source: str | None = None, ai_thresholds: dict[str, float] | None = None,
        force_refresh: bool = False,
    ) -> TagVocabSnapshot:
        """获取词库快照（磁盘 SWR + 内存 SWR + Singleflight）。"""
        if force_refresh:
            scope_key = (source or "").strip().lower()
            dbs = self._select_dbs(source)
            vocab_path = _resolve_vocab_json_path(self._custom_vocab_path)
            fp = self._compute_fingerprint(dbs, ai_thresholds=ai_thresholds, vocab_path=vocab_path)
            snap = self._build_snapshot_sync(
                dbs, ai_thresholds=ai_thresholds, vocab_path=vocab_path,
                fingerprint=fp, scope_key=scope_key, build_mode="force_refresh",
            )
            with self._lock:
                if not self._stop_event.is_set():
                    self._store_fresh_snapshot(scope_key, snap)
            return snap
        ready, cold_state, is_leader, scope_key, dbs, vocab_path, fp = self._resolve_snapshot_or_slot(
            source=source, ai_thresholds=ai_thresholds,
        )
        if ready is not None:
            return ready
        assert cold_state is not None
        if is_leader:
            return self._run_cold_build(cold_state, scope_key, dbs, ai_thresholds, vocab_path, fp)
        cold_state.event.wait()
        if cold_state.snapshot is not None:
            return cold_state.snapshot
        if cold_state.error is not None:
            raise cold_state.error
        if self._stop_event.is_set():
            raise InterruptedError("TagVocabIndex closed")
        with self._lock:
            cached = self._snapshots.get(scope_key)
            if cached is not None:
                return cached
        return self.get_snapshot(source=source, ai_thresholds=ai_thresholds, force_refresh=True)

    def get_snapshot_with_budget(
        self, source: str | None = None, wait_timeout_sec: float = 1.8,
        cancel_event: Any = None, *, ai_thresholds: dict[str, float] | None = None,
    ) -> TagVocabSnapshot | None:
        """带等待预算获取词库快照：超时不中断后台冷建，直接返回 None 供实时点查兜底。"""
        if self._stop_event.is_set() or (cancel_event is not None and cancel_event.is_set()):
            return None
        ready, cold_state, is_leader, scope_key, dbs, vocab_path, fp = self._resolve_snapshot_or_slot(
            source=source, ai_thresholds=ai_thresholds,
        )
        if ready is not None:
            return ready
        assert cold_state is not None
        if is_leader:
            def _bg() -> None:
                try:
                    self._run_cold_build(cold_state, scope_key, dbs, ai_thresholds, vocab_path, fp)
                except InterruptedError:
                    logger.debug("词库后台冷建已中止（scope=%s）", scope_key or "all")
                except Exception as exc:
                    logger.warning("词库后台冷建失败（scope=%s）: %s", scope_key or "all", exc)
            threading.Thread(target=_bg, daemon=True, name=f"nl-vocab-cold-{scope_key or 'all'}").start()
        status, payload = wait_cold_build_with_budget(
            cold_state, wait_timeout_sec=wait_timeout_sec,
            cancel_event=cancel_event, stop_event=self._stop_event,
        )
        if status == "ready":
            return payload
        if status == "error":
            if self._stop_event.is_set() or isinstance(payload, InterruptedError):
                return None
            raise payload
        return None
