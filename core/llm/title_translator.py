"""本子标题中文翻译与原名标签清洗。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import logging
import os
import re
import threading
import time
from typing import Any
import unicodedata

from .client import (
    AsyncLlmClient,
    LlmClientError,
    LlmConfig,
    LlmConfigError,
    LlmResponseFormatError,
    redact_llm_secrets,
    resolve_llm_config,
)

PROMPT_VERSION = "v1"
DEFAULT_CACHE_MAX_ENTRIES = 2000
DEFAULT_TITLE_TIMEOUT_SEC = 25.0

_LOG = logging.getLogger(__name__)
_CACHE_LOCK = threading.Lock()

_SYSTEM_PROMPT = (
    "你是专业的同人志与漫画标题整理助手。"
    "请将用户提供的标题翻译为自然简洁的简体中文，并提取去除前后缀后的干净原日文标题。"
    "要求：\n"
    "1. zh_title：译为简体中文，保留副标题、卷号或分篇标记（如 上/下/前篇/后篇/Vol.2）；"
    "去除漫展号、社团作者括号、汉化组/字幕组、语言、无修正/修正、DL版、出版分类、页数等噪声标签。"
    "若原标题已是中文，直接输出清洗后的中文核心标题。\n"
    "2. original_jp_title：提取去除上述前后缀后的干净日文原名（保留副标题与卷号）；"
    "若原标题不含日文内容，请输出空字符串 \"\"。\n"
    "3. 严格只输出 JSON 对象：{\"zh_title\": \"...\", \"original_jp_title\": \"...\"}，不要输出任何额外说明。"
)

# 日文平假名、片假名（含半角/扩展）、叠字记号与日文独有新字体汉字特征
_JAPANESE_RE = re.compile(
    r"[\u3040-\u309f\u30a0-\u30ff\u31f0-\u31ff\uff66-\uff9d々〆ヶゝゞ"
    r"駅絵訳図発単楽売読払戻歳桜滝沢鉄届悩脳歯渋縦剣竜斎獣庁団気帰広県検険権挙経継軽撃"
    r"従嬢浄縄醸粋戦捜蔵続帯鋳徴逓闘髪抜仏弁歩黙薬揺猟霊齢歴労辺豊変転伝]"
)

# 分卷/分篇/话数标识：命中时严禁剥离，防止丢失副篇信息
_PART_MARKER_RE = re.compile(
    r"^(?:"
    r"上|中|下|前|后|後|续|續|完|终|終|完結|完结|"
    r"前篇|中篇|后篇|後篇|前編|中編|後編|完結編|完结篇|"
    r"上卷|中卷|下卷|上册|下册|上冊|下冊|上巻|中巻|下巻|"
    r"总集篇|總集篇|総集編|合集|番外|番外篇|番外編|外传|外傳|外伝|后日谈|後日談|特别篇|特別篇|特別編|"
    r"ex|sp|extra|omake|prologue|epilogue|if|"
    r"part\s*\d+(?:\.\d+)?|vol\.?\s*\d+(?:\.\d+)?|ch\.?\s*\d+(?:\.\d+)?|ep\.?\s*\d+(?:\.\d+)?|"
    r"第?\s*\d+(?:\.\d+)?\s*[话話卷巻集部篇章回期]?|"
    r"[ivx]{1,4}"
    r")$",
    re.IGNORECASE,
)

# 漫展编号、期刊号与日期括号
_EVENT_OR_DATE_RE = re.compile(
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

# 出版分类、修正状态、语言、翻译制作组、发行版式等括号噪声关键字
_META_BRACKET_KW_RE = re.compile(
    r"(?:"
    r"成年コミック|成人コミック|一般コミック|成年漫画|成人漫画|同人誌|同人志|商業誌|商业志|商業|画集|cg集|"
    r"雑誌掲載|杂志刊载|杂志连载|雑誌連載|単行本|单行本|"
    r"无修正|無修正|无修|無修|无码|無碼|无圣光|無聖光|去码|去碼|去圣光|去聖光|去白光|去黑条|去黑條|步兵|"
    r"有修正|修正版|修正済|修正|有修|有码|有碼|骑兵|騎兵|白光|圣光|聖光|"
    r"中国翻訳|中国翻译|中國翻譯|中国语|中國語|中文|汉化|漢化|翻译|翻譯|译本|譯本|字幕|"
    r"繁中|简中|簡中|繁体|繁體|简体|簡體|个人汉化|個人漢化|个人翻译|個人翻譯|"
    r"机翻|機翻|机译|機譯|ai翻译|ai翻譯|gpt翻译|gpt翻譯|嵌字|重嵌|精嵌|改嵌|修嵌|"
    r"重翻|重译|重譯|精校|润色|潤色|校对|校對|修图|修圖|扫图|掃圖|自扫|自掃|"
    r"中字|中文字幕|官中|官方中文|台版|港版|华语|華語|国语|國語|汉语|漢語|"
    r"生肉|日文|日语|日語|日本語|日版|英訳|英译|英譯|英文|英语|英語|韩文|韓文|韩语|韓語|한국어|"
    r"dl版|デジタル|digital|web版?|完整版|完全版|高画质|高畫質|高清|再版|全彩|彩版|"
    r"试看|試看|预览|預覽|残缺|殘缺|无水印|無水印|无删减|無刪減|无字|無字|textless|连载|連載|ongoing|1080p|4k|"
    r"\b(?:chinese|japanese|jpn|english|eng|korean|kor|raw|cht|chs|mtl|uncensored|decensored|censored|dl|web|sample|preview)\b|"
    r"(?:汉化|漢化|翻译|翻譯|嵌字|制作|製作|字幕)[组組社]|"
    r"(?:漢化|汉化)$"
    r")",
    re.IGNORECASE,
)

# 标题末尾无括号裸露版本/发行后缀词
_TRAILING_VERSION_RE = re.compile(
    r"(?:[\s\-_/+]+(?:"
    r"无修正|無修正|无修|無修|无码|無碼|无圣光|無聖光|去码|去碼|去圣光|去聖光|去白光|去黑条|去黑條|"
    r"步兵|骑兵|騎兵|有修正|修正済|修正版|修正|有修|有码|有碼|"
    r"中国翻訳|中国翻译|中國翻譯|英訳|英译|英譯|日本語|中文版?|漢化版?|汉化版?|漢化|汉化|"
    r"个人翻译|個人翻譯|个人汉化|個人漢化|機翻|机翻|ai翻译|ai翻譯|嵌字|重嵌版?|精嵌|官中|中字|"
    r"生肉|日文版?|日版|英文版?|韩文版?|"
    r"dl版|デジタル|digital|web版?|雑誌掲載|杂志刊载|完整版|完全版|高画质|高畫質|高清版?|"
    r"无水印|無水印|试看版?|試看版?|预览版?|預覽版?|残缺版?|殘缺版?|"
    r"uncensored|decensored|censored|chinese|english|japanese|korean|raw|sample|preview|"
    r"[^\s\-_/+\[\]()（）]*(?:字幕|汉化|漢化|翻译|翻譯)[组組社]"
    r"))+$",
    re.IGNORECASE,
)

# 支持单层嵌套括号（如 [社团 (作者)]）
_LEADING_BRACKET_RE = re.compile(
    r"^\s*(?:"
    r"\[(?:[^\[\]]|\([^()]*\))*\]"
    r"|【(?:[^【】]|（[^（）]*）)*】"
    r"|\((?:[^()]|\[[^\[\]]*\])*\)"
    r"|（(?:[^（）]|【[^【】]*】)*）"
    r"|\{[^{}]*\}"
    r")\s*"
)
_BRACKET_TOKEN_RE = re.compile(r"(\[[^\[\]]*\]|【[^【】]*】|\([^()]*\)|（[^（）]*）|\{[^{}]*\})")
_EDGE_NOISE_RE = re.compile(r"^[\s\-_~～·・•|/\\:+]+|[\s\-_~～·・•|/\\:+]+$")
_MULTI_SPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class TranslatedTitleResult:
    """标题翻译与原名标签提取结果。"""

    title: str
    jp_tag: str
    translated: bool
    from_cache: bool


def _clean_single_line(text: Any) -> str:
    s = unicodedata.normalize("NFKC", str(text or ""))
    return _MULTI_SPACE_RE.sub(" ", s).strip()


def contains_japanese(text: str) -> bool:
    """判断文本是否包含日文假名或日文独有汉字特征。"""
    s = str(text or "")
    if not s:
        return False
    return bool(_JAPANESE_RE.search(s))


def _is_meta_bracket_inner(inner: str) -> bool:
    s = inner.strip()
    if not s:
        return True
    if _PART_MARKER_RE.match(s):
        return False
    if _EVENT_OR_DATE_RE.match(s) or _PAGE_COUNT_RE.match(s) or _META_BRACKET_KW_RE.search(s):
        return True
    return False


def strip_doujin_title_affixes(raw_title: str) -> str:
    """确定性剥离标题常见漫展/社团作者/汉化组/修正/版式前后缀，保留核心标题与分卷副标题。"""
    original = _clean_single_line(raw_title)
    if not original:
        return ""

    # 1. 先剥离前置括号块（社团/作者/活动号/出版分类等），若会洗空则保留回退
    without_leading = original
    while True:
        m = _LEADING_BRACKET_RE.match(without_leading)
        if not m:
            break
        inner = m.group(0).strip()[1:-1].strip()
        if _PART_MARKER_RE.match(inner):
            break
        candidate = without_leading[m.end() :]
        if not candidate.strip():
            break
        without_leading = candidate

    text = without_leading if without_leading.strip() else original

    # 2. 剥离中后部命中元信息特征的括号块，严格保留分卷/分篇/副标题括号
    def _replace_bracket(match: re.Match[str]) -> str:
        token = match.group(0)
        inner = token[1:-1].strip()
        return " " if _is_meta_bracket_inner(inner) else token

    text = _BRACKET_TOKEN_RE.sub(_replace_bracket, text)
    text = _MULTI_SPACE_RE.sub(" ", text).strip()

    # 3. 剥离末尾裸露的版本/语言/汉化组后缀词
    text = _TRAILING_VERSION_RE.sub("", text).strip()
    text = _EDGE_NOISE_RE.sub("", text).strip()
    text = _MULTI_SPACE_RE.sub(" ", text).strip()

    # 4. 防洗空保底：清洗结果为空时退回原规范化字符串
    return text or original


def _clean_llm_override(llm_cfg: LlmConfig | dict[str, Any] | None) -> LlmConfig | dict[str, Any] | None:
    """过滤字典中的空字符串与 None 字段，确保留空项回退至 plugins_global.llm。"""
    if llm_cfg is None or isinstance(llm_cfg, LlmConfig):
        return llm_cfg
    if not isinstance(llm_cfg, dict):
        return None
    cleaned: dict[str, Any] = {}
    for k, v in llm_cfg.items():
        if v is None:
            continue
        if isinstance(v, str) and not v.strip():
            continue
        cleaned[k] = v
    return cleaned or None


def _build_cache_key(model: str, raw_title: str) -> str:
    payload = f"{PROMPT_VERSION}|{str(model or '').strip()}|{str(raw_title or '').strip()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _load_cache_entries(cache_path: str) -> dict[str, dict[str, Any]]:
    if not cache_path or not os.path.isfile(cache_path):
        return {}
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as exc:
        _LOG.warning("标题翻译缓存文件已损坏，将自动重建: %s", exc)
        return {}
    if not isinstance(raw, dict):
        _LOG.warning("标题翻译缓存格式异常，将自动重建")
        return {}
    raw_entries = raw.get("entries")
    if not isinstance(raw_entries, dict):
        _LOG.warning("标题翻译缓存缺少 entries 字典，将自动重建")
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in raw_entries.items():
        if isinstance(k, str) and isinstance(v, dict):
            out[k] = v
    return out


def _read_cache_entry(cache_path: str | None, key: str) -> dict[str, Any] | None:
    if not cache_path:
        return None
    with _CACHE_LOCK:
        entries = _load_cache_entries(cache_path)
        item = entries.get(key)
        return dict(item) if isinstance(item, dict) else None


def _write_cache_entry(
    cache_path: str | None,
    key: str,
    *,
    zh_title: str,
    original_jp_title: str,
    max_entries: int = DEFAULT_CACHE_MAX_ENTRIES,
) -> None:
    if not cache_path:
        return
    limit = max(1, int(max_entries or DEFAULT_CACHE_MAX_ENTRIES))
    now_ts = time.time()
    with _CACHE_LOCK:
        entries = _load_cache_entries(cache_path)
        entries.pop(key, None)
        entries[key] = {
            "zh_title": zh_title,
            "original_jp_title": original_jp_title,
            "updated_at": now_ts,
        }
        if len(entries) > limit:
            ordered = sorted(
                entries.items(),
                key=lambda kv: float(kv[1].get("updated_at") or 0.0),
            )
            entries = dict(ordered[-limit:])

        parent = os.path.dirname(os.path.abspath(cache_path))
        os.makedirs(parent, exist_ok=True)
        tmp_path = f"{cache_path}.tmp.{os.getpid()}.{threading.get_ident()}"
        payload = {"version": PROMPT_VERSION, "entries": entries}
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, cache_path)
        except Exception as exc:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            _LOG.warning("写入标题翻译缓存失败: %s", exc)


def _build_fallback_result(raw_title: str, fallback_title: str, rule_jp_tag: str) -> TranslatedTitleResult:
    fb_title = _clean_single_line(fallback_title) or raw_title
    jp_tag = rule_jp_tag if contains_japanese(rule_jp_tag) else ""
    return TranslatedTitleResult(
        title=fb_title,
        jp_tag=jp_tag,
        translated=False,
        from_cache=False,
    )


async def translate_and_extract_title(
    raw_title: str,
    llm_cfg: LlmConfig | dict[str, Any] | None,
    *,
    cache_path: str | None = None,
    fallback_title: str = "",
    client: AsyncLlmClient | None = None,
    settings: dict[str, Any] | None = None,
    max_cache_entries: int = DEFAULT_CACHE_MAX_ENTRIES,
) -> TranslatedTitleResult:
    """调用语言模型将标题译为简体中文并提取干净日文原名标签，失败时自动降级不抛出异常。"""
    clean_raw = _clean_single_line(raw_title)
    clean_fallback = _clean_single_line(fallback_title)
    if not clean_raw:
        return TranslatedTitleResult(
            title=clean_fallback,
            jp_tag="",
            translated=False,
            from_cache=False,
        )

    rule_jp_tag = strip_doujin_title_affixes(clean_raw)
    secrets: tuple[str, ...] = ()

    try:
        if client is not None:
            cfg_obj = getattr(client, "config", None)
            model_name = str(getattr(cfg_obj, "model", "") or "custom").strip() or "custom"
            api_key = str(getattr(cfg_obj, "api_key", "") or "").strip()
            secrets = (api_key,) if api_key else ()
            timeout_sec = float(getattr(cfg_obj, "timeout_sec", DEFAULT_TITLE_TIMEOUT_SEC) or DEFAULT_TITLE_TIMEOUT_SEC)
        else:
            resolved = resolve_llm_config(_clean_llm_override(llm_cfg), settings=settings)
            model_name = resolved.model
            secrets = (resolved.api_key,) if resolved.api_key else ()
            timeout_sec = min(float(resolved.timeout_sec or DEFAULT_TITLE_TIMEOUT_SEC), 60.0)
    except LlmConfigError as exc:
        _LOG.warning("标题翻译已降级（LLM 未配置）: %s", redact_llm_secrets(str(exc), secrets=secrets))
        return _build_fallback_result(clean_raw, clean_fallback, rule_jp_tag)

    cache_key = _build_cache_key(model_name, clean_raw)
    cached = _read_cache_entry(cache_path, cache_key)
    if cached is not None:
        cached_zh = _clean_single_line(cached.get("zh_title")) or clean_fallback or clean_raw
        cached_jp_raw = _clean_single_line(cached.get("original_jp_title"))
        cached_jp = strip_doujin_title_affixes(cached_jp_raw) if cached_jp_raw else ""
        return TranslatedTitleResult(
            title=cached_zh,
            jp_tag=cached_jp,
            translated=True,
            from_cache=True,
        )

    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": f"原标题：{clean_raw}"},
    ]

    try:
        if client is not None:
            resp = await client.chat_completion(
                messages,
                json_mode=True,
                temperature=0.1,
                timeout_sec=timeout_sec,
            )
        else:
            async with AsyncLlmClient(resolved) as owned_client:
                resp = await owned_client.chat_completion(
                    messages,
                    json_mode=True,
                    temperature=0.1,
                    timeout_sec=timeout_sec,
                )

        parsed = getattr(resp, "parsed_json", None)
        if not isinstance(parsed, dict):
            raise LlmResponseFormatError("标题翻译响应不是有效 JSON 对象")

        zh_title = _clean_single_line(parsed.get("zh_title")) or clean_fallback or clean_raw
        raw_jp = _clean_single_line(parsed.get("original_jp_title"))
        jp_tag = strip_doujin_title_affixes(raw_jp) if raw_jp else ""
        if not jp_tag and contains_japanese(rule_jp_tag):
            jp_tag = rule_jp_tag

        _write_cache_entry(
            cache_path,
            cache_key,
            zh_title=zh_title,
            original_jp_title=jp_tag,
            max_entries=max_cache_entries,
        )
        return TranslatedTitleResult(
            title=zh_title,
            jp_tag=jp_tag,
            translated=True,
            from_cache=False,
        )
    except asyncio.CancelledError:
        raise
    except (LlmClientError, asyncio.TimeoutError, OSError, ValueError, RuntimeError, TypeError) as exc:
        safe_err = redact_llm_secrets(str(exc), secrets=secrets)
        _LOG.warning("标题翻译失败已降级回退原标题: %s", safe_err)
        return _build_fallback_result(clean_raw, clean_fallback, rule_jp_tag)
