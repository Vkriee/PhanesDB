# @role: AI 标签中英词典与分类树惰性加载服务
"""AI 标签中英词典与分类树惰性加载服务 (core/tag_lexicon.py)。

特性：
- 线程安全且按需惰性加载：模块导入与实例化均不读取 JSON 文件，仅在首次查询时于锁内加载并缓存。
- 缺失、不可读或损坏 JSON 时安全容错为空索引，绝不抛出异常。
- 统一解析：
  - `tag_categories.json`（兼容顶层 `list[str]` 与嵌套 `dict[str, list[str]]`，维护一/二级排序表）
  - `danbooru_zh_dict.json`（中英译名、一/二级中英文分类拆分、注释与热度频次）
  - `zh_index.json`（中文词/同义词 → 英文规范标签列表，合并大小写冲突并去重）
- 纯单向底层依赖：仅依赖标准库与 `core.app_config.PROJECT_ROOT`。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import threading
from typing import Any

from .app_config import PROJECT_ROOT

DEFAULT_AI_TAGS_ASSETS_DIR = os.path.join(PROJECT_ROOT, "core", "assets", "ai_tags")
UNCLASSIFIED_CATEGORY_ORDER = 999

_DICT_FILENAME = "danbooru_zh_dict.json"
_CATEGORIES_FILENAME = "tag_categories.json"
_ZH_INDEX_FILENAME = "zh_index.json"


def _split_colon(raw: str) -> tuple[str, str]:
    """将 `一级:二级` 文本拆分为 `(head, tail)`；无冒号时二级为空串。"""
    text = str(raw or "").strip()
    if ":" not in text:
        return text, ""
    head, tail = text.split(":", 1)
    return head.strip(), tail.strip()


def _normalize_tag_key(raw: str) -> str:
    return str(raw or "").lstrip("#").strip().lower()


def _load_json_dict(path: str) -> dict[str, Any]:
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


@dataclass(frozen=True)
class TagLexiconMeta:
    """单条 AI 标签词典元数据。"""

    name: str
    zh: str
    category: str
    zh_category: str
    subcategory: str
    zh_subcategory: str
    category_order: int
    note: str
    count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "zh": self.zh,
            "category": self.category,
            "zh_category": self.zh_category,
            "subcategory": self.subcategory,
            "zh_subcategory": self.zh_subcategory,
            "category_order": self.category_order,
            "note": self.note,
            "count": self.count,
        }


class AiTagLexicon:
    """线程安全、按需惰性加载的 AI 标签中英词典与分类服务。"""

    def __init__(self, assets_dir: str | os.PathLike[str] | None = None) -> None:
        self.assets_dir = os.fspath(assets_dir) if assets_dir is not None else DEFAULT_AI_TAGS_ASSETS_DIR
        self._lock = threading.RLock()
        self._loaded = False
        self._tag_meta: dict[str, TagLexiconMeta] = {}
        self._zh_index: dict[str, tuple[str, ...]] = {}
        self._category_order: dict[str, int] = {}
        self._subcategory_order: dict[str, dict[str, int]] = {}

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if self._loaded:
                return
            self._load_unlocked()
            self._loaded = True

    def _load_unlocked(self) -> None:
        cat_path = os.path.join(self.assets_dir, _CATEGORIES_FILENAME)
        dict_path = os.path.join(self.assets_dir, _DICT_FILENAME)
        zh_path = os.path.join(self.assets_dir, _ZH_INDEX_FILENAME)

        raw_cats = _load_json_dict(cat_path)
        raw_dict = _load_json_dict(dict_path)
        raw_zh = _load_json_dict(zh_path)

        category_order: dict[str, int] = {}
        subcategory_order: dict[str, dict[str, int]] = {}
        fallback_cat_by_tag: dict[str, tuple[str, str, str]] = {}

        for cat_key, val in raw_cats.items():
            cat_name = str(cat_key or "").strip()
            if not cat_name:
                continue
            if cat_name not in category_order:
                category_order[cat_name] = len(category_order)
            if isinstance(val, list):
                for item in val:
                    if not isinstance(item, str):
                        continue
                    tag = item.strip()
                    key = _normalize_tag_key(tag)
                    if key and key not in fallback_cat_by_tag:
                        fallback_cat_by_tag[key] = (tag, cat_name, "")
            elif isinstance(val, dict):
                sub_order = subcategory_order.setdefault(cat_name, {})
                for sub_key, sub_val in val.items():
                    sub_name = str(sub_key or "").strip()
                    if not sub_name:
                        continue
                    if sub_name not in sub_order:
                        sub_order[sub_name] = len(sub_order)
                    if not isinstance(sub_val, list):
                        continue
                    for item in sub_val:
                        if not isinstance(item, str):
                            continue
                        tag = item.strip()
                        key = _normalize_tag_key(tag)
                        if key and key not in fallback_cat_by_tag:
                            fallback_cat_by_tag[key] = (tag, cat_name, sub_name)

        tag_meta: dict[str, TagLexiconMeta] = {}
        cat_zh_map: dict[str, str] = {}
        sub_zh_map: dict[tuple[str, str], str] = {}

        for raw_name, raw_entry in raw_dict.items():
            if not isinstance(raw_entry, dict):
                continue
            name = str(raw_name or "").strip()
            key = _normalize_tag_key(name)
            if not key:
                continue
            cat, sub = _split_colon(str(raw_entry.get("category") or ""))
            zh_cat, zh_sub = _split_colon(str(raw_entry.get("zh_category") or ""))
            if not cat and key in fallback_cat_by_tag:
                _, cat, sub = fallback_cat_by_tag[key]
            if cat and zh_cat and cat not in cat_zh_map:
                cat_zh_map[cat] = zh_cat
            if cat and sub and zh_sub and (cat, sub) not in sub_zh_map:
                sub_zh_map[(cat, sub)] = zh_sub
            try:
                cnt = max(0, int(raw_entry.get("count") or 0))
            except (TypeError, ValueError):
                cnt = 0
            tag_meta[key] = TagLexiconMeta(
                name=name,
                zh=str(raw_entry.get("zh") or "").strip(),
                category=cat,
                zh_category=zh_cat,
                subcategory=sub,
                zh_subcategory=zh_sub,
                category_order=category_order.get(cat, UNCLASSIFIED_CATEGORY_ORDER),
                note=str(raw_entry.get("note") or "").strip(),
                count=cnt,
            )

        # 为仅出现在 tag_categories.json 中的标签提供兜底归类
        for key, (orig_name, cat, sub) in fallback_cat_by_tag.items():
            if key in tag_meta:
                continue
            tag_meta[key] = TagLexiconMeta(
                name=orig_name,
                zh="",
                category=cat,
                zh_category=cat_zh_map.get(cat, ""),
                subcategory=sub,
                zh_subcategory=sub_zh_map.get((cat, sub), "") if sub else "",
                category_order=category_order.get(cat, UNCLASSIFIED_CATEGORY_ORDER),
                note="",
                count=0,
            )

        # 中文反查表：大小写不敏感合并并去重
        zh_tmp: dict[str, list[str]] = {}
        zh_seen: dict[str, set[str]] = {}
        for raw_term, raw_targets in raw_zh.items():
            term_l = str(raw_term or "").strip().lower()
            if not term_l or not isinstance(raw_targets, list):
                continue
            bucket = zh_tmp.setdefault(term_l, [])
            seen = zh_seen.setdefault(term_l, set())
            for item in raw_targets:
                if not isinstance(item, str):
                    continue
                target = item.strip()
                target_l = target.lower()
                if target and target_l not in seen:
                    seen.add(target_l)
                    bucket.append(target)

        self._category_order = category_order
        self._subcategory_order = subcategory_order
        self._tag_meta = tag_meta
        self._zh_index = {k: tuple(v) for k, v in zh_tmp.items() if v}

    def _lookup_meta(self, tag_name: str) -> TagLexiconMeta | None:
        key = _normalize_tag_key(tag_name)
        if not key:
            return None
        self._ensure_loaded()
        meta = self._tag_meta.get(key)
        if meta is not None:
            return meta
        if " " in key:
            meta = self._tag_meta.get(key.replace(" ", "_"))
            if meta is not None:
                return meta
        if "_" in key:
            meta = self._tag_meta.get(key.replace("_", " "))
            if meta is not None:
                return meta
        return None

    def get_category_order(self, category: str) -> int:
        self._ensure_loaded()
        return self._category_order.get(str(category or "").strip(), UNCLASSIFIED_CATEGORY_ORDER)

    def get_subcategory_order(self, category: str, subcategory: str) -> int:
        self._ensure_loaded()
        sub_map = self._subcategory_order.get(str(category or "").strip())
        if not sub_map:
            return UNCLASSIFIED_CATEGORY_ORDER
        return sub_map.get(str(subcategory or "").strip(), UNCLASSIFIED_CATEGORY_ORDER)

    @property
    def category_order(self) -> dict[str, int]:
        self._ensure_loaded()
        return dict(self._category_order)

    @property
    def subcategory_order(self) -> dict[str, dict[str, int]]:
        self._ensure_loaded()
        return {k: dict(v) for k, v in self._subcategory_order.items()}

    def expand_zh_to_en(self, term: str, limit: int = 20) -> list[str]:
        """大小写不敏感查 `zh_index.json`，返回去重后的英文规范标签列表（最多 `limit` 条）。"""
        key = str(term or "").lstrip("#").strip().lower()
        try:
            lim = int(limit)
        except (TypeError, ValueError):
            lim = 20
        if not key or lim <= 0:
            return []
        self._ensure_loaded()
        hits = self._zh_index.get(key)
        if not hits:
            return []
        return list(hits[:lim])

    def lookup_tag(self, tag_name: str) -> dict[str, Any]:
        """规范化空格/下划线互容查找标签元数据；未命中返回空 dict。"""
        meta = self._lookup_meta(tag_name)
        return meta.to_dict() if meta is not None else {}

    def enrich_ai_tag(self, tag: dict[str, Any]) -> dict[str, Any]:
        """返回新 dict（不原地修改输入），为 AI 标签补全中文译名、一/二级分类与排序权重。"""
        out = dict(tag) if isinstance(tag, dict) else {}
        raw_name = str(out.get("name") or out.get("tag_name") or out.get("tag") or "")
        meta = self._lookup_meta(raw_name)
        orig_translated = str(out.get("translated_name") or "").strip()
        if meta is not None:
            out["translated_name"] = meta.zh or orig_translated
            out["ai_category"] = meta.category
            out["ai_zh_category"] = meta.zh_category
            out["ai_subcategory"] = meta.subcategory
            out["ai_zh_subcategory"] = meta.zh_subcategory
            out["ai_category_order"] = meta.category_order
            out["note"] = meta.note
        else:
            out["translated_name"] = orig_translated
            out["ai_category"] = ""
            out["ai_zh_category"] = ""
            out["ai_subcategory"] = ""
            out["ai_zh_subcategory"] = ""
            out["ai_category_order"] = UNCLASSIFIED_CATEGORY_ORDER
            out["note"] = ""
        return out


_DEFAULT_AI_TAG_LEXICON: AiTagLexicon | None = None
_DEFAULT_LEXICON_LOCK = threading.Lock()


def default_ai_tag_lexicon() -> AiTagLexicon:
    """获取进程级惰性加载单例（仅创建对象，不立即读取 JSON 文件）。"""
    global _DEFAULT_AI_TAG_LEXICON
    with _DEFAULT_LEXICON_LOCK:
        if _DEFAULT_AI_TAG_LEXICON is None:
            _DEFAULT_AI_TAG_LEXICON = AiTagLexicon()
        return _DEFAULT_AI_TAG_LEXICON
