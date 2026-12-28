"""
@role: AI 自然语言搜图词库磁盘快照原子持久化与跨重启加载器
"""

from __future__ import annotations

from array import array
import json
import logging
import math
import os
import stat
import threading
import time
from typing import Any, Iterable, Sequence

from ..app_config import DATA_DIR, PROJECT_ROOT

logger = logging.getLogger(__name__)

VOCAB_SNAPSHOT_VERSION = 1
DEFAULT_VOCAB_SNAPSHOT_FILENAME = "nl_vocab_snapshot.json"
DEFAULT_VOCAB_SNAPSHOT_PATH = os.path.join(DATA_DIR, DEFAULT_VOCAB_SNAPSHOT_FILENAME)
DEFAULT_MAX_PERSISTED_SCOPES = 16

_SNAPSHOT_IO_LOCK = threading.Lock()
_CATEGORY_CACHE_LOCK = threading.Lock()
_CATEGORY_CACHE: dict[str, tuple[int, int, dict[str, tuple[str, str, int]]]] = {}


def _normalize_th_sig(th_sig: Any) -> list[list[Any]] | None:
    """将阈值签名规范化为可比对/可 JSON 序列化的 [[key, round(val, 4)], ...]。"""
    if not isinstance(th_sig, (list, tuple)):
        return None
    normalized: list[list[Any]] = []
    for item in th_sig:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            return None
        key, value = item
        if not isinstance(key, str) or isinstance(value, bool):
            return None
        try:
            num = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(num):
            return None
        normalized.append([key, round(num, 4)])
    return normalized


def _clean_loaded_entries(raw_entries: Any) -> list[tuple[str, int, str, str]]:
    """清洗从磁盘 JSON 读取的词库条目，过滤非法行、空名称或非正计数。"""
    if not isinstance(raw_entries, list) or not raw_entries:
        return []
    cleaned: list[tuple[str, int, str, str]] = []
    for row in raw_entries:
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            continue
        name, count_raw, translated_raw, category_raw = row
        if not isinstance(name, str) or not name.strip():
            continue
        if isinstance(count_raw, bool) or not isinstance(count_raw, int) or count_raw <= 0:
            continue
        translated = translated_raw if isinstance(translated_raw, str) else ""
        category = category_raw if isinstance(category_raw, str) else ""
        cleaned.append((name, count_raw, translated, category))
    return cleaned


def _serialize_entries(entries: Iterable[Any]) -> list[list[Any]]:
    """将词库条目对象或 4 元组统一转换为紧凑 JSON 列表。"""
    serialized: list[list[Any]] = []
    for item in entries:
        if isinstance(item, (list, tuple)):
            if len(item) != 4:
                continue
            name, count_raw, translated_raw, category_raw = item
        else:
            name = getattr(item, "name", None)
            count_raw = getattr(item, "count", None)
            translated_raw = getattr(item, "translated_name", "")
            category_raw = getattr(item, "category", "")
        if not isinstance(name, str) or not name.strip():
            continue
        if isinstance(count_raw, bool) or not isinstance(count_raw, int) or count_raw <= 0:
            continue
        translated = translated_raw if isinstance(translated_raw, str) else ""
        category = category_raw if isinstance(category_raw, str) else ""
        serialized.append([name, count_raw, translated, category])
    return serialized


def _safe_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _read_existing_scopes(snapshot_path: str) -> dict[str, dict[str, Any]]:
    """读取现有同版本快照中的 scopes 映射；任何异常均回退为空 dict。"""
    try:
        if not os.path.isfile(snapshot_path):
            return {}
        with open(snapshot_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    if not isinstance(data, dict) or data.get("version") != VOCAB_SNAPSHOT_VERSION:
        return {}
    raw_scopes = data.get("scopes")
    if not isinstance(raw_scopes, dict):
        return {}
    return {
        str(k): v
        for k, v in raw_scopes.items()
        if isinstance(k, str) and isinstance(v, dict)
    }


def _prune_scopes(
    scopes: dict[str, dict[str, Any]],
    max_scopes: int,
) -> dict[str, dict[str, Any]]:
    """按 saved_at 降序截断 scopes，并优先保留全库 scope ''。"""
    limit = max(0, int(max_scopes))
    if limit == 0:
        return {}
    if len(scopes) <= limit:
        return scopes

    kept: dict[str, dict[str, Any]] = {}
    if "" in scopes:
        kept[""] = scopes[""]
    remaining_slots = limit - len(kept)
    if remaining_slots <= 0:
        return kept

    others = [
        (key, val)
        for key, val in scopes.items()
        if key != ""
    ]
    others.sort(key=lambda kv: _safe_float(kv[1].get("saved_at"), 0.0), reverse=True)
    for key, val in others[:remaining_slots]:
        kept[key] = val
    return kept


def compute_db_disk_signature(dbs: Sequence[tuple[str, Any]]) -> list[list[Any]] | None:
    """计算数据库主文件及 -wal 的轻量磁盘签名，用于跨重启精确命中校验。"""
    signature: list[list[Any]] = []
    for src, db in sorted(dbs, key=lambda pair: str(pair[0])):
        raw_path = getattr(db, "db_path", None)
        if not isinstance(raw_path, (str, os.PathLike)):
            return None
        path_str = os.fspath(raw_path).strip()
        if not path_str or path_str.lower() == ":memory:":
            return None
        try:
            db_st = os.stat(path_str)
            if not stat.S_ISREG(db_st.st_mode):
                return None
        except OSError:
            return None

        wal_size = 0
        wal_mtime_ns = 0
        try:
            wal_st = os.stat(f"{path_str}-wal")
            if stat.S_ISREG(wal_st.st_mode):
                wal_size = int(wal_st.st_size)
                # 0 字节空 -wal 在每次重开 WAL 连接时 mtime 都会刷新，不代表有未落盘事务
                wal_mtime_ns = int(wal_st.st_mtime_ns) if wal_size > 0 else 0
        except FileNotFoundError:
            wal_size = 0
            wal_mtime_ns = 0
        except OSError:
            return None

        signature.append([
            str(src),
            int(db_st.st_size),
            int(db_st.st_mtime_ns),
            wal_size,
            wal_mtime_ns,
        ])
    return signature


def load_vocab_disk_snapshot(
    snapshot_path: str,
    *,
    scope_key: str,
    expected_th_sig: tuple[tuple[str, float], ...],
) -> dict[str, Any] | None:
    """从磁盘快照安全加载指定 scope 的词库；任何失配或损坏均返回 None。"""
    expected_norm = _normalize_th_sig(expected_th_sig)
    if expected_norm is None:
        return None
    try:
        if not snapshot_path or not os.path.isfile(snapshot_path):
            return None
        if os.path.getsize(snapshot_path) <= 0:
            return None
        with open(snapshot_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None

    if not isinstance(data, dict) or data.get("version") != VOCAB_SNAPSHOT_VERSION:
        return None
    scopes = data.get("scopes")
    if not isinstance(scopes, dict):
        return None
    entry_payload = scopes.get(scope_key)
    if not isinstance(entry_payload, dict):
        return None

    saved_th_norm = _normalize_th_sig(entry_payload.get("ai_thresholds"))
    if saved_th_norm is None or saved_th_norm != expected_norm:
        return None

    cleaned_entries = _clean_loaded_entries(entry_payload.get("entries"))
    if not cleaned_entries:
        return None

    saved_sig = entry_payload.get("db_disk_sig")
    if not isinstance(saved_sig, list):
        saved_sig = None

    return {
        "entries": cleaned_entries,
        "db_disk_sig": saved_sig,
        "vocab_mtime_ns": _safe_int(entry_payload.get("vocab_mtime_ns"), 0),
        "saved_at": _safe_float(entry_payload.get("saved_at"), 0.0),
    }


def save_vocab_disk_snapshot(
    snapshot_path: str,
    *,
    scope_key: str,
    th_sig: tuple[tuple[str, float], ...],
    vocab_mtime_ns: int,
    db_disk_sig: list[list[Any]] | None,
    entries: Iterable[Any],
    max_scopes: int = DEFAULT_MAX_PERSISTED_SCOPES,
) -> bool:
    """线程安全且原子地合并写入指定 scope 的词库磁盘快照。"""
    normalized_th = _normalize_th_sig(th_sig)
    if normalized_th is None or not snapshot_path:
        return False
    serialized_entries = _serialize_entries(entries)
    if not serialized_entries:
        return False

    tmp_path = f"{snapshot_path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with _SNAPSHOT_IO_LOCK:
            scopes = _read_existing_scopes(snapshot_path)
            scopes[str(scope_key)] = {
                "ai_thresholds": normalized_th,
                "vocab_mtime_ns": int(vocab_mtime_ns),
                "db_disk_sig": db_disk_sig if isinstance(db_disk_sig, list) else None,
                "saved_at": time.time(),
                "entries": serialized_entries,
            }
            scopes = _prune_scopes(scopes, max_scopes)
            payload = {
                "version": VOCAB_SNAPSHOT_VERSION,
                "scopes": scopes,
            }
            raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
            parent_dir = os.path.dirname(os.path.abspath(snapshot_path))
            os.makedirs(parent_dir, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(raw)
                f.flush()
            os.replace(tmp_path, snapshot_path)
        return True
    except Exception as exc:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        logger.warning(
            "[nl_vocab] failed to persist snapshot %s (scope=%s): %s",
            snapshot_path,
            scope_key or "*",
            exc,
        )
        return False


def log_vocab_build_timings(
    logger_obj: logging.Logger,
    *,
    scope_key: str,
    mode: str,
    entry_count: int,
    total_ms: float,
    phases_ms: dict[str, float],
    slow_threshold_ms: float = 300.0,
) -> None:
    """输出紧凑可检索的词库构建分阶段耗时摘要。"""
    scope_label = scope_key or "*"
    phase_str = " ".join(f"{name}={ms:.1f}ms" for name, ms in phases_ms.items())
    message = (
        f"[nl_vocab] mode={mode} scope={scope_label} "
        f"entries={int(entry_count)} total={total_ms:.1f}ms"
    )
    if phase_str:
        message = f"{message} | {phase_str}"
    if total_ms >= slow_threshold_ms:
        logger_obj.info("%s", message)
    else:
        logger_obj.debug("%s", message)


def _collect_category_tags(
    node: Any,
    cat_prefix: str,
    out: dict[str, tuple[str, str, int]],
) -> None:
    """递归提取分类树叶子列表中的标签字符串，跳过所有分类/子分类键。"""
    if isinstance(node, list):
        for item in node:
            if not isinstance(item, str):
                continue
            tag = item.strip()
            if not tag:
                continue
            low = tag.lower()
            if low not in out:
                out[low] = (tag, cat_prefix, 0)
    elif isinstance(node, dict):
        for sub_key, sub_val in node.items():
            sub_name = str(sub_key or "").strip()
            if not sub_name:
                continue
            full_cat = f"{cat_prefix}:{sub_name}" if cat_prefix else sub_name
            _collect_category_tags(sub_val, full_cat, out)


def load_structured_tag_categories(path: str) -> dict[str, tuple[str, str, int]]:
    """使用结构化 JSON 解析词库文件，返回 `tag_lower -> (canonical_name, category, base_count)`。"""
    if not path or not os.path.isfile(path):
        return {}
    abs_path = os.path.abspath(path)
    try:
        st = os.stat(abs_path)
    except OSError:
        return {}
    file_sig = (st.st_mtime_ns, st.st_size)
    with _CATEGORY_CACHE_LOCK:
        cached = _CATEGORY_CACHE.get(abs_path)
        if cached is not None and cached[0] == file_sig[0] and cached[1] == file_sig[1]:
            return cached[2]

    try:
        with open(abs_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:
        return {}

    out: dict[str, tuple[str, str, int]] = {}
    if isinstance(raw, dict):
        _collect_category_tags(raw, "", out)
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            tag = str(item.get("name") or item.get("tag") or "").strip()
            if not tag:
                continue
            cat_name = str(item.get("category") or "").strip()
            try:
                cnt = max(0, int(item.get("count") or 0))
            except (TypeError, ValueError):
                cnt = 0
            low = tag.lower()
            prev = out.get(low)
            if prev is None or cnt > prev[2]:
                out[low] = (tag, cat_name, cnt)
    with _CATEGORY_CACHE_LOCK:
        _CATEGORY_CACHE[abs_path] = (file_sig[0], file_sig[1], out)
    return out


def default_vocab_json_paths() -> list[str]:
    return [
        os.path.join(PROJECT_ROOT, "core", "assets", "ai_tags", "tag_categories.json"),
        os.path.join(DATA_DIR, "tag_categories.json"),
        os.path.join(PROJECT_ROOT, ".修改记录", "tag_categories.json"),
    ]


def resolve_vocab_json_path(custom_path: str | None) -> str:
    if custom_path:
        return custom_path if os.path.isfile(custom_path) else ""
    for candidate in default_vocab_json_paths():
        if os.path.isfile(candidate):
            return candidate
    return ""


def get_file_mtime_ns(path: str) -> int:
    if not path:
        return 0
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


def build_bigram_index(entries: Iterable[Any]) -> dict[str, array[int]]:
    """预构建 2-gram 倒排索引（posting list 天然按热度降序对应的下标升序排列）。"""
    buckets: dict[str, array[int]] = {}
    for idx, entry in enumerate(entries):
        seen: set[str] = set()
        for text in (entry.name_lower, entry.translated_lower):
            for pos in range(len(text) - 1):
                gram = text[pos : pos + 2]
                if gram not in seen:
                    seen.add(gram)
                    buckets.setdefault(gram, array("I")).append(idx)
    return buckets


def normalize_search_terms(keywords: Iterable[str] | None, max_keywords: int) -> list[tuple[str, str]]:
    """归一化并去重 search_tags 检索关键词列表，附带空格/下划线等价变体。"""
    terms: list[tuple[str, str]] = []
    seen_kw: set[str] = set()
    for raw_kw in keywords or ():
        kw = str(raw_kw or "").strip().lower()
        if not kw or kw in seen_kw:
            continue
        seen_kw.add(kw)
        alt = kw.replace(" ", "_") if " " in kw else (kw.replace("_", " ") if "_" in kw else kw)
        terms.append((kw, alt))
        if len(terms) >= max_keywords:
            break
    return terms


def merge_vocab_counts(
    cat_vocab: dict[str, tuple[str, str, int]],
    per_db_maps: Sequence[dict[str, tuple[str, str, int]]],
) -> dict[str, list[Any]]:
    """合并结构化先验词库与多分库真实标签频次。"""
    merged: dict[str, list[Any]] = {
        low: [cname, "", int(base_cnt), category]
        for low, (cname, category, base_cnt) in cat_vocab.items()
    }
    for db_map in per_db_maps:
        for low, (name, trans, cnt) in db_map.items():
            cur = merged.get(low)
            if cur is None:
                merged[low] = [name, trans, cnt, ""]
            else:
                if cur[2] == 0:
                    cur[0] = name
                cur[2] += cnt
                if not cur[1] and trans:
                    cur[1] = trans
    return merged


def resolve_entry_tuples(
    merged: dict[str, list[Any]],
    batch_trans: dict[str, str],
    lexicon: Any,
    logger_obj: logging.Logger,
) -> list[tuple[str, str, int, str, str, str]]:
    """补齐译名（优先 DB 已有译名 -> tag_dict 批译 -> tag_lexicon 回退）并产出紧凑 6 元组。"""
    out: list[tuple[str, str, int, str, str, str]] = []
    for low, (name, trans, cnt, category) in merged.items():
        if cnt <= 0:
            continue
        final_trans = trans or batch_trans.get(name.lstrip("#").strip(), "")
        if not final_trans and lexicon is not None:
            try:
                meta = lexicon.lookup_tag(name)
                if isinstance(meta, dict):
                    final_trans = str(meta.get("zh") or "").strip()
            except Exception as exc:
                logger_obj.warning("查询 AI 标签词典失败，跳过后续译名回退: %s", exc)
                lexicon = None
        out.append((name, low, int(cnt), final_trans, final_trans.lower() if final_trans else "", category))
    return out


def compute_th_sig(
    dbs: Sequence[tuple[str, Any]],
    ai_thresholds: dict[str, float] | None,
    resolver: Any,
) -> tuple[tuple[str, float], ...]:
    """计算阈值规范签名（纯内存，零 SQLite I/O）。"""
    th_sig = tuple(sorted((str(k), round(float(v), 4)) for k, v in (ai_thresholds or {}).items()))
    if not th_sig and dbs:
        eff = resolver(dbs[0][1], None)
        th_sig = tuple(sorted((str(k), round(float(v), 4)) for k, v in eff.items()))
    return th_sig
