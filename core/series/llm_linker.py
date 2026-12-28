# @role: 跨图集多话 LLM 关联 Prompt 编排与严格防误合校验器
"""跨图集多话 LLM 关联 Prompt 编排、严格防误合校验与单次纠错重试引擎。

安全与精度护栏：
1. 宁缺毋滥：仅合并明确属于同一部连载/本子的不同话次、前后篇、上中下卷或正篇与番外/续集；
   同作者/同角色但剧情独立的短篇一律不合并。
2. 零信任校验：严格校验 ID 归属、跨组不交叠、新建系列 ≥2 本、标题非空截断、
   负样本 `work_series_exclusions` 硬阻断、人工锁定系列 `is_locked=1` 硬阻断。
3. 纠错重试：JSON 格式错误或校验未通过时，附带简洁违规摘要自动重试 1 次；仍失败则跳过该桶。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from typing import Any

from ..llm import (
    AsyncLlmClient,
    LlmAuthError,
    LlmClientError,
    LlmConfigError,
    LlmResponseFormatError,
    redact_llm_secrets,
)
from .bucketer import CandidateBucket, ExistingSeriesSummary

MAX_SERIES_TITLE_LEN = 120
MAX_VALIDATION_RETRIES = 1

SYSTEM_PROMPT = """你是一个个人本地漫画库编目与分话整理器。
你的唯一任务是：根据输入的纯文本图集元数据，将**明确属于同一部连载/本子的不同话次**归并为多话系列，并按自然阅读顺序排列。

严格规则（宁缺毋滥）：
1. 仅当多本图集明确为同一作品的第1话/第2话/第N话、前篇/中篇/后篇、上中下卷、正篇与番外/续集时，才归入同一系列。
2. 严禁把同作者、同社团、同原作或同角色但剧情独立的短篇硬拼在一起。拿不准时一律不合并。
3. 为每个新建系列提炼去掉话次/卷次/汉化组噪声的公共系列名称（title 必填，简洁准确，不超过 120 字）。
4. 若输入包含 existing_series（已有未锁定系列），仅当新图集明确是该系列的续话或缺失话次时，才放入 append_to_series，并给出包含原成员与新成员的完整阅读顺序 ordered_work_ids。
5. 严禁把 excluded_pairs 中列出的任意一对图集放进同一个系列（它们已被用户明确拆开）。
6. 每个图集 id 最多只能出现在一个系列中；若本桶没有任何明确的多话系列，请直接返回空数组。

输出格式要求：
仅输出严格合法的 JSON 对象，不要包含多余解释文字，结构如下：
{
  "new_series": [
    {"title": "公共系列标题", "work_ids": [101, 102]}
  ],
  "append_to_series": [
    {"series_id": 5, "work_ids": [103], "ordered_work_ids": [88, 89, 103]}
  ]
}"""


class BucketValidationError(ValueError):
    """LLM 输出未通过严格防误合校验。"""

    def __init__(self, violations: list[str]) -> None:
        self.violations = list(violations)
        summary = "; ".join(self.violations[:6])
        super().__init__(f"防误合校验失败：{summary}")


@dataclass(frozen=True)
class NewSeriesDecision:
    """校验通过的新建系列决策。"""

    title: str
    work_ids: tuple[int, ...]


@dataclass(frozen=True)
class AppendSeriesDecision:
    """校验通过的追加已有未锁定系列决策。"""

    series_id: int
    work_ids: tuple[int, ...]
    ordered_work_ids: tuple[int, ...]


@dataclass(frozen=True)
class ValidatedBucketPlan:
    """单桶经严格校验后的落库计划。"""

    new_series: tuple[NewSeriesDecision, ...] = ()
    append_to_series: tuple[AppendSeriesDecision, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.new_series and not self.append_to_series


@dataclass(frozen=True)
class BucketLinkResult:
    """单桶 LLM 关联执行结果。"""

    bucket_index: int
    ok: bool
    plan: ValidatedBucketPlan = ValidatedBucketPlan()
    skipped: bool = False
    error: str = ""
    retries_used: int = 0
    model: str = ""
    elapsed_ms: int = 0


def _norm_pair(a: int, b: int) -> tuple[int, int]:
    ia, ib = int(a), int(b)
    return (ia, ib) if ia < ib else (ib, ia)


def _as_int_id(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str) and raw.strip().isdigit():
        val = int(raw.strip())
        return val if val > 0 else None
    return None


def _filter_bucket_exclusions(
    bucket: CandidateBucket,
    excluded_pairs: set[tuple[int, int]],
) -> list[list[int]]:
    if not excluded_pairs:
        return []
    relevant_ids: set[int] = {w.work_id for w in bucket.works}
    for es in bucket.existing_series:
        relevant_ids.update(es.work_ids)
    hits: list[list[int]] = []
    for a, b in excluded_pairs:
        pa, pb = _norm_pair(a, b)
        if pa in relevant_ids and pb in relevant_ids:
            hits.append([pa, pb])
    hits.sort()
    return hits[:60]


def build_bucket_messages(
    bucket: CandidateBucket,
    *,
    excluded_pairs: set[tuple[int, int]] | None = None,
) -> list[dict[str, Any]]:
    """构造单桶 LLM 请求消息列表。"""
    payload: dict[str, Any] = {
        "works": [w.to_prompt_dict() for w in bucket.works],
    }
    if bucket.existing_series:
        payload["existing_series"] = [
            es.to_prompt_dict() for es in bucket.existing_series if not es.is_locked
        ]
    local_exclusions = _filter_bucket_exclusions(bucket, excluded_pairs or set())
    if local_exclusions:
        payload["excluded_pairs"] = local_exclusions

    user_content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


def validate_linker_output(
    raw_obj: Any,
    *,
    allowed_work_ids: set[int],
    existing_series_by_id: dict[int, ExistingSeriesSummary],
    excluded_pairs: set[tuple[int, int]] | None = None,
    locked_series_ids: set[int] | None = None,
) -> ValidatedBucketPlan:
    """对 LLM 返回的 JSON 结构执行零信任防误合校验。"""
    if not isinstance(raw_obj, dict):
        raise BucketValidationError(["顶层返回必须为 JSON 对象"])

    norm_exclusions = {_norm_pair(a, b) for a, b in (excluded_pairs or set()) if a != b}
    violations: list[str] = []
    assigned_work_ids: set[int] = set()
    new_decisions: list[NewSeriesDecision] = []
    append_decisions: list[AppendSeriesDecision] = []

    raw_new = raw_obj.get("new_series")
    if raw_new is None:
        raw_new = []
    if not isinstance(raw_new, list):
        violations.append("new_series 必须为数组")
        raw_new = []

    for idx, entry in enumerate(raw_new):
        if not isinstance(entry, dict):
            violations.append(f"new_series[{idx}] 必须为对象")
            continue
        title = str(entry.get("title") or "").strip()[:MAX_SERIES_TITLE_LEN]
        if not title:
            violations.append(f"new_series[{idx}] 缺少非空 title")
            continue
        raw_wids = entry.get("work_ids")
        if not isinstance(raw_wids, list):
            violations.append(f"new_series[{idx}] work_ids 必须为数组")
            continue

        parsed_wids: list[int] = []
        local_seen: set[int] = set()
        entry_bad = False
        for rw in raw_wids:
            wid = _as_int_id(rw)
            if wid is None or wid not in allowed_work_ids:
                violations.append(f"new_series[{idx}] 包含非法或越界 work_id={rw!r}")
                entry_bad = True
                continue
            if wid in local_seen:
                violations.append(f"new_series[{idx}] 内存在重复 work_id={wid}")
                entry_bad = True
                continue
            if wid in assigned_work_ids:
                violations.append(f"work_id={wid} 被重复分配到多个系列")
                entry_bad = True
                continue
            local_seen.add(wid)
            parsed_wids.append(wid)

        if len(parsed_wids) < 2:
            violations.append(f"new_series[{idx}] 有效图集不足 2 本")
            entry_bad = True

        # 负样本硬阻断
        for i in range(len(parsed_wids)):
            for j in range(i + 1, len(parsed_wids)):
                pair = _norm_pair(parsed_wids[i], parsed_wids[j])
                if pair in norm_exclusions:
                    violations.append(f"new_series[{idx}] 违背负样本黑名单对 {pair}")
                    entry_bad = True

        if not entry_bad:
            assigned_work_ids.update(parsed_wids)
            new_decisions.append(NewSeriesDecision(title=title, work_ids=tuple(parsed_wids)))

    raw_append = raw_obj.get("append_to_series")
    if raw_append is None:
        raw_append = []
    if not isinstance(raw_append, list):
        violations.append("append_to_series 必须为数组")
        raw_append = []

    locked_ids = set(locked_series_ids or set())
    seen_series_ids: set[int] = set()
    for idx, entry in enumerate(raw_append):
        if not isinstance(entry, dict):
            violations.append(f"append_to_series[{idx}] 必须为对象")
            continue
        sid = _as_int_id(entry.get("series_id"))
        if sid is not None and sid in locked_ids:
            violations.append(f"append_to_series[{idx}] 试图修改人工锁定系列 series_id={sid}")
            continue
        if sid is None or sid not in existing_series_by_id:
            violations.append(f"append_to_series[{idx}] 引用了不存在或不在当前桶的 series_id={entry.get('series_id')!r}")
            continue
        target_series = existing_series_by_id[sid]
        if target_series.is_locked:
            violations.append(f"append_to_series[{idx}] 试图修改人工锁定系列 series_id={sid}")
            continue
        if sid in seen_series_ids:
            violations.append(f"append_to_series 中重复出现 series_id={sid}")
            continue
        seen_series_ids.add(sid)

        raw_wids = entry.get("work_ids")
        if not isinstance(raw_wids, list) or not raw_wids:
            violations.append(f"append_to_series[{idx}] work_ids 必须为非空数组")
            continue

        add_wids: list[int] = []
        local_seen: set[int] = set()
        entry_bad = False
        for rw in raw_wids:
            wid = _as_int_id(rw)
            if wid is None or wid not in allowed_work_ids:
                violations.append(f"append_to_series[{idx}] 包含非法或越界 work_id={rw!r}")
                entry_bad = True
                continue
            if wid in local_seen or wid in assigned_work_ids:
                violations.append(f"append_to_series[{idx}] 重复分配 work_id={wid}")
                entry_bad = True
                continue
            local_seen.add(wid)
            add_wids.append(wid)

        # 负样本硬阻断：新增成员两两之间 + 新增成员与已有成员之间
        existing_wids = list(target_series.work_ids)
        for i in range(len(add_wids)):
            for j in range(i + 1, len(add_wids)):
                pair = _norm_pair(add_wids[i], add_wids[j])
                if pair in norm_exclusions:
                    violations.append(f"append_to_series[{idx}] 新增成员违背负样本对 {pair}")
                    entry_bad = True
            for ew in existing_wids:
                pair = _norm_pair(add_wids[i], ew)
                if pair in norm_exclusions:
                    violations.append(f"append_to_series[{idx}] 与已有成员违背负样本对 {pair}")
                    entry_bad = True

        expected_all = set(existing_wids) | set(add_wids)
        raw_ordered = entry.get("ordered_work_ids")
        final_ordered: list[int]
        if raw_ordered is None:
            final_ordered = existing_wids + add_wids
        elif not isinstance(raw_ordered, list):
            violations.append(f"append_to_series[{idx}] ordered_work_ids 必须为数组")
            entry_bad = True
            final_ordered = []
        else:
            parsed_ord: list[int] = []
            ord_seen: set[int] = set()
            for rw in raw_ordered:
                wid = _as_int_id(rw)
                if wid is None or wid not in expected_all or wid in ord_seen:
                    violations.append(f"append_to_series[{idx}] ordered_work_ids 包含非法或重复 id={rw!r}")
                    entry_bad = True
                    continue
                ord_seen.add(wid)
                parsed_ord.append(wid)
            if ord_seen != expected_all:
                violations.append(f"append_to_series[{idx}] ordered_work_ids 必须包含全部原成员与新成员")
                entry_bad = True
            final_ordered = parsed_ord

        if not entry_bad and add_wids:
            assigned_work_ids.update(add_wids)
            append_decisions.append(
                AppendSeriesDecision(
                    series_id=sid,
                    work_ids=tuple(add_wids),
                    ordered_work_ids=tuple(final_ordered),
                )
            )

    if violations:
        raise BucketValidationError(violations)

    return ValidatedBucketPlan(
        new_series=tuple(new_decisions),
        append_to_series=tuple(append_decisions),
    )


async def link_bucket(
    client: AsyncLlmClient,
    bucket: CandidateBucket,
    *,
    excluded_pairs: set[tuple[int, int]] | None = None,
    all_existing_series_by_id: dict[int, ExistingSeriesSummary] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> BucketLinkResult:
    """调用 LLM 关联单个候选桶；格式或校验失败时附带纠错提示自动重试 1 次，仍失败则跳过。"""
    allowed_work_ids = {w.work_id for w in bucket.works}
    # 仅允许追加至当前桶内提供的未锁定系列，防止跨桶幻觉 series_id 穿透；
    # 同时记录整夹锁定系列 ID 以便对越权修改锁定系列给出明确拦截提示
    bucket_series_map: dict[int, ExistingSeriesSummary] = {
        es.series_id: es for es in bucket.existing_series
    }
    locked_series_ids: set[int] = {
        es.series_id for es in bucket.existing_series if es.is_locked
    }
    if all_existing_series_by_id:
        for sid, es in all_existing_series_by_id.items():
            if es.is_locked:
                locked_series_ids.add(sid)

    messages = build_bucket_messages(bucket, excluded_pairs=excluded_pairs)
    secrets = (client.config.api_key,) if client.config.api_key else ()
    retries_used = 0
    last_error = ""
    total_elapsed_ms = 0
    used_model = client.config.model

    for attempt in range(MAX_VALIDATION_RETRIES + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        last_assistant_reply = ""
        try:
            resp = await client.chat_completion(
                messages,
                json_mode=True,
                temperature=0.0,
                cancel_event=cancel_event,
            )
            last_assistant_reply = (resp.cleaned_content or resp.content or "").strip()
            total_elapsed_ms += resp.elapsed_ms
            used_model = resp.model or used_model
            plan = validate_linker_output(
                resp.parsed_json,
                allowed_work_ids=allowed_work_ids,
                existing_series_by_id=bucket_series_map,
                excluded_pairs=excluded_pairs,
                locked_series_ids=locked_series_ids,
            )
            return BucketLinkResult(
                bucket_index=bucket.bucket_index,
                ok=True,
                plan=plan,
                skipped=False,
                error="",
                retries_used=retries_used,
                model=used_model,
                elapsed_ms=total_elapsed_ms,
            )
        except (asyncio.CancelledError, LlmAuthError, LlmConfigError):
            raise
        except (LlmResponseFormatError, BucketValidationError) as exc:
            last_error = redact_llm_secrets(str(exc), secrets=secrets)
            if attempt < MAX_VALIDATION_RETRIES:
                retries_used += 1
                assistant_stub = (
                    redact_llm_secrets(last_assistant_reply, secrets=secrets)[:2000]
                    if last_assistant_reply
                    else "(上轮输出未通过 JSON 格式解析)"
                )
                messages = list(messages) + [
                    {
                        "role": "assistant",
                        "content": assistant_stub,
                    },
                    {
                        "role": "user",
                        "content": (
                            f"你上一轮的输出未通过严格校验：{last_error}。\n"
                            "请立即修正上述问题，仅使用输入中合法的 work_id 与未锁定 series_id，"
                            "不得合并 excluded_pairs 中的图集对，仅输出修正后的合法 JSON 对象。"
                        ),
                    },
                ]
                continue
            return BucketLinkResult(
                bucket_index=bucket.bucket_index,
                ok=False,
                plan=ValidatedBucketPlan(),
                skipped=True,
                error=last_error,
                retries_used=retries_used,
                model=used_model,
                elapsed_ms=total_elapsed_ms,
            )
        except LlmClientError as exc:
            last_error = redact_llm_secrets(str(exc), secrets=secrets)
            return BucketLinkResult(
                bucket_index=bucket.bucket_index,
                ok=False,
                plan=ValidatedBucketPlan(),
                skipped=True,
                error=last_error,
                retries_used=retries_used,
                model=used_model,
                elapsed_ms=total_elapsed_ms,
            )

    return BucketLinkResult(
        bucket_index=bucket.bucket_index,
        ok=False,
        plan=ValidatedBucketPlan(),
        skipped=True,
        error=last_error or "未知关联失败",
        retries_used=retries_used,
        model=used_model,
        elapsed_ms=total_elapsed_ms,
    )
