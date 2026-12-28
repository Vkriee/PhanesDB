"""
本地多语言标签映射词典 (core/tag_dict.py)。

特性：
- 持久化存储于 `data/tag_translations.json`（原子写盘 + mtime 懒加载）
- 增量吸收 Pixiv `body.tagTranslation` 与 `tags[].translation`（支持 zh / zh_tw / en / ko / romaji）
- 支持全站（Pixiv / Twitter / EHentai）搜索双向扩展与详情页译名自动补全
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

from .app_config import DATA_DIR

DEFAULT_TAG_DICT_PATH = os.path.join(DATA_DIR, "tag_translations.json")
DEFAULT_HUNTER_LEXICON_PATH = os.path.join(
    os.path.dirname(DATA_DIR), "plugins", "hunter", "data", "tag_lexicon_cache.json"
)
_LANG_KEYS = ("zh", "zh_tw", "en", "ko", "romaji")
_HUNTER_DIALECT_KEYS = ("danbooru", "pixiv", "zh")


def _split_distinct(raw: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for part in str(raw or "").split("/"):
        s = part.strip()
        if s and s.lower() not in seen:
            out.append(s)
            seen.add(s.lower())
    return out


def _merge_lang_value(old_val: str, new_val: str) -> str:
    parts = _split_distinct(old_val)
    seen = {p.lower() for p in parts}
    for cand in _split_distinct(new_val):
        if cand.lower() not in seen:
            parts.append(cand)
            seen.add(cand.lower())
    return " / ".join(parts)


class TagTranslationDictionary:
    """线程安全的本地多语言标签词典。"""

    def __init__(
        self,
        file_path: str = DEFAULT_TAG_DICT_PATH,
        hunter_lexicon_path: str | None = DEFAULT_HUNTER_LEXICON_PATH,
    ):
        self.file_path = os.path.abspath(file_path)
        self.hunter_lexicon_path = os.path.abspath(hunter_lexicon_path) if hunter_lexicon_path else None
        self._lock = threading.RLock()
        self._entries: dict[str, dict[str, str]] = {}
        self._lower_index: dict[str, str] = {}
        self._updated_at: int = 0
        self._last_mtime: float = -1.0
        self._hunter_lexicon_mtime: float = -1.0
        self._hunter_concepts: list[tuple[str, list[str]]] | None = None
        self._load_unlocked()

    @staticmethod
    def _extract_hunter_concept_terms(concept_key: str, raw_entry: Any) -> list[str]:
        if not isinstance(raw_entry, dict):
            return []
        terms: list[str] = []
        seen: set[str] = set()

        def _add(val: str) -> None:
            s = str(val or "").strip().lstrip("#").strip()
            if not s:
                return
            sl = s.lower()
            if sl not in seen:
                seen.add(sl)
                terms.append(s)
            if s.isascii():
                if "_" in s:
                    sp = s.replace("_", " ")
                    if sp.lower() not in seen:
                        seen.add(sp.lower())
                        terms.append(sp)
                elif " " in s:
                    us = s.replace(" ", "_")
                    if us.lower() not in seen:
                        seen.add(us.lower())
                        terms.append(us)

        _add(concept_key)
        for dk in _HUNTER_DIALECT_KEYS:
            vals = raw_entry.get(dk)
            if isinstance(vals, str):
                for seg in _split_distinct(vals):
                    _add(seg)
            elif isinstance(vals, (list, tuple, set)):
                for item in vals:
                    _add(str(item or ""))
        return terms

    def _get_hunter_concepts_unlocked(self) -> list[tuple[str, list[str]]]:
        """懒加载并按 mtime 缓存哈基米动态学习标签转换表（仅读取 tag_lexicon_cache.json）。"""
        cur_mtime = -1.0
        if self.hunter_lexicon_path and os.path.isfile(self.hunter_lexicon_path):
            try:
                cur_mtime = float(os.stat(self.hunter_lexicon_path).st_mtime)
            except OSError:
                cur_mtime = -1.0

        if self._hunter_concepts is not None and cur_mtime == self._hunter_lexicon_mtime:
            return self._hunter_concepts

        merged: dict[str, list[str]] = {}
        if self.hunter_lexicon_path and os.path.isfile(self.hunter_lexicon_path):
            try:
                with open(self.hunter_lexicon_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                entries = raw.get("entries") if isinstance(raw, dict) else {}
                if isinstance(entries, dict):
                    for ck, entry in entries.items():
                        key_l = str(ck or "").strip().lower()
                        terms = self._extract_hunter_concept_terms(str(ck), entry)
                        if not key_l or not terms:
                            continue
                        if key_l in merged:
                            seen = {t.lower() for t in merged[key_l]}
                            for t in terms:
                                if t.lower() not in seen:
                                    seen.add(t.lower())
                                    merged[key_l].append(t)
                        else:
                            merged[key_l] = terms
            except Exception:
                pass

        self._hunter_concepts = list(merged.items())
        self._hunter_lexicon_mtime = cur_mtime
        return self._hunter_concepts

    def _rebuild_lower_index_unlocked(self) -> None:
        self._lower_index = {k.lower(): k for k in self._entries}

    def _load_unlocked(self) -> None:
        if not os.path.isfile(self.file_path):
            self._entries = {}
            self._lower_index = {}
            self._updated_at = 0
            self._last_mtime = -1.0
            return
        try:
            st = os.stat(self.file_path)
            with open(self.file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            raw_entries = data.get("entries") if isinstance(data, dict) else {}
            cleaned: dict[str, dict[str, str]] = {}
            if isinstance(raw_entries, dict):
                for raw_k, lang_obj in raw_entries.items():
                    k = str(raw_k or "").strip()
                    if not k or not isinstance(lang_obj, dict):
                        continue
                    item: dict[str, str] = {}
                    for lk in _LANG_KEYS:
                        v = _merge_lang_value("", str(lang_obj.get(lk) or ""))
                        if v:
                            item[lk] = v
                    if item:
                        cleaned[k] = item
            self._entries = cleaned
            self._updated_at = int((data or {}).get("updated_at") or 0)
            self._last_mtime = float(st.st_mtime)
            self._rebuild_lower_index_unlocked()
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
        self._updated_at = int(time.time())
        payload = {
            "version": 1,
            "updated_at": self._updated_at,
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

    def _upsert_entry_unlocked(self, raw_name: str, lang_obj: dict[str, Any]) -> bool:
        k = str(raw_name or "").strip()
        if not k or not isinstance(lang_obj, dict):
            return False
        canon_k = self._lower_index.get(k.lower(), k)
        existing = self._entries.get(canon_k)
        cur = dict(existing) if existing else {}
        changed = False
        for lk in _LANG_KEYS:
            nv = str(lang_obj.get(lk) or "").strip()
            if not nv:
                continue
            merged = _merge_lang_value(cur.get(lk, ""), nv)
            if merged and merged != cur.get(lk, ""):
                cur[lk] = merged
                changed = True
        if changed and cur:
            self._entries[canon_k] = cur
            self._lower_index[canon_k.lower()] = canon_k
            return True
        return False

    def merge_pixiv_translations(
        self,
        tag_translation_map: dict[str, Any] | None,
        raw_tags: Any = None,
    ) -> int:
        with self._lock:
            self._reload_if_changed_unlocked()
            changed_cnt = 0
            if isinstance(tag_translation_map, dict):
                for raw_k, lang_obj in tag_translation_map.items():
                    if self._upsert_entry_unlocked(str(raw_k), lang_obj):
                        changed_cnt += 1

            tag_items: list[Any] = []
            if isinstance(raw_tags, dict) and isinstance(raw_tags.get("tags"), list):
                tag_items = raw_tags["tags"]
            elif isinstance(raw_tags, list):
                tag_items = raw_tags
            for it in tag_items:
                if isinstance(it, dict):
                    name = str(it.get("tag") or it.get("name") or "").strip()
                    tr_obj = it.get("translation")
                    if name and isinstance(tr_obj, dict):
                        if self._upsert_entry_unlocked(name, tr_obj):
                            changed_cnt += 1

            if changed_cnt > 0:
                self._save_unlocked()
            return changed_cnt

    def merge_tag_pairs(self, tags_list: list[dict[str, Any]]) -> int:
        with self._lock:
            self._reload_if_changed_unlocked()
            changed_cnt = 0
            for t in tags_list or []:
                if not isinstance(t, dict):
                    continue
                name = str(t.get("name") or "").strip()
                tr = str(t.get("translated_name") or "").strip()
                if not name or not tr:
                    continue
                zh_parts: list[str] = []
                en_parts: list[str] = []
                for seg in _split_distinct(tr):
                    if seg.lower() == name.lower():
                        continue
                    if seg.isascii():
                        en_parts.append(seg)
                    else:
                        zh_parts.append(seg)
                obj: dict[str, str] = {}
                if zh_parts:
                    obj["zh"] = " / ".join(zh_parts)
                if en_parts:
                    obj["en"] = " / ".join(en_parts)
                if obj and self._upsert_entry_unlocked(name, obj):
                    changed_cnt += 1
            if changed_cnt > 0:
                self._save_unlocked()
            return changed_cnt

    def get_entry(self, tag_name: str) -> dict[str, str] | None:
        key = str(tag_name or "").lstrip("#").strip()
        if not key:
            return None
        with self._lock:
            self._reload_if_changed_unlocked()
            canon = self._entries.get(key)
            if canon is None:
                lk = self._lower_index.get(key.lower())
                canon = self._entries.get(lk) if lk else None
            return dict(canon) if canon else None

    def get_all_terms(self, tag_name: str) -> list[str]:
        entry = self.get_entry(tag_name)
        if not entry:
            return []
        terms: list[str] = []
        seen: set[str] = set()
        for lk in _LANG_KEYS:
            for seg in _split_distinct(entry.get(lk, "")):
                if seg.lower() not in seen:
                    terms.append(seg)
                    seen.add(seg.lower())
        return terms

    def format_translated_name(self, tag_name: str, provided_translation: str = "") -> str:
        clean_name = str(tag_name or "").lstrip("#").strip()
        parts: list[str] = []
        seen: set[str] = {clean_name.lower()} if clean_name else set()

        for seg in _split_distinct(provided_translation):
            if seg.lower() not in seen:
                parts.append(seg)
                seen.add(seg.lower())

        entry = self.get_entry(clean_name)
        if entry:
            for lk in ("zh", "zh_tw", "en"):
                for seg in _split_distinct(entry.get(lk, "")):
                    if seg.lower() not in seen:
                        parts.append(seg)
                        seen.add(seg.lower())
        elif not parts and clean_name:
            from .tag_lexicon import default_ai_tag_lexicon

            zh_fallback = str(default_ai_tag_lexicon().lookup_tag(clean_name).get("zh") or "").strip()
            for seg in _split_distinct(zh_fallback):
                if seg.lower() not in seen:
                    parts.append(seg)
                    seen.add(seg.lower())
        return " / ".join(parts)

    def format_translated_names_batch(self, tag_names: list[str] | set[str]) -> dict[str, str]:
        """批量解析一组标签的规范译名（全过程仅加锁并检测文件 mtime 一次，避免循环内高频 os.stat）。"""
        if not tag_names:
            return {}
        with self._lock:
            self._reload_if_changed_unlocked()
            entries = self._entries
            if not entries:
                return {}
            lower_index = self._lower_index
            out: dict[str, str] = {}
            for raw_name in tag_names:
                clean_name = str(raw_name or "").lstrip("#").strip()
                if not clean_name or clean_name in out:
                    continue
                canon = entries.get(clean_name)
                if canon is None:
                    lk_name = lower_index.get(clean_name.lower())
                    canon = entries.get(lk_name) if lk_name else None
                if not canon:
                    continue
                parts: list[str] = []
                seen: set[str] = {clean_name.lower()}
                for lk in ("zh", "zh_tw", "en"):
                    for seg in _split_distinct(canon.get(lk, "")):
                        sl = seg.lower()
                        if sl not in seen:
                            parts.append(seg)
                            seen.add(sl)
                if parts:
                    out[clean_name] = " / ".join(parts)
            return out

    def expand_search_terms(
        self,
        tok: str,
        max_terms: int = 80,
        *,
        exact_only: bool = False,
    ) -> set[str]:
        q = str(tok or "").lstrip("#").strip()
        if not q:
            return set()
        ql = q.lower()
        ql_space = ql.replace("_", " ")
        ascii_single = len(ql) <= 1 and ql.isascii()

        scored: list[tuple[int, int, str, list[str]]] = []
        with self._lock:
            self._reload_if_changed_unlocked()
            for raw_k, entry in self._entries.items():
                fields = [raw_k]
                for lk in _LANG_KEYS:
                    if entry.get(lk):
                        fields.extend(_split_distinct(entry[lk]))

                best_rank: int | None = None
                for fv in fields:
                    fl = fv.lower()
                    fl_space = fl.replace("_", " ")
                    if fl == ql or fl_space == ql_space:
                        best_rank = 0
                        break
                    if not exact_only and not ascii_single:
                        if fl.startswith(ql) and (best_rank is None or best_rank > 1):
                            best_rank = 1
                        elif ql in fl and (best_rank is None or best_rank > 2):
                            best_rank = 2
                if best_rank is not None:
                    emit_terms = [raw_k]
                    for lk in ("zh", "zh_tw", "en"):
                        emit_terms.extend(_split_distinct(entry.get(lk, "")))
                    scored.append((best_rank, len(raw_k), raw_k, emit_terms))

            # 联动哈基米动态学习标签转换表（tag_lexicon_cache.json）
            for concept_key, concept_terms in self._get_hunter_concepts_unlocked():
                best_rank = None
                for fv in concept_terms:
                    fl = fv.lower()
                    fl_space = fl.replace("_", " ")
                    if fl == ql or fl_space == ql_space:
                        best_rank = 0
                        break
                    if not exact_only and not ascii_single:
                        if (fl.startswith(ql) or fl_space.startswith(ql_space)) and (
                            best_rank is None or best_rank > 1
                        ):
                            best_rank = 1
                        elif (ql in fl or ql_space in fl_space) and (best_rank is None or best_rank > 2):
                            best_rank = 2
                if best_rank is not None:
                    scored.append((best_rank, len(concept_key), concept_key, concept_terms))

        scored.sort(key=lambda x: (x[0], x[1], x[2].lower()))
        out: set[str] = set()
        for _, _, _, emit_terms in scored[:max_terms]:
            for seg in emit_terms:
                if seg:
                    out.add(seg)

        # 仅当查询词包含非纯 ASCII 字符（如中文词）时按需惰性补充 AI 标签中文反向扩展
        if not q.isascii():
            from .tag_lexicon import default_ai_tag_lexicon

            for en_tag in default_ai_tag_lexicon().expand_zh_to_en(q, limit=max(1, int(max_terms))):
                en_clean = str(en_tag or "").strip()
                if en_clean:
                    out.add(en_clean)
                    if "_" in en_clean:
                        out.add(en_clean.replace("_", " "))
        return out

    def lookup(self, query: str = "", limit: int = 50) -> list[dict[str, Any]]:
        q = str(query or "").strip().lower()
        results: list[tuple[int, str, dict[str, str]]] = []
        with self._lock:
            self._reload_if_changed_unlocked()
            for raw_k, entry in self._entries.items():
                if not q:
                    results.append((0, raw_k, dict(entry)))
                    continue
                fields = [raw_k] + [entry.get(lk, "") for lk in _LANG_KEYS if entry.get(lk)]
                rank: int | None = None
                for fv in fields:
                    fl = fv.lower()
                    if fl == q:
                        rank = 0
                        break
                    if fl.startswith(q) and (rank is None or rank > 1):
                        rank = 1
                    elif q in fl and (rank is None or rank > 2):
                        rank = 2
                if rank is not None:
                    results.append((rank, raw_k, dict(entry)))
        results.sort(key=lambda x: (x[0], len(x[1]), x[1].lower()))
        return [{"name": rk, **ent} for _, rk, ent in results[: max(1, int(limit))]]

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            self._reload_if_changed_unlocked()
            return {
                "path": self.file_path,
                "count": len(self._entries),
                "updated_at": self._updated_at,
            }


_DEFAULT_TAG_DICT: TagTranslationDictionary | None = None
_DEFAULT_DICT_LOCK = threading.Lock()


def default_tag_dict() -> TagTranslationDictionary:
    global _DEFAULT_TAG_DICT
    with _DEFAULT_DICT_LOCK:
        if _DEFAULT_TAG_DICT is None:
            _DEFAULT_TAG_DICT = TagTranslationDictionary()
        return _DEFAULT_TAG_DICT


def set_default_tag_dict_for_test(inst: TagTranslationDictionary | None) -> TagTranslationDictionary | None:
    global _DEFAULT_TAG_DICT
    with _DEFAULT_DICT_LOCK:
        prev = _DEFAULT_TAG_DICT
        _DEFAULT_TAG_DICT = inst
        return prev
