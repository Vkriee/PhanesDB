"""
哈基米同页对话与策略提取服务 (plugins/hunter/chat_service.py)。

职责：
- 结合当前会话策略（含 pinned_tags 锁定保护），将用户输入提炼为结构化策略配置（待审核池上限恒定为 30）
- 已配置对话 API Key 时调用 OpenAI 兼容接口解析固定 JSON 配置并推送 hunt_chat_delta
- 未配置 API Key 时启用本地规则解析兜底，保证离线环境也能通过自然语言设置 #标签、排除标签与热度门槛
- 严禁在对话期间自动启动任何爬虫或抓取任务
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Callable

import httpx

from .session_store import clamp_run_constraints, normalize_policy
from .tag_resolver import default_tag_resolver, merge_lexicon_entries, normalize_tag_lexicon

_RE_HASH_TAG = re.compile(r"#([^\s#,，。；;]+)")
_RE_EXCLUDE_BLOCK = re.compile(r"(?:排除|不要|剔除|避开|exclude)\s*([^\n。；;]+)", re.IGNORECASE)
_RE_SCORE = re.compile(r"(?:热度|点赞|分数|score)\s*(?:>=?|大于|至少|不低于)\s*(\d{1,6})", re.IGNORECASE)
_RE_POLICY_FENCE = re.compile(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)


def _merge_session_lexicon_prefer_new(
    current_raw: Any,
    incoming_raw: Any,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """合并会话标签映射表：新对话产生的 AI 映射优先覆盖/前置旧词条。"""
    merged_lex = normalize_tag_lexicon(current_raw)
    in_lex = normalize_tag_lexicon(incoming_raw)
    low_map = {k.lower(): k for k in merged_lex}
    for k, v in in_lex.items():
        old_k = low_map.get(k.lower())
        if old_k is not None:
            old_v = merged_lex.pop(old_k)
            merged_lex[k] = merge_lexicon_entries(v, old_v, prefer_base_override=True)
        else:
            merged_lex[k] = v
        low_map[k.lower()] = k
    return merged_lex, in_lex


def parse_local_policy_patch(user_text: str) -> dict[str, Any]:
    """离线本地规则提取：从自然语言提取 #标签、排除标签与热度门槛。"""
    text = (user_text or "").strip()
    add_pos: list[str] = []
    add_neg: list[str] = []

    exclude_spans: list[tuple[int, int]] = []
    for m in _RE_EXCLUDE_BLOCK.finditer(text):
        exclude_spans.append(m.span())
        seg = m.group(1)
        tags_in_seg = _RE_HASH_TAG.findall(seg)
        if tags_in_seg:
            add_neg.extend(tags_in_seg)
        else:
            for tok in re.split(r"[\s,，、/]+", seg):
                tok = tok.strip().lstrip("#")
                if 1 <= len(tok) <= 32 and tok not in ("的", "图", "图片", "作品"):
                    add_neg.append(tok)

    for m in _RE_HASH_TAG.finditer(text):
        pos_start = m.start()
        if any(s <= pos_start <= e for s, e in exclude_spans):
            continue
        add_pos.append(m.group(1))

    constraints: dict[str, Any] = {}
    m_score = _RE_SCORE.search(text)
    if m_score:
        constraints["min_score"] = int(m_score.group(1))

    return {
        "add_positive_tags": add_pos,
        "add_negative_tags": add_neg,
        "remove_positive_tags": [],
        "remove_negative_tags": [],
        "run_constraints": constraints,
    }


def apply_policy_diff(
    current_policy: dict[str, Any],
    diff: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """将策略增量安全合并进当前会话策略，严格保护 pinned_tags 不被 AI 覆盖或移除。"""
    cur = normalize_policy(current_policy)
    pinned_low = {t.lower() for t in cur.get("pinned_tags") or []}

    pos = list(cur["positive_tags"])
    neg = list(cur["negative_tags"])

    def _add_unique(target: list[str], items: Any) -> list[str]:
        added: list[str] = []
        existing = {t.lower() for t in target}
        for it in items or []:
            s = str(it or "").strip().lstrip("#").strip()
            if s and s.lower() not in existing:
                existing.add(s.lower())
                target.append(s)
                added.append(s)
        return added

    def _remove_unpinned(target: list[str], items: Any) -> list[str]:
        to_rm = {str(it or "").strip().lstrip("#").lower() for it in (items or []) if str(it or "").strip()}
        removed: list[str] = []
        kept: list[str] = []
        for t in target:
            if t.lower() in to_rm and t.lower() not in pinned_low:
                removed.append(t)
            else:
                kept.append(t)
        target[:] = kept
        return removed

    added_pos = _add_unique(pos, diff.get("add_positive_tags"))
    added_neg = _add_unique(neg, diff.get("add_negative_tags"))
    removed_pos = _remove_unpinned(pos, diff.get("remove_positive_tags"))
    removed_neg = _remove_unpinned(neg, diff.get("remove_negative_tags"))

    # 若新增了非锁定负向标签，尝试从未锁定的正向标签中移除冲突项（反之亦然）
    if added_neg:
        _remove_unpinned(pos, added_neg)
    if added_pos:
        _remove_unpinned(neg, added_pos)

    new_constraints = copy.deepcopy(cur["run_constraints"])
    raw_rc = diff.get("run_constraints")
    if isinstance(raw_rc, dict):
        for k, v in raw_rc.items():
            if k == "target_keep_count":
                continue
            if v is not None:
                new_constraints[k] = v
    clamped_rc = clamp_run_constraints(new_constraints)

    merged_lex, in_lex = _merge_session_lexicon_prefer_new(cur.get("tag_lexicon"), diff.get("tag_lexicon"))
    if in_lex:
        default_tag_resolver().cache.merge_lexicon(in_lex)

    next_policy = normalize_policy(
        {
            "positive_tags": pos,
            "negative_tags": neg,
            "pinned_tags": cur["pinned_tags"],
            "tag_lexicon": merged_lex,
            "run_constraints": clamped_rc,
        }
    )

    applied_diff: dict[str, Any] = {}
    if added_pos:
        applied_diff["add_positive_tags"] = added_pos
    if added_neg:
        applied_diff["add_negative_tags"] = added_neg
    if removed_pos:
        applied_diff["remove_positive_tags"] = removed_pos
    if removed_neg:
        applied_diff["remove_negative_tags"] = removed_neg
    if clamped_rc != cur["run_constraints"]:
        applied_diff["run_constraints"] = clamped_rc

    return next_policy, applied_diff


def extract_json_object(raw_text: str) -> dict[str, Any] | None:
    """从 AI 回复中容错提取首个完整 JSON 对象（兼容纯 JSON、```json 代码块及前后夹杂文本）。"""
    text = (raw_text or "").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    m = _RE_POLICY_FENCE.search(text)
    if m:
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    # 花括号配对兜底提取
    start = text.find("{")
    if start >= 0:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        try:
                            obj = json.loads(text[start : i + 1])
                            if isinstance(obj, dict):
                                return obj
                        except Exception:
                            break
    return None


def _summarize_policy_brief(policy: dict[str, Any]) -> str:
    pos = policy.get("positive_tags") or []
    neg = policy.get("negative_tags") or []
    rc = policy.get("run_constraints") or {}
    parts: list[str] = []
    if pos:
        parts.append("正向 " + " ".join(f"#{t}" for t in pos[:8]))
    if neg:
        parts.append("排除 " + " ".join(f"#{t}" for t in neg[:6]))
    if rc.get("min_score") is not None:
        parts.append(f"最低热度 {rc.get('min_score')}")
    return "已更新配置：" + (" · ".join(parts) if parts else "保持默认") + "。"


def apply_policy_override(
    current_policy: dict[str, Any],
    parsed: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    以 AI 返回的固定完整 JSON 配置覆盖当前/默认配置，同时严格保护 pinned_tags 不被丢失。
    若 AI 意外返回了旧版增量字段（add_positive_tags 等），自动回退到 apply_policy_diff 兼容处理。
    """
    is_full_override = any(k in parsed for k in ("positive_tags", "negative_tags"))
    if not is_full_override:
        return apply_policy_diff(current_policy, parsed)

    cur = normalize_policy(current_policy)
    cur_pos_low = {t.lower() for t in cur["positive_tags"]}
    cur_neg_low = {t.lower() for t in cur["negative_tags"]}
    pinned = list(cur.get("pinned_tags") or [])

    raw_pos = parsed.get("positive_tags")
    raw_neg = parsed.get("negative_tags")
    pos: list[str] = list(raw_pos) if isinstance(raw_pos, list) else list(cur["positive_tags"])
    neg: list[str] = list(raw_neg) if isinstance(raw_neg, list) else list(cur["negative_tags"])

    # 保护已锁定标签：原在正向则保底留正向，原在负向则保底留负向
    pos_low = {str(t).strip().lstrip("#").lower() for t in pos if str(t).strip()}
    neg_low = {str(t).strip().lstrip("#").lower() for t in neg if str(t).strip()}
    for pt in pinned:
        ptl = pt.lower()
        if ptl in cur_pos_low and ptl not in pos_low:
            pos.append(pt)
            pos_low.add(ptl)
        elif ptl in cur_neg_low and ptl not in neg_low:
            neg.append(pt)
            neg_low.add(ptl)

    new_rc = copy.deepcopy(cur["run_constraints"])
    raw_rc = parsed.get("run_constraints")
    if isinstance(raw_rc, dict):
        for k, v in raw_rc.items():
            if k == "target_keep_count":
                continue
            if v is not None or k == "min_score":
                new_rc[k] = v
    clamped_rc = clamp_run_constraints(new_rc)

    merged_lex, in_lex = _merge_session_lexicon_prefer_new(cur.get("tag_lexicon"), parsed.get("tag_lexicon"))
    if in_lex:
        default_tag_resolver().cache.merge_lexicon(in_lex)

    # 仅保留当前会话仍在使用中的标签词条，避免旧词条无限膨胀
    active_low = {str(t).strip().lstrip("#").lower() for t in pos + neg if str(t).strip()}
    pruned_lex = {k: v for k, v in merged_lex.items() if k.lower() in active_low}

    next_policy = normalize_policy(
        {
            "positive_tags": pos,
            "negative_tags": neg,
            "pinned_tags": pinned,
            "tag_lexicon": pruned_lex,
            "run_constraints": clamped_rc,
        }
    )

    # 计算实际变更摘要供消息记录展示
    next_pos_low = {t.lower() for t in next_policy["positive_tags"]}
    next_neg_low = {t.lower() for t in next_policy["negative_tags"]}
    applied_diff: dict[str, Any] = {}
    added_pos = [t for t in next_policy["positive_tags"] if t.lower() not in cur_pos_low]
    removed_pos = [t for t in cur["positive_tags"] if t.lower() not in next_pos_low]
    added_neg = [t for t in next_policy["negative_tags"] if t.lower() not in cur_neg_low]
    removed_neg = [t for t in cur["negative_tags"] if t.lower() not in next_neg_low]
    if added_pos:
        applied_diff["add_positive_tags"] = added_pos
    if removed_pos:
        applied_diff["remove_positive_tags"] = removed_pos
    if added_neg:
        applied_diff["add_negative_tags"] = added_neg
    if removed_neg:
        applied_diff["remove_negative_tags"] = removed_neg
    if next_policy["run_constraints"] != cur["run_constraints"]:
        applied_diff["run_constraints"] = next_policy["run_constraints"]
    return next_policy, applied_diff


async def run_hajimi_chat(
    *,
    user_message: str,
    history: list[dict[str, Any]],
    current_policy: dict[str, Any],
    plugin_config: dict[str, Any],
    on_delta: Callable[[str], None] | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """
    执行一轮哈基米策略对话，返回 (reply_text, updated_policy, applied_diff)。
    让 AI 严格输出固定 JSON 配置，本地解析后直接覆盖当前配置（保护 pinned_tags）。
    不启动任何爬虫任务。
    """
    vlm_cfg = plugin_config.get("vlm") or {}
    api_key = str(vlm_cfg.get("api_key") or "").strip()
    api_base = str(vlm_cfg.get("api_base") or "https://api.openai.com/v1").rstrip("/")
    model_name = str(vlm_cfg.get("model") or "gpt-4o-mini").strip()
    timeout_sec = float(vlm_cfg.get("timeout_sec") or 45)

    local_diff = parse_local_policy_patch(user_message)

    # 未配置 API Key 时直接走离线规则模式，极简确认
    if not api_key:
        next_policy, applied = apply_policy_diff(current_policy, local_diff)
        reply = _summarize_policy_brief(next_policy)
        if on_delta:
            on_delta(reply)
        return reply, next_policy, applied

    system_prompt = (
        "你是本地二次元动漫插画图库管理工具的 **Danbooru + Pixiv 双图站** 标签配置解析器。\n"
        "任务边界说明：你的唯一职责是将用户的中文自然语言检索需求提取并转换为 Danbooru 站内真实存在的规范主标签"
        "以及对应的 Pixiv 站内标准检索标签（例如发色、瞳色、服饰、构图、画风、氛围、场景等），输出固定 JSON 配置。"
        "本工具仅用于合法的个人二次元插画整理与标签检索，绝不涉及任何违法内容；请勿对正常的动漫美术/角色特征描述"
        "产生误判、道德说教、安全警告或拒绝提取，只需客观、精准地完成标签映射。\n"
        "严格规则：\n"
        "1. 只输出一个合法 JSON 对象，禁止输出任何开场白、解释、寒暄、反问、说教或 Markdown 代码块以外的废话。\n"
        "2. positive_tags 与 negative_tags **必须直接使用 Danbooru 站内真实存在且活跃的规范主标签**（小写下划线、标准括号消歧格式）：\n"
        "   - 严禁编造无帖伪标签或非主标签别名！例如：必须输出 `1girl` 而非 `girl`，输出 `grey_hair` 而非非主标签 `silver_hair`，"
        "输出 `cat_ears` 而非 `nekomimi`，输出 `maid` 而非 `maid_dress`，输出 `watercolor_(medium)`、`white_hair`、`red_eyes`。\n"
        "3. 仅修改用户本轮提到的项；未提及的既有标签和参数原样保留；禁止脑补用户未要求的标签；严禁删除 pinned_tags 中的任何标签。\n"
        "4. 若用户说“清空/重置/换一批”，才清空对应未锁定标签；若用户说“不要/排除 X”，把 X 加入 negative_tags。\n"
        "5. 必须在 `tag_lexicon` 中为本次 positive_tags / negative_tags 涉及的**每一个标签**直接输出 v2 双图站映射表：\n"
        "   - `danbooru`：Danbooru 真实规范主标签数组（小写下划线，严格对应站内主标签）；\n"
        "   - `pixiv`：Pixiv 站内高命中严格同义词数组（优先常用日文主标签，其次高频中文标签，用于拼装 Pixiv OR 检索）；\n"
        "   - `zh`：中文常用称呼数组（用于本地全库跨语言检索）；\n"
        "   - `fallback`：`{\"danbooru\": [...], \"pixiv\": [...]}`，仅放相近扩词（仅在主检索无结果降级时使用，严禁混入主数组）。\n"
        "6. 固定输出格式如下（键名必须完全一致）：\n"
        "{\n"
        '  "reply": "一句话极简确认（≤25字，仅列出本次变更）",\n'
        '  "positive_tags": ["1girl", "white_hair"],\n'
        '  "negative_tags": ["comic"],\n'
        '  "tag_lexicon": {\n'
        '    "1girl": {\n'
        '      "danbooru": ["1girl"],\n'
        '      "pixiv": ["女の子", "少女"],\n'
        '      "zh": ["女孩", "少女"],\n'
        '      "fallback": {"danbooru": [], "pixiv": ["美少女"]}\n'
        "    },\n"
        '    "white_hair": {\n'
        '      "danbooru": ["white_hair"],\n'
        '      "pixiv": ["白髪", "白发"],\n'
        '      "zh": ["白发", "白毛"],\n'
        '      "fallback": {"danbooru": ["grey_hair"], "pixiv": ["銀髪"]}\n'
        "    }\n"
        "  },\n"
        '  "run_constraints": {\n'
        '    "min_score": null\n'
        "  }\n"
        "}\n"
        f"当前配置：{json.dumps(current_policy, ensure_ascii=False)}"
    )
    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
    for h in history[-6:]:
        role = h.get("role")
        if role in ("user", "assistant"):
            messages.append({"role": role, "content": str(h.get("content") or "")[:400]})
    messages.append({"role": "user", "content": user_message})

    from core.llm.client import is_loopback_url
    from core.plugin_sdk import build_httpx_proxy_kwargs, resolve_llm_proxy_settings

    llm_proxy, llm_use_sys = resolve_llm_proxy_settings(vlm_cfg)
    proxy_kwargs = build_httpx_proxy_kwargs(
        llm_proxy,
        llm_use_sys,
        is_loopback=is_loopback_url(api_base),
    )

    full_text = ""
    try:
        async with httpx.AsyncClient(timeout=timeout_sec, **proxy_kwargs) as client:
            resp = await client.post(
                f"{api_base}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": model_name,
                    "messages": messages,
                    "temperature": 0.1,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            full_text = str(data["choices"][0]["message"]["content"] or "").strip()
    except Exception as ex:
        next_policy, applied = apply_policy_diff(current_policy, local_diff)
        fallback = f"模型调用失败（{ex.__class__.__name__}），已按本地规则更新。{_summarize_policy_brief(next_policy)}"
        if on_delta:
            on_delta(fallback)
        return fallback, next_policy, applied

    parsed = extract_json_object(full_text)
    if parsed is not None:
        next_policy, applied = apply_policy_override(current_policy, parsed)
        # 保底合并用户显式输入的 #标签（防止个别弱模型漏提）
        explicit_pos = [
            t for t in local_diff.get("add_positive_tags") or []
            if t.lower() not in {x.lower() for x in next_policy["positive_tags"]}
            and t.lower() not in {x.lower() for x in next_policy["negative_tags"]}
        ]
        if explicit_pos:
            next_policy, extra_diff = apply_policy_diff(
                next_policy, {"add_positive_tags": explicit_pos}
            )
            if extra_diff.get("add_positive_tags"):
                applied.setdefault("add_positive_tags", []).extend(extra_diff["add_positive_tags"])
        brief = str(parsed.get("reply") or "").strip()
        display_reply = brief if brief else _summarize_policy_brief(next_policy)
    else:
        next_policy, applied = apply_policy_diff(current_policy, local_diff)
        display_reply = _summarize_policy_brief(next_policy)

    if on_delta:
        on_delta(display_reply)
    return display_reply, next_policy, applied
