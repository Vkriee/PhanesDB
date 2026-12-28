# @role: OpenAI/Ollama/Google 兼容 `/models` 模型目录拉取、安全密钥还原与脱敏错误映射
"""OpenAI 兼容 `/models` 模型目录拉取与推理档位清单服务。

特性与硬红线：
1. 读取未脱敏配置仅通过公开函数 `load_app_settings()`，绝不直访私有状态。
2. 掩码占位符或空 Key 还原遵循最小权限：`scope="nl_search"` 更换 `api_base` 时
   绝不继承 `nl_search.api_key` 或 `llm.api_key`，严防跨站凭据泄露。
3. 本机回环地址（127.0.0.1 / localhost / ::1）允许空 `api_key` 且强制绕过代理
   （`proxy=None`, `trust_env=False`）；非回环缺 Key 直接返回 `missing_api_key`。
4. 仅允许 `http://` 与 `https://` scheme，规整尾斜杠避免 `/models/models` 重复；
   所有响应错误文本全量脱敏，严禁泄露 API Key / Bearer Token。
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Iterable
from urllib.parse import urlparse

import httpx

from ..app_config import SECRET_MASK_SENTINEL, load_app_settings
from ..plugin_sdk import build_httpx_proxy_kwargs, normalize_bool
from .client import is_loopback_url, redact_llm_secrets

SUPPORTED_REASONING_EFFORTS: tuple[str, ...] = ("off", "low", "medium", "high", "max")
MODELS_CONNECT_TIMEOUT_SEC = 5.0
MODELS_READ_TIMEOUT_SEC = 12.0
VALID_SCOPES: tuple[str, ...] = ("llm", "nl_search")


class _CatalogError(RuntimeError):
    """模型目录拉取内部结构化异常（统一映射为 HTTP 200 脱敏响应）。"""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "models_fetch_error")


@dataclass(frozen=True)
class ModelsRequestConfig:
    scope: str
    api_base: str
    models_url: str
    api_key: str
    use_system_proxy: bool
    proxy: str | None
    is_loopback: bool


def _normalize_api_base(raw: Any) -> str:
    """校验并规整 API Base URL（仅允许 http/https，去除尾斜杠与末尾 `/models`）。"""
    val = str(raw or "").strip()
    if not val:
        raise _CatalogError("invalid_api_base", "请先填写 API 地址")
    parsed = urlparse(val)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise _CatalogError("invalid_api_base", "API 地址无效，仅支持 http:// 或 https://")
    clean = val.rstrip("/")
    return clean[:-7].rstrip("/") if parsed.path.rstrip("/").lower().endswith("/models") else clean


def _build_models_url(api_base: str) -> str:
    base = api_base.rstrip("/")
    return base if urlparse(base).path.rstrip("/").lower().endswith("/models") else f"{base}/models"


def _bases_match(base_a: str, base_b: str) -> bool:
    try:
        key_a = _normalize_api_base(base_a).lower()
        key_b = _normalize_api_base(base_b).lower()
    except _CatalogError:
        return False
    return bool(key_a and key_b and key_a == key_b)


def _error_payload(error_code: str, message: str, *, secrets: Iterable[str] = ()) -> dict[str, Any]:
    safe = redact_llm_secrets(message, secrets=secrets)
    return {
        "ok": False,
        "error_code": str(error_code or "models_fetch_error"),
        "error": safe or "获取模型列表失败",
        "reasoning_efforts": list(SUPPORTED_REASONING_EFFORTS),
    }


def _extract_error_detail(resp: httpx.Response, *, secrets: Iterable[str]) -> str:
    raw_msg = ""
    try:
        body = resp.json()
        if isinstance(body, dict):
            err_obj = body.get("error")
            if isinstance(err_obj, dict):
                raw_msg = str(err_obj.get("message") or "").strip()
            elif isinstance(err_obj, str):
                raw_msg = err_obj.strip()
            if not raw_msg:
                raw_msg = str(body.get("message") or body.get("detail") or "").strip()
    except Exception:
        pass
    if not raw_msg:
        raw_msg = (resp.text or "").strip()
    safe = redact_llm_secrets(raw_msg, secrets=secrets)
    if len(safe) > 240:
        safe = f"{safe[:240]}..."
    return safe or f"HTTP {resp.status_code}"


def resolve_models_request_config(
    payload: dict[str, Any] | None,
    *,
    settings: dict[str, Any] | None = None,
) -> ModelsRequestConfig:
    """结合磁盘未脱敏配置与安全边界解析 `/models` 拉取参数。"""
    body = payload if isinstance(payload, dict) else {}
    scope = str(body.get("scope") or "llm").strip().lower()
    if scope not in VALID_SCOPES:
        raise _CatalogError("invalid_scope", "不支持的模型配置作用域（仅支持 llm 或 nl_search）")

    app_cfg = settings if isinstance(settings, dict) else load_app_settings()
    pg = app_cfg.get("plugins_global") if isinstance(app_cfg.get("plugins_global"), dict) else {}
    global_llm = pg.get("llm") if isinstance(pg.get("llm"), dict) else {}
    nl_cfg = pg.get("nl_search") if isinstance(pg.get("nl_search"), dict) else {}

    global_base = str(global_llm.get("api_base") or "").strip()
    global_key = str(global_llm.get("api_key") or "").strip()
    req_base = str(body.get("api_base") or "").strip()
    req_key = str(body.get("api_key") or "").strip()

    if scope == "llm":
        effective_base_raw = req_base or global_base
        effective_key = req_key if (req_key and req_key != SECRET_MASK_SENTINEL) else global_key
        use_sys_proxy = (
            normalize_bool(body.get("use_system_proxy"), True)
            if body.get("use_system_proxy") is not None
            else normalize_bool(global_llm.get("use_system_proxy"), True)
        )
        proxy = (
            (str(body.get("proxy") or "").strip() or None)
            if ("proxy" in body and body.get("proxy") is not None)
            else (str(global_llm.get("proxy") or "").strip() or None)
        )
    else:
        saved_nl_base = str(nl_cfg.get("api_base") or "").strip()
        saved_nl_key = str(nl_cfg.get("api_key") or "").strip()
        effective_base_raw = req_base or saved_nl_base or global_base
        if req_key and req_key != SECRET_MASK_SENTINEL:
            effective_key = req_key
        else:
            # 安全边界：更换 api_base 时绝不继承 nl_search.api_key 或跨站继承 llm.api_key
            nl_anchor = saved_nl_base or global_base
            effective_key = (
                saved_nl_key
                if (saved_nl_key and ((not req_base) or _bases_match(effective_base_raw, nl_anchor)))
                else ""
            )
            if not effective_key and _bases_match(effective_base_raw, global_base):
                effective_key = global_key
        use_sys_proxy = (
            normalize_bool(body.get("use_system_proxy"), True)
            if body.get("use_system_proxy") is not None
            else (
                normalize_bool(nl_cfg.get("use_system_proxy"), True)
                if nl_cfg.get("use_system_proxy") is not None
                else normalize_bool(global_llm.get("use_system_proxy"), True)
            )
        )
        proxy = (
            str(body.get("proxy") or "").strip()
            or str(nl_cfg.get("proxy") or "").strip()
            or str(global_llm.get("proxy") or "").strip()
            or None
        )

    api_base = _normalize_api_base(effective_base_raw)
    is_loopback = is_loopback_url(api_base)
    if not is_loopback and not effective_key:
        raise _CatalogError("missing_api_key", "请先填写 API Key")

    return ModelsRequestConfig(
        scope=scope,
        api_base=api_base,
        models_url=_build_models_url(api_base),
        api_key=effective_key,
        use_system_proxy=use_sys_proxy,
        proxy=proxy,
        is_loopback=is_loopback,
    )


def parse_models_payload(data: Any) -> list[dict[str, str]]:
    """兼容解析 OpenAI (`data`)、Google/Ollama (`models`) 与顶层数组三种模型列表格式。"""
    if isinstance(data, list):
        raw_items = data
    elif isinstance(data, dict):
        if isinstance(data.get("data"), list):
            raw_items = data["data"]
        elif isinstance(data.get("models"), list):
            raw_items = data["models"]
        else:
            raise _CatalogError("invalid_response", "上游返回的模型列表 JSON 格式不受支持")
    else:
        raise _CatalogError("invalid_response", "上游返回的模型列表 JSON 格式不受支持")

    dedup: dict[str, dict[str, str]] = {}
    for entry in raw_items:
        if isinstance(entry, str):
            mid, owned_by = entry.strip(), ""
        elif isinstance(entry, dict):
            mid = str(entry.get("id") or entry.get("name") or "").strip()
            owned_by = str(entry.get("owned_by") or "").strip()
        else:
            continue
        if not mid:
            continue
        if mid not in dedup:
            dedup[mid] = {"id": mid, **({"owned_by": owned_by} if owned_by else {})}
        elif owned_by and "owned_by" not in dedup[mid]:
            dedup[mid]["owned_by"] = owned_by
    return sorted(dedup.values(), key=lambda m: m["id"])


async def fetch_llm_models_catalog(
    payload: dict[str, Any] | None,
    *,
    settings: dict[str, Any] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """异步请求 `{api_base}/models` 并返回统一脱敏结果（所有业务与上游错误均适合 HTTP 200）。"""
    try:
        cfg = resolve_models_request_config(payload, settings=settings)
    except _CatalogError as exc:
        return _error_payload(exc.error_code, str(exc))

    headers: dict[str, str] = {"Accept": "application/json"}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"
    secrets = (cfg.api_key,) if cfg.api_key else ()

    timeout = httpx.Timeout(
        connect=MODELS_CONNECT_TIMEOUT_SEC,
        read=MODELS_READ_TIMEOUT_SEC,
        write=MODELS_READ_TIMEOUT_SEC,
        pool=MODELS_CONNECT_TIMEOUT_SEC,
    )
    client_kwargs: dict[str, Any] = {
        "timeout": timeout,
        **build_httpx_proxy_kwargs(cfg.proxy, cfg.use_system_proxy, is_loopback=cfg.is_loopback),
    }
    if cfg.is_loopback:
        client_kwargs["proxy"] = None
        client_kwargs["trust_env"] = False
    if transport is not None:
        client_kwargs["transport"] = transport

    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(cfg.models_url, headers=headers)
    except httpx.ConnectTimeout as exc:
        return _error_payload("connect_timeout", f"连接模型服务超时（5s）：{exc}", secrets=secrets)
    except httpx.ReadTimeout as exc:
        return _error_payload("read_timeout", f"读取模型列表超时（12s）：{exc}", secrets=secrets)
    except httpx.TimeoutException as exc:
        return _error_payload("timeout", f"请求模型列表超时：{exc}", secrets=secrets)
    except httpx.HTTPError as exc:
        code = "unreachable" if cfg.is_loopback else "network_error"
        prefix = f"本地模型服务未启动或无法连接（{cfg.api_base}）" if cfg.is_loopback else "请求模型列表网络异常"
        return _error_payload(code, f"{prefix}：{exc}", secrets=secrets)

    status = int(resp.status_code)
    if status == 404:
        return _error_payload("not_found", "上游接口不支持 /models 模型列表（HTTP 404），请手动填写模型名称", secrets=secrets)
    if status >= 400:
        detail = _extract_error_detail(resp, secrets=secrets)
        if status in (401, 403):
            return _error_payload("auth_error", f"鉴权失败（HTTP {status}）：{detail}", secrets=secrets)
        if status == 429:
            return _error_payload("rate_limit", f"上游接口触发限流（HTTP 429）：{detail}", secrets=secrets)
        if status >= 500:
            return _error_payload("upstream_error", f"上游服务异常（HTTP {status}）：{detail}", secrets=secrets)
        return _error_payload(f"http_{status}", f"获取模型列表失败（HTTP {status}）：{detail}", secrets=secrets)

    try:
        data = resp.json()
    except Exception:
        return _error_payload("invalid_response", "上游返回的模型列表不是有效 JSON", secrets=secrets)

    try:
        models = parse_models_payload(data)
    except _CatalogError as exc:
        return _error_payload(exc.error_code, str(exc), secrets=secrets)

    if not models:
        return _error_payload("empty_models", "上游未返回任何可用模型，请检查接口地址或手动填写模型名称", secrets=secrets)

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    return {
        "ok": True,
        "api_base": cfg.api_base,
        "models": models,
        "reasoning_efforts": list(SUPPORTED_REASONING_EFFORTS),
        "elapsed_ms": elapsed_ms,
    }
