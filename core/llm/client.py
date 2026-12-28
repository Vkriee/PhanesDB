# @role: Core 共享 OpenAI 兼容异步 LLM 客户端，复用 plugins_global.llm
"""Core 共享 OpenAI 兼容异步 LLM 客户端。

特性与硬红线：
1. 直接复用 `load_app_settings()["plugins_global"]["llm"]`，不引入第二套配置。
2. 回环地址（127.0.0.1 / localhost / ::1）强制 `httpx.AsyncClient(trust_env=False)` 绕过系统代理，
   且允许 `api_key` 为空（兼容 Ollama / LM Studio / vLLM）。
3. 远程地址强制校验 `api_key` 非空；建连超时与读超时分离。
4. 错误消息、日志与异常文本全量脱敏，绝不泄露 `api_key` 或 `Bearer` 令牌。
5. 默认请求 `response_format={"type": "json_object"}`，遇 HTTP 400 自动剥离降级重试；
   兼容 `<think>...</think>` 思考块与 Markdown 代码围栏抽取；明确区分可重试与不可重试错误。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import ipaddress
import json
import re
import time
from typing import Any, Iterable
from urllib.parse import urlparse

import httpx

from ..app_config import load_app_settings
from ..plugin_sdk import build_httpx_proxy_kwargs, normalize_bool

DEFAULT_CONNECT_TIMEOUT_SEC = 10.0
DEFAULT_READ_TIMEOUT_SEC = 45.0
MIN_READ_TIMEOUT_SEC = 5.0
MAX_READ_TIMEOUT_SEC = 180.0
DEFAULT_MAX_RETRIES = 2
MAX_RETRY_DELAY_SEC = 5.0

_THINK_BLOCK_RE = re.compile(r"<(?:think|thought)>.*?</(?:think|thought)>", re.IGNORECASE | re.DOTALL)
_UNCLOSED_THINK_RE = re.compile(r"<(?:think|thought)>[\s\S]*$", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[^\s\"'`,;}{)\]]+", re.IGNORECASE)
_API_KEY_KV_RE = re.compile(
    r"((?:api[_-]?key|authorization|x-api-key)\s*[:=]\s*[\"']?)([^\s\"'`,;}{)\]]+)",
    re.IGNORECASE,
)
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b")


class LlmClientError(RuntimeError):
    """LLM 客户端调用异常基类（消息均已脱敏）。"""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        status_code: int | None = None,
        error_code: str = "",
    ) -> None:
        super().__init__(message)
        self.retryable = bool(retryable)
        self.status_code = status_code
        self.error_code = str(error_code or "")


class LlmConfigError(LlmClientError):
    """LLM 配置缺失或不合法（不可重试）。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False, error_code="config_error")


class LlmAuthError(LlmClientError):
    """LLM 鉴权失败（401 / 403，不可重试）。"""

    def __init__(self, message: str, *, status_code: int = 401) -> None:
        super().__init__(message, retryable=False, status_code=status_code, error_code="auth_error")


class LlmContentFilterError(LlmClientError):
    """上游触发内容审查过滤（不可重试）。"""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message, retryable=False, status_code=status_code, error_code="content_filter")


class LlmRateLimitError(LlmClientError):
    """上游触发频率限制（HTTP 429，可重试）。"""

    def __init__(self, message: str, *, status_code: int = 429) -> None:
        super().__init__(message, retryable=True, status_code=status_code, error_code="rate_limit")


class LlmTransientError(LlmClientError):
    """网络超时、连接中断或上游 5xx 临时错误（可重试）。"""

    def __init__(self, message: str, *, status_code: int | None = None, error_code: str = "transient") -> None:
        super().__init__(message, retryable=True, status_code=status_code, error_code=error_code)


class LlmResponseFormatError(LlmClientError):
    """模型输出为空或 JSON 解析失败。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False, error_code="response_format")


@dataclass(frozen=True)
class LlmConfig:
    """标准化后的 LLM 调用配置。"""

    api_base: str
    api_key: str
    model: str
    connect_timeout_sec: float = DEFAULT_CONNECT_TIMEOUT_SEC
    timeout_sec: float = DEFAULT_READ_TIMEOUT_SEC
    max_retries: int = DEFAULT_MAX_RETRIES
    reasoning_effort: str = "low"
    use_system_proxy: bool = True
    proxy: str | None = None

    @property
    def is_loopback(self) -> bool:
        return is_loopback_url(self.api_base)

    @property
    def completions_url(self) -> str:
        base = self.api_base.rstrip("/")
        if base.lower().endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"


@dataclass(frozen=True)
class LlmResponse:
    """单次 LLM Chat Completion 响应结果。"""

    content: str
    cleaned_content: str
    parsed_json: Any
    model: str
    usage: dict[str, Any]
    elapsed_ms: int
    finish_reason: str = ""
    retried_without_response_format: bool = False
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    raw_message: dict[str, Any] = field(default_factory=dict)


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


def redact_llm_secrets(text: str, *, secrets: Iterable[str] = ()) -> str:
    """从错误文本与日志中剥离 api_key、Bearer Token 与常见凭据片段。"""
    out = str(text or "")
    if not out:
        return ""
    for secret in secrets:
        s = str(secret or "").strip()
        if len(s) >= 4:
            out = out.replace(s, "[REDACTED]")
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _API_KEY_KV_RE.sub(r"\1[REDACTED]", out)
    out = _SK_TOKEN_RE.sub("[REDACTED]", out)
    return out


def _clamp_read_timeout(raw: Any) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        val = DEFAULT_READ_TIMEOUT_SEC
    return max(MIN_READ_TIMEOUT_SEC, min(MAX_READ_TIMEOUT_SEC, val))


def _clamp_connect_timeout(raw: Any) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        val = DEFAULT_CONNECT_TIMEOUT_SEC
    return max(1.0, min(60.0, val))


VALID_REASONING_EFFORTS = ("off", "low", "medium", "high", "max")
DEFAULT_REASONING_EFFORT = "low"


def normalize_reasoning_effort(raw: Any, *, default: str = DEFAULT_REASONING_EFFORT) -> str:
    val = str(raw or "").strip().lower()
    if val in VALID_REASONING_EFFORTS:
        return val
    return default if default in VALID_REASONING_EFFORTS else DEFAULT_REASONING_EFFORT


def build_reasoning_payload_fields(reasoning_effort: Any) -> dict[str, Any]:
    """根据推理强度配置生成 OpenAI 兼容思考控制字段（绝不返回空字典）。"""
    effort = normalize_reasoning_effort(reasoning_effort)
    if effort == "off":
        return {"thinking": {"type": "disabled"}}
    return {"thinking": {"type": "enabled"}, "reasoning_effort": effort}


def resolve_llm_config(
    override: LlmConfig | dict[str, Any] | None = None,
    *,
    settings: dict[str, Any] | None = None,
) -> LlmConfig:
    """读取 `plugins_global.llm` 并合并可选覆盖项，强制校验远程 Key 与超时范围。"""
    if isinstance(override, LlmConfig):
        cfg = LlmConfig(
            api_base=str(override.api_base or "").strip(),
            api_key=str(override.api_key or "").strip(),
            model=str(override.model or "").strip(),
            connect_timeout_sec=_clamp_connect_timeout(override.connect_timeout_sec),
            timeout_sec=_clamp_read_timeout(override.timeout_sec),
            max_retries=max(0, min(5, int(override.max_retries))),
            reasoning_effort=normalize_reasoning_effort(override.reasoning_effort),
            use_system_proxy=normalize_bool(override.use_system_proxy, True),
            proxy=str(override.proxy).strip() if (override.proxy is not None and str(override.proxy).strip()) else None,
        )
    else:
        app_cfg = settings if isinstance(settings, dict) else load_app_settings()
        base_llm = ((app_cfg.get("plugins_global") or {}).get("llm") or {})
        merged: dict[str, Any] = dict(base_llm) if isinstance(base_llm, dict) else {}
        if isinstance(override, dict):
            for k, v in override.items():
                if v is not None:
                    merged[k] = v
        raw_proxy = merged.get("proxy")
        clean_proxy = str(raw_proxy).strip() if (raw_proxy is not None and str(raw_proxy).strip()) else None
        cfg = LlmConfig(
            api_base=str(merged.get("api_base") or "").strip(),
            api_key=str(merged.get("api_key") or "").strip(),
            model=str(merged.get("model") or "").strip(),
            connect_timeout_sec=_clamp_connect_timeout(
                merged.get("connect_timeout_sec", DEFAULT_CONNECT_TIMEOUT_SEC)
            ),
            timeout_sec=_clamp_read_timeout(merged.get("timeout_sec", DEFAULT_READ_TIMEOUT_SEC)),
            max_retries=max(0, min(5, int(merged.get("max_retries", DEFAULT_MAX_RETRIES) or 0))),
            reasoning_effort=normalize_reasoning_effort(merged.get("reasoning_effort")),
            use_system_proxy=normalize_bool(merged.get("use_system_proxy"), True),
            proxy=clean_proxy,
        )

    if not cfg.api_base:
        raise LlmConfigError("未配置 LLM API 地址（plugins_global.llm.api_base）")
    if not cfg.model:
        raise LlmConfigError("未配置 LLM 模型名称（plugins_global.llm.model）")
    if not cfg.is_loopback and not cfg.api_key:
        raise LlmConfigError("远程 LLM 接口未配置 API Key（plugins_global.llm.api_key）")
    return cfg


def strip_think_blocks(text: str) -> str:
    """移除模型输出中的 `<think>...</think>` / `<thought>...</thought>` 推理片段。"""
    raw = str(text or "")
    cleaned = _THINK_BLOCK_RE.sub("", raw)
    cleaned = _UNCLOSED_THINK_RE.sub("", cleaned)
    return cleaned.strip()


def _extract_balanced_json_fragment(text: str) -> str | None:
    """在带前后缀文本中扫描首个语法配平的 JSON 对象或数组。"""
    for idx, ch in enumerate(text):
        if ch not in ("{", "["):
            continue
        open_ch = ch
        close_ch = "}" if ch == "{" else "]"
        depth = 0
        in_str = False
        escaped = False
        for pos in range(idx, len(text)):
            c = text[pos]
            if in_str:
                if escaped:
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif c == '"':
                    in_str = False
                continue
            if c == '"':
                in_str = True
            elif c == open_ch:
                depth += 1
            elif c == close_ch:
                depth -= 1
                if depth == 0:
                    return text[idx : pos + 1]
    return None


def extract_json_payload(text: str) -> Any:
    """从模型文本中提取并解析 JSON（兼容 `<think>` 块、Markdown 代码围栏与前后说明文字）。"""
    cleaned = strip_think_blocks(text)
    if not cleaned:
        raise LlmResponseFormatError("LLM 返回内容为空")

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    for match in _CODE_FENCE_RE.finditer(cleaned):
        candidate = match.group(1).strip()
        if not candidate:
            continue
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue

    balanced = _extract_balanced_json_fragment(cleaned)
    if balanced:
        try:
            return json.loads(balanced)
        except json.JSONDecodeError as exc:
            raise LlmResponseFormatError(f"无法解析模型返回的 JSON：{exc.msg}") from exc

    raise LlmResponseFormatError("模型输出中未找到有效 JSON 对象")


def _extract_error_detail(resp: httpx.Response, *, secrets: Iterable[str]) -> tuple[str, str]:
    """解析上游错误体，返回 (脱敏错误摘要, error_code)。"""
    err_code = ""
    raw_msg = ""
    try:
        body = resp.json()
        if isinstance(body, dict):
            err_obj = body.get("error")
            if isinstance(err_obj, dict):
                err_code = str(err_obj.get("code") or err_obj.get("type") or "").strip()
                raw_msg = str(err_obj.get("message") or "").strip()
            elif isinstance(err_obj, str):
                raw_msg = err_obj.strip()
            if not raw_msg:
                raw_msg = str(body.get("message") or body.get("detail") or "").strip()
    except Exception:
        pass
    if not raw_msg:
        raw_msg = (resp.text or "").strip()
    safe_msg = redact_llm_secrets(raw_msg, secrets=secrets)
    if len(safe_msg) > 240:
        safe_msg = f"{safe_msg[:240]}..."
    return safe_msg or f"HTTP {resp.status_code}", err_code


def _is_content_filter_error(error_code: str, message: str) -> bool:
    code_l = error_code.lower()
    msg_l = message.lower()
    return "content_filter" in code_l or "content_filter" in msg_l or "content_policy" in code_l


def _parse_retry_after(resp: httpx.Response, attempt: int) -> float:
    raw = resp.headers.get("Retry-After")
    if raw:
        try:
            return max(0.2, min(MAX_RETRY_DELAY_SEC, float(raw)))
        except ValueError:
            pass
    return min(MAX_RETRY_DELAY_SEC, 0.5 * (2**attempt))


async def _sleep_cancellable(seconds: float, cancel_event: asyncio.Event | None) -> None:
    if seconds <= 0:
        return
    if cancel_event is None:
        await asyncio.sleep(seconds)
        return
    if cancel_event.is_set():
        raise asyncio.CancelledError()
    try:
        await asyncio.wait_for(cancel_event.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        return
    if cancel_event.is_set():
        raise asyncio.CancelledError()


async def _await_cancellable(coro: Any, cancel_event: asyncio.Event | None) -> Any:
    if cancel_event is None:
        return await coro
    if cancel_event.is_set():
        if asyncio.iscoroutine(coro):
            coro.close()
        raise asyncio.CancelledError()
    post_task, cancel_task = asyncio.create_task(coro), asyncio.create_task(cancel_event.wait())
    try:
        done, _ = await asyncio.wait((post_task, cancel_task), return_when=asyncio.FIRST_COMPLETED)
        if cancel_task in done and cancel_event.is_set():
            raise asyncio.CancelledError()
        return post_task.result()
    finally:
        for t in (cancel_task, post_task):
            if not t.done():
                t.cancel()
        await asyncio.gather(cancel_task, post_task, return_exceptions=True)


class AsyncLlmClient:
    """Core 共享 OpenAI 兼容异步 LLM 客户端。"""

    def __init__(
        self,
        config: LlmConfig | dict[str, Any] | None = None,
        *,
        settings: dict[str, Any] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = resolve_llm_config(config, settings=settings)
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def _build_http_client(self, *, read_timeout: float) -> httpx.AsyncClient:
        timeout = httpx.Timeout(
            connect=self.config.connect_timeout_sec,
            read=read_timeout,
            write=min(read_timeout, 30.0),
            pool=self.config.connect_timeout_sec,
        )
        kwargs: dict[str, Any] = {
            "timeout": timeout,
            # 回环地址强制绕过代理；远程地址遵循 LLM 独立代理配置
            **build_httpx_proxy_kwargs(
                self.config.proxy,
                self.config.use_system_proxy,
                is_loopback=self.config.is_loopback,
            ),
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    async def __aenter__(self) -> AsyncLlmClient:
        if self._client is None:
            self._client = self._build_http_client(read_timeout=self.config.timeout_sec)
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        json_mode: bool = True,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        model: str | None = None,
        timeout_sec: float | None = None,
        cancel_event: asyncio.Event | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
        extra_body: dict[str, Any] | None = None,
    ) -> LlmResponse:
        """发送 OpenAI 兼容 Chat Completion 请求并返回标准化响应。"""
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()

        req_model = str(model or self.config.model).strip()
        if not req_model:
            raise LlmConfigError("未指定 LLM 模型名称")

        read_timeout = _clamp_read_timeout(timeout_sec) if timeout_sec is not None else self.config.timeout_sec
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"

        base_payload: dict[str, Any] = {
            "model": req_model,
            "messages": messages,
            "temperature": float(temperature),
        }
        if max_tokens is not None and int(max_tokens) > 0:
            base_payload["max_tokens"] = int(max_tokens)
        has_tools = bool(tools)
        if has_tools:
            base_payload["tools"] = tools
            if tool_choice is not None:
                base_payload["tool_choice"] = tool_choice

        eff_reasoning = self.config.reasoning_effort if reasoning_effort is None else reasoning_effort
        reasoning_fields = build_reasoning_payload_fields(eff_reasoning)
        use_reasoning = bool(reasoning_fields)
        use_response_format = bool(json_mode) and not has_tools
        blocked = ("model", "messages", "tools", "tool_choice", "stream", "stream_options")
        extra_fields = (
            {k: v for k, v in extra_body.items() if isinstance(k, str) and k and k not in blocked}
            if isinstance(extra_body, dict) else {}
        )
        retried_without_rf = False
        secrets = (self.config.api_key,) if self.config.api_key else ()
        started = time.perf_counter()

        owns_client = self._client is None
        client = self._client or self._build_http_client(read_timeout=read_timeout)
        try:
            attempt = 0
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise asyncio.CancelledError()

                payload = dict(base_payload)
                if use_reasoning:
                    payload.update(reasoning_fields)
                if extra_fields:
                    payload.update(extra_fields)
                if use_response_format:
                    payload["response_format"] = {"type": "json_object"}

                try:
                    req_timeout = httpx.Timeout(
                        connect=self.config.connect_timeout_sec, read=read_timeout,
                        write=min(read_timeout, 30.0), pool=self.config.connect_timeout_sec,
                    )
                    resp = await _await_cancellable(
                        client.post(self.config.completions_url, headers=headers, json=payload, timeout=req_timeout), cancel_event
                    )
                except httpx.ConnectTimeout as exc:
                    safe = redact_llm_secrets(str(exc), secrets=secrets)
                    if attempt < self.config.max_retries:
                        await _sleep_cancellable(min(MAX_RETRY_DELAY_SEC, 0.5 * (2**attempt)), cancel_event)
                        attempt += 1
                        continue
                    raise LlmTransientError(
                        f"连接 LLM 服务超时（{self.config.connect_timeout_sec:.0f}s）：{safe}",
                        error_code="connect_timeout",
                    ) from None
                except httpx.ReadTimeout as exc:
                    safe = redact_llm_secrets(str(exc), secrets=secrets)
                    if attempt < self.config.max_retries:
                        await _sleep_cancellable(min(MAX_RETRY_DELAY_SEC, 0.5 * (2**attempt)), cancel_event)
                        attempt += 1
                        continue
                    raise LlmTransientError(
                        f"等待 LLM 响应超时（{read_timeout:.0f}s）：{safe}",
                        error_code="read_timeout",
                    ) from None
                except httpx.TimeoutException as exc:
                    safe = redact_llm_secrets(str(exc), secrets=secrets)
                    if attempt < self.config.max_retries:
                        await _sleep_cancellable(min(MAX_RETRY_DELAY_SEC, 0.5 * (2**attempt)), cancel_event)
                        attempt += 1
                        continue
                    raise LlmTransientError(f"LLM 请求超时：{safe}", error_code="timeout") from None
                except httpx.HTTPError as exc:
                    safe = redact_llm_secrets(str(exc), secrets=secrets)
                    if attempt < self.config.max_retries:
                        await _sleep_cancellable(min(MAX_RETRY_DELAY_SEC, 0.5 * (2**attempt)), cancel_event)
                        attempt += 1
                        continue
                    raise LlmTransientError(f"LLM 网络请求失败：{safe}", error_code="network_error") from None

                status = int(resp.status_code)
                if status in (400, 422) and (use_reasoning or use_response_format):
                    detail, err_code = _extract_error_detail(resp, secrets=secrets)
                    if _is_content_filter_error(err_code, detail):
                        raise LlmContentFilterError(f"LLM 内容过滤拒绝请求：{detail}", status_code=status)
                    detail_low = detail.lower()
                    mentions_rf = ("response_format" in detail_low) or ("json_object" in detail_low)
                    if use_response_format and (mentions_rf or not use_reasoning):
                        # 部分开源/本地模型不支持 response_format=json_object，自动剥离降级重试
                        use_response_format = False
                        retried_without_rf = True
                        continue
                    if use_reasoning:
                        # 部分上游模型/中转不支持 thinking / reasoning_effort，剥离思考字段降级重试
                        use_reasoning = False
                        continue

                if status in (401, 403):
                    detail, _ = _extract_error_detail(resp, secrets=secrets)
                    raise LlmAuthError(f"LLM 鉴权失败（HTTP {status}）：{detail}", status_code=status)

                if status == 429:
                    detail, _ = _extract_error_detail(resp, secrets=secrets)
                    if attempt < self.config.max_retries:
                        await _sleep_cancellable(_parse_retry_after(resp, attempt), cancel_event)
                        attempt += 1
                        continue
                    raise LlmRateLimitError(f"LLM 触发限流（HTTP 429）：{detail}", status_code=429)

                if status >= 500:
                    detail, _ = _extract_error_detail(resp, secrets=secrets)
                    if attempt < self.config.max_retries:
                        await _sleep_cancellable(min(MAX_RETRY_DELAY_SEC, 0.5 * (2**attempt)), cancel_event)
                        attempt += 1
                        continue
                    raise LlmTransientError(
                        f"LLM 上游服务异常（HTTP {status}）：{detail}",
                        status_code=status,
                        error_code=f"http_{status}",
                    )

                if status >= 400:
                    detail, err_code = _extract_error_detail(resp, secrets=secrets)
                    if _is_content_filter_error(err_code, detail):
                        raise LlmContentFilterError(f"LLM 内容过滤拒绝请求：{detail}", status_code=status)
                    raise LlmClientError(
                        f"LLM 请求失败（HTTP {status}）：{detail}",
                        retryable=False,
                        status_code=status,
                        error_code=err_code or f"http_{status}",
                    )

                try:
                    data = resp.json()
                except Exception as exc:
                    raise LlmResponseFormatError("LLM 返回了非 JSON 响应体") from exc

                choices = data.get("choices") if isinstance(data, dict) else None
                if not isinstance(choices, list) or not choices:
                    raise LlmResponseFormatError("LLM 响应缺少 choices 字段")

                first = choices[0] if isinstance(choices[0], dict) else {}
                finish_reason = str(first.get("finish_reason") or "").strip()
                if finish_reason.lower() == "content_filter":
                    raise LlmContentFilterError("LLM 响应被内容过滤拦截", status_code=status)

                message_obj = first.get("message") if isinstance(first.get("message"), dict) else {}
                raw_content = message_obj.get("content")
                if isinstance(raw_content, list):
                    parts = [
                        str(part.get("text") or "")
                        for part in raw_content
                        if isinstance(part, dict) and part.get("text") is not None
                    ]
                    content = "\n".join(parts)
                else:
                    content = str(raw_content or "")

                raw_tool_calls = message_obj.get("tool_calls")
                norm_tool_calls: list[dict[str, Any]] = []
                if isinstance(raw_tool_calls, list):
                    for idx, tc in enumerate(raw_tool_calls):
                        if not isinstance(tc, dict):
                            continue
                        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                        fn_name = str(fn.get("name") or "").strip()
                        if not fn_name:
                            continue
                        raw_args = fn.get("arguments")
                        args_str = (
                            raw_args
                            if isinstance(raw_args, str)
                            else json.dumps(raw_args if raw_args is not None else {}, ensure_ascii=False)
                        )
                        norm_tool_calls.append(
                            {
                                "id": str(tc.get("id") or f"call_{idx + 1}"),
                                "type": str(tc.get("type") or "function"),
                                "function": {"name": fn_name, "arguments": args_str},
                            }
                        )

                raw_msg: dict[str, Any] = {"role": str(message_obj.get("role") or "assistant"), "content": content}
                if norm_tool_calls:
                    raw_msg["tool_calls"] = norm_tool_calls

                cleaned = strip_think_blocks(content)
                parsed_json = extract_json_payload(content) if (json_mode and not norm_tool_calls) else None
                usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                elapsed_ms = int((time.perf_counter() - started) * 1000)
                return LlmResponse(
                    content=content,
                    cleaned_content=cleaned,
                    parsed_json=parsed_json,
                    model=str(data.get("model") or req_model),
                    usage=dict(usage),
                    elapsed_ms=elapsed_ms,
                    finish_reason=finish_reason,
                    retried_without_response_format=retried_without_rf,
                    tool_calls=norm_tool_calls,
                    raw_message=raw_msg,
                )
        finally:
            if owns_client:
                await client.aclose()
