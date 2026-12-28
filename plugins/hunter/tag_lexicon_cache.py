"""
哈基米双图站（Danbooru / Pixiv）v2 标签映射规范化与本地动态学习缓存 (plugins/hunter/tag_lexicon_cache.py)。
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

SITE_KEYS: tuple[str, ...] = ("danbooru", "pixiv", "zh")
FALLBACK_SITE_KEYS: tuple[str, ...] = ("danbooru", "pixiv")
LEXICON_VERSION = 2

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LEXICON_CACHE_PATH = os.path.join(_PLUGIN_DIR, "data", "tag_lexicon_cache.json")


def _dedup_str_list(items: Any) -> list[str]:
    if isinstance(items, str):
        items = [items]
    if not isinstance(items, (list, tuple, set)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        s = str(it or "").strip().lstrip("#").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


def normalize_lexicon_entry(raw: Any) -> dict[str, Any]:
    """将单条词典概念标准化为 v2 结构：{danbooru, pixiv, zh, fallback: {danbooru, pixiv}}。"""
    entry: dict[str, Any] = {k: [] for k in SITE_KEYS}
    entry["fallback"] = {k: [] for k in FALLBACK_SITE_KEYS}
    if not isinstance(raw, dict):
        return entry
    for k in SITE_KEYS:
        vals = _dedup_str_list(raw.get(k))
        if k == "danbooru":
            vals = _dedup_str_list([v.lower().replace(" ", "_") for v in vals])
        entry[k] = vals
    raw_fb = raw.get("fallback")
    if isinstance(raw_fb, dict):
        for k in FALLBACK_SITE_KEYS:
            vals = _dedup_str_list(raw_fb.get(k))
            if k == "danbooru":
                vals = _dedup_str_list([v.lower().replace(" ", "_") for v in vals])
            primary_low = {x.lower() for x in entry[k]}
            entry["fallback"][k] = [v for v in vals if v.lower() not in primary_low]
    return entry


def normalize_tag_lexicon(raw_lexicon: Any) -> dict[str, dict[str, Any]]:
    """标准化整个 v2 tag_lexicon 字典。"""
    if not isinstance(raw_lexicon, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for raw_k, raw_v in raw_lexicon.items():
        key = str(raw_k or "").strip().lstrip("#").strip()
        if not key or not isinstance(raw_v, dict):
            continue
        norm = normalize_lexicon_entry(raw_v)
        if any(norm[d] for d in SITE_KEYS) or any(norm["fallback"][d] for d in FALLBACK_SITE_KEYS):
            out[key] = norm
    return out


def merge_lexicon_entries(
    base: dict[str, Any],
    extra: dict[str, Any],
    *,
    prefer_base_override: bool = False,
) -> dict[str, Any]:
    """
    合并两条 v2 概念词典记录，优先保留 base 的顺序。
    当 prefer_base_override=True 时，base 中非空的站点检索词（danbooru / pixiv 及对应 fallback）
    直接覆盖 extra 的旧词条，zh 别名则前置去重合并以保留跨语搜索能力。
    """
    a = normalize_lexicon_entry(base)
    b = normalize_lexicon_entry(extra)
    merged: dict[str, Any] = {"fallback": {}}
    for k in SITE_KEYS:
        if prefer_base_override and k in FALLBACK_SITE_KEYS and a[k]:
            merged[k] = list(a[k])
        else:
            merged[k] = _dedup_str_list(a[k] + b[k])
    for k in FALLBACK_SITE_KEYS:
        primary_low = {x.lower() for x in merged[k]}
        if prefer_base_override and a["fallback"][k]:
            fb_all = list(a["fallback"][k])
        else:
            fb_all = _dedup_str_list(a["fallback"][k] + b["fallback"][k])
        merged["fallback"][k] = [x for x in fb_all if x.lower() not in primary_low]
    return merged


class TagLexiconCache:
    """线程安全的本地动态学习词典持久化缓存 (plugins/hunter/data/tag_lexicon_cache.json, version=2)。"""

    def __init__(self, file_path: str = DEFAULT_LEXICON_CACHE_PATH):
        self.file_path = os.path.abspath(file_path)
        self._lock = threading.RLock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._rev_index: dict[str, str] = {}
        self._last_mtime: float = -1.0
        self._load_unlocked()

    def _rebuild_rev_unlocked(self) -> None:
        rev: dict[str, str] = {}
        for k in self._entries:
            kl = k.lower()
            rev[kl] = k
            rev[kl.replace("_", " ")] = k
        for k, entry in self._entries.items():
            for d in SITE_KEYS:
                for term in entry.get(d) or []:
                    tl = str(term).strip().lower()
                    if tl:
                        rev.setdefault(tl, k)
                        rev.setdefault(tl.replace("_", " "), k)
        self._rev_index = rev

    def _load_unlocked(self) -> None:
        if not os.path.isfile(self.file_path):
            self._entries = {}
            self._rev_index = {}
            self._last_mtime = -1.0
            return
        try:
            st = os.stat(self.file_path)
            with open(self.file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            raw_entries = data.get("entries") if isinstance(data, dict) else {}
            self._entries = normalize_tag_lexicon(raw_entries)
            self._last_mtime = float(st.st_mtime)
            self._rebuild_rev_unlocked()
        except Exception:
            pass

    def _reload_if_changed_unlocked(self) -> None:
        if not os.path.isfile(self.file_path):
            return
        try:
            mtime = float(os.stat(self.file_path).st_mtime)
        except OSError:
            return
        if mtime != self._last_mtime:
            self._load_unlocked()

    def _save_unlocked(self) -> None:
        parent = os.path.dirname(self.file_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        payload = {
            "version": LEXICON_VERSION,
            "updated_at": int(time.time()),
            "entries": self._entries,
        }
        tmp = f"{self.file_path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, self.file_path)
        try:
            self._last_mtime = float(os.stat(self.file_path).st_mtime)
        except OSError:
            pass

    def get(self, tag: str) -> dict[str, Any] | None:
        q = str(tag or "").strip().lstrip("#").strip().lower()
        if not q:
            return None
        with self._lock:
            self._reload_if_changed_unlocked()
            key = self._rev_index.get(q) or self._rev_index.get(q.replace("_", " "))
            if key and key in self._entries:
                return normalize_lexicon_entry(self._entries[key])
            return None

    def merge_lexicon(self, lexicon: dict[str, Any] | None) -> int:
        """将新对话学习到的 v2 映射表合入本地缓存；新映射优先覆盖/前置旧词条。"""
        norm_in = normalize_tag_lexicon(lexicon)
        if not norm_in:
            return 0
        with self._lock:
            self._reload_if_changed_unlocked()
            changed = 0
            for raw_k, entry in norm_in.items():
                existing_k = self._rev_index.get(raw_k.lower()) or raw_k
                if existing_k in self._entries:
                    merged = merge_lexicon_entries(
                        entry,
                        self._entries[existing_k],
                        prefer_base_override=True,
                    )
                    if merged != self._entries[existing_k]:
                        self._entries[existing_k] = merged
                        changed += 1
                else:
                    self._entries[raw_k] = entry
                    changed += 1
            if changed > 0:
                self._rebuild_rev_unlocked()
                try:
                    self._save_unlocked()
                except Exception:
                    pass
            return changed
