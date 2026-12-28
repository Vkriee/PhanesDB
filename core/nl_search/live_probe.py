# @role: 冷库兜底实时索引点查词库适配器与 SQLite 覆盖索引/中断护栏辅助
"""冷库兜底实时索引点查词库适配器（`LiveProbeVocab`）与 SQLite 中断/索引护栏。

用途：
1. 为 `vocab.py` 提供共享的连接登记、进度中断回调、`idx_ai_work_tags_vocab_cover` 存在性检查
   以及带预算的 singleflight 等待器，避免在冷库聚合时阻塞或触发随机回表。
2. 当全库词库快照冷建超过等待预算时，由 `LiveProbeVocab` 在请求内基于内存词典 + 目标分库
   `tags` 表生成有限候选，并用 O(1) 索引点查 `LIMIT 1`（排除回收站）实时确认真实存在性。
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import sqlite3
import threading
import time
from typing import Any, Callable

from ..db.ai_tag_ops import build_ai_threshold_sql, resolve_ai_tag_thresholds
from ..tag_dict import default_tag_dict
from ..tag_lexicon import default_ai_tag_lexicon
from .vocab_snapshot_store import (
    load_structured_tag_categories,
    normalize_search_terms,
    resolve_vocab_json_path,
)

logger = logging.getLogger(__name__)

_PROGRESS_HANDLER_VM_STEPS = 2000
_COLD_WAIT_SLICE_SEC = 0.1
_MAX_KEYWORDS_PER_CALL = 20
_DEFAULT_SEARCH_LIMIT = 40
_MIN_SEARCH_LIMIT = 1
_MAX_SEARCH_LIMIT = 100


@dataclass(frozen=True, slots=True)
class LiveProbeEntry:
    """与 `TagVocabEntry` 字段完全兼容的实时点查条目。"""

    name: str
    name_lower: str
    count: int
    translated_name: str = ""
    translated_lower: str = ""
    category: str = ""


def is_sqlite_interrupted(exc: BaseException) -> bool:
    """判断异常是否为 SQLite `interrupt()` 或 progress handler 触发的中止错误。"""
    return isinstance(exc, sqlite3.OperationalError) and "interrupted" in str(exc).lower()


def has_ai_vocab_cover_index(conn: Any) -> bool:
    """检查目标分库 `ai_work_tags` 是否存在 `idx_ai_work_tags_vocab_cover` 覆盖索引。"""
    try:
        rows = conn.execute("PRAGMA index_list('ai_work_tags')").fetchall()
    except Exception:
        return False
    for row in rows:
        try:
            idx_name = str(row[1] or "").strip().lower()
        except Exception:
            continue
        if idx_name == "idx_ai_work_tags_vocab_cover":
            return True
    return False


def _is_any_event_set(stop_event: Any, cancel_event: Any = None) -> bool:
    return bool(
        (stop_event is not None and stop_event.is_set())
        or (cancel_event is not None and cancel_event.is_set())
    )


class ActiveConnGuard:
    """在 SQLite 查询期间登记连接并挂载可中断 `progress_handler`，退出时可靠清理。"""

    __slots__ = ("_conn", "_lock", "_conns", "_stop_event", "_cancel_event", "_registered", "_handler_set")

    def __init__(
        self,
        conn: Any,
        *,
        active_conns_lock: threading.Lock | None = None,
        active_conns: set[Any] | None = None,
        stop_event: Any = None,
        cancel_event: Any = None,
    ) -> None:
        self._conn = conn
        self._lock = active_conns_lock
        self._conns = active_conns
        self._stop_event = stop_event
        self._cancel_event = cancel_event
        self._registered = False
        self._handler_set = False

    def __enter__(self) -> Any:
        if self._lock is not None and self._conns is not None:
            with self._lock:
                self._conns.add(self._conn)
                self._registered = True
        if (self._stop_event is not None or self._cancel_event is not None) and hasattr(
            self._conn, "set_progress_handler"
        ):
            stop_ev = self._stop_event
            cancel_ev = self._cancel_event
            try:
                self._conn.set_progress_handler(
                    lambda: 1 if _is_any_event_set(stop_ev, cancel_ev) else 0,
                    _PROGRESS_HANDLER_VM_STEPS,
                )
                self._handler_set = True
            except Exception:
                self._handler_set = False
        if _is_any_event_set(self._stop_event, self._cancel_event):
            self._cleanup()
            raise InterruptedError("SQLite query aborted before execution")
        return self._conn

    def _cleanup(self) -> None:
        if self._handler_set:
            self._handler_set = False
            try:
                self._conn.set_progress_handler(None, 0)
            except Exception:
                pass
        if self._registered and self._lock is not None and self._conns is not None:
            self._registered = False
            with self._lock:
                self._conns.discard(self._conn)

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._cleanup()


def interrupt_active_conns(active_conns_lock: threading.Lock, active_conns: set[Any]) -> None:
    """安全快照所有活跃 SQLite 连接并逐个调用 `interrupt()`。"""
    with active_conns_lock:
        snapshot = list(active_conns)
    for conn in snapshot:
        try:
            conn.interrupt()
        except Exception:
            pass


def select_hub_dbs(db_hub: Any, source: str | None) -> list[tuple[str, Any]]:
    """严格按 `source` 选取分库列表（严禁跨库混查或硬编码默认站点）。"""
    if hasattr(db_hub, "all_dbs"):
        dbs = list(db_hub.all_dbs())
        if source:
            target = source.strip().lower()
            return [(src, db) for src, db in dbs if src.strip().lower() == target]
        return dbs
    return [("default", db_hub)]


def wait_cold_build_with_budget(
    cold_state: Any,
    *,
    wait_timeout_sec: float,
    cancel_event: Any = None,
    stop_event: Any = None,
) -> tuple[str, Any]:
    """按 0.1s 短切片等待后台 singleflight 冷建完成，及时响应取消/关闭/超时。

    返回 `(status, payload)`：`status` 为 `"ready" | "error" | "cancelled" | "timeout"`。
    """
    budget = max(0.0, float(wait_timeout_sec))
    deadline = time.monotonic() + budget
    while True:
        if _is_any_event_set(stop_event, cancel_event):
            return ("cancelled", None)
        if cold_state.event.is_set():
            if cold_state.error is not None:
                return ("error", cold_state.error)
            if cold_state.snapshot is not None:
                return ("ready", cold_state.snapshot)
            return ("cancelled", None) if _is_any_event_set(stop_event, cancel_event) else ("timeout", None)
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return ("timeout", None)
        cold_state.event.wait(timeout=min(_COLD_WAIT_SLICE_SEC, remaining))


def _clean_tag_token(raw_tag: str) -> str:
    cleaned = str(raw_tag or "").strip()
    if cleaned.startswith("#"):
        cleaned = cleaned[1:].strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
        cleaned = cleaned[1:-1].strip()
    return cleaned


def _escape_like_pattern(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _format_entry(entry: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"tag": entry.name, "count": entry.count}
    if entry.translated_name:
        item["zh"] = entry.translated_name
    if entry.category:
        item["category"] = entry.category
    return item


class LiveProbeVocab:
    """冷库兜底实时点查词库适配器：按需 O(1) 索引点查校验标签真实存在性。"""

    is_live_probe: bool = True

    def __init__(
        self,
        db_hub: Any,
        *,
        source: str | None = None,
        ai_thresholds: dict[str, float] | None = None,
        vocab_json_path: str | None = None,
        cancel_event: Any = None,
        stop_event: threading.Event | None = None,
        entry_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._hub = db_hub
        self._source = source
        self._dbs = select_hub_dbs(db_hub, source)
        self._ai_thresholds = ai_thresholds
        self._custom_vocab_path = vocab_json_path
        self._cancel_event = cancel_event
        self._stop_event = stop_event
        self._entry_factory = entry_factory or LiveProbeEntry
        self._probe_cache: dict[str, Any | None] = {}
        self._positive_tags: set[str] = set()
        self._is_empty_cached: bool | None = None
        self._db_ai_filters: list[tuple[Any, str, list[Any], float]] = []
        for _, db in self._dbs:
            eff_th = resolve_ai_tag_thresholds(db, ai_thresholds)
            th_sql, th_params = build_ai_threshold_sql(
                eff_th, col_score="awt.score", col_namespace="awt.namespace"
            )
            min_th = min((float(v) for v in eff_th.values()), default=0.0)
            self._db_ai_filters.append((db, th_sql, th_params, min_th))
        self._cat_vocab_loaded = False
        self._cat_vocab: dict[str, tuple[str, str, int]] = {}
        self._lexicon_attempted = False
        self._lexicon: Any = None
        self._tag_dict_attempted = False
        self._tag_dict: Any = None
        self._active_lock = threading.Lock()
        self._active_conns: set[Any] = set()

    @property
    def size(self) -> int:
        return len(self._positive_tags)

    @property
    def vocab_size(self) -> int:
        return len(self._positive_tags)

    def __len__(self) -> int:
        if self.is_empty():
            return 0
        return max(1, len(self._positive_tags))

    def _check_aborted(self) -> None:
        if _is_any_event_set(self._stop_event, self._cancel_event):
            raise InterruptedError("LiveProbeVocab aborted")

    def _get_cat_vocab(self) -> dict[str, tuple[str, str, int]]:
        if not self._cat_vocab_loaded:
            self._cat_vocab_loaded = True
            vpath = resolve_vocab_json_path(self._custom_vocab_path)
            self._cat_vocab = load_structured_tag_categories(vpath) if vpath else {}
        return self._cat_vocab

    def _get_lexicon(self) -> Any:
        if not self._lexicon_attempted:
            self._lexicon_attempted = True
            try:
                self._lexicon = default_ai_tag_lexicon()
            except Exception as exc:
                logger.debug("[live_probe] load ai_tag_lexicon skipped: %s", exc)
                self._lexicon = None
        return self._lexicon

    def _get_tag_dict(self) -> Any:
        if not self._tag_dict_attempted:
            self._tag_dict_attempted = True
            try:
                self._tag_dict = default_tag_dict()
            except Exception as exc:
                logger.debug("[live_probe] load tag_dict skipped: %s", exc)
                self._tag_dict = None
        return self._tag_dict

    def _conn_guard(self, conn: Any) -> ActiveConnGuard:
        return ActiveConnGuard(
            conn,
            active_conns_lock=self._active_lock,
            active_conns=self._active_conns,
            stop_event=self._stop_event,
            cancel_event=self._cancel_event,
        )

    def is_empty(self) -> bool:
        """快速判定目标分库是否存在至少一条未进回收站的原生或达阈值 AI 标签。"""
        if self._is_empty_cached is not None:
            return self._is_empty_cached
        if not self._dbs:
            self._is_empty_cached = True
            return True

        for db, th_sql, th_params, min_th in self._db_ai_filters:
            self._check_aborted()
            conn = db._get_conn()
            try:
                with self._conn_guard(conn):
                    if conn.execute("SELECT 1 FROM work_tags LIMIT 1").fetchone() is not None:
                        hit = conn.execute(
                            """
                            SELECT 1 FROM work_tags wt
                            JOIN works w ON w.id = wt.work_id
                            WHERE COALESCE(w.trashed_at, 0) = 0
                            LIMIT 1
                            """
                        ).fetchone()
                        if hit is not None:
                            self._is_empty_cached = False
                            return False
                    if conn.execute("SELECT 1 FROM ai_work_tags LIMIT 1").fetchone() is not None:
                        hit = conn.execute(
                            f"""
                            SELECT 1 FROM ai_work_tags awt
                            JOIN works w ON w.id = awt.work_id
                            WHERE awt.score >= ? AND ({th_sql})
                              AND COALESCE(w.trashed_at, 0) = 0
                            LIMIT 1
                            """,
                            [min_th, *th_params],
                        ).fetchone()
                        if hit is not None:
                            self._is_empty_cached = False
                            return False
            except sqlite3.OperationalError as exc:
                if is_sqlite_interrupted(exc):
                    raise InterruptedError("LiveProbeVocab is_empty interrupted") from None
                raise

        self._is_empty_cached = True
        return True

    def _enrich_meta(self, name: str, db_zh: str = "", category: str = "") -> tuple[str, str]:
        zh = str(db_zh or "").strip()
        cat = str(category or "").strip()
        if not cat:
            cat_hit = self._get_cat_vocab().get(name.lower())
            if cat_hit is not None:
                cat = cat_hit[1]
        if not zh:
            tdict = self._get_tag_dict()
            if tdict is not None:
                try:
                    zh = str(tdict.format_translated_name(name) or "").strip()
                except Exception:
                    zh = ""
        if not zh:
            lex = self._get_lexicon()
            if lex is not None:
                try:
                    meta = lex.lookup_tag(name)
                    if isinstance(meta, dict):
                        zh = str(meta.get("zh") or "").strip()
                except Exception:
                    pass
        return zh, cat

    def _make_entry(self, name: str, *, db_zh: str = "", category: str = "") -> Any:
        zh, cat = self._enrich_meta(name, db_zh=db_zh, category=category)
        low = name.lower()
        return self._entry_factory(name, low, 1, zh, zh.lower() if zh else "", cat)

    def _probe_exact_name_in_dbs(self, candidate: str) -> tuple[str, str] | None:
        """在目标分库用 O(1) 索引点查 `LIMIT 1` 验证精确标签名，返回 `(canonical_name, db_zh)` 或 `None`。"""
        for db, th_sql, th_params, min_th in self._db_ai_filters:
            self._check_aborted()
            conn = db._get_conn()
            try:
                with self._conn_guard(conn):
                    tag_rows = conn.execute(
                        "SELECT id, name, translated_name FROM tags WHERE name = ? COLLATE NOCASE LIMIT 8",
                        (candidate,),
                    ).fetchall()
                    for tr in tag_rows:
                        hit = conn.execute(
                            """
                            SELECT 1 FROM work_tags wt
                            JOIN works w ON w.id = wt.work_id
                            WHERE wt.tag_id = ? AND COALESCE(w.trashed_at, 0) = 0
                            LIMIT 1
                            """,
                            (int(tr[0]),),
                        ).fetchone()
                        if hit is not None:
                            return (str(tr[1] or candidate).strip(), str(tr[2] or "").strip())

                    ai_hit = conn.execute(
                        f"""
                        SELECT awt.tag_name FROM ai_work_tags awt
                        JOIN works w ON w.id = awt.work_id
                        WHERE awt.tag_name = ? AND awt.score >= ? AND ({th_sql})
                          AND COALESCE(w.trashed_at, 0) = 0
                        LIMIT 1
                        """,
                        [candidate, min_th, *th_params],
                    ).fetchone()
                    if ai_hit is not None:
                        return (str(ai_hit[0] or candidate).strip(), "")
            except sqlite3.OperationalError as exc:
                if is_sqlite_interrupted(exc):
                    raise InterruptedError("LiveProbeVocab verify_tag interrupted") from None
                raise
        return None

    def _record_positive(self, name: str, *, db_zh: str = "", category: str = "", alias_key: str = "") -> Any:
        entry = self._make_entry(name, db_zh=db_zh, category=category)
        low = entry.name_lower
        self._probe_cache[low] = entry
        if alias_key:
            self._probe_cache[alias_key] = entry
        self._positive_tags.add(low)
        self._is_empty_cached = False
        return entry

    def verify_tag(self, raw_tag: str) -> Any | None:
        """白名单实时校验（带单请求 memo 缓存）：仅放行在目标分库真实存在的非回收站标签。"""
        cleaned = _clean_tag_token(raw_tag)
        if not cleaned:
            return None
        low = cleaned.lower()
        if low in self._probe_cache:
            return self._probe_cache[low]

        candidates = [cleaned]
        if "_" in cleaned:
            alt = cleaned.replace("_", " ")
            if alt.lower() in self._probe_cache and self._probe_cache[alt.lower()] is not None:
                entry = self._probe_cache[alt.lower()]
                self._probe_cache[low] = entry
                return entry
            candidates.append(alt)
        elif " " in cleaned:
            alt = cleaned.replace(" ", "_")
            if alt.lower() in self._probe_cache and self._probe_cache[alt.lower()] is not None:
                entry = self._probe_cache[alt.lower()]
                self._probe_cache[low] = entry
                return entry
            candidates.append(alt)

        for cand in candidates:
            hit = self._probe_exact_name_in_dbs(cand)
            if hit is not None:
                cname, db_zh = hit
                return self._record_positive(cname, db_zh=db_zh, alias_key=low)

        for cand in candidates:
            self._probe_cache[cand.lower()] = None
        return None

    def lookup_exact(self, raw_tag: str) -> Any | None:
        """兼容 `query_builder.parse_and_validate_tag_groups` 的白名单精确校验入口。"""
        return self.verify_tag(raw_tag)

    def _collect_ai_candidates(
        self,
        terms: list[tuple[str, str]],
        *,
        max_candidates: int,
    ) -> list[tuple[int, str, str]]:
        """在内存中结合词典与分类词库收集有限 AI 候选标签，返回 `(priority, name, category)`。"""
        seen: dict[str, tuple[int, str, str]] = {}

        def _add(name: str, prio: int, cat: str = "") -> None:
            clean = str(name or "").strip()
            if not clean:
                return
            low = clean.lower()
            prev = seen.get(low)
            if prev is None or prio < prev[0] or (not prev[2] and cat):
                seen[low] = (min(prio, prev[0]) if prev else prio, prev[1] if prev else clean, prev[2] if (prev and prev[2]) else cat)

        # 1. 字面关键词自身（确保未收录进词典的自定义 AI 标签也能命中）
        for kw, alt in terms:
            _add(kw, 0)
            if alt != kw:
                _add(alt, 0)

        # 2. 中文反查与多语言词典扩展
        lex = self._get_lexicon()
        if lex is not None:
            for kw, alt in terms:
                for q in (kw, alt) if alt != kw else (kw,):
                    try:
                        for hit_name in lex.expand_zh_to_en(q, limit=40):
                            _add(hit_name, 0)
                    except Exception:
                        break

        tdict = self._get_tag_dict()
        if tdict is not None:
            for kw, _ in terms:
                try:
                    for hit_term in tdict.expand_search_terms(kw, max_terms=40):
                        t_clean = str(hit_term or "").strip()
                        if t_clean and t_clean.isascii():
                            _add(t_clean, 1)
                except Exception:
                    break

        # 3. 结构化 tag_categories.json 名称匹配
        cat_vocab = self._get_cat_vocab()
        for low, (cname, cat, _) in cat_vocab.items():
            for kw, alt in terms:
                if low == kw or low == alt:
                    _add(cname, 0, cat)
                    break
                if low.startswith(kw) or (alt != kw and low.startswith(alt)):
                    _add(cname, 1, cat)
                    break
                if kw in low or (alt != kw and alt in low):
                    _add(cname, 2, cat)
                    break

        # 4. 仅在候选不足或含非 ASCII 词时，扫描已加载词典以支持中文子串匹配
        need_lex_scan = len(seen) < max_candidates or any(not kw.isascii() for kw, _ in terms)
        if need_lex_scan and lex is not None:
            try:
                lex._ensure_loaded()
                tag_meta = getattr(lex, "_tag_meta", {})
                if isinstance(tag_meta, dict):
                    for low, meta in tag_meta.items():
                        zh_l = str(getattr(meta, "zh", "") or "").lower()
                        name = str(getattr(meta, "name", "") or "").strip()
                        cat = str(getattr(meta, "category", "") or "").strip()
                        if not name:
                            continue
                        for kw, alt in terms:
                            if low == kw or low == alt or (zh_l and kw == zh_l):
                                _add(name, 0, cat)
                                break
                            if (zh_l and kw in zh_l) or low.startswith(kw) or (alt != kw and low.startswith(alt)):
                                _add(name, 1, cat)
                                break
                            if kw in low or (alt != kw and alt in low):
                                _add(name, 2, cat)
                                break
            except Exception as exc:
                logger.debug("[live_probe] lexicon scan skipped: %s", exc)

        ranked = sorted(seen.values(), key=lambda item: (item[0], len(item[1]), item[1].lower()))
        return ranked[:max_candidates]

    def _collect_and_verify_native(
        self,
        terms: list[tuple[str, str]],
        *,
        limit: int,
        seen_out: set[str],
        results: list[dict[str, Any]],
    ) -> None:
        """在目标分库 `tags` 表做有上限模糊匹配，并以 `work_tags` 索引点查 `LIMIT 1` 确认存在。"""
        cand_cap = max(limit * 3, 60)
        clauses: list[str] = []
        params: list[Any] = []
        for kw, alt in terms:
            like_kw = f"%{_escape_like_pattern(kw)}%"
            clauses.append("(LOWER(name) LIKE ? ESCAPE '\\' OR LOWER(translated_name) LIKE ? ESCAPE '\\')")
            params.extend([like_kw, like_kw])
            if alt != kw:
                like_alt = f"%{_escape_like_pattern(alt)}%"
                clauses.append("LOWER(name) LIKE ? ESCAPE '\\'")
                params.append(like_alt)
        if not clauses:
            return
        where_sql = " OR ".join(clauses)

        for db, _, _, _ in self._db_ai_filters:
            if len(results) >= limit:
                return
            self._check_aborted()
            conn = db._get_conn()
            try:
                with self._conn_guard(conn):
                    rows = conn.execute(
                        f"SELECT id, name, translated_name FROM tags WHERE {where_sql} LIMIT ?",
                        [*params, cand_cap],
                    ).fetchall()
                    for tr in rows:
                        if len(results) >= limit:
                            return
                        cname = str(tr[1] or "").strip()
                        low = cname.lower()
                        if not cname or low in seen_out:
                            continue
                        hit = conn.execute(
                            """
                            SELECT 1 FROM work_tags wt
                            JOIN works w ON w.id = wt.work_id
                            WHERE wt.tag_id = ? AND COALESCE(w.trashed_at, 0) = 0
                            LIMIT 1
                            """,
                            (int(tr[0]),),
                        ).fetchone()
                        if hit is None:
                            continue
                        entry = self._record_positive(cname, db_zh=str(tr[2] or "").strip())
                        seen_out.add(entry.name_lower)
                        results.append(_format_entry(entry))
            except sqlite3.OperationalError as exc:
                if is_sqlite_interrupted(exc):
                    raise InterruptedError("LiveProbeVocab native search interrupted") from None
                raise

    def search_tags(self, keywords: list[str], limit: int = _DEFAULT_SEARCH_LIMIT) -> list[dict[str, Any]]:
        """冷库兜底标签检索：内存候选 + 有上限原生 `tags` 候选 + O(1) 索引点查 `LIMIT 1`。"""
        try:
            lim = int(limit)
        except (TypeError, ValueError):
            lim = _DEFAULT_SEARCH_LIMIT
        lim = max(_MIN_SEARCH_LIMIT, min(_MAX_SEARCH_LIMIT, lim))

        terms = normalize_search_terms(keywords, _MAX_KEYWORDS_PER_CALL)
        if not terms or not self._dbs:
            return []

        results: list[dict[str, Any]] = []
        seen_out: set[str] = set()

        # 1. 原生标签候选（直接在目标分库 tags 表按上限匹配并点查 work_tags）
        self._collect_and_verify_native(terms, limit=lim, seen_out=seen_out, results=results)
        if len(results) >= lim:
            return results[:lim]

        # 2. AI 标签候选（内存词库/词典收集有限候选 + 逐个 O(1) 索引点查 LIMIT 1）
        max_ai_cands = max(lim * 4, 160)
        ai_cands = self._collect_ai_candidates(terms, max_candidates=max_ai_cands)
        for _, cand_name, cand_cat in ai_cands:
            if len(results) >= lim:
                break
            self._check_aborted()
            low = cand_name.lower()
            if low in seen_out:
                continue
            entry = self.verify_tag(cand_name)
            if entry is None:
                continue
            if not entry.category and cand_cat:
                entry = self._record_positive(entry.name, db_zh=entry.translated_name, category=cand_cat)
            if entry.name_lower in seen_out:
                continue
            seen_out.add(entry.name_lower)
            results.append(_format_entry(entry))
        return results[:lim]
