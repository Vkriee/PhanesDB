"""抖音接口模式传输层：curl_cffi Chrome 指纹会话、回环直连与风控响应分类。"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import inspect
import json
import re
from typing import Any

import httpx

from core.plugin_sdk import build_httpx_proxy_kwargs

DOUYIN_FAV_PAGE_URL = "https://www.douyin.com/user/self?showTab=favorite_collection"
_CHALLENGE_TEXT_MARKERS = ("<html", "<!doctype html", "verifycenter", "captcha", "secsdk", "baxia", "x-vc-bdturing")
_CHALLENGE_MSG_MARKERS = ("captcha", "verify", "verify_fp", "验证", "风控", "人机", "滑动", "安全")
_RISK_STATUS_CODES = frozenset({10000, 2154, 10101, 10102})


class DouyinAuthError(RuntimeError):
  """抖音登录态失效或未认证异常（HTTP 401 或 status_code == 8）。"""


class DouyinVerificationRequiredError(RuntimeError):
  """抖音触发人机验证 / 风控质询异常（绝不自动绕过或求解）。"""

  def __init__(self, *, url: str, reason: str, message: str) -> None:
    super().__init__(message)
    self.url = str(url or DOUYIN_FAV_PAGE_URL)
    self.reason = str(reason or "verification_required")
    self.message = str(message or "抖音触发人机验证，请在浏览器完成验证后重试")


@dataclass
class HttpResponse:
  status_code: int
  text: str
  headers: dict[str, str]
  cookies: dict[str, str]


def resolve_chrome_impersonate(target_major: int = 155) -> str:
  """选择当前 curl_cffi 支持的最新桌面 Chrome 传输指纹。"""
  try:
    from curl_cffi.requests.impersonate import BrowserType

    supported = {item.value for item in BrowserType}
  except Exception:
    return "chrome"
  candidates = sorted(
    int(v[6:]) for v in supported if re.fullmatch(r"chrome\d+", v) and int(v[6:]) <= target_major
  )
  if candidates:
    return f"chrome{candidates[-1]}"
  return "chrome" if "chrome" in supported else "chrome124"


def is_loopback_url(base_url: str) -> bool:
  low = str(base_url or "").lower()
  return "127.0.0.1" in low or "localhost" in low or "[::1]" in low


def parse_mutation_result(status: int, body: dict[str, Any] | None, err: str) -> tuple[bool, int, str]:
  if status == 200 and isinstance(body, dict) and int(body.get("status_code", -1)) == 0:
    return True, 0, ""
  if status == 429:
    return False, 429, str((body or {}).get("status_msg") or err or "HTTP 429")
  sc = int(body.get("status_code", -1)) if isinstance(body, dict) else -1
  msg = (
    str(body.get("status_msg") or err or f"HTTP {status}")
    if isinstance(body, dict)
    else (err or f"HTTP {status}")
  )
  return False, sc, msg


def classify_response(status_code: int, text: str,
  headers: dict[str, str] | None = None) -> tuple[str, dict[str, Any] | None, str]:
  """识别抖音响应类别：ok / auth / verify / rate_limit / transient / http_error / json_error。"""
  lower_hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
  logid = lower_hdrs.get("x-tt-logid", "").strip()
  log_suffix = f" (logid={logid})" if logid else ""

  if status_code == 401:
    return "auth", None, f"http_401{log_suffix}"
  if status_code == 429:
    return "rate_limit", None, f"http_429{log_suffix}"
  if status_code >= 500:
    return "transient", None, f"http_{status_code}{log_suffix}"
  if status_code in (403, 444):
    return "verify", None, f"http_{status_code}{log_suffix}"

  bd = lower_hdrs.get("x-vc-bdturing-parameters") or lower_hdrs.get("bdturing-verify")
  if bd:
    subtype = ""
    try:
      info = json.loads(base64.b64decode(bd + "=" * (-len(bd) % 4)))
      subtype = str(info.get("subtype") or "")
    except Exception:
      pass
    tag = f"bdturing_{subtype}" if subtype else "bdturing"
    return "verify", None, f"{tag}{log_suffix}"

  pp = lower_hdrs.get("x-tt-verify-passport-decision")
  if pp:
    scene = ""
    try:
      scene = str((json.loads(pp).get("event_params") or {}).get("verify_scene") or "")
    except Exception:
      pass
    tag = f"passport_{scene}" if scene else "passport_verify"
    return "verify", None, f"{tag}{log_suffix}"

  stripped = str(text or "").strip()
  if status_code == 200 and not stripped:
    return "verify", None, f"empty_response{log_suffix}"
  if status_code != 200:
    low = stripped.lower()
    if any(m in low for m in _CHALLENGE_TEXT_MARKERS):
      return "verify", None, f"http_{status_code}_challenge{log_suffix}"
    return "http_error", None, f"http_{status_code}{log_suffix}"

  if "__ac_nonce" in stripped or "_$jsvmprt" in stripped:
    return "verify", None, f"acrawler_challenge{log_suffix}"

  try:
    data = json.loads(stripped)
  except Exception:
    low = stripped.lower()
    if any(m in low for m in _CHALLENGE_TEXT_MARKERS):
      return "verify", None, f"html_challenge{log_suffix}"
    return "json_error", None, f"invalid_json{log_suffix}"
  if not isinstance(data, dict):
    return "json_error", None, f"non_object_json{log_suffix}"

  sc_raw = data.get("status_code")
  sc = int(sc_raw) if sc_raw is not None and str(sc_raw).lstrip("-").isdigit() else None
  msg_low = str(data.get("status_msg") or "").strip().lower()
  if sc == 8:
    return "auth", data, "login_expired"
  if data.get("verify_data") or data.get("verify_center_decision_conf"):
    return "verify", data, f"verify_data{log_suffix}"
  if sc in _RISK_STATUS_CODES:
    return "verify", data, f"risk_code_{sc}{log_suffix}"
  if sc is not None and sc != 0 and any(m in msg_low for m in _CHALLENGE_MSG_MARKERS):
    return "verify", data, f"captcha_status_{sc}{log_suffix}"
  return "ok", data, ""


class DouyinHttpTransport:
  """统一管理 curl_cffi 持久 Chrome TLS/HTTP2 会话与可注入测试客户端。"""

  def __init__(self, *, base_url: str, proxy: str | None = None, use_system_proxy: bool = True,
    timeout: float = 20.0, http_client: httpx.AsyncClient | None = None) -> None:
    self._base_url = base_url
    self._proxy = str(proxy).strip() if (proxy and str(proxy).strip()) else None
    self._use_system_proxy = bool(use_system_proxy)
    self._timeout = max(3.0, float(timeout))
    self._http_client = http_client
    self._curl_session: Any | None = None

  def ensure_curl_session(self) -> Any:
    if self._curl_session is None:
      from curl_cffi.requests import AsyncSession as CurlAsyncSession

      proxy_kw = build_httpx_proxy_kwargs(
        self._proxy, self._use_system_proxy, is_loopback=is_loopback_url(self._base_url)
      )
      self._curl_session = CurlAsyncSession(
        impersonate=resolve_chrome_impersonate(),
        default_headers=False,
        http_version="v2",
        discard_cookies=True,
        timeout=self._timeout,
        **proxy_kw,
      )
    return self._curl_session

  async def send(self, method: str, url: str, *, headers: dict[str, str],
    content: str | bytes | None = None, timeout: float | None = None) -> HttpResponse:
    eff_timeout = self._timeout if timeout is None else max(2.0, float(timeout))
    m_upper = method.strip().upper()
    if self._http_client is not None:
      resp = await self._http_client.request(m_upper, url, headers=headers, content=content, timeout=eff_timeout)
      cookies = {k: v for k, v in resp.cookies.items()} if resp.cookies else {}
      return HttpResponse(
        status_code=int(resp.status_code),
        text=resp.text,
        headers={k.lower(): v for k, v in resp.headers.items()},
        cookies=cookies,
      )

    sess = self.ensure_curl_session()
    data = content.encode("utf-8") if isinstance(content, str) else content
    resp = await sess.request(m_upper, url, headers=headers, data=data, timeout=eff_timeout)
    cookies = resp.cookies.get_dict() if hasattr(resp, "cookies") and hasattr(resp.cookies, "get_dict") else {}
    return HttpResponse(
      status_code=int(resp.status_code),
      text=str(resp.text or ""),
      headers={str(k).lower(): str(v) for k, v in resp.headers.items()},
      cookies=dict(cookies or {}),
    )

  async def aclose(self) -> None:
    if self._curl_session is not None:
      sess = self._curl_session
      self._curl_session = None
      try:
        res = sess.close()
        if inspect.isawaitable(res):
          await res
      except Exception:
        pass


__all__ = [
  "DOUYIN_FAV_PAGE_URL",
  "DouyinAuthError",
  "DouyinHttpTransport",
  "DouyinVerificationRequiredError",
  "HttpResponse",
  "classify_response",
  "is_loopback_url",
  "parse_mutation_result",
  "resolve_chrome_impersonate",
]
