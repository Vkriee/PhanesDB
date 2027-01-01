"""Twitter / X twifork HTTP/TLS 传输桥接、RFC 6265 Cookie 隔离与挑战检测。"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

import httpx

from .constants import COOKIE_DOMAINS, DOMAIN

_SET_COOKIE_CT0_RE = re.compile(r"^\s*ct0=([^;]*)", re.IGNORECASE)
_CHALLENGE_KEYWORDS = (
  "arkose",
  "captcha",
  "cf-challenge",
  "cf-turnstile",
  "challenge-platform",
  "cloudflare",
  "just a moment",
  "attention required",
  "verify you are human",
  "account/access",
  "temporarily locked",
  "unlock your account",
)


def is_html_body(body_text: str, norm_headers: dict[str, str]) -> bool:
  if "text/html" in norm_headers.get("content-type", "").lower():
    return True
  head = body_text.lstrip()[:256].lower()
  return head.startswith("<!doctype html") or head.startswith("<html")


def detect_verification_challenge(status_code: int, norm_headers: dict[str, str], body_text: str,
  fallback_url: str) -> tuple[str, str, str] | None:
  """检测 Cloudflare / Arkose / HTML 挑战拦截（严禁自动绕过）。"""
  lower_body = body_text[:4096].lower()
  cf_mitigated = norm_headers.get("cf-mitigated", "").strip().lower()
  has_kw = any(kw in lower_body for kw in _CHALLENGE_KEYWORDS)
  if status_code == 403 and (cf_mitigated or has_kw):
    is_cf = bool(cf_mitigated) or any(k in lower_body for k in ("cloudflare", "cf-turnstile", "cf-challenge"))
    if is_cf:
      return (
        fallback_url or f"https://{DOMAIN}/account/access",
        "cloudflare_challenge",
        "X 接口触发 Cloudflare 人机验证，请在浏览器完成验证或重新同步 Cookies 后点击继续",
      )
    target = (
      f"https://{DOMAIN}/account/access"
      if ("arkose" in lower_body or "account/access" in lower_body)
      else (fallback_url or f"https://{DOMAIN}/account/access")
    )
    return (target, "human_verification_required", "X 接口触发人机验证拦截，请在浏览器完成验证或重新同步 Cookies 后点击继续")
  if is_html_body(body_text, norm_headers) and (status_code in (403, 503) or has_kw):
    target = (
      f"https://{DOMAIN}/account/access"
      if ("account/access" in lower_body or "arkose" in lower_body)
      else (fallback_url or f"https://{DOMAIN}/account/access")
    )
    return (target, "html_challenge", "X 返回了人机验证页面，请在浏览器完成验证或重新同步 Cookies 后点击继续")
  return None


def extract_rotated_ct0(headers: Any) -> str | None:
  """从响应 Set-Cookie 头中提取新的非空 ct0 令牌。"""
  raw_list: list[str] = []
  if hasattr(headers, "get_list"):
    try:
      raw_list = list(headers.get_list("set-cookie"))
    except Exception:
      raw_list = []
  if not raw_list and hasattr(headers, "get") and headers.get("set-cookie"):
    raw_list = [str(headers.get("set-cookie"))]
  for item in raw_list:
    m = _SET_COOKIE_CT0_RE.match(str(item))
    if not m:
      continue
    val = m.group(1).strip().strip('"')
    low = str(item).lower().replace(" ", "")
    if val and val.lower() != "deleted" and "max-age=0" not in low:
      return val
  return None


def fatal_errors(response: Any, data_key: str) -> list[dict[str, Any]]:
  """若响应含 errors 且缺失目标 data_key，则返回致命错误列表。"""
  if not isinstance(response, dict):
    return []
  errors = response.get("errors")
  if not isinstance(errors, list) or not errors:
    return []
  text = json.dumps(response.get("data") or {}, ensure_ascii=False)
  if f'"{data_key}"' in text:
    return []
  return [e for e in errors if isinstance(e, dict)]


def has_rate_limit_error(response: Any) -> bool:
  """判断 GraphQL 响应体是否包含 code 88 或 rate limit 软限流错误。"""
  if not isinstance(response, dict):
    return False
  errors = response.get("errors")
  if not isinstance(errors, list):
    return False
  for err in errors:
    if not isinstance(err, dict):
      continue
    if err.get("code") == 88 or "rate limit" in str(err.get("message") or "").lower():
      return True
  return False


def get_jar_cookies(http_client: httpx.AsyncClient) -> dict[str, str]:
  """遍历 cookie jar 读取全部 Cookies（规避多域同名触发 CookieConflict）。"""
  cookies: dict[str, str] = {}
  for cookie in http_client.cookies.jar:
    if cookie.name:
      cookies[cookie.name] = cookie.value or ""
  return cookies


def cookies_for_url(http_client: httpx.AsyncClient, url: str) -> dict[str, str]:
  """严格按 RFC 6265 域名作用域筛选应发往目标 URL 的 Cookies。"""
  host = (urlparse(url).hostname or "").lower()
  cookies: dict[str, str] = {}
  for cookie in http_client.cookies.jar:
    domain = (cookie.domain or "").lower()
    if not domain:
      cookies[cookie.name] = cookie.value or ""
    elif domain.startswith("."):
      base = domain[1:]
      if host == base or host.endswith("." + base):
        cookies[cookie.name] = cookie.value or ""
    elif host == domain:
      cookies[cookie.name] = cookie.value or ""
  return cookies


def set_scoped_cookie(http_client: httpx.AsyncClient, curl_session: Any, name: str, value: str) -> None:
  """清除所有域上的同名旧副本后写入共享域，防止旧账号 Cookie 残留引发 403 code 353。"""
  for cookie in list(http_client.cookies.jar):
    if cookie.name == name:
      http_client.cookies.jar.clear(cookie.domain, cookie.path, cookie.name)
  if curl_session is not None and hasattr(curl_session, "cookies"):
    jar = getattr(curl_session.cookies, "jar", None)
    if jar is not None:
      for cookie in list(jar):
        if cookie.name == name:
          jar.clear(cookie.domain, cookie.path, cookie.name)
  for domain in COOKIE_DOMAINS:
    http_client.cookies.set(name, value, domain=domain)


def remove_duplicate_ct0_cookie(http_client: httpx.AsyncClient, curl_session: Any,
  resp_headers: Any = None) -> bool:
  """保留最新 ct0 值同步至共享域并清除多余主机级副本；返回 ct0 是否发生了轮换更新。"""
  current_ct0 = get_jar_cookies(http_client).get("ct0", "")
  rotated = extract_rotated_ct0(resp_headers)
  if rotated and rotated != current_ct0:
    set_scoped_cookie(http_client, curl_session, "ct0", rotated)
    return True
  captured_host_ct0 = ""
  surplus: list[tuple[str, str, str]] = []
  for cookie in list(http_client.cookies.jar):
    if cookie.name == "ct0" and cookie.domain not in COOKIE_DOMAINS:
      if cookie.value and cookie.value.lower() != "deleted":
        captured_host_ct0 = cookie.value
      surplus.append((cookie.domain, cookie.path, cookie.name))
  if captured_host_ct0 and captured_host_ct0 != current_ct0:
    set_scoped_cookie(http_client, curl_session, "ct0", captured_host_ct0)
    return True
  for dom, path, name in surplus:
    http_client.cookies.jar.clear(dom, path, name)
  return False


async def send_via_transport(http_client: httpx.AsyncClient, curl_session: Any, method: str, url: str,
  **kwargs: Any) -> httpx.Response:
  """统一发送请求：无 curl_session 时走 httpx；启用 impersonate 时桥接 curl_cffi 并隔离 Cookie。"""
  if curl_session is None:
    return await http_client.request(method, url, **kwargs)
  forwarded = {k: kwargs[k] for k in ("headers", "params", "data", "json", "timeout") if k in kwargs}
  # 显式透传 follow_redirects，避免 curl_cffi 默认跟随重定向吞掉 /account/access
  forwarded["allow_redirects"] = bool(kwargs.get("follow_redirects", False))
  sent = cookies_for_url(http_client, url)
  r = await curl_session.request(method, url, cookies=sent, **forwarded)
  if hasattr(r, "cookies") and getattr(r.cookies, "jar", None) is not None:
    for cookie in r.cookies.jar:
      if sent.get(cookie.name) == cookie.value:
        continue
      # 清理所有域上的同名旧副本后写入新值，防止 .twitter.com 上的旧 ct0 覆盖新值
      set_scoped_cookie(http_client, None, cookie.name, cookie.value)
  if hasattr(curl_session, "cookies"):
    curl_session.cookies.clear()
  resp_headers = {k: v for k, v in r.headers.items() if k.lower() not in ("content-encoding", "content-length")}
  return httpx.Response(
    status_code=r.status_code,
    headers=resp_headers,
    content=r.content,
    request=httpx.Request(method, url),
  )


__all__ = [
  "cookies_for_url",
  "detect_verification_challenge",
  "extract_rotated_ct0",
  "fatal_errors",
  "get_jar_cookies",
  "has_rate_limit_error",
  "is_html_body",
  "remove_duplicate_ct0_cookie",
  "send_via_transport",
  "set_scoped_cookie",
]
