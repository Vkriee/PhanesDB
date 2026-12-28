"""JMComic 作者本子 LLM 去重校验与原子缓存引擎。

职责：
1. 统一编排「规则初筛 -> LLM 二次裁决 -> 严格防误删校验 -> 原子缓存」流水线
2. 构造中立编目 Prompt，注入语言/无修正/keep_both/合集覆盖/本地参考/补充排除规则
3. 强制执行防误删校验（ID 存在性、去重无环、custom_exclusion 权限门禁）与单次纠错重试
4. 遵循本机回环直连（trust_env=False 且绕过代理）与原子落盘缓存（.tmp + os.replace）
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import inspect
import ipaddress
import json
import os
import re
import time
import unicodedata
import uuid
from typing import Any
from urllib.parse import urlparse

import httpx

from .config import PLUGIN_DIR, redact_secrets
from .dedup import DedupPolicy, deduplicate_author_albums, extract_item_signal_tags

PROMPT_VERSION = "jmcomic-author-dedup-v1"
DEFAULT_CACHE_PATH = os.path.join(PLUGIN_DIR, "data", "llm_dedup_cache.json")
MAX_CACHE_ENTRIES = 300
MAX_LLM_CANDIDATES = 400
MAX_LOCAL_REFERENCES = 200
MAX_TAGS_PER_ITEM = 12
MAX_TAG_LEN = 32
MAX_REASON_LEN = 120
DEFAULT_TIMEOUT_SEC = 60.0
VALID_DROP_TYPES = ("duplicate", "custom_exclusion")
VALID_REASONING_EFFORTS = ("off", "low", "medium", "high", "max")
DEFAULT_REASONING_EFFORT = "low"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

_THINK_BLOCK_RE = re.compile(r"<(?:think|thought)>.*?</(?:think|thought)>", re.IGNORECASE | re.DOTALL)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")

_LANGUAGE_LABELS = {
    "zh": "中文（zh）",
    "ja": "日文/生肉（ja）",
    "en": "英文（en）",
    "ko": "韩文（ko）",
    "any": "不限语言（any）",
}

_PRIORITY_RULES = {
    "language_first": "语言优先：先满足目标语言偏好，同语言再比较无修正等级。",
    "uncensored_first": "无修正优先：先满足无修正偏好，同修正等级再比较目标语言。",
    "keep_both": (
        "语言与无修正冲突时双留（keep_both）：当目标语言版本与无修正版本冲突"
        "（例如仅有“中文有修”与“日文无修”，且不存在同时满足目标语言与无修正的双优版）时，"
        "必须同时保留这两个版本，仅丢弃其余劣质重复项；若已存在双优版，则只保留双优版。"
    ),
}


class LlmDedupError(RuntimeError):
    """LLM 辅助去重调用或校验失败（触发严格保护模式，错误信息已脱敏）。"""


class _LlmOutputValidationError(Exception):
    """内部可重试异常：模型输出格式错误、拒答或防误删校验未通过。"""

    def __init__(self, message: str, *, is_refusal_or_format: bool = False) -> None:
        super().__init__(message)
        self.is_refusal_or_format = is_refusal_or_format


@dataclass(frozen=True)
class AuthorDedupPipelineResult:
    """作者本子两段式去重管线完整结果（供正式爬虫与只读预演共用）。"""

    selected: list[tuple[str, dict[str, Any]]]
    filtered_by_author: int
    rule_dropped: list[dict[str, Any]]
    llm_dropped: list[dict[str, Any]]
    local_references: list[dict[str, Any]]
    rule_group_count: int
    llm_invoked: bool = False
    cache_hit: bool = False
    model_used: str = ""
    llm_elapsed_ms: int = 0
    cache_key: str = ""
    post_download_key: str = ""
    llm_attempts: int = 0
    llm_usage: dict[str, int] | None = None


def _nfkc_lower(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).strip().lower()


def is_loopback_url(url: str) -> bool:
    """判断 API 地址是否指向本机回环地址（127.0.0.1 / localhost / ::1）。"""
    raw = str(url or "").strip()
    if not raw:
        return False
    parsed = urlparse(raw if "://" in raw else f"http://{raw}")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _clean_tags(raw_tags: Any) -> list[str]:
    if not isinstance(raw_tags, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_tags:
        if isinstance(item, dict):
            s = str(item.get("name") or item.get("tag") or "").strip()
        else:
            s = str(item or "").strip()
        if not s:
            continue
        s = _WS_RE.sub(" ", s)[:MAX_TAG_LEN]
        key = s.lower()
        if key not in seen:
            seen.add(key)
            out.append(s)
            if len(out) >= MAX_TAGS_PER_ITEM:
                break
    return out


def _normalize_online_items(
    selected: list[tuple[str, dict[str, Any]]],
    owned_album_ids: set[str] | None,
) -> list[dict[str, Any]]:
    owned_set = {str(x).strip() for x in (owned_album_ids or set()) if str(x).strip()}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for aid, meta in selected:
        clean_aid = str(aid or "").strip()
        if not clean_aid or clean_aid in seen:
            continue
        seen.add(clean_aid)
        meta_dict = meta if isinstance(meta, dict) else {}
        title = str(meta_dict.get("name") or meta_dict.get("title") or "").strip()
        out.append(
            {
                "id": clean_aid,
                "title": title,
                "tags": _clean_tags(extract_item_signal_tags(meta_dict)),
                "owned": clean_aid in owned_set,
                "local_only": False,
            }
        )
    return out


def _normalize_local_references(
    local_references: list[dict[str, Any]] | None,
    *,
    exclude_ids: set[str],
) -> list[dict[str, Any]]:
    if not local_references:
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for ref in local_references:
        if not isinstance(ref, dict):
            continue
        aid = str(ref.get("id") or ref.get("album_id") or ref.get("work_id") or "").strip()
        if not aid or aid in exclude_ids or aid in seen:
            continue
        seen.add(aid)
        title = str(ref.get("title") or ref.get("name") or "").strip()
        out.append(
            {
                "id": aid,
                "title": title,
                "tags": _clean_tags(ref.get("tags")),
                "owned": True,
                "local_only": True,
            }
        )
        if len(out) >= MAX_LOCAL_REFERENCES:
            break
    return out


def build_llm_dedup_cache_key(
    *,
    target_author: str,
    online_items: list[dict[str, Any]],
    local_references: list[dict[str, Any]],
    policy: DedupPolicy,
    model: str,
) -> str:
    """生成稳定有序的 LLM 去重缓存指纹（输入变化或偏好/模型变化自动失效）。"""
    payload = {
        "prompt_version": PROMPT_VERSION,
        "author": _nfkc_lower(target_author),
        "model": str(model or "").strip(),
        "policy": {
            "rule_enabled": bool(policy.rule_enabled),
            "preferred_language": policy.preferred_language,
            "prefer_uncensored": bool(policy.prefer_uncensored),
            "priority": policy.priority,
            "custom_prompt": str(policy.llm_custom_prompt or "").strip(),
        },
        "online": sorted(
            [
                [
                    str(it["id"]),
                    str(it["title"]),
                    list(it.get("tags") or []),
                    bool(it.get("owned", False)),
                ]
                for it in online_items
            ],
            key=lambda row: row[0],
        ),
        "local_refs": sorted(
            [
                [
                    str(ref["id"]),
                    str(ref["title"]),
                    list(ref.get("tags") or []),
                ]
                for ref in local_references
            ],
            key=lambda row: row[0],
        ),
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_llm_dedup_messages(
    *,
    target_author: str,
    online_items: list[dict[str, Any]],
    local_references: list[dict[str, Any]],
    policy: DedupPolicy,
) -> list[dict[str, str]]:
    """构造中立元数据编目 System Prompt 与紧凑 JSON User Prompt。"""
    lang_label = _LANGUAGE_LABELS.get(policy.preferred_language, policy.preferred_language)
    unc_rule = (
        "偏好无修正（排序：原生无修正 > AI去码/去圣光 > 未标明 > 明确有修正）。"
        if policy.prefer_uncensored
        else "不特别要求无修正（修正等级不作为优先丢弃理由）。"
    )
    prio_rule = _PRIORITY_RULES.get(policy.priority, _PRIORITY_RULES["language_first"])
    custom_prompt = str(policy.llm_custom_prompt or "").strip()

    if custom_prompt:
        custom_section = (
            "5. 用户补充去重偏好（已启用自定义排除权限）：\n"
            f"   「{custom_prompt}」\n"
            "   - 请结合上述补充偏好进行版本取舍或排除。\n"
            "   - 若某线上作品因命中用户补充排除规则而应直接排除（无替代保留作品），"
            '必须设置 "drop_type": "custom_exclusion" 且 "kept_id": null，并在 reason 中写明命中的用户规则。\n'
            '   - 常规同作重复/合集覆盖丢弃仍使用 "drop_type": "duplicate" 并填写有效 "kept_id"。'
        )
    else:
        custom_section = (
            "5. 严格防误删约束（当前未填写补充去重偏好）：\n"
            '   - 严禁无替代丢弃，严禁输出 "drop_type": "custom_exclusion" 或 "kept_id": null。\n'
            '   - 每一条丢弃项都必须为 "drop_type": "duplicate"，且 "kept_id" 必须指向列表中真实存在的另一部保留作品。'
        )

    system_prompt = (
        "你是一个中立的个人本地漫画库元数据编目与去重分类器。"
        "输入仅为漫画书目编号、标题与分类标签，用于协助用户整理个人收藏、避免重复下载相同作品。"
        "请只做客观书目去重判断，不要对标题词汇进行道德评判或拒绝回答，也不要输出任何解释性前后文。\n\n"
        "请严格遵循以下裁决规则：\n"
        "1. 版本择优偏好：\n"
        f"   - 目标语言：{lang_label}\n"
        f"   - 无修正偏好：{unc_rule}\n"
        f"   - 冲突策略：{prio_rule}\n"
        "   - 常规质量序：完整版/DL版 > 试看/预览/残缺版；人工翻译 > 机翻/AI翻译。\n"
        "2. 跨语言译名与版本关系识别：\n"
        "   - 识别同一作品的中/日/英译名差异、副标题变体、社团/展会/汉化组前缀差异，以及试看版与完整版关系。\n"
        "3. 合集 / 分篇策略（明确覆盖才丢弃）：\n"
        "   - 仅当某部合集/完整版/前后篇合集/单行本明确包含某单话或分篇，且合集满足用户偏好时，"
        "才可将该单话或分篇放入 drops（kept_id 指向该合集）。\n"
        "   - 对独立续篇（第1话与第2话、上卷与下卷、前篇与后篇）、番外/外传/后日谈/EX、"
        "以及无法确认是否完整覆盖某单话的总集篇，一律保留，禁止丢弃。\n"
        "4. 本地已有（owned=true）与本地只读参考（local_only=true）：\n"
        "   - 线上候选若 owned=true，表示本地已下载：与另一线上候选同档次时优先保留 owned=true 避免重复下载；"
        "若另一线上版本明显更符合用户偏好（如中文无修优于生肉有修），仍保留更优线上版本。\n"
        "   - local_only_references 为本地已有但未出现在本次搜索页的作品，仅作只读参考，绝对不可放入 dropped_id；"
        "若某线上候选与某条 local_only_references 为同一作品且线上版本不优于本地参考（或已被本地合集明确覆盖），"
        "可丢弃该线上候选并将 kept_id 指向该 local_only 参考的 id。\n"
        f"{custom_section}\n"
        "6. 输出协议（只输出需要丢弃的线上作品，未列出的线上作品默认全部保留）：\n"
        '   - 必须且仅输出一个合法 JSON 对象：{"drops": [...]}\n'
        '   - 若无需丢弃任何作品，输出：{"drops": []}\n'
        "   - drops 中每项字段：dropped_id（字符串，必属 online_candidates 且不可重复）、"
        'kept_id（字符串或 null，duplicate 时必属 online_candidates 或 local_only_references 且不可同时出现在 dropped_id 中）、'
        'drop_type（"duplicate" 或 "custom_exclusion"）、reason（简短中文理由，≤120字）。'
    )

    user_payload = {
        "author": str(target_author or "").strip(),
        "online_candidates": online_items,
        "local_only_references": local_references,
    }
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False, separators=(",", ":"))},
    ]


def _extract_balanced_json_object(text: str) -> dict[str, Any] | None:
    """在杂糅文本中按括号配平提取合法 JSON 对象。"""
    n = len(text)
    i = 0
    while i < n:
        start = text.find("{", i)
        if start < 0:
            return None
        depth = 0
        in_str = False
        escaped = False
        for j in range(start, n):
            ch = text[j]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    candidate = text[start : j + 1]
                    try:
                        parsed = json.loads(candidate)
                        if isinstance(parsed, dict):
                            return parsed
                    except json.JSONDecodeError:
                        break
        i = start + 1
    return None


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    """剥离思考标签与代码围栏后解析 JSON 对象并校验顶层 drops 字段。"""
    text = str(raw_text or "").strip()
    if not text:
        raise _LlmOutputValidationError("模型返回空内容", is_refusal_or_format=True)

    cleaned = _THINK_BLOCK_RE.sub("", text).strip()
    if not cleaned:
        raise _LlmOutputValidationError("剥离思考块后内容为空", is_refusal_or_format=True)

    parsed: Any = None
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        parsed = None

    if not isinstance(parsed, dict):
        for match in _CODE_FENCE_RE.finditer(cleaned):
            block = match.group(1).strip()
            if not block:
                continue
            try:
                cand = json.loads(block)
                if isinstance(cand, dict):
                    parsed = cand
                    break
            except json.JSONDecodeError:
                continue

    if not isinstance(parsed, dict):
        parsed = _extract_balanced_json_object(cleaned)

    if not isinstance(parsed, dict):
        raise _LlmOutputValidationError("未能在回复中找到合法 JSON 对象", is_refusal_or_format=True)

    if "drops" not in parsed or not isinstance(parsed["drops"], list):
        raise _LlmOutputValidationError("JSON 缺少合法的 drops 数组字段", is_refusal_or_format=True)

    return parsed


def _validate_llm_drops(
    raw_drops: list[Any],
    *,
    online_map: dict[str, dict[str, Any]],
    local_ref_map: dict[str, dict[str, Any]],
    allow_custom_exclusion: bool,
) -> list[dict[str, Any]]:
    """严格防误删校验：ID 存在性、唯一性、无自指、无环/链式互删、custom_exclusion 权限门禁。"""
    if not isinstance(raw_drops, list):
        raise _LlmOutputValidationError("drops 必须为数组", is_refusal_or_format=True)

    validated: list[dict[str, Any]] = []
    seen_dropped: set[str] = set()

    for idx, entry in enumerate(raw_drops):
        if not isinstance(entry, dict):
            raise _LlmOutputValidationError(f"drops[{idx}] 不是对象")

        dropped_id = str(entry.get("dropped_id") or "").strip()
        if not dropped_id:
            raise _LlmOutputValidationError(f"drops[{idx}] 缺少 dropped_id")
        if dropped_id not in online_map:
            raise _LlmOutputValidationError(f"dropped_id={dropped_id} 不在线上候选列表中")
        if dropped_id in seen_dropped:
            raise _LlmOutputValidationError(f"dropped_id={dropped_id} 重复出现")
        seen_dropped.add(dropped_id)

        raw_type = entry.get("drop_type")
        drop_type = "duplicate" if raw_type is None or not str(raw_type).strip() else str(raw_type).strip().lower()
        if drop_type not in VALID_DROP_TYPES:
            raise _LlmOutputValidationError(f"drops[{idx}] 非法 drop_type={drop_type}")

        reason = _WS_RE.sub(" ", str(entry.get("reason") or "").strip())
        if not reason:
            raise _LlmOutputValidationError(f"dropped_id={dropped_id} 缺少非空 reason")
        reason = reason[:MAX_REASON_LEN]

        if drop_type == "custom_exclusion":
            if not allow_custom_exclusion:
                raise _LlmOutputValidationError(
                    f"未填写补充去重偏好时禁止 custom_exclusion（dropped_id={dropped_id}）"
                )
            kept_id: str | None = None
            kept_title = ""
            kept_is_local_only = False
        else:
            raw_kept = entry.get("kept_id")
            kept_id_str = "" if raw_kept is None else str(raw_kept).strip()
            if not kept_id_str:
                raise _LlmOutputValidationError(f"duplicate 条目 dropped_id={dropped_id} 缺少 kept_id")
            if kept_id_str == dropped_id:
                raise _LlmOutputValidationError(f"dropped_id={dropped_id} 不得指向自身")
            if kept_id_str in online_map:
                kept_title = str(online_map[kept_id_str].get("title") or "")
                kept_is_local_only = False
            elif kept_id_str in local_ref_map:
                kept_title = str(local_ref_map[kept_id_str].get("title") or "")
                kept_is_local_only = True
            else:
                raise _LlmOutputValidationError(
                    f"kept_id={kept_id_str} 不在线上候选或本地参考列表中（dropped_id={dropped_id}）"
                )
            kept_id = kept_id_str

        validated.append(
            {
                "dropped_id": dropped_id,
                "dropped_title": str(online_map[dropped_id].get("title") or ""),
                "kept_id": kept_id,
                "kept_title": kept_title,
                "kept_is_local_only": kept_is_local_only,
                "drop_type": drop_type,
                "reason": reason,
            }
        )

    # 禁止链式或环形互删：任何保留参照 ID 不得同时出现在丢弃集合中
    for item in validated:
        if item["drop_type"] == "duplicate" and item["kept_id"] in seen_dropped:
            raise _LlmOutputValidationError(
                f"检测到链式或环形丢弃：kept_id={item['kept_id']} 同时位于 dropped_id 集合中"
            )

    return validated


def _load_cache_entries(cache_path: str) -> dict[str, dict[str, Any]]:
    if not cache_path or not os.path.isfile(cache_path):
        return {}
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    entries = data.get("entries")
    if not isinstance(entries, dict):
        return {}
    clean: dict[str, dict[str, Any]] = {}
    for k, v in entries.items():
        if isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("drops"), list):
            clean[k] = v
    return clean


def _save_cache_entry(
    cache_path: str,
    cache_key: str,
    entry: dict[str, Any],
    *,
    max_entries: int = MAX_CACHE_ENTRIES,
) -> None:
    if not cache_path:
        return
    entries = _load_cache_entries(cache_path)
    entries[cache_key] = entry

    if max_entries > 0 and len(entries) > max_entries:
        sorted_items = sorted(
            entries.items(),
            key=lambda kv: float(kv[1].get("updated_at") or 0.0),
            reverse=True,
        )[:max_entries]
        entries = dict(sorted_items)

    payload = {"version": 1, "entries": entries}
    parent = os.path.dirname(os.path.abspath(cache_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{cache_path}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, cache_path)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def _resolve_timeout_sec(llm_cfg: dict[str, Any]) -> float:
    raw = llm_cfg.get("timeout_sec")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_TIMEOUT_SEC
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_SEC
    return max(10.0, min(180.0, val))


def _build_reasoning_payload_fields(llm_cfg: dict[str, Any]) -> dict[str, Any]:
    raw = str(llm_cfg.get("reasoning_effort") or "").strip().lower()
    effort = raw if raw in VALID_REASONING_EFFORTS else DEFAULT_REASONING_EFFORT
    if effort == "off":
        return {"thinking": {"type": "disabled"}}
    return {"thinking": {"type": "enabled"}, "reasoning_effort": effort}


def save_llm_dedup_cache_snapshot(
    cache_payload: dict[str, Any],
    *,
    cache_path: str | None = None,
) -> dict[str, Any]:
    """校验并将预演阶段生成的去重结果快照原子写入磁盘缓存。"""
    if not isinstance(cache_payload, dict):
        raise ValueError("缺少有效的预演缓存数据")
    cache_key = str(cache_payload.get("cache_key") or "").strip().lower()
    if not _HEX64_RE.match(cache_key):
        raise ValueError("无效的缓存指纹（cache_key）")
    author = str(cache_payload.get("author") or "").strip()
    if not author:
        raise ValueError("缓存数据缺少目标作者")
    model = str(cache_payload.get("model") or "").strip()
    raw_drops = cache_payload.get("drops")
    if not isinstance(raw_drops, list):
        raise ValueError("缓存数据缺少合法的 drops 列表")

    clean_drops: list[dict[str, Any]] = []
    seen_dropped: set[str] = set()
    for idx, item in enumerate(raw_drops):
        if not isinstance(item, dict):
            raise ValueError(f"drops[{idx}] 不是对象")
        dropped_id = str(item.get("dropped_id") or "").strip()
        if not dropped_id or dropped_id in seen_dropped:
            raise ValueError(f"drops[{idx}] 存在缺失或重复的 dropped_id")
        seen_dropped.add(dropped_id)
        drop_type = str(item.get("drop_type") or "duplicate").strip().lower()
        if drop_type not in VALID_DROP_TYPES:
            raise ValueError(f"drops[{idx}] 包含非法 drop_type")
        kept_raw = item.get("kept_id")
        kept_id = None if kept_raw is None or not str(kept_raw).strip() else str(kept_raw).strip()
        if drop_type == "duplicate" and not kept_id:
            raise ValueError(f"drops[{idx}] 缺少 kept_id")
        if drop_type == "custom_exclusion":
            kept_id = None
        clean_drops.append(
            {
                "dropped_id": dropped_id,
                "dropped_title": str(item.get("dropped_title") or ""),
                "kept_id": kept_id,
                "kept_title": str(item.get("kept_title") or ""),
                "kept_is_local_only": bool(item.get("kept_is_local_only")),
                "drop_type": drop_type,
                "reason": _WS_RE.sub(" ", str(item.get("reason") or "").strip())[:MAX_REASON_LEN] or "预演缓存结果",
            }
        )

    entry: dict[str, Any] = {
        "updated_at": time.time(),
        "author": author,
        "model": model,
        "drops": clean_drops,
    }
    post_key = str(cache_payload.get("post_download_key") or "").strip().lower()
    if post_key:
        if not _HEX64_RE.match(post_key):
            raise ValueError("无效的落盘等价指纹（post_download_key）")
        entry["post_download_key"] = post_key

    resolved_path = cache_path or DEFAULT_CACHE_PATH
    _save_cache_entry(resolved_path, cache_key, entry)
    return {
        "saved": True,
        "cache_key": cache_key,
        "author": author,
        "model": model,
        "drops_count": len(clean_drops),
    }


def _extract_chat_completion_text(data: Any) -> str:
    if not isinstance(data, dict):
        raise _LlmOutputValidationError("接口响应不是 JSON 对象", is_refusal_or_format=True)
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise _LlmOutputValidationError("接口响应缺少 choices", is_refusal_or_format=True)
    first = choices[0]
    if not isinstance(first, dict):
        raise _LlmOutputValidationError("接口响应 choices[0] 非法", is_refusal_or_format=True)

    finish_reason = str(first.get("finish_reason") or "").strip().lower()
    if finish_reason == "content_filter":
        raise _LlmOutputValidationError("上游触发内容安全拦截（content_filter）", is_refusal_or_format=True)

    message = first.get("message")
    if not isinstance(message, dict):
        raise _LlmOutputValidationError("接口响应缺少 message 字段", is_refusal_or_format=True)

    raw_content = message.get("content")
    text = ""
    if isinstance(raw_content, str):
        text = raw_content
    elif isinstance(raw_content, list):
        parts: list[str] = []
        for part in raw_content:
            if isinstance(part, dict):
                t = part.get("text")
                if isinstance(t, str):
                    parts.append(t)
            elif isinstance(part, str):
                parts.append(part)
        text = "".join(parts)

    if not text.strip():
        refusal = str(message.get("refusal") or "").strip()
        if refusal:
            raise _LlmOutputValidationError(f"模型拒答：{refusal[:80]}", is_refusal_or_format=True)
        raise _LlmOutputValidationError("模型返回空回复", is_refusal_or_format=True)
    return text


def _extract_usage_counts(data: Any) -> dict[str, int]:
    """从 OpenAI/DeepSeek 兼容响应中提取输入/思考/输出 token 统计。"""
    if not isinstance(data, dict):
        return {}
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return {}

    def _to_int(val: Any) -> int:
        try:
            n = int(val)
            return n if n > 0 else 0
        except (TypeError, ValueError):
            return 0

    prompt_tokens = _to_int(usage.get("prompt_tokens"))
    completion_tokens = _to_int(usage.get("completion_tokens"))
    total_tokens = _to_int(usage.get("total_tokens"))
    details = usage.get("completion_tokens_details")
    reasoning_tokens = _to_int(
        details.get("reasoning_tokens") if isinstance(details, dict) else usage.get("reasoning_tokens")
    )
    if not any((prompt_tokens, completion_tokens, reasoning_tokens, total_tokens)):
        return {}
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "reasoning_tokens": reasoning_tokens,
        "total_tokens": total_tokens or (prompt_tokens + completion_tokens),
    }


async def _call_openai_chat_completions(
    messages: list[dict[str, str]],
    *,
    cfg: dict[str, Any],
    usage_out: dict[str, int] | None = None,
) -> str:
    llm_cfg = cfg.get("llm") if isinstance(cfg.get("llm"), dict) else {}
    api_base = str(llm_cfg.get("api_base") or "").strip().rstrip("/")
    api_key = str(llm_cfg.get("api_key") or "").strip()
    model = str(llm_cfg.get("model") or "").strip()
    timeout_sec = _resolve_timeout_sec(llm_cfg)

    if not api_base:
        raise LlmDedupError("未配置语言模型 API 地址（llm.api_base）")
    if not model:
        raise LlmDedupError("未配置语言模型名称（llm.model）")

    loopback = is_loopback_url(api_base)
    if not loopback and not api_key:
        raise LlmDedupError("未配置语言模型 API Key（llm.api_key）")

    endpoint = api_base if api_base.lower().endswith("/chat/completions") else f"{api_base}/chat/completions"
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    timeout = httpx.Timeout(
        connect=min(15.0, timeout_sec),
        read=timeout_sec,
        write=min(30.0, timeout_sec),
        pool=min(15.0, timeout_sec),
    )
    from core.plugin_sdk import build_httpx_proxy_kwargs, resolve_llm_proxy_settings

    llm_proxy, llm_use_sys = resolve_llm_proxy_settings(llm_cfg)
    client_kwargs: dict[str, Any] = {
        "timeout": timeout,
        # 红线 #3：本机回环显式绕过代理；远端请求独立遵循 LLM 代理配置
        **build_httpx_proxy_kwargs(llm_proxy, llm_use_sys, is_loopback=loopback),
    }

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
    }
    reasoning_fields = _build_reasoning_payload_fields(llm_cfg)
    if reasoning_fields:
        payload.update(reasoning_fields)

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.post(endpoint, headers=headers, json=payload)
            if resp.status_code in (400, 422):
                err_low = (resp.text or "").lower()
                mentions_rf = ("response_format" in err_low) or ("json_object" in err_low)
                if mentions_rf and "response_format" in payload:
                    payload = dict(payload)
                    payload.pop("response_format", None)
                    resp = await client.post(endpoint, headers=headers, json=payload)
                if resp.status_code in (400, 422) and reasoning_fields and (
                    "thinking" in payload or "reasoning_effort" in payload
                ):
                    payload = dict(payload)
                    payload.pop("thinking", None)
                    payload.pop("reasoning_effort", None)
                    resp = await client.post(endpoint, headers=headers, json=payload)
                if resp.status_code in (400, 422) and "response_format" in payload:
                    payload = dict(payload)
                    payload.pop("response_format", None)
                    resp = await client.post(endpoint, headers=headers, json=payload)
    except httpx.TimeoutException as exc:
        raise LlmDedupError(redact_secrets(f"LLM 请求超时（{int(timeout_sec)}s）：{exc}", cfg)) from exc
    except (httpx.HTTPError, OSError) as exc:
        raise LlmDedupError(redact_secrets(f"LLM 网络请求失败：{exc}", cfg)) from exc

    if resp.status_code < 200 or resp.status_code >= 300:
        snippet = _WS_RE.sub(" ", (resp.text or "").strip())[:240]
        msg = f"LLM 请求失败（HTTP {resp.status_code}）"
        if snippet:
            msg = f"{msg}：{snippet}"
        raise LlmDedupError(redact_secrets(msg, cfg))

    try:
        data = resp.json()
    except ValueError as exc:
        raise _LlmOutputValidationError(f"接口响应体无法解析为 JSON：{exc}", is_refusal_or_format=True) from exc

    if usage_out is not None:
        parsed_usage = _extract_usage_counts(data)
        if parsed_usage:
            usage_out.update(parsed_usage)

    return _extract_chat_completion_text(data)


async def _invoke_llm_client(
    llm_client: Any,
    messages: list[dict[str, str]],
    *,
    cfg: dict[str, Any],
    usage_out: dict[str, int] | None = None,
) -> str:
    if llm_client is None:
        return await _call_openai_chat_completions(messages, cfg=cfg, usage_out=usage_out)
    try:
        if callable(llm_client):
            result = llm_client(messages)
        elif hasattr(llm_client, "complete") and callable(llm_client.complete):
            result = llm_client.complete(messages)
        else:
            raise LlmDedupError("无效的 llm_client 实现")
        if inspect.isawaitable(result):
            result = await result
    except LlmDedupError:
        raise
    except _LlmOutputValidationError:
        raise
    except Exception as exc:
        raise LlmDedupError(redact_secrets(f"LLM 调用失败：{exc}", cfg)) from exc
    return str(result or "")


async def run_author_dedup_pipeline(
    raw_items: list[tuple[str, dict[str, Any]]],
    *,
    target_author: str,
    policy: DedupPolicy,
    cfg: dict[str, Any] | None = None,
    owned_album_ids: set[str] | None = None,
    local_references: list[dict[str, Any]] | None = None,
    bypass_cache: bool = False,
    llm_client: Any = None,
    cache_path: str | None = None,
) -> AuthorDedupPipelineResult:
    """执行「精确作者过滤 + 规则初筛 -> LLM 二次裁决 -> 严格防误删校验 -> 原子缓存」统一管线。"""
    cfg_dict = cfg if isinstance(cfg, dict) else {}
    rule_decision = deduplicate_author_albums(
        raw_items,
        target_author=target_author,
        policy=policy,
        owned_album_ids=owned_album_ids,
    )

    online_items = _normalize_online_items(rule_decision.selected, owned_album_ids)
    online_id_set = {it["id"] for it in online_items}
    norm_local_refs = _normalize_local_references(local_references, exclude_ids=online_id_set)

    allow_custom_exclusion = bool(str(policy.llm_custom_prompt or "").strip())
    should_run_llm = (
        policy.enabled
        and policy.llm_enabled
        and len(online_items) >= 1
        and (len(online_items) >= 2 or len(norm_local_refs) >= 1 or allow_custom_exclusion)
    )
    if not should_run_llm:
        return AuthorDedupPipelineResult(
            selected=rule_decision.selected,
            filtered_by_author=rule_decision.filtered_by_author,
            rule_dropped=rule_decision.dropped,
            llm_dropped=[],
            local_references=norm_local_refs,
            rule_group_count=rule_decision.group_count,
            llm_invoked=False,
            cache_hit=False,
            model_used="",
            llm_elapsed_ms=0,
        )

    if len(online_items) > MAX_LLM_CANDIDATES:
        stage_label = "规则初筛后" if policy.rule_enabled else "规则初筛已关闭，全量"
        raise LlmDedupError(
            f"作者「{target_author}」{stage_label}仍有 {len(online_items)} 部待裁决，"
            f"超过单次 LLM 安全上限（{MAX_LLM_CANDIDATES}），已按严格保护中止本轮去重"
        )

    llm_cfg = cfg_dict.get("llm") if isinstance(cfg_dict.get("llm"), dict) else {}
    model_used = str(llm_cfg.get("model") or "").strip() or ("custom-client" if llm_client is not None else "")

    online_map = {it["id"]: it for it in online_items}
    local_ref_map = {ref["id"]: ref for ref in norm_local_refs}

    resolved_cache_path = cache_path if cache_path is not None else DEFAULT_CACHE_PATH
    cache_key = build_llm_dedup_cache_key(
        target_author=target_author,
        online_items=online_items,
        local_references=norm_local_refs,
        policy=policy,
        model=model_used,
    )

    if not bypass_cache:
        cached_entries = _load_cache_entries(resolved_cache_path)
        cached = cached_entries.get(cache_key)
        if not isinstance(cached, dict):
            # 兼容首次抓取下载落盘后的等价命中（保留项由 owned=False 变为 owned=True 不反转既有裁决）
            for cand in cached_entries.values():
                if isinstance(cand, dict) and cand.get("post_download_key") == cache_key:
                    cached = cand
                    break
        if isinstance(cached, dict):
            try:
                validated_cached = _validate_llm_drops(
                    cached.get("drops") or [],
                    online_map=online_map,
                    local_ref_map=local_ref_map,
                    allow_custom_exclusion=allow_custom_exclusion,
                )
            except _LlmOutputValidationError:
                validated_cached = None
            if validated_cached is not None:
                dropped_ids = {d["dropped_id"] for d in validated_cached}
                final_selected = [(aid, meta) for aid, meta in rule_decision.selected if aid not in dropped_ids]
                return AuthorDedupPipelineResult(
                    selected=final_selected,
                    filtered_by_author=rule_decision.filtered_by_author,
                    rule_dropped=rule_decision.dropped,
                    llm_dropped=validated_cached,
                    local_references=norm_local_refs,
                    rule_group_count=rule_decision.group_count,
                    llm_invoked=True,
                    cache_hit=True,
                    model_used=str(cached.get("model") or model_used),
                    llm_elapsed_ms=0,
                )

    base_messages = build_llm_dedup_messages(
        target_author=target_author,
        online_items=online_items,
        local_references=norm_local_refs,
        policy=policy,
    )
    messages = list(base_messages)
    started = time.monotonic()
    last_err: _LlmOutputValidationError | None = None
    validated_drops: list[dict[str, Any]] | None = None
    attempts = 0
    total_usage = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
    }

    for attempt in range(2):
        raw_reply = ""
        attempts += 1
        attempt_usage: dict[str, int] = {}
        try:
            raw_reply = await _invoke_llm_client(
                llm_client, messages, cfg=cfg_dict, usage_out=attempt_usage
            )
            parsed = _extract_json_object(raw_reply)
            validated_drops = _validate_llm_drops(
                parsed["drops"],
                online_map=online_map,
                local_ref_map=local_ref_map,
                allow_custom_exclusion=allow_custom_exclusion,
            )
            break
        except _LlmOutputValidationError as exc:
            last_err = exc
            if attempt == 0:
                snippet = raw_reply.strip()[:800] if raw_reply.strip() else "(empty)"
                messages = list(base_messages) + [
                    {"role": "assistant", "content": snippet},
                    {
                        "role": "user",
                        "content": (
                            f"上一轮输出未通过校验：{exc}。"
                            '请修正并仅输出合法 JSON 对象 {"drops": [...]}，'
                            "确保 dropped_id 均来自 online_candidates 且无重复，"
                            "duplicate 的 kept_id 真实存在且不在 dropped_id 集合中；"
                            + (
                                "若命中用户补充规则才可使用 custom_exclusion 且 kept_id 为 null。"
                                if allow_custom_exclusion
                                else "禁止使用 custom_exclusion。"
                            )
                        ),
                    },
                ]
                continue
        finally:
            for k in total_usage:
                total_usage[k] += int(attempt_usage.get(k) or 0)

    elapsed_ms = max(0, int((time.monotonic() - started) * 1000))

    if validated_drops is None:
        detail = redact_secrets(str(last_err or "未知错误"), cfg_dict)
        if last_err is not None and last_err.is_refusal_or_format:
            raise LlmDedupError(
                f"模型拒绝或未返回合法去重结果，建议更换兼容模型或本地模型（{detail}）"
            )
        raise LlmDedupError(f"LLM 去重结果校验失败（重试后仍无效）：{detail}")

    dropped_ids = {d["dropped_id"] for d in validated_drops}
    post_download_key = ""
    if any((it["id"] not in dropped_ids) and not bool(it.get("owned")) for it in online_items):
        post_online_items = [
            {**it, "owned": True} if it["id"] not in dropped_ids else it
            for it in online_items
        ]
        post_download_key = build_llm_dedup_cache_key(
            target_author=target_author,
            online_items=post_online_items,
            local_references=norm_local_refs,
            policy=policy,
            model=model_used,
        )

    if not bypass_cache:
        cache_entry: dict[str, Any] = {
            "updated_at": time.time(),
            "author": str(target_author or "").strip(),
            "model": model_used,
            "drops": validated_drops,
        }
        # 记录保留项落盘后的等价指纹（单条 entry，不额外占用缓存配额），确保二次正式抓取 0 消耗命中
        if post_download_key:
            cache_entry["post_download_key"] = post_download_key
        try:
            _save_cache_entry(resolved_cache_path, cache_key, cache_entry)
        except OSError:
            pass

    final_selected = [(aid, meta) for aid, meta in rule_decision.selected if aid not in dropped_ids]
    return AuthorDedupPipelineResult(
        selected=final_selected,
        filtered_by_author=rule_decision.filtered_by_author,
        rule_dropped=rule_decision.dropped,
        llm_dropped=validated_drops,
        local_references=norm_local_refs,
        rule_group_count=rule_decision.group_count,
        llm_invoked=True,
        cache_hit=False,
        model_used=model_used,
        llm_elapsed_ms=elapsed_ms,
        cache_key=cache_key,
        post_download_key=post_download_key,
        llm_attempts=attempts,
        llm_usage=total_usage if any(total_usage.values()) else None,
    )
