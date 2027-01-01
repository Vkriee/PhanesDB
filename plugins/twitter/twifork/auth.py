"""Twitter / X twifork Cookie 解析、RFC 6238 TOTP 生成与登录状态机。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import json
import re
import struct
import time
from typing import Any, Awaitable, Callable
from urllib.parse import unquote

from .errors import ClientTransactionError, LoginRetired, Unauthorized, sanitize_error_text

LOGIN_RETIRED_MESSAGE = (
  "X 已停用旧版账号密码登录接口 (LoginFlow / code 366)，"
  "请改用「更新 Cookies」从浏览器同步，或粘贴包含 auth_token 的 Cookies。"
)

_LOGIN_SUBTASK_VERSIONS: dict[str, int] = {
  "action_list": 2,
  "alert_dialog": 1,
  "app_download_cta": 1,
  "check_logged_in_account": 1,
  "choice_selection": 3,
  "contacts_live_sync_permission_prompt": 0,
  "cta": 7,
  "email_verification": 2,
  "end_flow": 1,
  "enter_date": 1,
  "enter_email": 2,
  "enter_password": 5,
  "enter_phone": 2,
  "enter_recaptcha": 1,
  "enter_text": 5,
  "enter_username": 2,
  "generic_urt": 3,
  "in_app_notification": 1,
  "interest_picker": 3,
  "js_instrumentation": 1,
  "menu_dialog": 1,
  "notifications_permission_prompt": 2,
  "open_account": 2,
  "open_home_timeline": 1,
  "open_link": 1,
  "phone_verification": 4,
  "privacy_options": 1,
  "security_key": 3,
  "select_avatar": 4,
  "select_banner": 2,
  "settings_list": 7,
  "show_code": 1,
  "sign_up": 2,
  "sign_up_review": 4,
  "tweet_selection_urt": 1,
  "update_users": 1,
  "upload_media": 1,
  "user_recommendations_list": 4,
  "user_recommendations_urt": 1,
  "wait_spinner": 3,
  "web_modal": 1,
}


def parse_cookies_input(raw: Any) -> dict[str, str]:
  """解析浏览器 Cookie 头字符串、twifork JSON 字典或 EditThisCookie/Playwright JSON 列表。"""
  if isinstance(raw, dict):
    out: dict[str, str] = {}
    for k, v in raw.items():
      key = str(k or "").strip()
      val = str(v if v is not None else "").strip()
      if key:
        out[key] = val
    return out

  if isinstance(raw, list):
    out = {}
    for item in raw:
      if not isinstance(item, dict) or "name" not in item or "value" not in item:
        continue
      key = str(item.get("name") or "").strip()
      val = str(item.get("value") if item.get("value") is not None else "").strip()
      if key:
        out[key] = val
    return out

  text = str(raw or "").strip()
  if not text:
    return {}

  if text[0] in ("{", "["):
    try:
      parsed_json = json.loads(text)
    except ValueError:
      parsed_json = None
    if isinstance(parsed_json, (dict, list)):
      return parse_cookies_input(parsed_json)

  out = {}
  for part in text.split(";"):
    seg = part.strip()
    if not seg or "=" not in seg:
      continue
    k, v = seg.split("=", 1)
    key = k.strip()
    if key:
      out[key] = v.strip()
  return out


def format_cookie_header_from_map(cookie_map: dict[str, str]) -> str:
  """将 Cookie 字典格式化为标准请求头字符串。"""
  return "; ".join(f"{k}={v}" for k, v in (cookie_map or {}).items() if k and v)


def extract_uid_from_cookies(cookie_map: dict[str, str]) -> str:
  """从 twid Cookie（URL 解码后）提取纯数字用户 ID。"""
  twid_raw = str((cookie_map or {}).get("twid") or "").strip()
  if not twid_raw:
    return ""
  decoded = unquote(twid_raw).strip().strip('"').strip("'")
  match = re.search(r"(\d+)", decoded)
  return match.group(1) if match else ""


def generate_totp_code(secret: str, *, for_time: float | None = None, interval: int = 30, digits: int = 6) -> str:
  """纯标准库 RFC 6238 HMAC-SHA1 TOTP 验证码生成器。"""
  clean = re.sub(r"[\s\-]+", "", str(secret or "")).upper()
  if not clean:
    raise ValueError("TOTP 密钥为空")
  pad_len = (-len(clean)) % 8
  padded = clean + ("=" * pad_len)
  try:
    key = base64.b32decode(padded, casefold=True)
  except Exception as exc:
    raise ValueError("TOTP 密钥不是合法的 Base32 字符串") from exc

  ts = time.time() if for_time is None else float(for_time)
  counter = int(ts // max(1, int(interval)))
  digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
  offset = digest[-1] & 0x0F
  code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10 ** int(digits))
  return str(code_int).zfill(int(digits))


def find_dict_values(obj: Any, key: str, *, find_one: bool = False) -> list[Any]:
  """递归在嵌套 dict/list 中查找指定键的所有值。"""
  results: list[Any] = []
  if isinstance(obj, dict):
    if key in obj:
      results.append(obj.get(key))
      if find_one:
        return results
    for val in obj.values():
      sub = find_dict_values(val, key, find_one=find_one)
      if sub:
        results.extend(sub)
        if find_one:
          return results
  elif isinstance(obj, list):
    for elem in obj:
      sub = find_dict_values(elem, key, find_one=find_one)
      if sub:
        results.extend(sub)
        if find_one:
          return results
  return results


def _extract_deny_message(response: dict[str, Any] | None, *, secrets: tuple[str, ...]) -> str:
  if isinstance(response, dict):
    subtasks = response.get("subtasks")
    if isinstance(subtasks, list) and subtasks and isinstance(subtasks[0], dict):
      sec_text = (subtasks[0].get("cta") or {}).get("secondary_text") or {}
      if isinstance(sec_text, dict) and sec_text.get("text"):
        return sanitize_error_text(str(sec_text["text"]), secrets=secrets)
  return "X 拒绝了登录请求，请核对账号密码或改用 Cookies 登录"


def _check_login_retired(response: Any) -> None:
  if not isinstance(response, dict):
    return
  errors = response.get("errors")
  if not isinstance(errors, list):
    return
  for err in errors:
    if not isinstance(err, dict):
      continue
    code = err.get("code")
    msg = str(err.get("message") or "").lower()
    if code == 366 or ("loginflow" in msg and "not accessible" in msg):
      raise LoginRetired(LOGIN_RETIRED_MESSAGE)


class LoginFlow:
  """完整复刻 twifork Client.login() 的 onboarding 登录状态机（严禁阻塞 stdin）。"""

  def __init__(self, client: Any) -> None:
    self._client = client
    self.guest_token: str = ""
    self.response: dict[str, Any] | None = None

  @property
  def token(self) -> str | None:
    if not isinstance(self.response, dict):
      return None
    val = self.response.get("flow_token")
    return str(val) if val is not None else None

  @property
  def task_id(self) -> str | None:
    if not isinstance(self.response, dict):
      return None
    subtasks = self.response.get("subtasks")
    if not isinstance(subtasks, list) or not subtasks:
      return None
    first = subtasks[0]
    if not isinstance(first, dict):
      return None
    val = first.get("subtask_id")
    return str(val) if val is not None else None

  async def _execute_task(self, *subtask_inputs: dict[str, Any], params: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None) -> None:
    resp_data, _ = await self._client.v11_onboarding_task(
      self.guest_token,
      self.token,
      list(subtask_inputs) if subtask_inputs else None,
      data=data,
      params=params,
    )
    _check_login_retired(resp_data)
    self.response = resp_data if isinstance(resp_data, dict) else {}

  @staticmethod
  async def _invoke_code_callback(callback: Callable[[str], str | Awaitable[str]], prompt: str) -> str:
    res = callback(prompt)
    if inspect.isawaitable(res):
      res = await res
    return str(res or "").strip()

  async def run(self, *, auth_info_1: str, password: str, auth_info_2: str = "", totp_secret: str = "",
    code_callback: Callable[[str], str | Awaitable[str]] | None = None) -> dict[str, Any]:
    """执行完整 twifork 登录流；返回 `{"user_id": str, "response": dict}`。"""
    secrets = (auth_info_1, auth_info_2, password, totp_secret)
    if not auth_info_1 or not password:
      raise Unauthorized("缺少登录账号 (auth_info_1) 或登录密码，请在核心配置页填写或改用 Cookies 登录")

    try:
      self.guest_token = await self._client.v11_guest_activate()
    except ClientTransactionError as exc:
      raise LoginRetired(LOGIN_RETIRED_MESSAGE) from exc

    await self._execute_task(
      params={"flow_name": "login"},
      data={
        "input_flow_data": {"flow_context": {"debug_overrides": {}, "start_location": {"location": "splash_screen"}}},
        "subtask_versions": dict(_LOGIN_SUBTASK_VERSIONS),
      },
    )
    await self._client.v11_sso_init("apple", self.guest_token)

    await self._execute_task(
      {"subtask_id": "LoginJsInstrumentationSubtask", "js_instrumentation": {"response": "", "link": "next_link"}}
    )
    await self._execute_task(
      {
        "subtask_id": "LoginEnterUserIdentifierSSO",
        "settings_list": {
          "setting_responses": [{"key": "user_identifier", "response_data": {"text_data": {"result": auth_info_1}}}],
          "link": "next_link",
        },
      }
    )

    if self.task_id == "LoginEnterAlternateIdentifierSubtask":
      if not auth_info_2:
        raise Unauthorized("X 要求二次验证账号归属，请在核心配置页填写「备用验证账号」或改用 Cookies 登录")
      await self._execute_task(
        {"subtask_id": "LoginEnterAlternateIdentifierSubtask", "enter_text": {"text": auth_info_2, "link": "next_link"}}
      )

    if self.task_id == "DenyLoginSubtask":
      raise Unauthorized(_extract_deny_message(self.response, secrets=secrets))

    await self._execute_task(
      {"subtask_id": "LoginEnterPassword", "enter_password": {"password": password, "link": "next_link"}}
    )

    if self.task_id == "DenyLoginSubtask":
      raise Unauthorized(_extract_deny_message(self.response, secrets=secrets))

    # 精确复刻 twifork：LoginAcid 与 LoginTwoFactorAuthChallenge 可能任意顺序连续出现
    for _ in range(4):
      if self.task_id == "LoginAcid":
        if code_callback is None:
          raise Unauthorized("X 登录要求输入一次性邮箱/短信验证码，后台无法交互输入，请改用浏览器同步或粘贴 Cookies")
        prompts = find_dict_values(self.response, "secondary_text", find_one=True)
        prompt_text = str(prompts[0].get("text") or "") if (prompts and isinstance(prompts[0], dict)) else ""
        code = await self._invoke_code_callback(code_callback, prompt_text)
        await self._execute_task({"subtask_id": "LoginAcid", "enter_text": {"text": code, "link": "next_link"}})
      elif self.task_id == "LoginTwoFactorAuthChallenge":
        if totp_secret:
          try:
            totp_code = generate_totp_code(totp_secret)
          except ValueError as exc:
            raise Unauthorized(f"两步验证密钥 (TOTP) 无效：{sanitize_error_text(str(exc), secrets=secrets)}") from exc
        elif code_callback is not None:
          prompts = find_dict_values(self.response, "secondary_text", find_one=True)
          prompt_text = str(prompts[0].get("text") or "") if (prompts and isinstance(prompts[0], dict)) else ""
          totp_code = await self._invoke_code_callback(code_callback, prompt_text)
        else:
          raise Unauthorized("X 账号开启了两步验证，请在核心配置页填写「两步验证密钥 (TOTP)」或改用 Cookies 登录")
        await self._execute_task(
          {"subtask_id": "LoginTwoFactorAuthChallenge", "enter_text": {"text": totp_code, "link": "next_link"}}
        )
      else:
        break

      if self.task_id == "DenyLoginSubtask":
        raise Unauthorized(_extract_deny_message(self.response, secrets=secrets))

    if self.task_id == "AccountDuplicationCheck":
      await self._execute_task(
        {
          "subtask_id": "AccountDuplicationCheck",
          "check_logged_in_account": {"link": "AccountDuplicationCheck_false"},
        }
      )

    subtasks = (self.response or {}).get("subtasks")
    if not subtasks:
      return {"user_id": "", "response": self.response or {}}

    found_ids = find_dict_values(self.response, "id_str", find_one=True)
    user_id = str(found_ids[0] or "").strip() if found_ids else ""
    if not user_id:
      raise Unauthorized(f"登录未完成，X 未返回账号信息（最后步骤：{self.task_id}）")
    return {"user_id": user_id, "response": self.response or {}}


__all__ = [
  "LOGIN_RETIRED_MESSAGE",
  "LoginFlow",
  "extract_uid_from_cookies",
  "find_dict_values",
  "format_cookie_header_from_map",
  "generate_totp_code",
  "parse_cookies_input",
]
