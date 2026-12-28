"""Cats 插件管理器辅助工具：路径归一化、配置脱敏与 Chrome 零弹窗被动探活。"""

from __future__ import annotations

import copy
import inspect
import json
import os
import re
import socket
from typing import Any
import urllib.request

EVENT_PREFIX = "@@EVENT@@"
DEFAULT_INSTANCE_ID = "default"
SECRET_MASK_SENTINEL = "••••••••"


def _get_nested(data: dict[str, Any], dotted_key: str, default: Any = None) -> Any:
    cur: Any = data
    for part in dotted_key.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return default
    return cur


def _set_nested(data: dict[str, Any], dotted_key: str, value: Any) -> None:
    parts = [p for p in dotted_key.split(".") if p]
    if not parts:
        return
    cur: dict[str, Any] = data
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def extract_masked_schema_keys(schema: dict[str, Any]) -> list[str]:
    """
    从 config_schema.json 中提取需要后端脱敏回传的字段键路径：
    仅作用于显式声明 `type == "secret_text"` 或 `mask_in_response == true` 的字段，
    不改变现有 twitter/pixiv/ehentai 的 `secret_textarea` 行为。
    """
    keys: list[str] = []
    seen: set[str] = set()

    def _visit_field(field: Any) -> None:
        if not isinstance(field, dict):
            return
        ftype = str(field.get("type") or "")
        fkey = str(field.get("key") or "").strip()
        if fkey and (ftype == "secret_text" or bool(field.get("mask_in_response"))):
            if fkey not in seen:
                seen.add(fkey)
                keys.append(fkey)

    for page in schema.get("pages") or []:
        if not isinstance(page, dict):
            continue
        for section in page.get("sections") or []:
            if not isinstance(section, dict):
                continue
            for fld in section.get("fields") or []:
                _visit_field(fld)
    return keys


def mask_config_for_display(config: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """返回脱敏后的配置副本，避免将 API Key 明文下发给前端。"""
    masked_keys = extract_masked_schema_keys(schema)
    if not masked_keys:
        return config
    cloned = copy.deepcopy(config)
    for dotted_key in masked_keys:
        raw = _get_nested(cloned, dotted_key, "")
        if isinstance(raw, str) and raw.strip():
            _set_nested(cloned, dotted_key, SECRET_MASK_SENTINEL)
    return cloned


def restore_masked_secrets(
    new_cfg: dict[str, Any],
    current_cfg: dict[str, Any],
    schema: dict[str, Any],
) -> dict[str, Any]:
    """若前端提交的脱敏字段仍为占位符，则保留磁盘中的真实密钥，防止保存其它配置时覆盖丢失。"""
    masked_keys = extract_masked_schema_keys(schema)
    if not masked_keys:
        return new_cfg
    cleaned = copy.deepcopy(new_cfg)
    for dotted_key in masked_keys:
        incoming = _get_nested(cleaned, dotted_key, None)
        if incoming == SECRET_MASK_SENTINEL:
            existing = _get_nested(current_cfg, dotted_key, "")
            _set_nested(cleaned, dotted_key, existing)
    return cleaned


def _call_hook_flexible(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """按 Hook 函数实际签名透传可选关键字参数，兼容精简签名。"""
    try:
        sig = inspect.signature(fn)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        filtered = {k: v for k, v in kwargs.items() if has_var_kw or k in sig.parameters}
        return fn(*args, **filtered)
    except (TypeError, ValueError):
        return fn(*args)


def resolve_plugin_chrome_target(plugin: Any, cfg: dict[str, Any] | None = None) -> tuple[str, str]:
    """解析插件当前生效的 `(chrome_debug_addr, chrome_user_path)`。"""
    eff_cfg = cfg if isinstance(cfg, dict) else plugin.load_config(resolve_global=True)
    addr = str(_get_nested(eff_cfg, "browser.chrome_debug_addr", "") or "").strip() or "127.0.0.1:9222"
    user_dir = str(_get_nested(eff_cfg, "paths.chrome_user_path", "") or "").strip()
    return addr, user_dir


def normalize_chrome_probe_key(addr: str, user_data_dir: str = "") -> tuple[str, str]:
    """将 `(addr, user_data_dir)` 归一化为探测去重键，避免同实例重复探测。"""
    clean = re.sub(r"^(?:https?|wss?)://", "", (addr or "127.0.0.1:9222").strip()).split("/", 1)[0].rstrip("/")
    clean = clean.replace("localhost", "127.0.0.1")
    host, _, port_str = clean.partition(":")
    norm_host = (host or "127.0.0.1").lower()
    norm_port = port_str if port_str.isdigit() else "9222"
    norm_dir = os.path.normcase(os.path.abspath(user_data_dir.strip())) if (user_data_dir or "").strip() else ""
    return f"{norm_host}:{norm_port}", norm_dir


def call_cdp_status_provider(provider: Any, addr: str = "", user_data_dir: str = "") -> bool:
    """调用 `cdp_status_provider`，兼容零参 mock 与接收 `(addr, user_data_dir)` 的 `CDPHub`。"""
    if provider is None:
        return False
    try:
        sig = inspect.signature(provider)
        positional = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        if addr and (has_var_pos or len(positional) >= 2):
            res = provider(addr, user_data_dir)
        elif addr and len(positional) == 1:
            res = provider(addr)
        else:
            res = provider()
        if isinstance(res, dict):
            return bool(res.get("connected"))
        return bool(res)
    except Exception:
        return False


def plugin_requires_debug_browser(plugin: Any, cfg: dict[str, Any] | None = None) -> bool:
    """通过探活敏感度对比判断插件当前配置是否依赖调试浏览器（零站点硬编码）。"""
    if not plugin.manifest.get("supports_browser_probe"):
        return False
    eff_cfg = cfg if isinstance(cfg, dict) else plugin.load_config(resolve_global=True)
    hook_fn = plugin.get_hooks().get("inspect_crawl_readiness")
    if hook_fn is not None:
        try:
            base = _call_hook_flexible(hook_fn, eff_cfg, cdp_connected=False, chrome_probed=False)
            probed = _call_hook_flexible(hook_fn, eff_cfg, cdp_connected=False, chrome_probed=True)
            if isinstance(base, dict) and isinstance(probed, dict):
                if base == probed:
                    return False
                return bool(probed.get("ready")) or str(probed.get("auth_kind") or "").lower() == "browser"
        except Exception:
            pass
    return str(_get_nested(eff_cfg, "crawler.crawl_mode", "") or "").strip().lower() != "api"


def probe_chrome_port_passive(addr: str, user_data_dir: str = "") -> dict[str, Any]:
    """
    零弹窗被动检测 Chrome 调试端口就绪状态：
    仅通过 HTTP /json/version 或 DevToolsActivePort 文件 + 纯 TCP 连接测试，
    绝不发起 WebSocket 握手。
    """
    clean = re.sub(r"^https?://", "", (addr or "127.0.0.1:9222").strip()).rstrip("/")
    clean = clean.replace("localhost", "127.0.0.1")
    host, _, port_str = clean.partition(":")
    port = int(port_str) if port_str.isdigit() else 9222

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{host}:{port}/json/version", timeout=0.8) as resp:
            info = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if info.get("webSocketDebuggerUrl") or info.get("Browser"):
                return {
                    "ready": True,
                    "addr": f"{host}:{port}",
                    "mode": "http_json_version",
                    "browser": info.get("Browser", "Chrome"),
                }
    except Exception:
        pass

    candidates: list[str] = []
    if user_data_dir:
        candidates.append(os.path.join(user_data_dir, "DevToolsActivePort"))
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidates.extend(
            [
                os.path.join(local_app, "Google", "Chrome", "User Data", "DevToolsActivePort"),
                os.path.join(local_app, "Google", "Chrome Beta", "User Data", "DevToolsActivePort"),
                os.path.join(local_app, "Google", "Chrome Dev", "User Data", "DevToolsActivePort"),
                os.path.join(local_app, "Microsoft", "Edge", "User Data", "DevToolsActivePort"),
            ]
        )

    seen_paths: set[str] = set()
    for cpath in candidates:
        norm = os.path.normcase(os.path.abspath(cpath))
        if norm in seen_paths or not os.path.isfile(cpath):
            continue
        seen_paths.add(norm)
        try:
            with open(cpath, "r", encoding="utf-8") as f:
                lines = [ln.strip() for ln in f if ln.strip()]
            if len(lines) >= 2 and lines[0].isdigit():
                aport = int(lines[0])
                with socket.create_connection((host, aport), timeout=0.4):
                    return {
                        "ready": True,
                        "addr": f"{host}:{aport}",
                        "mode": "devtools_active_port",
                        "browser": "Chrome Remote Debugging",
                    }
        except OSError:
            continue

    try:
        with socket.create_connection((host, port), timeout=0.4):
            return {
                "ready": True,
                "addr": f"{host}:{port}",
                "mode": "tcp_port_open",
                "browser": "Chrome",
            }
    except OSError:
        return {
            "ready": False,
            "addr": f"{host}:{port}",
            "mode": "offline",
            "browser": "",
        }
