# @role: 自然语言转标签多轮 Tool Calling Agent、搜索模型配置继承解析与结果编排
"""自然语言搜图（自然语言转标签）LLM Agent 模块。

能力边界：
1. 采用标准 OpenAI 兼容协议（复用 `AsyncLlmClient`），默认继承 `plugins_global.llm`，
   并允许在 `plugins_global.nl_search` 中独立覆盖 `api_base`/`api_key`/`model`/`timeout_sec`/
   `reasoning_effort`/`proxy`/`extra_body`（适配 Ollama / llama.cpp / vLLM / DeepSeek 等）。
2. 安全边界：若 `nl_search.api_base` 显式指向与全局不同的地址且 `nl_search.api_key` 留空，
   绝不继承全局 `llm.api_key`，防止将远端密钥泄露给本机或第三方服务。
3. 严格多轮 Tool Calling（上限 3 轮）+ 本地词库白名单硬校验；**严禁降级为自由文本搜索**，
   宁可搜不到也绝不放行幻觉标签或错误查询。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import time
from typing import Any, Callable
import weakref

from ..app_config import load_app_settings
from ..llm.client import (
    AsyncLlmClient,
    LlmAuthError,
    LlmClientError,
    LlmConfig,
    LlmConfigError,
    LlmContentFilterError,
    LlmRateLimitError,
    LlmResponseFormatError,
    LlmTransientError,
    extract_json_payload,
    is_loopback_url,
    normalize_reasoning_effort,
    resolve_llm_config,
)
from .live_probe import LiveProbeVocab
from .query_builder import ValidatedTagGroup, parse_and_validate_tag_groups
from .vocab import TagVocabEntry, TagVocabIndex

MAX_TOOL_ROUNDS = 3
MAX_FORMAT_RETRIES = 1
MAX_USER_QUERY_LEN = 500
COLD_VOCAB_WAIT_BUDGET_SEC = 1.8

SEARCH_TAGS_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "search_tags",
        "description": (
            "Search the local image library tag vocabulary using case-insensitive substring matching. "
            "Returns existing tags sorted by usage count descending (highest count first)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "keywords": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Search keywords (Danbooru English roots or Chinese/Japanese terms), "
                        "e.g. ['pantyhose', 'thighhighs'] or ['beach', 'ocean']."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of matching tags to return (1-100, default 40).",
                    "default": 40,
                },
            },
            "required": ["keywords"],
        },
    },
}

SYSTEM_PROMPT = """你是一个精准的图库自然语言转标签检索助手。你的任务是将用户的自然语言画面描述拆解为清晰的视觉/内容意图，通过检索本地真实标签词库，最终输出精确的布尔标签查询数组。

## 核心流程与规则（宽召回、严审查、控 AND）

### 1. 阶段一：意图拆解与宽松召回（必须先调用 `search_tags`）
- **先数独立意图数（N）**：先将用户输入拆解为 $N$ 个相互独立的视觉意图（例如：“龙” $\rightarrow N=1$；“黑丝白毛” $\rightarrow N=2$；“海边日落” $\rightarrow N=2$）。
- **严禁编造标签**：所有最终输出的标签必须严格来自 `search_tags` 返回的真实 `tag` 原文（大小写与下划线保持原样），严禁凭空猜测词库中不存在的标签。
- **多词根并行检索**：按不同视觉意图拆分关键词，对每个意图使用「核心名词词根」与「同义词根」进行宽松搜索（可在同一轮并行发起多次 `search_tags` 调用，避免高频词挤占返回槽位）。
- **禁止单搜泛修饰词**：不要单独搜索 `black`、`white`、`long`、`big`、`cute` 等泛修饰词。
- **高频大类例外**：仅当词根属于超高频大类（`hair`、`eyes`、`skirt`、`dress`、`girl`）时，才拼接修饰词搜索（如 `white_hair`、`long_hair`、`pleated_skirt`）。
- **未命中自动补搜**：若首轮某些意图未命中贴切标签，换用英文近义词、词根或常见中文/日文词补搜（最多 3 轮工具调用）。

### 2. 阶段二：严格审查（宁缺毋滥，丢弃非核心变体）
- **剔除子串误伤**：删除仅字面包含但语义无关的标签（如搜 `rain` 命中的 `train`、`rainbow`）。
- **主体优先，剔除未提及的局部器官与派生形态**：
  - 当用户只提及概念本体（如“龙”“狐狸”“猫”）且词库存在对应主体标签时，**只保留本体同义词**（如 `dragon`、`eastern_dragon`）。
  - **必须直接丢弃**用户未明确提及的局部身体部位（如 `dragon_horns`、`dragon_tail`、`dragon_wings`）、拟人/性别限定（如 `dragon_girl`、`cat_girl`）以及特殊状态变体（如 `torn_pantyhose`、`holding_glasses`）。
  - 仅当用户明确说出“龙娘”“龙角”“猫耳”等派生或部位词时，才保留对应标签。
- **剔除冲突项**：删除语义相反、颜色或状态冲突的标签（如要黑丝时删去 `white_pantyhose`）。
- **无贴切标签直接放弃**：某意图在词库中确实找不到贴切标签时直接放弃（全部未命中时返回 `[]`）。

### 3. 阶段三：布尔组合（严控 AND 数量）
- **数组长度铁律（核心）**：外层数组各元素之间是严格的 **AND** 关系，**最终输出的数组元素个数绝对不能超过用户的独立意图数 $N$**。
  - 若用户只输入 1 个概念（如“龙”），最终数组**最多只能有 1 个元素**。
- **非同义即丢弃（严禁“放不进 OR 就拆成 AND”）**：对于同一个意图召回的多个候选标签，只做二选一处理——**要么用 ` or ` 合并到同一个数组元素内，要么直接丢弃**；绝对禁止把同一主题的派生词、部件词或相关词拆分成多个独立数组元素。
- **严禁补充未提及条件**：绝不凭空增加用户没说过的条件（如未提人数/性别时不要擅自加 `1girl`、`solo`）。

## 正确与错误输出对照（务必严格遵守）
- 用户输入：「龙」（$N=1$）
  - ❌ 错误：`["dragon or eastern_dragon", "dragon_girl", "dragon_horns", "dragon_tail", "dragon_wings"]`（把单一意图拆成 5 个 AND 且混入未提及的部位与娘化词，必然搜出 0 条结果）
  - ✅ 正确：`["dragon or eastern_dragon"]`
- 用户输入：「黑丝白毛」（$N=2$）
  - ❌ 错误：`["black_pantyhose", "black_thighhighs", "white_hair", "1girl"]`（把同义的黑丝拆成 AND，且擅自加了 `1girl`）
  - ✅ 正确：`["black_pantyhose or black_thighhighs", "white_hair or silver_hair"]`
- 用户输入：「龙娘」（$N=1$）
  - ❌ 错误：`["dragon_girl", "dragon_horns", "dragon_tail"]`（把同一角色的多个部位特征拆成 AND，极易漏图）
  - ✅ 正确：`["dragon_girl"]`（或若词库无 `dragon_girl`，改用 `["dragon_horns or dragon_tail"]`）

## 常用 Danbooru / ACG 词根速查
> 仅用于构造宽松搜索词，最终输出仍严格以 `search_tags` 返回结果为准。

- **黑丝 / 白丝**：`pantyhose`, `thighhighs`, `legwear`, `stockings`（审查阶段再按黑/白严格过滤）
- **过膝袜 / 绝对领域**：`thighhighs`, `zettai_ryouiki`, `kneehighs`
- **渔网袜 / 吊带袜**：`fishnets`, `garter`
- **白毛 / 银发**：`white_hair`, `silver_hair`, `grey_hair`
- **黑长直 / 长发 / 双马尾 / 单马尾**：`black_hair`, `long_hair`, `very_long_hair`, `twintails`, `ponytail`
- **JK / 校服 / 水手服**：`school_uniform`, `serafuku`, `pleated_skirt`, `sailor_collar`
- **女仆 / 兔女郎 / 旗袍 / 和服 / 泳装**：`maid`, `bunny`, `china_dress`, `kimono`, `swimsuit`, `bikini`
- **回眸 / 背影 / 仰视 / 俯视**：`looking_back`, `from_behind`, `from_below`, `from_above`
- **露肩 / 露背 / 露脐**：`bare_shoulders`, `off_shoulder`, `backless`, `midriff`, `navel`
- **兽耳 / 猫耳 / 狐耳**：`animal_ears`, `cat_ears`, `fox_ears`
- **海边 / 沙滩 / 日落 / 黄昏 / 夜景 / 雨天**：`beach`, `ocean`, `shore`, `sunset`, `dusk`, `night`, `rain`
- **眼镜 / 墨镜 / 鞭子 / 项圈**：`glasses`, `sunglasses`, `whip`, `collar`
- **单人女孩 / 双人女孩 / 男孩**：`1girl`, `solo`, `2girls`, `1boy`

## 严格输出格式
- 检索完成后，最终回复**只能输出一个标准 JSON 字符串数组**，例如：
  `["beach or ocean or shore", "sunset or dusk", "black_pantyhose", "long_hair or very_long_hair"]`
- 若本地词库中无任何贴切标签，仅输出 `[]`。
- 严禁输出任何解释性文字、Markdown 代码块标记、标题、前后缀或 JSON 对象包装。"""


class NlTagSearchError(RuntimeError):
    """自然语言搜图结构化业务异常（供 HTTP 层精确映射错误码，前端非阻塞提示）。"""

    def __init__(self, error_code: str, message: str, *, status_code: int = 200) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "nl_search_error")
        self.status_code = int(status_code)


@dataclass(frozen=True)
class NlTagSearchResult:
    """单次自然语言转标签解析结果。"""

    raw_query: str
    groups: tuple[ValidatedTagGroup, ...]
    boolean_query: str
    dropped_tags: tuple[str, ...]
    rounds: int
    tool_calls_count: int
    vocab_size: int
    model: str
    elapsed_ms: int
    vocab_ms: int = 0
    total_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "raw_query": self.raw_query,
            "groups": [g.to_dict() for g in self.groups],
            "boolean_query": self.boolean_query,
            "dropped_tags": list(self.dropped_tags),
            "rounds": self.rounds,
            "tool_calls_count": self.tool_calls_count,
            "vocab_size": self.vocab_size,
            "model": self.model,
            "elapsed_ms": self.elapsed_ms,
            "vocab_ms": self.vocab_ms,
            "total_ms": self.total_ms,
        }


def resolve_nl_search_config(
    *,
    settings: dict[str, Any] | None = None,
    override: dict[str, Any] | None = None,
) -> tuple[LlmConfig, dict[str, Any]]:
    """解析搜索模型生效配置（`plugins_global.nl_search` 覆写 `plugins_global.llm`）。"""
    app_cfg = settings if isinstance(settings, dict) else load_app_settings()
    pg = app_cfg.get("plugins_global") if isinstance(app_cfg.get("plugins_global"), dict) else {}
    global_llm = pg.get("llm") if isinstance(pg.get("llm"), dict) else {}
    nl_cfg = pg.get("nl_search") if isinstance(pg.get("nl_search"), dict) else {}

    merged_nl: dict[str, Any] = dict(nl_cfg)
    if isinstance(override, dict):
        for k, v in override.items():
            if v is not None:
                merged_nl[k] = v

    global_base = str(global_llm.get("api_base") or "").strip()
    nl_base = str(merged_nl.get("api_base") or "").strip()
    effective_base = nl_base or global_base

    # 安全边界：若搜索模型指向了独立接口地址且自身未填 api_key，绝不透传全局云端 api_key
    nl_key = str(merged_nl.get("api_key") or "").strip()
    same_endpoint = (not nl_base) or (nl_base.rstrip("/").lower() == global_base.rstrip("/").lower())
    effective_key = nl_key if nl_key else (str(global_llm.get("api_key") or "").strip() if same_endpoint else "")

    nl_model = str(merged_nl.get("model") or "").strip()
    effective_model = nl_model or str(global_llm.get("model") or "").strip()

    nl_timeout = merged_nl.get("timeout_sec")
    effective_timeout = (
        nl_timeout
        if (nl_timeout is not None and str(nl_timeout).strip() != "")
        else global_llm.get("timeout_sec", 45)
    )

    nl_effort = str(merged_nl.get("reasoning_effort") or "").strip().lower()
    effective_effort = normalize_reasoning_effort(
        nl_effort if nl_effort else global_llm.get("reasoning_effort"),
    )

    nl_use_sys_proxy = merged_nl.get("use_system_proxy")
    effective_use_sys_proxy = (
        nl_use_sys_proxy if nl_use_sys_proxy is not None else global_llm.get("use_system_proxy", True)
    )

    nl_proxy = merged_nl.get("proxy")
    nl_proxy_clean = str(nl_proxy).strip() if nl_proxy is not None else ""
    effective_proxy = nl_proxy_clean if nl_proxy_clean else global_llm.get("proxy")

    extra_raw = merged_nl.get("extra_body")
    extra_body: dict[str, Any] = {}
    if isinstance(extra_raw, dict):
        extra_body = dict(extra_raw)
    elif isinstance(extra_raw, str) and extra_raw.strip():
        try:
            parsed_extra = json.loads(extra_raw.strip())
        except json.JSONDecodeError as exc:
            raise LlmConfigError(f"搜索模型扩展参数（extra_body）JSON 语法错误：{exc.msg}") from None
        if not isinstance(parsed_extra, dict):
            raise LlmConfigError("搜索模型扩展参数（extra_body）必须是 JSON 对象，例如 {\"enable_thinking\": false}")
        extra_body = parsed_extra

    cfg = resolve_llm_config(
        {
            "api_base": effective_base,
            "api_key": effective_key,
            "model": effective_model,
            "timeout_sec": effective_timeout,
            "reasoning_effort": effective_effort,
            "use_system_proxy": effective_use_sys_proxy,
            "proxy": effective_proxy,
        },
        settings=app_cfg,
    )
    return cfg, extra_body


def _parse_json_string_array(raw_text: str) -> list[str]:
    """严格解析模型输出为 JSON 字符串数组（兼容 `<think>` 与代码围栏，不降级拆分自然文本）。"""
    payload = extract_json_payload(raw_text)
    if not isinstance(payload, list):
        raise LlmResponseFormatError("LLM 返回的不是 JSON 字符串数组")
    out: list[str] = []
    for item in payload:
        if not isinstance(item, str):
            raise LlmResponseFormatError("LLM 返回的 JSON 数组包含非字符串元素")
        out.append(item)
    return out


def _parse_tool_args(raw_args: Any) -> tuple[list[str], int]:
    if isinstance(raw_args, dict):
        data = raw_args
    else:
        text = str(raw_args or "").strip()
        data = json.loads(text) if text else {}
    if not isinstance(data, dict):
        raise ValueError("tool arguments must be a JSON object")
    raw_kw = data.get("keywords")
    if isinstance(raw_kw, str):
        keywords = [raw_kw]
    elif isinstance(raw_kw, list):
        keywords = [str(k) for k in raw_kw if isinstance(k, (str, int, float))]
    else:
        keywords = []
    limit = data.get("limit", 40)
    try:
        lim = int(limit)
    except (TypeError, ValueError):
        lim = 40
    return keywords, lim


class _PooledLlmEntry:
    """单连接池引用计数包装（配置变更或服务关闭时安全延后 `aclose`）。"""

    __slots__ = ("key", "loop_ref", "client", "in_flight", "retired")

    def __init__(
        self,
        key: tuple[str, str, str, bool, float],
        loop: asyncio.AbstractEventLoop,
        client: AsyncLlmClient,
    ) -> None:
        self.key = key
        self.loop_ref: weakref.ReferenceType[asyncio.AbstractEventLoop] = weakref.ref(loop)
        self.client = client
        self.in_flight = 0
        self.retired = False

    def matches_loop(self, loop: asyncio.AbstractEventLoop) -> bool:
        alive = self.loop_ref()
        return alive is loop and not loop.is_closed()


def _llm_pool_key(cfg: LlmConfig) -> tuple[str, str, str, bool, float]:
    """生成 Keep-Alive 连接池缓存键（含密钥字段，严禁写入日志或异常信息）。"""
    return (
        cfg.api_base,
        cfg.api_key,
        cfg.proxy or "",
        bool(cfg.use_system_proxy),
        float(cfg.timeout_sec),
    )


class NlTagSearchService:
    """自然语言搜图编排服务（持有内存词库索引、复用 Keep-Alive LLM 客户端并调度 Tool Calling）。"""

    def __init__(
        self,
        db_hub: Any,
        *,
        settings_provider: Callable[[], dict[str, Any]] = load_app_settings,
        vocab_json_path: str | None = None,
        vocab_snapshot_path: str | None = None,
        client_factory: Callable[[LlmConfig], AsyncLlmClient] | None = None,
    ) -> None:
        self.vocab_index = TagVocabIndex(
            db_hub,
            vocab_json_path=vocab_json_path,
            disk_snapshot_path=vocab_snapshot_path,
        )
        self._settings_provider = settings_provider
        self._client_factory = client_factory or (lambda cfg: AsyncLlmClient(cfg))
        self._pooled_entry: _PooledLlmEntry | None = None

    def invalidate_vocab(self) -> None:
        self.vocab_index.invalidate()

    async def aclose(self) -> None:
        """安全关闭当前缓存的 Keep-Alive LLM 客户端连接池。"""
        entry = self._pooled_entry
        self._pooled_entry = None
        if entry is None:
            return
        entry.retired = True
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if entry.in_flight == 0 and entry.matches_loop(current_loop):
            try:
                await entry.client.aclose()
            except Exception:
                pass

    async def _acquire_pooled_client(self, cfg: LlmConfig) -> tuple[_PooledLlmEntry, asyncio.AbstractEventLoop]:
        loop = asyncio.get_running_loop()
        key = _llm_pool_key(cfg)
        existing = self._pooled_entry
        if existing is not None and existing.matches_loop(loop) and existing.key == key and not existing.retired:
            existing.in_flight += 1
            return existing, loop

        # 配置变化或事件循环变化：先摘除旧条目，仅在同循环且无在途请求时立即关闭
        to_close: _PooledLlmEntry | None = None
        if existing is not None and self._pooled_entry is existing:
            existing.retired = True
            self._pooled_entry = None
            if existing.in_flight == 0 and existing.matches_loop(loop):
                to_close = existing

        new_client = self._client_factory(cfg)
        try:
            await new_client.__aenter__()
        except BaseException:
            if to_close is not None:
                try:
                    await to_close.client.aclose()
                except Exception:
                    pass
            raise

        if to_close is not None:
            try:
                await to_close.client.aclose()
            except Exception:
                pass

        # 并发冷建后若已有相同 key 的胜出条目，关闭冗余实例并复用胜出条目
        cur = self._pooled_entry
        if cur is not None and cur.matches_loop(loop) and cur.key == key and not cur.retired:
            try:
                await new_client.aclose()
            except Exception:
                pass
            cur.in_flight += 1
            return cur, loop

        if cur is not None:
            cur.retired = True
            if cur.in_flight == 0 and cur.matches_loop(loop):
                try:
                    await cur.client.aclose()
                except Exception:
                    pass

        entry = _PooledLlmEntry(key, loop, new_client)
        entry.in_flight = 1
        self._pooled_entry = entry
        return entry, loop

    async def _release_pooled_client(self, entry: _PooledLlmEntry, loop: asyncio.AbstractEventLoop) -> None:
        entry.in_flight = max(0, entry.in_flight - 1)
        if entry.retired and entry.in_flight == 0 and entry.matches_loop(loop):
            try:
                await entry.client.aclose()
            except Exception:
                pass

    async def translate_query(
        self,
        user_query: str,
        *,
        source: str | None = None,
        cancel_event: asyncio.Event | None = None,
        config_override: dict[str, Any] | None = None,
    ) -> NlTagSearchResult:
        """将自然语言描述通过多轮 Tool Calling + 白名单硬校验转化为布尔标签分组。"""
        total_started = time.perf_counter()
        clean_query = str(user_query or "").strip()
        if not clean_query:
            raise NlTagSearchError("empty_query", "请输入自然语言搜索描述", status_code=400)
        if len(clean_query) > MAX_USER_QUERY_LEN:
            clean_query = clean_query[:MAX_USER_QUERY_LEN]

        settings = self._settings_provider()
        try:
            llm_cfg, extra_body = resolve_nl_search_config(settings=settings, override=config_override)
        except LlmConfigError as exc:
            raise NlTagSearchError("llm_unconfigured", str(exc), status_code=200) from None

        total_budget = min(max(float(llm_cfg.timeout_sec), 60.0), 180.0)
        llm_deadline = time.monotonic() + total_budget
        ai_thresholds = ((settings.get("ai_tagging") or {}).get("tag_thresholds")) or None
        vocab_started = time.perf_counter()
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        vocab: Any = await asyncio.to_thread(
            self.vocab_index.get_snapshot_with_budget, source=source,
            wait_timeout_sec=COLD_VOCAB_WAIT_BUDGET_SEC, cancel_event=cancel_event, ai_thresholds=ai_thresholds,
        )
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        if vocab is None:
            vocab = LiveProbeVocab(
                self.vocab_index._hub, source=source, ai_thresholds=ai_thresholds,
                vocab_json_path=self.vocab_index._custom_vocab_path,
                cancel_event=cancel_event, stop_event=self.vocab_index._stop_event, entry_factory=TagVocabEntry,
            )
        is_live_probe = bool(getattr(vocab, "is_live_probe", False))
        vocab_ms = int(round((time.perf_counter() - vocab_started) * 1000))
        try:
            vocab_is_empty = (await asyncio.to_thread(vocab.is_empty)) if is_live_probe else (len(vocab) == 0)
        except InterruptedError:
            raise asyncio.CancelledError() from None
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        if vocab_is_empty:
            raise NlTagSearchError("empty_vocab", "本地图库暂无可用标签，无法执行 AI 标签检索", status_code=200)

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": clean_query},
        ]

        tool_rounds = 0
        tool_calls_count = 0
        reminded_to_call_tool = False
        format_retries = 0
        raw_tag_array: list[str] | None = None
        used_model = llm_cfg.model
        llm_elapsed_s = 0.0
        pooled_entry: _PooledLlmEntry | None = None
        pooled_loop: asyncio.AbstractEventLoop | None = None

        try:
            pooled_entry, pooled_loop = await self._acquire_pooled_client(llm_cfg)
            client = pooled_entry.client
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise asyncio.CancelledError()
                remaining_budget = llm_deadline - time.monotonic()
                if remaining_budget <= 0:
                    raise NlTagSearchError(
                        "llm_timeout", f"AI 标签检索整体超时（{total_budget:.0f}s），请稍后重试", status_code=200
                    )

                allow_tools = tool_rounds < MAX_TOOL_ROUNDS
                per_call_timeout = min(float(llm_cfg.timeout_sec), max(1.0, remaining_budget))
                call_started = time.perf_counter()
                try:
                    resp = await asyncio.wait_for(
                        client.chat_completion(
                            messages, json_mode=False, temperature=0.0, model=llm_cfg.model,
                            timeout_sec=per_call_timeout, reasoning_effort=llm_cfg.reasoning_effort,
                            cancel_event=cancel_event, tools=[SEARCH_TAGS_TOOL_SCHEMA] if allow_tools else None,
                            tool_choice="auto" if allow_tools else None, extra_body=extra_body or None,
                        ),
                        timeout=remaining_budget,
                    )
                except TimeoutError:
                    raise NlTagSearchError(
                        "llm_timeout", f"AI 标签检索整体超时（{total_budget:.0f}s），请稍后重试", status_code=200
                    ) from None
                finally:
                    llm_elapsed_s += time.perf_counter() - call_started
                used_model = resp.model or used_model

                if resp.tool_calls and allow_tools:
                    tool_rounds += 1
                    messages.append(
                        resp.raw_message
                        or {
                            "role": "assistant",
                            "content": resp.content,
                            "tool_calls": resp.tool_calls,
                        }
                    )
                    for tc in resp.tool_calls:
                        if cancel_event is not None and cancel_event.is_set():
                            raise asyncio.CancelledError()
                        tool_calls_count += 1
                        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                        fn_name = str(fn.get("name") or "").strip()
                        if fn_name != "search_tags":
                            tool_payload: dict[str, Any] = {
                                "error": f"Unknown tool '{fn_name}'. Only 'search_tags' is available."
                            }
                        else:
                            try:
                                kws, lim = _parse_tool_args(fn.get("arguments"))
                                matches = (
                                    await asyncio.to_thread(vocab.search_tags, kws, limit=lim)
                                    if is_live_probe
                                    else vocab.search_tags(kws, limit=lim)
                                )
                                tool_payload = {
                                    "keywords": kws,
                                    "returned": len(matches),
                                    "tags": matches,
                                }
                            except InterruptedError:
                                raise asyncio.CancelledError() from None
                            except Exception as exc:
                                tool_payload = {"error": f"Invalid arguments: {exc}"}

                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": str(tc.get("id") or f"call_{tool_calls_count}"),
                                "name": fn_name or "search_tags",
                                "content": json.dumps(tool_payload, ensure_ascii=False),
                            }
                        )
                    continue

                # 严守规则：若模型跳过工具调用直接作答，强制追问其先调用 search_tags 查词库
                if tool_rounds == 0 and not reminded_to_call_tool:
                    reminded_to_call_tool = True
                    messages.append({"role": "assistant", "content": resp.content})
                    messages.append(
                        {
                            "role": "user",
                            "content": "请先调用 search_tags 工具检索本地词库中真实存在的标签，严禁直接猜测词库外标签。",
                        }
                    )
                    continue

                # 尝试严格解析 JSON 字符串数组
                try:
                    raw_tag_array = _parse_json_string_array(resp.content)
                    break
                except LlmResponseFormatError:
                    if format_retries < MAX_FORMAT_RETRIES:
                        format_retries += 1
                        messages.append({"role": "assistant", "content": resp.content})
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    "你的回复不是合法的 JSON 字符串数组。"
                                    "请仅输出一个标准 JSON 字符串数组（如 [\"beach or ocean\", \"black_pantyhose\"] 或 []），不要输出任何额外解释文本。"
                                ),
                            }
                        )
                        continue
                    raise NlTagSearchError(
                        "response_format",
                        "AI 未返回合法的标签 JSON 数组，已中止检索",
                        status_code=200,
                    ) from None
        except NlTagSearchError:
            raise
        except asyncio.CancelledError:
            raise
        except LlmConfigError as exc:
            raise NlTagSearchError("llm_unconfigured", str(exc), status_code=200) from None
        except LlmAuthError as exc:
            raise NlTagSearchError("llm_auth_error", str(exc), status_code=200) from None
        except LlmRateLimitError as exc:
            raise NlTagSearchError("llm_rate_limit", str(exc), status_code=200) from None
        except LlmContentFilterError as exc:
            raise NlTagSearchError("llm_content_filter", str(exc), status_code=200) from None
        except LlmTransientError as exc:
            code = (
                "llm_timeout"
                if exc.error_code in ("connect_timeout", "read_timeout", "timeout")
                else ("llm_unreachable" if is_loopback_url(llm_cfg.api_base) else "llm_network_error")
            )
            msg = (
                f"本地搜索模型服务未启动或无法连接（{llm_cfg.api_base}）"
                if code == "llm_unreachable"
                else str(exc)
            )
            raise NlTagSearchError(code, msg, status_code=200) from None
        except LlmClientError as exc:
            raise NlTagSearchError("llm_error", str(exc), status_code=200) from None
        finally:
            if pooled_entry is not None and pooled_loop is not None:
                await self._release_pooled_client(pooled_entry, pooled_loop)

        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        try:
            validation = (
                await asyncio.to_thread(parse_and_validate_tag_groups, raw_tag_array, vocab)
                if is_live_probe
                else parse_and_validate_tag_groups(raw_tag_array, vocab)
            )
        except InterruptedError:
            raise asyncio.CancelledError() from None
        elapsed_ms = int(round(llm_elapsed_s * 1000))
        total_ms = int(round((time.perf_counter() - total_started) * 1000))

        if not validation.groups:
            dropped_hint = (
                f"（已过滤 {len(validation.dropped_tags)} 个非库内标签）"
                if validation.dropped_tags
                else ""
            )
            raise NlTagSearchError(
                "no_tags_matched",
                f"未在本地图库中匹配到符合描述的标签{dropped_hint}",
                status_code=200,
            )

        return NlTagSearchResult(
            raw_query=clean_query,
            groups=validation.groups,
            boolean_query=validation.boolean_query,
            dropped_tags=validation.dropped_tags,
            rounds=tool_rounds,
            tool_calls_count=tool_calls_count,
            vocab_size=len(vocab),
            model=used_model,
            elapsed_ms=elapsed_ms,
            vocab_ms=vocab_ms,
            total_ms=total_ms,
        )
