"""JMComic 作者全量作品自动去重与版本择优引擎 (plugins/jmcomic/dedup.py)。

职责：
1. 严格作者名匹配过滤（可选，防止模糊检索混入同名或近似作者作品；HTML 模式缺 author 字段时保守放行）
2. 核心标题归一化：剥离活动/社团/作者/汉化组/语言/修正/版式等元信息，严格保留卷号、话数与上下/前后篇分卷标识
3. 多维版本识别：从标题与可用 tags 提取无修正等级（原生无修 > AI去码/去圣光 > 未知 > 明确有修）、译本语言（zh/ja/en/ko/unknown）与质量信号（人工译本优于机翻、完整版优于试看版）
4. 按用户配置的优先策略（language_first / uncensored_first / keep_both）从同作品多版本中择优保留（keep_both 在语言与无修正冲突时同时保留两版，存在双优版时仍只留 1 版），同分优先保留本地已有版本
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
import unicodedata
from typing import Any

VALID_DEDUP_LANGUAGES = ("zh", "ja", "en", "ko", "any")
VALID_DEDUP_PRIORITIES = ("language_first", "uncensored_first", "keep_both")

_AUTHOR_SPLIT_RE = re.compile(r"[,，、;；/&×]+")
_PAREN_PAIR_RE = re.compile(r"[（(]([^()（）]+)[)）]")
_BRACKET_TOKEN_RE = re.compile(r"(\[[^\[\]]*\]|【[^【】]*】|\([^()]*\)|（[^（）]*）|\{[^{}]*\})")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_PUNCT_SPACE_RE = re.compile(
    r"[\s·・•\-_~～!！?？:：,，.。'\"`‘’“”「」『』《》〈〉【】\[\]()（）{}\\/|+=*☆★♡♥♪♫]+"
)

# 分卷/分篇/话数标识：命中时绝不剥离，防止将系列不同卷/上下篇误合并
_PART_MARKER_RE = re.compile(
    r"^(?:"
    r"上|中|下|前|后|後|续|續|完|终|終|"
    r"前篇|中篇|后篇|後篇|前編|中編|後編|"
    r"上卷|中卷|下卷|上册|下册|上冊|下冊|"
    r"总集篇|總集篇|合集|番外|番外篇|外传|外傳|后日谈|後日談|特别篇|特別篇|"
    r"ex|sp|extra|omake|prologue|epilogue|if|"
    r"part\s*\d+(?:\.\d+)?|vol\.?\s*\d+(?:\.\d+)?|ch\.?\s*\d+(?:\.\d+)?|ep\.?\s*\d+(?:\.\d+)?|"
    r"第?\s*\d+(?:\.\d+)?\s*[话話卷集部篇章回期]?|"
    r"[ivx]{1,4}"
    r")$",
    re.IGNORECASE,
)

# 明确应剥离的元信息括号规则
_EVENT_OR_MAG_RE = re.compile(
    r"^(?:"
    r"c\d{2,3}|comic1(?:☆\d+)?|ff\d+|pf\d+|sc\d+|"
    r"例大祭\d*|红楼梦\d*|紅樓夢\d*|サンクリ\d*|コミティア\d*|comitia\d*|コミックマーケット\d*|"
    r"comic\s+.+|"
    r"\d{4}\s*年?\s*\d{1,2}\s*月?号?|"
    r"\d{4}[-/.]\d{1,2}(?:[-/.]\d{1,2})?"
    r")$",
    re.IGNORECASE,
)
_PAGE_COUNT_RE = re.compile(r"^\d{1,4}\s*(?:p|页|頁)$", re.IGNORECASE)
_META_BRACKET_KW_RE = re.compile(
    r"(?:"
    r"中国翻訳|中国翻译|中國翻譯|中国语|中國語|中文|汉化|漢化|翻译|翻譯|译本|譯本|字幕|"
    r"繁中|简中|簡中|繁体|繁體|简体|簡體|个人汉化|個人漢化|个人翻译|個人翻譯|禁漫|"
    r"机翻|機翻|机译|機譯|ai翻译|ai翻譯|gpt翻译|gpt翻譯|嵌字|重嵌|精嵌|改嵌|修嵌|"
    r"重翻|重译|重譯|精校|润色|潤色|校对|校對|修图|修圖|扫图|掃圖|自扫|自掃|"
    r"中字|中文字幕|官中|官方中文|台版|港版|华语|華語|国语|國語|汉语|漢語|"
    r"生肉|日文|日语|日語|日本語|日版|英文|英语|英語|韩文|韓文|韩语|韓語|한국어|"
    r"无修正|無修正|无修|無修|无码|無碼|无圣光|無聖光|去码|去碼|去圣光|去聖光|去白光|去黑条|去黑條|步兵|"
    r"有修正|修正版|修正済|有修|有码|有碼|骑兵|騎兵|白光|圣光|聖光|"
    r"dl版|デジタル|digital|单行本|單行本|完整版|完全版|高画质|高畫質|高清|再版|全彩|彩版|"
    r"试看|試看|预览|預覽|残缺|殘缺|"
    r"无水印|無水印|无删减|無刪減|无字|無字|textless|连载|連載|ongoing|1080p|4k|"
    r"\b(?:chinese|japanese|jpn|english|eng|korean|kor|raw|cht|chs|mtl|uncensored|decensored|censored|dl|sample|preview)\b|"
    r"(?:汉化|漢化|翻译|翻譯|嵌字|制作|製作|字幕)[组組社]$"
    r")",
    re.IGNORECASE,
)

# 标题末尾裸露版本后缀词（无括号包裹时）
_TRAILING_VERSION_RE = re.compile(
    r"(?:[\s\-_/+]+(?:"
    r"无修正|無修正|无修|無修|无码|無碼|无圣光|無聖光|去码|去碼|去圣光|去聖光|去白光|去黑条|去黑條|"
    r"有修正|修正済|有修|有码|有碼|"
    r"中文版?|汉化版?|漢化版?|中国翻訳|重嵌版?|官中|中字|生肉|日文版?|日版|英文版?|韩文版?|機翻|机翻|ai翻译|ai翻譯|"
    r"dl版|完整版|完全版|高画质|高畫質|高清版?|无水印|無水印|试看版?|試看版?|预览版?|預覽版?|残缺版?|殘缺版?|"
    r"uncensored|decensored|censored|chinese|english|japanese|korean|raw|sample|preview"
    r"))+$",
    re.IGNORECASE,
)

# 版本属性判定正则
_NEGATED_UNCENSORED_RE = re.compile(r"(?:非无修|非無修|并非无修|並非無修|not\s+uncensored)", re.IGNORECASE)
_NATIVE_UNCENSORED_RE = re.compile(
    r"(?:无修正|無修正|无修|無修|无码|無碼|无圣光|無聖光|步兵|\buncensored\b|\bno\s+mosaic\b)",
    re.IGNORECASE,
)
_DECENSORED_RE = re.compile(
    r"(?:ai去码|ai去碼|去码|去碼|去圣光|去聖光|去白光|去黑条|去黑條|去马赛克|去馬賽克|魔改无修|魔改無修|\bdecensored\b)",
    re.IGNORECASE,
)
_EXPLICIT_CENSORED_RE = re.compile(
    r"(?:有修正|修正版|修正済|有修|有码|有碼|骑兵|騎兵|白光|圣光|聖光|\bcensored\b)",
    re.IGNORECASE,
)

_LANG_ZH_RE = re.compile(
    r"(?:中国翻訳|中国翻译|中國翻譯|中国语|中國語|中文|汉化|漢化|翻译|翻譯|译本|譯本|"
    r"繁中|简中|簡中|繁体|繁體|简体|簡體|机翻|機翻|机译|機譯|禁漫|嵌字|重嵌|精嵌|改嵌|修嵌|"
    r"重翻|重译|重譯|精校|校对|校對|润色|潤色|中字|中文字幕|官中|官方中文|台版|港版|"
    r"华语|華語|国语|國語|汉语|漢語|字幕|"
    r"(?:汉化|漢化|翻译|翻譯|嵌字|字幕)[组組社]|"
    r"\b(?:chinese|cht|chs)\b)",
    re.IGNORECASE,
)
_LANG_EN_RE = re.compile(r"(?:英文|英语|英語|\b(?:english|eng)\b)", re.IGNORECASE)
_LANG_KO_RE = re.compile(r"(?:韩文|韓文|韩语|韓語|한국어|\b(?:korean|kor)\b)", re.IGNORECASE)
_LANG_JA_RE = re.compile(r"(?:生肉|日文|日语|日語|日本語|日版|\b(?:japanese|jpn|raw)\b)", re.IGNORECASE)

_MACHINE_TL_RE = re.compile(
    r"(?:机翻|機翻|机译|機譯|ai翻译|ai翻譯|gpt翻译|gpt翻譯|机器翻译|機器翻譯|\bmtl\b)",
    re.IGNORECASE,
)
_SAMPLE_RE = re.compile(r"(?:试看|試看|预览|預覽|残缺|殘缺|\b(?:sample|preview)\b)", re.IGNORECASE)
_COMPLETE_RE = re.compile(r"(?:dl版|完整版|完全版|高画质|高畫質|无水印|無水印|无删减|無刪減|\bdigital\b)", re.IGNORECASE)


@dataclass(frozen=True)
class DedupPolicy:
    """作者本子自动去重与版本偏好策略。"""

    enabled: bool = True
    rule_enabled: bool = True
    prefer_uncensored: bool = True
    preferred_language: str = "zh"
    priority: str = "language_first"
    exact_author_match: bool = True
    llm_enabled: bool = False
    llm_custom_prompt: str = ""

    @classmethod
    def from_config(cls, cfg: dict[str, Any] | None) -> "DedupPolicy":
        crawler = cfg.get("crawler") if isinstance(cfg, dict) and isinstance(cfg.get("crawler"), dict) else {}
        lang = str(crawler.get("author_preferred_language") or "zh").strip().lower()
        if lang not in VALID_DEDUP_LANGUAGES:
            lang = "zh"
        prio = str(crawler.get("author_dedup_priority") or "language_first").strip().lower()
        if prio not in VALID_DEDUP_PRIORITIES:
            prio = "language_first"
        custom_prompt = str(crawler.get("author_dedup_llm_custom_prompt") or "").strip()[:2000]
        return cls(
            enabled=bool(crawler.get("author_dedup_enabled", True)),
            rule_enabled=bool(crawler.get("author_dedup_rule_enabled", True)),
            prefer_uncensored=bool(crawler.get("author_prefer_uncensored", True)),
            preferred_language=lang,
            priority=prio,
            exact_author_match=bool(crawler.get("author_exact_match", True)),
            llm_enabled=bool(crawler.get("author_dedup_llm_enabled", False)),
            llm_custom_prompt=custom_prompt,
        )


@dataclass(frozen=True)
class AlbumVersionInfo:
    """单部候选本子的去重归组键与版本属性剖析结果。"""

    album_id: str
    title: str
    canonical_key: str
    language: str
    uncensored_tier: int
    is_machine_tl: bool
    is_sample: bool
    is_complete_edition: bool


@dataclass(frozen=True)
class DedupDecision:
    """作者搜索结果去重决策明细。"""

    selected: list[tuple[str, dict[str, Any]]]
    dropped: list[dict[str, Any]]
    filtered_by_author: int
    group_count: int


def _nfkc_lower(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).strip().lower()


def author_matches_target(item_meta: dict[str, Any], target_author: str) -> bool:
    """校验搜索条目作者是否命中目标作者；HTML 模式等缺失 author 字段时保守放行。"""
    target_norm = _nfkc_lower(target_author)
    if not target_norm:
        return True

    raw_author = item_meta.get("author")
    if raw_author is None:
        raw_author = item_meta.get("authors")

    candidates: list[str] = []
    if isinstance(raw_author, (list, tuple, set)):
        for a in raw_author:
            s = str(a or "").strip()
            if s:
                candidates.append(s)
    elif isinstance(raw_author, str) and raw_author.strip():
        candidates.append(raw_author.strip())

    if not candidates:
        return True

    tokens: set[str] = set()
    for raw in candidates:
        full_norm = _nfkc_lower(raw)
        if full_norm:
            tokens.add(full_norm)
        for m in _PAREN_PAIR_RE.finditer(raw):
            inner = _nfkc_lower(m.group(1))
            if inner:
                tokens.add(inner)
        stripped_paren = _PAREN_PAIR_RE.sub(" ", raw)
        for part in _AUTHOR_SPLIT_RE.split(stripped_paren):
            p = _nfkc_lower(part)
            if p:
                tokens.add(p)
        for part in _AUTHOR_SPLIT_RE.split(raw):
            p = _nfkc_lower(part)
            if p:
                tokens.add(p)

    return target_norm in tokens


def _should_strip_bracket(inner: str, *, author_norm: str, is_leading: bool) -> bool:
    norm = _nfkc_lower(inner)
    if not norm:
        return True
    if _PART_MARKER_RE.match(norm):
        return False
    if author_norm and (norm == author_norm or author_norm in norm):
        return True
    if _EVENT_OR_MAG_RE.match(norm):
        return True
    if _PAGE_COUNT_RE.match(norm):
        return True
    if _META_BRACKET_KW_RE.search(norm):
        return True
    if is_leading:
        return True
    return False


def extract_item_signal_tags(item_meta: dict[str, Any] | None) -> list[str]:
    """从搜索/详情元数据中提取可用于语言与版本识别的标签及分类信号（去重保序）。"""
    if not isinstance(item_meta, dict):
        return []
    out: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        s = unicodedata.normalize("NFKC", str(val or "")).strip()
        if not s:
            return
        k = s.lower()
        if k not in seen:
            seen.add(k)
            out.append(s)

    raw_tags = item_meta.get("tags")
    if isinstance(raw_tags, (list, tuple, set)):
        for item in raw_tags:
            if isinstance(item, dict):
                _add(item.get("name") or item.get("tag") or item.get("title"))
            else:
                _add(item)

    for cat_key in ("category", "category_sub"):
        cat = item_meta.get(cat_key)
        if isinstance(cat, dict):
            _add(cat.get("title") or cat.get("name"))
        elif isinstance(cat, str):
            _add(cat)

    return out


def _extract_core_title_text(title: str, *, author: str = "") -> str:
    """剥离前置活动/社团/作者与元信息括号，返回核心正文标题文本（用于避免作者假名误判）。"""
    raw = unicodedata.normalize("NFKC", str(title or "")).strip()
    if not raw:
        return ""

    author_norm = _nfkc_lower(author)
    pieces: list[tuple[bool, str]] = []
    pos = 0
    for m in _BRACKET_TOKEN_RE.finditer(raw):
        if m.start() > pos:
            pieces.append((False, raw[pos : m.start()]))
        pieces.append((True, m.group(1)))
        pos = m.end()
    if pos < len(raw):
        pieces.append((False, raw[pos:]))

    has_non_bracket_text = any((not is_b) and bool(txt.strip()) for is_b, txt in pieces)
    seen_main_text = False
    kept_parts: list[str] = []

    for is_b, txt in pieces:
        if not is_b:
            if txt.strip():
                seen_main_text = True
            kept_parts.append(txt)
            continue

        inner = txt[1:-1].strip()
        is_leading = has_non_bracket_text and (not seen_main_text)
        if _should_strip_bracket(inner, author_norm=author_norm, is_leading=is_leading):
            continue
        kept_parts.append(f" {inner} ")
        seen_main_text = True

    cleaned = "".join(kept_parts).strip()
    return _TRAILING_VERSION_RE.sub("", cleaned).strip()


def canonicalize_work_title(title: str, *, author: str = "", album_id: str = "") -> str:
    """提取作品核心归组标题，用于将同一作品的不同译本/修正版本归入同一组。"""
    raw = unicodedata.normalize("NFKC", str(title or "")).strip()
    if not raw:
        return f"id:{album_id}" if album_id else ""

    cleaned = _extract_core_title_text(raw, author=author)
    canonical = _PUNCT_SPACE_RE.sub("", cleaned).lower()

    if canonical:
        return canonical

    fallback = _PUNCT_SPACE_RE.sub("", raw).lower()
    if fallback:
        return fallback
    return f"id:{album_id}" if album_id else ""


def analyze_album_version(
    album_id: str,
    title: str,
    *,
    tags: list[str] | None = None,
    author: str = "",
) -> AlbumVersionInfo:
    """解析单部本子的归组标题、语言译本、无修正等级与版本质量信号。"""
    norm_title = unicodedata.normalize("NFKC", str(title or "")).strip()
    norm_tags = [unicodedata.normalize("NFKC", str(t or "")).strip() for t in (tags or []) if str(t or "").strip()]
    signal_text = " ".join([norm_title, *norm_tags]).strip()
    core_title = _extract_core_title_text(norm_title, author=author)

    # 1. 无修正判定（原生无修正 > AI去码/去圣光 > 未知 > 明确有修正）
    if _NEGATED_UNCENSORED_RE.search(signal_text):
        uncensored_tier = -1
    elif _DECENSORED_RE.search(signal_text):
        uncensored_tier = 1
    elif _NATIVE_UNCENSORED_RE.search(signal_text):
        uncensored_tier = 2
    elif _EXPLICIT_CENSORED_RE.search(signal_text):
        uncensored_tier = -1
    else:
        uncensored_tier = 0

    # 2. 语言判定（显式译本标记优先；假名仅检测剥离作者/社团括号后的正文，避免作者假名误判）
    if _LANG_ZH_RE.search(signal_text):
        lang = "zh"
    elif _LANG_EN_RE.search(signal_text):
        lang = "en"
    elif _LANG_KO_RE.search(signal_text):
        lang = "ko"
    elif _LANG_JA_RE.search(signal_text):
        lang = "ja"
    elif _KANA_RE.search(core_title or norm_title):
        lang = "ja"
    else:
        lang = "unknown"

    is_machine_tl = bool(_MACHINE_TL_RE.search(signal_text))
    is_sample = bool(_SAMPLE_RE.search(signal_text))
    is_complete_edition = bool(_COMPLETE_RE.search(signal_text))
    canonical_key = canonicalize_work_title(norm_title, author=author, album_id=album_id)

    return AlbumVersionInfo(
        album_id=str(album_id).strip(),
        title=norm_title,
        canonical_key=canonical_key,
        language=lang,
        uncensored_tier=uncensored_tier,
        is_machine_tl=is_machine_tl,
        is_sample=is_sample,
        is_complete_edition=is_complete_edition,
    )


def version_rank_key(
    info: AlbumVersionInfo,
    policy: DedupPolicy,
    *,
    owned_album_ids: set[str] | None = None,
    priority_override: str | None = None,
) -> tuple[int, ...]:
    """计算候选本子的综合偏好分（越大越优先）。"""
    if policy.preferred_language == "any":
        lang_score = 0
    elif info.language == policy.preferred_language:
        lang_score = 2
    elif info.language == "unknown":
        lang_score = 1
    else:
        lang_score = 0

    unc_score = info.uncensored_tier if policy.prefer_uncensored else 0
    eff_priority = priority_override or policy.priority

    if eff_priority == "uncensored_first":
        primary = (unc_score, lang_score)
    else:
        primary = (lang_score, unc_score)

    is_owned = 1 if (owned_album_ids and info.album_id in owned_album_ids) else 0
    try:
        numeric_aid = int(info.album_id)
    except (TypeError, ValueError):
        numeric_aid = 0

    return (
        primary[0],
        primary[1],
        0 if info.is_sample else 1,
        0 if info.is_machine_tl else 1,
        is_owned,
        1 if info.is_complete_edition else 0,
        numeric_aid,
    )


async def enrich_missing_tags_for_dedup(
    items: list[tuple[str, dict[str, Any]]],
    *,
    adapter: Any,
    target_author: str,
    policy: DedupPolicy,
    max_pages: int = 20,
    stop_event: Any = None,
) -> tuple[list[tuple[str, dict[str, Any]]], int]:
    """API 模式下通过 HTML 作者搜索页整页批量补齐缺失 tags（每页 ~80 本，避免逐本查详情触发 429）。

    返回 `(enriched_items, enriched_count)`；HTML 不可用或请求失败时静默降级返回原列表。
    """
    if not policy.enabled or (not policy.rule_enabled and not policy.llm_enabled):
        return items, 0
    if not items or adapter is None or not callable(getattr(adapter, "search_author_html", None)):
        return items, 0
    if str(getattr(adapter, "impl", "api") or "api").strip().lower() == "html":
        return items, 0

    enriched: list[tuple[str, dict[str, Any]]] = [
        (aid, dict(meta) if isinstance(meta, dict) else {})
        for aid, meta in items
    ]
    missing_by_id: dict[str, dict[str, Any]] = {}
    for aid, meta in enriched:
        clean_aid = str(aid or "").strip()
        if not clean_aid:
            continue
        if policy.exact_author_match and not author_matches_target(meta, target_author):
            continue
        raw_tags = meta.get("tags")
        has_tags = isinstance(raw_tags, (list, tuple, set)) and any(str(t or "").strip() for t in raw_tags)
        if not has_tags:
            missing_by_id[clean_aid] = meta

    if not missing_by_id:
        return items, 0

    limit_pages = max(1, min(50, int(max_pages or 20)))
    has_pace = callable(getattr(adapter, "pace_api", None))
    enriched_count = 0
    seen_html_ids: set[str] = set()

    for page_num in range(1, limit_pages + 1):
        if stop_event is not None and stop_event.is_set():
            raise asyncio.CancelledError("收到 STOP 信号")
        if page_num > 1 and has_pace:
            await adapter.pace_api()
        try:
            html_page = await adapter.search_author_html(target_author, page=page_num)
        except asyncio.CancelledError:
            raise
        except Exception:
            break
        if html_page is None:
            break

        content = list(getattr(html_page, "content", None) or [])
        if not content and bool(getattr(html_page, "is_single_album", False)):
            single_album = getattr(html_page, "single_album", None)
            if single_album is not None:
                aid_single = str(
                    getattr(single_album, "album_id", "") or getattr(single_album, "id", "")
                ).strip()
                if aid_single:
                    content = [(aid_single, {"tags": list(getattr(single_album, "tags", None) or [])})]

        if not content:
            break

        added_in_page = 0
        for raw_aid, raw_info in content:
            clean_aid = re.sub(r"^jm", "", str(raw_aid or "").strip(), flags=re.IGNORECASE)
            if not clean_aid or clean_aid in seen_html_ids:
                continue
            seen_html_ids.add(clean_aid)
            added_in_page += 1
            target_meta = missing_by_id.get(clean_aid)
            if target_meta is None or not isinstance(raw_info, dict):
                continue
            html_tags = [
                str(t).strip()
                for t in (raw_info.get("tags") or [])
                if str(t).strip()
            ]
            if html_tags:
                target_meta["tags"] = html_tags
                enriched_count += 1
                missing_by_id.pop(clean_aid, None)

        if not missing_by_id or added_in_page == 0 or bool(getattr(html_page, "is_single_album", False)):
            break

        try:
            page_count = int(getattr(html_page, "page_count", 0) or 0)
        except Exception:
            page_count = 0
        if page_count > 0 and page_num >= page_count:
            break

    return enriched, enriched_count


def deduplicate_author_albums(
    items: list[tuple[str, dict[str, Any]]],
    *,
    target_author: str,
    policy: DedupPolicy,
    owned_album_ids: set[str] | None = None,
) -> DedupDecision:
    """对作者搜索结果执行精确作者过滤与多版本自动去重择优。"""
    filtered_by_author = 0
    eligible: list[tuple[str, dict[str, Any]]] = []

    for aid, meta in items:
        clean_aid = str(aid or "").strip()
        if not clean_aid:
            continue
        meta_dict = dict(meta) if isinstance(meta, dict) else {}
        if policy.exact_author_match and not author_matches_target(meta_dict, target_author):
            filtered_by_author += 1
            continue
        eligible.append((clean_aid, meta_dict))

    if not policy.enabled or not policy.rule_enabled or len(eligible) <= 1:
        return DedupDecision(
            selected=eligible,
            dropped=[],
            filtered_by_author=filtered_by_author,
            group_count=len(eligible),
        )

    groups: dict[str, list[tuple[str, dict[str, Any], AlbumVersionInfo]]] = {}
    group_order: list[str] = []

    for aid, meta in eligible:
        title = str(meta.get("name") or meta.get("title") or "").strip()
        tags = extract_item_signal_tags(meta)
        info = analyze_album_version(aid, title, tags=tags, author=target_author)
        key = info.canonical_key or f"id:{aid}"
        if key not in groups:
            groups[key] = []
            group_order.append(key)
        groups[key].append((aid, meta, info))

    selected: list[tuple[str, dict[str, Any]]] = []
    dropped: list[dict[str, Any]] = []

    for key in group_order:
        entries = groups[key]
        if len(entries) == 1:
            aid, meta, _info = entries[0]
            selected.append((aid, meta))
            continue

        if (
            policy.priority == "keep_both"
            and policy.prefer_uncensored
            and policy.preferred_language != "any"
        ):
            lang_ranked = sorted(
                entries,
                key=lambda e: version_rank_key(
                    e[2],
                    policy,
                    owned_album_ids=owned_album_ids,
                    priority_override="language_first",
                ),
                reverse=True,
            )
            unc_ranked = sorted(
                entries,
                key=lambda e: version_rank_key(
                    e[2],
                    policy,
                    owned_album_ids=owned_album_ids,
                    priority_override="uncensored_first",
                ),
                reverse=True,
            )
            lang_win = lang_ranked[0]
            unc_win = unc_ranked[0]
            has_conflict = (
                lang_win[0] != unc_win[0]
                and lang_win[2].language == policy.preferred_language
                and unc_win[2].language != policy.preferred_language
                and unc_win[2].uncensored_tier > 0
                and unc_win[2].uncensored_tier > lang_win[2].uncensored_tier
            )
            winners = [lang_win, unc_win] if has_conflict else [lang_win]
            kept_ids = {w[0] for w in winners}
            for win_aid, win_meta, _win_info in winners:
                selected.append((win_aid, win_meta))
            primary_win = lang_win
            for lose_aid, _lose_meta, lose_info in lang_ranked:
                if lose_aid in kept_ids:
                    continue
                ref_win = (
                    unc_win
                    if (
                        has_conflict
                        and lose_info.language != policy.preferred_language
                        and lose_info.uncensored_tier > 0
                    )
                    else primary_win
                )
                dropped.append(
                    {
                        "dropped_id": lose_aid,
                        "dropped_title": lose_info.title,
                        "dropped_lang": lose_info.language,
                        "dropped_uncensored": lose_info.uncensored_tier,
                        "kept_id": ref_win[0],
                        "kept_title": ref_win[2].title,
                        "kept_lang": ref_win[2].language,
                        "kept_uncensored": ref_win[2].uncensored_tier,
                        "canonical_key": key,
                    }
                )
            continue

        ranked = sorted(
            entries,
            key=lambda e: version_rank_key(e[2], policy, owned_album_ids=owned_album_ids),
            reverse=True,
        )
        win_aid, win_meta, win_info = ranked[0]
        selected.append((win_aid, win_meta))
        for lose_aid, _lose_meta, lose_info in ranked[1:]:
            dropped.append(
                {
                    "dropped_id": lose_aid,
                    "dropped_title": lose_info.title,
                    "dropped_lang": lose_info.language,
                    "dropped_uncensored": lose_info.uncensored_tier,
                    "kept_id": win_aid,
                    "kept_title": win_info.title,
                    "kept_lang": win_info.language,
                    "kept_uncensored": win_info.uncensored_tier,
                    "canonical_key": key,
                }
            )

    return DedupDecision(
        selected=selected,
        dropped=dropped,
        filtered_by_author=filtered_by_author,
        group_count=len(group_order),
    )
