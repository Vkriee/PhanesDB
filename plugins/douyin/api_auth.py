"""抖音接口模式 Cookie 规范化、脱敏与 Chrome 请求头/公共参数构造。"""

from __future__ import annotations

import re
import secrets
import uuid
from typing import Any

try:
  from .api_sign import DEFAULT_BROWSER_PROFILE, generate_s_v_web_id
except ImportError:
  from api_sign import DEFAULT_BROWSER_PROFILE, generate_s_v_web_id

DOUYIN_API_BASE = "https://www.douyin.com"

# 对齐 Chrome 登录稳态发送顺序；未列出键保持原相对顺序附于末尾
BROWSER_COOKIE_ORDER: tuple[str, ...] = (
  "bd_ticket_guard_client_web_domain", "n_mh", "has_biz_token",
  "__security_server_data_status", "_bd_ticket_crypt_doamin",
  "SEARCH_RESULT_LIST_TYPE", "live_use_vvc", "store-region",
  "store-region-src", "d_ticket", "is_staff_user", "enter_pc_once",
  "hevc_supported", "passport_csrf_token", "passport_csrf_token_default",
  "UIFID", "uid_tt", "uid_tt_ss", "sid_tt", "sessionid", "sessionid_ss",
  "bd_ticket_guard_ts_sign_id", "__security_mc_1_s_sdk_crypt_sdk",
  "__security_mc_1_s_sdk_cert_key",
  "__security_mc_1_s_sdk_sign_data_key_web_protect", "is_dbsc",
  "is_support_rtm_web_ts", "stream_recommend_feed_params",
  "home_can_add_dy_2_desktop", "strategyABtestKey",
  "publish_badge_show_info", "is_dash_user", "sid_guard",
  "session_tlb_tag", "sid_ucp_v1", "ssid_ucp_v1", "IsDouyinActive",
  "x-web-secsdk-uid", "ttwid", "csrf_session_id", "s_v_web_id",
  "odin_tt", "x_tt_token", "fpk1", "fpk2",
)

_SESSION_COOKIE_KEYS = ("sessionid", "sessionid_ss", "sid_tt", "uid_tt", "uid_tt_ss")
_SENSITIVE_COOKIE_KEYS = (
  "sessionid", "sessionid_ss", "sid_tt", "sid_guard", "uid_tt", "uid_tt_ss",
  "sid_ucp_v1", "ssid_ucp_v1", "fpk1", "fpk2", "bd_ticket_guard_ts_sign_id",
  "x-web-secsdk-uid", "n_mh",
  "odin_tt", "UIFID", "uifid", "msToken", "s_v_web_id", "ttwid",
  "passport_csrf_token", "passport_csrf_token_default", "passport_auth_status",
  "csrf_session_id", "x_tt_token", "d_ticket", "web_sign_token",
)


def parse_cookie_string(cookie_str: str) -> dict[str, str]:
  """将 Cookie 字符串解析为保序字典（跳过空片段与无等号裸项）。"""
  out: dict[str, str] = {}
  for chunk in str(cookie_str or "").split(";"):
    name, sep, value = chunk.strip().partition("=")
    if name and sep:
      out[name.strip()] = value.strip()
  return out


def inspect_douyin_cookies(cookie_str: str) -> dict[str, Any]:
  """安全检查抖音 Cookie 是否含登录态与 UIFID（绝不返回任何明文 Cookie 值）。"""
  parsed = parse_cookie_string(cookie_str)
  has_session = any(bool(parsed.get(k)) for k in _SESSION_COOKIE_KEYS)
  has_uifid = bool(parsed.get("UIFID"))
  return {
    "logged_in": bool(has_session),
    "cookie_count": len(parsed),
    "uid": "",
    "has_session": bool(has_session),
    "has_uifid": has_uifid,
  }


def sanitize_error_text(text: str, cookie_str: str = "") -> str:
  """脱敏日志或异常文本，防止任意敏感 Cookie 明文泄露。"""
  cleaned = str(text or "")
  if not cleaned:
    return ""
  if cookie_str:
    parsed = parse_cookie_string(cookie_str)
    for key in _SENSITIVE_COOKIE_KEYS:
      val = parsed.get(key)
      if val and len(val) >= 4:
        cleaned = cleaned.replace(val, "[REDACTED]")
    if len(cookie_str.strip()) >= 8:
      cleaned = cleaned.replace(cookie_str.strip(), "[REDACTED]")
  for key in _SENSITIVE_COOKIE_KEYS:
    cleaned = re.sub(rf"(?i)\b{re.escape(key)}\s*=\s*[^;\s,'\"]+", f"{key}=[REDACTED]", cleaned)
  return cleaned


class DouyinAuthState:
  """管理抖音接口会话的规范化 Cookie、自动补全字段与浏览器 wire 序序列化。"""

  def __init__(self, cookie_str: str = "") -> None:
    self.raw_cookie_str = ""
    self.cookies: dict[str, str] = {}
    self._bare_tokens: list[str] = []
    self.initial_ms_token = ""
    self.update(cookie_str)

  def update(self, cookie_str: str) -> None:
    raw = str(cookie_str or "").strip()
    self.raw_cookie_str = raw
    parsed: dict[str, str] = {}
    bare: list[str] = []
    for chunk in raw.split(";"):
      name, sep, value = chunk.strip().partition("=")
      if not name:
        continue
      if not sep:
        bare.append(name)
        continue
      parsed[name.strip()] = value.strip()

    # msToken 仅放 query，不留在 Cookie 头中，避免与动态刷新冲突
    self.initial_ms_token = parsed.pop("msToken", "")
    self._bare_tokens = bare

    # 按浏览器 wire 序重排并自动补齐前端安全 SDK / UI 存在性 Cookie
    if not parsed.get("s_v_web_id"):
      parsed["s_v_web_id"] = generate_s_v_web_id()
    if parsed and any(parsed.get(k) for k in _SESSION_COOKIE_KEYS):
      parsed.setdefault("__security_server_data_status", "1")
      parsed.setdefault("__security_mc_1_s_sdk_cert_key", uuid.uuid4().hex[:18])
      parsed.setdefault("__security_mc_1_s_sdk_sign_data_key_web_protect", uuid.uuid4().hex[:18])
      parsed.setdefault("_bd_ticket_crypt_doamin", "2")
      parsed.setdefault("csrf_session_id", secrets.token_hex(16))
      parsed.setdefault("SEARCH_RESULT_LIST_TYPE", '"single"')
      parsed.setdefault("live_use_vvc", '"false"')
      parsed.setdefault("publish_badge_show_info", "0,0,0,0")

    known = [k for k in BROWSER_COOKIE_ORDER if k in parsed]
    rest = [k for k in parsed if k not in BROWSER_COOKIE_ORDER]
    self.cookies = {k: parsed[k] for k in known + rest}

  @property
  def uifid(self) -> str:
    return self.cookies.get("UIFID", "")

  @property
  def verify_fp(self) -> str:
    return self.cookies.get("s_v_web_id", "")

  @property
  def ttwid(self) -> str:
    return self.cookies.get("ttwid", "")

  def merge_response_cookies(self, fresh: dict[str, str] | None) -> None:
    if not fresh:
      return
    for name, value in fresh.items():
      if not name or value in (None, "") or name == "msToken":
        continue
      self.cookies[str(name)] = str(value)

  def cookie_header(self) -> str:
    known = [k for k in BROWSER_COOKIE_ORDER if k in self.cookies]
    rest = [k for k in self.cookies if k not in BROWSER_COOKIE_ORDER]
    parts = [f"{k}={self.cookies[k]}" for k in known + rest]
    parts.extend(tok for tok in self._bare_tokens if tok not in self.cookies)
    return "; ".join(parts)

  def all_sensitive_cookie_str(self) -> str:
    """合并原始与运行时更新后的 Cookie 串，供日志/异常脱敏全覆盖使用。"""
    hdr = self.cookie_header()
    if self.raw_cookie_str and hdr and self.raw_cookie_str != hdr:
      return f"{self.raw_cookie_str}; {hdr}"
    return self.raw_cookie_str or hdr


def build_xhr_headers(method: str, *, referer: str | None = None, uifid: str = "", cookie_str: str = "",
  has_form: bool = False, csrf_token: str = "", session_dtrait: str = "",
  origin: str = DOUYIN_API_BASE, user_agent: str = "") -> dict[str, str]:
  """按 Chrome 155 实录顺序构造抖音主站 XHR 请求头。"""
  del has_form
  prof = DEFAULT_BROWSER_PROFILE
  m = method.strip().upper()
  headers: dict[str, str] = {
    "user-agent": str(user_agent or prof["ua"]),
    "accept": "application/json, text/plain, */*",
  }
  if m == "POST":
    headers["content-type"] = "application/x-www-form-urlencoded; charset=UTF-8"

  headers["sec-ch-ua"] = prof["sec_ch_ua"]
  headers["sec-ch-ua-mobile"] = "?0"
  headers["sec-ch-ua-platform"] = prof["sec_ch_ua_platform"]
  headers["accept-language"] = prof["accept_language"]
  headers["priority"] = "u=1, i"
  headers["sec-fetch-dest"] = "empty"
  headers["sec-fetch-mode"] = "cors"
  headers["sec-fetch-site"] = "same-origin"
  if referer:
    headers["referer"] = referer
  if m == "POST":
    headers["origin"] = origin
  if uifid:
    headers["uifid"] = uifid
  if csrf_token:
    headers["x-secsdk-csrf-token"] = csrf_token
  if session_dtrait:
    headers["x-tt-session-dtrait"] = session_dtrait
  if cookie_str:
    headers["cookie"] = cookie_str
  return headers


def build_mssdk_headers(*, user_agent: str = "") -> dict[str, str]:
  """构造 mssdk.bytedance.com 跨域令牌交换请求头（绝不附带主站 Cookie）。"""
  prof = DEFAULT_BROWSER_PROFILE
  return {
    "sec-ch-ua-platform": prof["sec_ch_ua_platform"],
    "referer": f"{DOUYIN_API_BASE}/",
    "user-agent": str(user_agent or prof["ua"]),
    "sec-ch-ua": prof["sec_ch_ua"],
    "content-type": "text/plain;charset=UTF-8",
    "sec-ch-ua-mobile": "?0",
    "accept": "*/*",
    "accept-language": "zh-CN,zh;q=0.9",
    "cache-control": "no-cache",
    "origin": DOUYIN_API_BASE,
    "pragma": "no-cache",
    "priority": "u=1, i",
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "cross-site",
  }


def build_csrf_head_headers(cookie_str: str, *, origin: str = DOUYIN_API_BASE,
  user_agent: str = "") -> dict[str, str]:
  """构造向主站换取 x-secsdk-csrf-token 的 6 字段 HEAD 请求头。"""
  prof = DEFAULT_BROWSER_PROFILE
  headers = {
    "x-secsdk-csrf-request": "1",
    "referer": f"{origin}/",
    "user-agent": str(user_agent or prof["ua"]),
    "x-secsdk-csrf-version": "1.2.22",
    "accept": "*/*",
    "accept-language": prof["accept_language"],
  }
  if cookie_str:
    headers["cookie"] = cookie_str
  return headers


def build_platform_params(*, webid: str = "", uifid: str = "", verify_fp: str = "",
  round_trip_time: str = "0", version_code: str = "170400", version_name: str = "17.4.0",
  include_uifid: bool = True, include_verify_fp: bool = True) -> dict[str, str]:
  """构造对齐 Chrome 155 实录顺序的抖音主站公共查询参数组。"""
  prof = DEFAULT_BROWSER_PROFILE
  params: dict[str, str] = {
    "device_platform": "webapp",
    "aid": "6383",
    "channel": "channel_pc_web",
    "update_version_code": "170400",
    "pc_client_type": "1",
    "pc_libra_divert": "Windows",
    "support_h265": "1",
    "support_dash": "1",
    "cpu_core_num": prof["cpu_core_num"],
    "version_code": version_code,
    "version_name": version_name,
    "cookie_enabled": "true",
    "screen_width": prof["screen_width"],
    "screen_height": prof["screen_height"],
    "browser_language": "zh-CN",
    "browser_platform": "Win32",
    "browser_name": prof["browser_name"],
    "browser_version": prof["browser_version"],
    "browser_online": "true",
    "engine_name": "Blink",
    "engine_version": prof["engine_version"],
    "os_name": "Windows",
    "os_version": "10",
    "device_memory": prof["device_memory"],
    "platform": "PC",
    "downlink": "10",
    "effective_type": "4g",
    "round_trip_time": round_trip_time,
  }
  if webid:
    params["webid"] = webid
  if include_uifid and uifid:
    params["uifid"] = uifid
  if include_verify_fp and verify_fp:
    params["verifyFp"] = verify_fp
    params["fp"] = verify_fp
  return params


__all__ = [
  "BROWSER_COOKIE_ORDER",
  "DOUYIN_API_BASE",
  "DouyinAuthState",
  "build_csrf_head_headers",
  "build_mssdk_headers",
  "build_platform_params",
  "build_xhr_headers",
  "inspect_douyin_cookies",
  "parse_cookie_string",
  "sanitize_error_text",
]
