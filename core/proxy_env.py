"""纯标准库系统代理探测与子进程代理环境变量构建模块。"""

from __future__ import annotations

import json
import os
from typing import Any, Mapping
import urllib.request

_PROXY_ENV_KEYS: tuple[str, ...] = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
  "npm_config_proxy", "npm_config_https_proxy")

_SCHEME_KEYS: tuple[str, ...] = ("http", "https", "all", "socks")

_DEFAULT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def _normalize_proxy_url(raw: str | None) -> str:
  clean = str(raw or "").strip()
  if not clean:
    return ""
  if "://" not in clean:
    return f"http://{clean}"
  return clean

def _normalize_bool_value(raw: Any, default: bool = True) -> bool:
  if raw is None:
    return default
  if isinstance(raw, bool):
    return raw
  if isinstance(raw, str):
    low = raw.strip().lower()
    if low in ("true", "1", "yes", "on"):
      return True
    if low in ("false", "0", "no", "off"):
      return False
    return default
  if isinstance(raw, (int, float)):
    return bool(raw)
  return default

def _normalize_proxy_dict(raw: Mapping[Any, Any]) -> dict[str, str]:
  out: dict[str, str] = {}
  for k, v in raw.items():
    key = str(k or "").strip().lower()
    val = str(v or "").strip()
    if key and val:
      out[key] = val
  return out

def read_system_proxies() -> dict[str, str]:
  """读取当前环境变量与 Windows 注册表系统代理映射（键名小写）。"""
  try:
    raw_proxies = urllib.request.getproxies()
  except Exception:
    return {}
  proxies = _normalize_proxy_dict(raw_proxies) if isinstance(raw_proxies, Mapping) else {}

  # Python 的 getproxies() 在仅设置了 NO_PROXY 时会短路跳过 Windows 注册表，这里补读并合并
  has_scheme_proxy = any(k in proxies for k in _SCHEME_KEYS)
  if not has_scheme_proxy and hasattr(urllib.request, "getproxies_registry"):
    try:
      raw_reg = urllib.request.getproxies_registry()
    except Exception:
      raw_reg = {}
    reg = _normalize_proxy_dict(raw_reg) if isinstance(raw_reg, Mapping) else {}
    if reg:
      proxies = {**reg, **proxies}
  return proxies

def get_system_proxy_fingerprint() -> tuple[tuple[str, str], ...]:
  """返回当前系统代理映射的稳定可哈希指纹，用于连接池缓存键。"""
  return tuple(sorted(read_system_proxies().items()))

def _read_network_section(settings_path: str) -> dict[str, Any]:
  if not os.path.isfile(settings_path):
    return {}
  try:
    with open(settings_path, "r", encoding="utf-8") as f:
      data = json.load(f)
  except Exception:
    return {}
  if not isinstance(data, dict):
    return {}
  pg = data.get("plugins_global")
  if not isinstance(pg, dict):
    return {}
  net = pg.get("network")
  return net if isinstance(net, dict) else {}

def load_global_network_proxy_settings(project_root: str | None = None) -> tuple[str | None, bool]:
  """纯标准库读取全局网络代理配置 `(proxy, use_system_proxy)`，异常安全回退 `(None, True)`。"""
  root = os.path.abspath(project_root) if project_root else _DEFAULT_ROOT
  default_net = _read_network_section(os.path.join(root, "core", "default_app_settings.json"))
  user_net = _read_network_section(os.path.join(root, "data", "app_settings.json"))
  merged: dict[str, Any] = {**default_net, **user_net}

  raw_proxy = merged.get("proxy")
  clean_proxy = str(raw_proxy).strip() if (raw_proxy is not None and str(raw_proxy).strip()) else None
  use_system_proxy = _normalize_bool_value(merged.get("use_system_proxy"), True)
  return clean_proxy, use_system_proxy

def build_subprocess_proxy_env(base_env: Mapping[str, str] | None = None, *, proxy: str | None = None,
  use_system_proxy: bool = True) -> dict[str, str]:
  """为 git/pip/npm 等命令行子进程构造遵循代理配置的环境变量副本。"""
  env: dict[str, str] = dict(os.environ if base_env is None else base_env)

  explicit = _normalize_proxy_url(proxy)
  if explicit:
    env.pop("ALL_PROXY", None)
    env.pop("all_proxy", None)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "npm_config_proxy", "npm_config_https_proxy"):
      env[key] = explicit
    return env

  if not use_system_proxy:
    for key in _PROXY_ENV_KEYS:
      env.pop(key, None)
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    return env

  sys_proxies = read_system_proxies()
  http_p = _normalize_proxy_url(sys_proxies.get("http") or sys_proxies.get("all"))
  https_p = _normalize_proxy_url(sys_proxies.get("https") or sys_proxies.get("http") or sys_proxies.get("all"))
  all_p = _normalize_proxy_url(sys_proxies.get("all"))

  if http_p:
    env["HTTP_PROXY"] = http_p
    env["http_proxy"] = http_p
    env["npm_config_proxy"] = http_p
  if https_p:
    env["HTTPS_PROXY"] = https_p
    env["https_proxy"] = https_p
    env["npm_config_https_proxy"] = https_p
  if all_p:
    env["ALL_PROXY"] = all_p
    env["all_proxy"] = all_p

  no_proxy = sys_proxies.get("no", "")
  if no_proxy and "NO_PROXY" not in env and "no_proxy" not in env:
    env["NO_PROXY"] = no_proxy
    env["no_proxy"] = no_proxy

  return env

def build_subprocess_proxy_env_for_project(project_root: str,
  base_env: Mapping[str, str] | None = None) -> dict[str, str]:
  """读取指定项目根目录的全局网络代理配置并构造子进程环境变量。"""
  proxy_url, use_system_proxy = load_global_network_proxy_settings(project_root)
  return build_subprocess_proxy_env(base_env, proxy=proxy_url, use_system_proxy=use_system_proxy)
