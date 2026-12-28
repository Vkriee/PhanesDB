"""
双图站（Danbooru / Pixiv）标签解析器 (plugins/hunter/tag_resolver.py)。

设计理念：
- 统一采用 v2 双图站映射结构（danbooru / pixiv / zh + fallback: {danbooru, pixiv}），零静态硬编码
- 三级联动解析（优先级 L1 > L2 > L3）：
  L1 会话策略 policy.tag_lexicon（AI 策略对话直出双图站标准标签与 Pixiv 严格同义词）
  L2 本地动态学习缓存 plugins/hunter/data/tag_lexicon_cache.json（version=2，跨会话与离线模式复用）
  L3 全站多语词典 data/tag_translations.json（双向查译名与 Pixiv 原词）
- 为阶段一过滤（quality_filter）提供跨语言等价词集合展开，确保 Pixiv 与 Danbooru 一致命中
"""

from __future__ import annotations

import threading
from typing import Any

from .tag_lexicon_cache import (
    DEFAULT_LEXICON_CACHE_PATH,
    FALLBACK_SITE_KEYS,
    LEXICON_VERSION,
    SITE_KEYS,
    TagLexiconCache,
    _dedup_str_list,
    merge_lexicon_entries,
    normalize_lexicon_entry,
    normalize_tag_lexicon,
)

__all__ = [
    "DEFAULT_LEXICON_CACHE_PATH",
    "FALLBACK_SITE_KEYS",
    "LEXICON_VERSION",
    "SITE_KEYS",
    "TagLexiconCache",
    "TagResolver",
    "default_tag_resolver",
    "merge_lexicon_entries",
    "normalize_lexicon_entry",
    "normalize_tag_lexicon",
]


def _is_cjk_jp_kana(s: str) -> bool:
    for ch in s:
        code = ord(ch)
        if (0x3040 <= code <= 0x309F) or (0x30A0 <= code <= 0x30FF):
            return True
    return False


class TagResolver:
    """三级联动双图站标签解析器（L1 会话策略 -> L2 动态学习缓存 -> L3 全站词典）。"""

    def __init__(self, cache_path: str | None = None):
        self.cache = TagLexiconCache(cache_path or DEFAULT_LEXICON_CACHE_PATH)

    @staticmethod
    def _lookup_session_lexicon(
        tag: str,
        session_lexicon: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if not isinstance(session_lexicon, dict) or not session_lexicon:
            return None
        q = str(tag or "").strip().lstrip("#").strip().lower()
        q_space = q.replace("_", " ")
        for k, raw_v in session_lexicon.items():
            kl = str(k or "").strip().lstrip("#").lower()
            if kl == q or kl.replace("_", " ") == q_space:
                return normalize_lexicon_entry(raw_v)
            if isinstance(raw_v, dict):
                for d in SITE_KEYS:
                    for term in _dedup_str_list(raw_v.get(d)):
                        tl = term.lower()
                        if tl == q or tl.replace("_", " ") == q_space:
                            return normalize_lexicon_entry(raw_v)
        return None

    @staticmethod
    def _lookup_core_tag_dict(tag: str) -> dict[str, Any] | None:
        """从全站 data/tag_translations.json 反向/正向查译名与 Pixiv 原词。"""
        try:
            from core.tag_dict import default_tag_dict

            tdict = default_tag_dict()
            raw = str(tag or "").strip().lstrip("#").strip()
            if not raw:
                return None
            clean = raw.lower()
            spaced = clean.replace("_", " ")
            pixiv_terms: list[str] = []
            zh_terms: list[str] = []
            danbooru_terms: list[str] = []

            direct = tdict.get_entry(raw)
            if direct:
                if not raw.isascii():
                    pixiv_terms.append(raw)
                for seg in str(direct.get("zh") or "").split("/"):
                    s = seg.strip()
                    if s:
                        zh_terms.append(s)
                for seg in str(direct.get("en") or "").split("/"):
                    s = seg.strip()
                    if s:
                        danbooru_terms.append(s.lower().replace(" ", "_"))

            for q in (spaced, clean, raw):
                rows = tdict.lookup(q, limit=6)
                for row in rows:
                    orig = str(row.get("name") or row.get("tag") or "").strip()
                    en_val = str(row.get("en") or "").strip()
                    zh_val = str(row.get("zh") or "").strip()
                    en_parts = [p.strip().lower() for p in en_val.split("/") if p.strip()]
                    zh_parts = [p.strip().lower() for p in zh_val.split("/") if p.strip()]
                    matched = (
                        orig.lower() == clean
                        or q.lower() in en_parts
                        or spaced in en_parts
                        or q.lower() in zh_parts
                    )
                    if not matched:
                        continue
                    if orig and not orig.isascii():
                        pixiv_terms.append(orig)
                    elif orig and orig.isascii():
                        danbooru_terms.append(orig.lower().replace(" ", "_"))
                    for seg in zh_val.split("/"):
                        s = seg.strip()
                        if s:
                            zh_terms.append(s)
                    for seg in en_val.split("/"):
                        s = seg.strip()
                        if s:
                            danbooru_terms.append(s.lower().replace(" ", "_"))

            if danbooru_terms or pixiv_terms or zh_terms:
                return normalize_lexicon_entry(
                    {
                        "danbooru": danbooru_terms,
                        "pixiv": pixiv_terms,
                        "zh": zh_terms,
                    }
                )
        except Exception:
            pass
        return None

    def resolve_entry(
        self,
        tag: str,
        session_lexicon: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """三级联动解析单个标签，合并各层可用映射（优先级 L1 > L2 > L3）。"""
        raw = str(tag or "").strip().lstrip("#").strip()
        if not raw:
            return normalize_lexicon_entry({})

        result = normalize_lexicon_entry({})

        # L1: 会话策略 policy.tag_lexicon
        s_hit = self._lookup_session_lexicon(raw, session_lexicon)
        if s_hit:
            result = merge_lexicon_entries(result, s_hit)

        # L2: 本地持久化动态学习缓存 tag_lexicon_cache.json
        c_hit = self.cache.get(raw)
        if c_hit:
            result = merge_lexicon_entries(result, c_hit)

        # L3: 全站共享 tag_translations.json（仅在部分字段缺失时补全，避免污染精确词）
        if not result["pixiv"] or not result["danbooru"] or not result["zh"]:
            d_hit = self._lookup_core_tag_dict(raw)
            if d_hit:
                result = merge_lexicon_entries(result, d_hit)

        # 原词兜底归位
        if raw.isascii():
            d_form = raw.lower().replace(" ", "_")
            if not result["danbooru"]:
                result["danbooru"] = [d_form]
        else:
            if _is_cjk_jp_kana(raw):
                if not result["pixiv"]:
                    result["pixiv"] = [raw]
            else:
                if not result["zh"]:
                    result["zh"] = [raw]
                if not result["pixiv"]:
                    result["pixiv"] = [raw]

        return result

    def resolve_for_dialects(
        self,
        tag: str,
        dialects: tuple[str, ...] | list[str],
        session_lexicon: dict[str, Any] | None = None,
        *,
        include_fallback: bool = False,
        max_terms: int = 3,
    ) -> list[str]:
        """按图站方言优先级提取严格同义词（可选追加 fallback 近义词）。"""
        entry = self.resolve_entry(tag, session_lexicon)
        out: list[str] = []
        seen: set[str] = set()

        def _push(items: list[str]) -> None:
            for it in items:
                s = str(it or "").strip()
                if s and s.lower() not in seen:
                    seen.add(s.lower())
                    out.append(s)
                    if len(out) >= max_terms:
                        return

        primary_limit = max_terms - 1 if (include_fallback and max_terms >= 2) else max_terms
        for d in dialects:
            if d in SITE_KEYS:
                for it in entry.get(d) or []:
                    s = str(it or "").strip()
                    if s and s.lower() not in seen:
                        seen.add(s.lower())
                        out.append(s)
                        if len(out) >= primary_limit:
                            break
                if len(out) >= primary_limit:
                    break

        if include_fallback:
            fb = entry.get("fallback") or {}
            for d in dialects:
                if d in FALLBACK_SITE_KEYS:
                    _push(fb.get(d) or [])
                    if len(out) >= max_terms:
                        return out
            # 若无 fallback 词，允许用剩余主词补足至 max_terms
            if len(out) < max_terms:
                for d in dialects:
                    if d in SITE_KEYS:
                        _push(entry.get(d) or [])
                        if len(out) >= max_terms:
                            return out

        # 全部指定图站均无映射时，优雅回退至原标签
        if not out:
            raw = str(tag or "").strip().lstrip("#").strip()
            if raw:
                if "danbooru" in dialects and raw.isascii():
                    out.append(raw.lower().replace(" ", "_"))
                else:
                    out.append(raw.replace("_", " ") if raw.isascii() else raw)
        return out

    def expand_equivalent_tags(
        self,
        tags: list[str] | tuple[str, ...],
        session_lexicon: dict[str, Any] | None = None,
        *,
        include_fallback: bool = False,
    ) -> set[str]:
        """将一组标签展开为全站小写等价集合，供阶段一跨语言黑名单过滤与正向命中统计使用。"""
        expanded: set[str] = set()
        for raw_t in tags or []:
            t = str(raw_t or "").strip().lstrip("#").strip()
            if not t:
                continue
            tl = t.lower()
            expanded.add(tl)
            expanded.add(tl.replace("_", " "))
            expanded.add(tl.replace(" ", "_"))

            entry = self.resolve_entry(t, session_lexicon)
            for d in SITE_KEYS:
                for term in entry.get(d) or []:
                    s = str(term).strip().lower()
                    if s:
                        expanded.add(s)
                        expanded.add(s.replace("_", " "))
                        expanded.add(s.replace(" ", "_"))
            if include_fallback:
                fb = entry.get("fallback") or {}
                for d in FALLBACK_SITE_KEYS:
                    for term in fb.get(d) or []:
                        s = str(term).strip().lower()
                        if s:
                            expanded.add(s)
                            expanded.add(s.replace("_", " "))
                            expanded.add(s.replace(" ", "_"))
        return expanded

    def build_tag_preview(
        self,
        tag: str,
        session_lexicon: dict[str, Any] | None = None,
    ) -> str:
        """生成单行双图站映射预览文案（Danbooru: ... · Pixiv: ...），供前端悬浮提示使用。"""
        entry = self.resolve_entry(tag, session_lexicon)
        dan_terms = (entry.get("danbooru") or [])[:2]
        pixiv_terms = (entry.get("pixiv") or [])[:3]
        parts: list[str] = []
        if dan_terms:
            parts.append("Danbooru: " + " / ".join(dan_terms))
        if pixiv_terms:
            parts.append("Pixiv: " + " / ".join(pixiv_terms))
        fb = entry.get("fallback") or {}
        fb_terms = _dedup_str_list((fb.get("pixiv") or []) + (fb.get("danbooru") or []))[:2]
        if fb_terms:
            parts.append("降级扩词: " + " / ".join(fb_terms))
        return " · ".join(parts) if parts else str(tag)

    def build_policy_previews(self, policy: dict[str, Any] | None) -> dict[str, str]:
        """为会话政策中的全部正/负标签生成多站映射悬浮预览字典。"""
        if not isinstance(policy, dict):
            return {}
        lex = policy.get("tag_lexicon") if isinstance(policy.get("tag_lexicon"), dict) else None
        all_tags = list(policy.get("positive_tags") or []) + list(policy.get("negative_tags") or [])
        out: dict[str, str] = {}
        for t in all_tags:
            s = str(t or "").strip().lstrip("#").strip()
            if s and s not in out:
                out[s] = self.build_tag_preview(s, lex)
        return out


_DEFAULT_RESOLVER: TagResolver | None = None
_DEFAULT_RESOLVER_LOCK = threading.Lock()


def default_tag_resolver() -> TagResolver:
    global _DEFAULT_RESOLVER
    if _DEFAULT_RESOLVER is None:
        with _DEFAULT_RESOLVER_LOCK:
            if _DEFAULT_RESOLVER is None:
                _DEFAULT_RESOLVER = TagResolver()
    return _DEFAULT_RESOLVER
