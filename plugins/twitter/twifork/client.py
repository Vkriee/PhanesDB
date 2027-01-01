"""Twitter / X twifork 异步接口客户端（含 TLS 指纹伪装、交易签名与验证交接）。"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from typing import Any, Callable, Collection
from urllib.parse import urlparse

import httpx

from core.plugin_sdk import build_httpx_proxy_kwargs

try:
  from ..rate_pacing import ArtistSwitchPacer, TwitterQuotaTracker
except ImportError:
  from rate_pacing import ArtistSwitchPacer, TwitterQuotaTracker

from .auth import LoginFlow, extract_uid_from_cookies, parse_cookies_input
from .constants import (
  DEFAULT_GQL_QUERY_IDS, DEFAULT_IMPERSONATE, DEFAULT_LANGUAGE, DOMAIN, FEATURES,
  TOKEN, USER_FEATURES, V11Endpoints, build_gql_url, flatten_params, resolve_user_agent,
)
from .errors import (
  AccountLocked, AccountSuspended, BadRequest, Forbidden, InvalidSession, NotFound,
  RequestTimeout, ServerError, TooManyRequests, TwiforkError, TwiforkVerificationRequiredError,
  Unauthorized, UserNotFound, UserUnavailable, compute_rate_limit_wait_sec, lowercase_headers,
  sanitize_error_text,
)
from .query_ids import fetch_fresh_gql_query_ids
from .transaction import ClientTransaction
from .transport import (
  cookies_for_url, detect_verification_challenge, fatal_errors, get_jar_cookies,
  has_rate_limit_error, remove_duplicate_ct0_cookie, send_via_transport, set_scoped_cookie,
)

_AUTH_ERROR_CODES = frozenset({32, 64, 89, 215})
_MAX_VERIFICATION_RETRIES = 5
_USER_STATE_PROBE_COOLDOWN_SEC = 300.0
_HANDSHAKE_MAX_ATTEMPTS = 3


class _TransactionSession:
  """供 ClientTransaction 握手复用的请求适配器，确保 TLS 伪装覆盖首包并容忍短暂网络/429/5xx 抖动。"""

  def __init__(self, client: "TwiforkClient") -> None:
    self._client = client

  async def request(self, method: str = "GET", url: str = "", **kwargs: Any) -> httpx.Response:
    last_exc: Exception | None = None
    for attempt in range(1, _HANDSHAKE_MAX_ATTEMPTS + 1):
      if self._client.stop_event is not None and self._client.stop_event.is_set():
        raise asyncio.CancelledError("收到停止指令")
      try:
        resp = await self._client._send(method, url, **kwargs)
      except (httpx.TimeoutException, httpx.TransportError) as exc:
        last_exc = exc
        if attempt >= _HANDSHAKE_MAX_ATTEMPTS:
          raise
        await self._client._sleep_interruptible(min(2.0 * attempt, 5.0))
        continue
      status = int(getattr(resp, "status_code", 0) or 0)
      if status == 429 or 500 <= status < 600:
        norm_headers = lowercase_headers(resp.headers)
        if status == 429 and any(k.startswith("x-rate-limit-") for k in norm_headers):
          self._client.quota_tracker.record_rate_limit(url, norm_headers, 429)
        if attempt >= _HANDSHAKE_MAX_ATTEMPTS:
          return resp
        wait_s = (
          min(30.0, compute_rate_limit_wait_sec(norm_headers, default_sec=min(3.0 * attempt, 10.0)))
          if status == 429
          else min(2.0 * attempt, 5.0)
        )
        await self._client._sleep_interruptible(wait_s)
        continue
      return resp
    if last_exc is not None:
      raise last_exc
    raise RuntimeError("握手请求重试异常结束")


class TwiforkClient:
  """完整参考 PawiX25/twifork v2.5.0 的异步 Twitter/X 接口客户端。"""

  def __init__(
    self, cookie_str: Any = "", *, auth_info_1: str = "", auth_info_2: str = "", password: str = "",
    totp_secret: str = "", language: str = DEFAULT_LANGUAGE, impersonate: str | None = DEFAULT_IMPERSONATE,
    user_agent: str | None = None, proxy: str | None = None, use_system_proxy: bool = True,
    timeout: float = 25.0, quota_tracker: TwitterQuotaTracker | None = None,
    switch_pacer: ArtistSwitchPacer | None = None, http_client: httpx.AsyncClient | None = None,
    curl_session: Any = None, resume_event: asyncio.Event | None = None, stop_event: asyncio.Event | None = None,
    cookie_reloader: Callable[[], Any] | None = None,
    cookie_persister: Callable[[dict[str, str], str, str], Any] | None = None,
    emit_fn: Callable[[str, dict[str, Any]], None] | None = None,
    code_callback: Callable[[str], Any] | None = None,
  ) -> None:
    self._auth_info_1 = str(auth_info_1 or "").strip()
    self._auth_info_2 = str(auth_info_2 or "").strip()
    self._password = str(password if password is not None else "")
    self._totp_secret = str(totp_secret or "").strip()
    self.language = str(language or DEFAULT_LANGUAGE).strip() or DEFAULT_LANGUAGE
    self._impersonate = str(impersonate).strip() if impersonate else None
    self._user_agent = resolve_user_agent(self._impersonate, user_agent)
    self._proxy = str(proxy).strip() if proxy else None
    self._use_system_proxy = bool(use_system_proxy)
    self._timeout = float(timeout)
    self._token = TOKEN
    self._user_id: str | None = None
    self._screen_name: str = ""
    self._response_headers: dict[str, str] | None = None
    self._login_attempted: bool = False
    self._gql_query_ids: dict[str, str] = dict(DEFAULT_GQL_QUERY_IDS)
    self._qid_refresh_lock: asyncio.Lock | None = None
    self._last_user_state_check_mono: float = 0.0
    self._auth_fatal: BaseException | None = None

    self.quota_tracker = quota_tracker or TwitterQuotaTracker()
    self.switch_pacer = switch_pacer or ArtistSwitchPacer(self.quota_tracker)
    self.client_transaction = ClientTransaction(logged_out=False)
    self.resume_event, self.stop_event = resume_event, stop_event
    self._cookie_reloader, self._cookie_persister = cookie_reloader, cookie_persister
    self._emit_fn, self._code_callback = emit_fn, code_callback

    self._http_client = http_client
    self._owns_http = http_client is None
    if self._http_client is None:
      proxy_kw = build_httpx_proxy_kwargs(self._proxy, self._use_system_proxy)
      self._http_client = httpx.AsyncClient(timeout=self._timeout, follow_redirects=False, **proxy_kw)

    self._curl_session, self._owns_curl = curl_session, False
    if self._curl_session is None and self._impersonate and http_client is None:
      try:
        from curl_cffi.requests import AsyncSession as CurlAsyncSession
        proxy_kw = build_httpx_proxy_kwargs(self._proxy, self._use_system_proxy)
        self._curl_session = CurlAsyncSession(impersonate=self._impersonate, timeout=self._timeout, **proxy_kw)
        self._owns_curl = True
      except Exception:
        self._curl_session = None

    if cookie_str:
      self.set_cookies(cookie_str)

  @property
  def http(self) -> httpx.AsyncClient:
    assert self._http_client is not None
    return self._http_client

  @property
  def has_cookie_auth(self) -> bool:
    return bool(self.get_cookies().get("auth_token"))

  @property
  def has_credential_auth(self) -> bool:
    return bool(self._auth_info_1 and self._password)

  @property
  def rate_limit_remaining(self) -> int | None:
    raw = (self._response_headers or {}).get("x-rate-limit-remaining")
    try:
      return int(raw) if raw is not None else None
    except (TypeError, ValueError):
      return None

  @property
  def rate_limit_reset(self) -> int | None:
    raw = (self._response_headers or {}).get("x-rate-limit-reset")
    try:
      return int(float(raw)) if raw is not None else None
    except (TypeError, ValueError):
      return None

  def _sanitize(self, text: str) -> str:
    cks = self.get_cookies()
    return sanitize_error_text(text, secrets=(self._password, self._totp_secret, cks.get("auth_token", ""), cks.get("ct0", "")))

  def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
    if self._emit_fn is not None:
      try:
        self._emit_fn(event_type, payload)
      except Exception:
        pass

  def _base_headers(self) -> dict[str, str]:
    headers = {
      "authorization": f"Bearer {self._token}", "content-type": "application/json",
      "X-Twitter-Auth-Type": "OAuth2Session", "X-Twitter-Active-User": "yes",
      "Referer": f"https://{DOMAIN}/", "User-Agent": self._user_agent,
    }
    if self.language:
      headers["Accept-Language"] = self.language
      headers["X-Twitter-Client-Language"] = self.language
    csrf = self._get_csrf_token()
    if csrf:
      headers["X-Csrf-Token"] = csrf
    return headers

  def get_cookies(self) -> dict[str, str]:
    return get_jar_cookies(self.http)

  def _get_csrf_token(self) -> str:
    return self.get_cookies().get("ct0", "")

  def _cookies_for(self, url: str) -> dict[str, str]:
    return cookies_for_url(self.http, url)

  def _set_cookie(self, name: str, value: str) -> None:
    set_scoped_cookie(self.http, self._curl_session, name, value)

  def _restore_cookies(self, cookies: dict[str, str]) -> None:
    self.http.cookies.clear()
    for k, v in dict(cookies).items():
      if k:
        self._set_cookie(k, str(v))

  def set_cookies(self, cookies: Any, clear_cookies: bool = False) -> None:
    """载入字符串 / JSON dict / JSON list 格式 Cookies；仅含 auth_token 时自动补齐 32 位 hex ct0。"""
    parsed = parse_cookies_input(cookies)
    if clear_cookies:
      self.http.cookies.clear()
    for key, val in parsed.items():
      self._set_cookie(key, val)
    if "ct0" not in parsed and not self.get_cookies().get("ct0"):
      self._set_cookie("ct0", secrets.token_hex(16))
    self._user_id, self._screen_name = None, ""
    self.client_transaction.reset()

  def refresh_transaction(self) -> None:
    self.client_transaction.reset()

  async def _sleep_interruptible(self, seconds: float) -> None:
    delay = max(0.0, float(seconds))
    if delay <= 0:
      return
    if self.stop_event is None:
      await asyncio.sleep(delay)
      return
    if self.stop_event.is_set():
      raise asyncio.CancelledError("收到停止指令")
    try:
      await asyncio.wait_for(self.stop_event.wait(), timeout=delay)
    except asyncio.TimeoutError:
      return
    raise asyncio.CancelledError("收到停止指令")

  def _persist_current_cookies(self) -> None:
    if self._cookie_persister is None or not self.has_cookie_auth:
      return
    cookies = self.get_cookies()
    if not cookies:
      return
    uid = str(self._user_id or extract_uid_from_cookies(cookies) or "").strip()
    try:
      self._cookie_persister(cookies, uid, self._screen_name)
    except Exception:
      pass

  def _gql_url(self, operation: str, *, default_query_id: str = "") -> str:
    qid = self._gql_query_ids.get(operation) or default_query_id or DEFAULT_GQL_QUERY_IDS.get(operation, "")
    return build_gql_url(operation, qid)

  async def refresh_gql_query_ids(self, *, target_ops: Collection[str] | None = None) -> dict[str, str]:
    if self._qid_refresh_lock is None:
      self._qid_refresh_lock = asyncio.Lock()
    async with self._qid_refresh_lock:
      doc = getattr(self.client_transaction, "home_page_response", None)
      cached_html = str(getattr(doc, "raw_html", "") or "")
      try:
        fresh = await fetch_fresh_gql_query_ids(
          self._send,
          {"User-Agent": self._user_agent, "Referer": f"https://{DOMAIN}/"},
          cached_home_html=cached_html,
          target_ops=target_ops,
        )
      except Exception:
        return {}
      if fresh:
        self._gql_query_ids.update(fresh)
      return fresh

  async def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
    return await send_via_transport(self.http, self._curl_session, method, url, **kwargs)

  async def _wait_for_resume(self) -> bool:
    assert self.resume_event is not None
    if self.stop_event is None:
      await self.resume_event.wait()
      return True
    if self.stop_event.is_set():
      return False
    r_task, s_task = asyncio.create_task(self.resume_event.wait()), asyncio.create_task(self.stop_event.wait())
    try:
      done, pending = await asyncio.wait({r_task, s_task}, return_when=asyncio.FIRST_COMPLETED)
      for task in pending:
        task.cancel()
      if pending:
        await asyncio.gather(*pending, return_exceptions=True)
      return False if self.stop_event.is_set() else (r_task in done)
    except asyncio.CancelledError:
      r_task.cancel()
      s_task.cancel()
      await asyncio.gather(r_task, s_task, return_exceptions=True)
      raise

  async def _handle_verification_pause(self, ch_url: str, ch_reason: str, ch_msg: str, retries: int) -> None:
    if self.resume_event is None:
      raise TwiforkVerificationRequiredError(ch_url, ch_reason, ch_msg)
    if retries >= _MAX_VERIFICATION_RETRIES:
      raise TwiforkVerificationRequiredError(ch_url, ch_reason, f"{ch_msg}（已达重试上限 {_MAX_VERIFICATION_RETRIES} 次）")
    self.resume_event.clear()
    self._emit("verification_required", {"url": ch_url, "reason": ch_reason, "message": ch_msg, "supports_cookie_sync": True})
    if not await self._wait_for_resume():
      raise asyncio.CancelledError("收到停止指令，已取消人工验证等待")
    if self._cookie_reloader is not None:
      reloaded = self._cookie_reloader()
      if reloaded:
        self.set_cookies(reloaded, clear_cookies=True)
    self.client_transaction.reset()

  async def _ensure_transaction(self) -> None:
    if self.client_transaction.is_inited():
      return
    cookies_backup = self.get_cookies().copy()
    ct_headers = {
      "Accept-Language": f"{self.language},{self.language.split('-')[0]};q=0.9",
      "Cache-Control": "no-cache", "Referer": f"https://{DOMAIN}", "User-Agent": self._user_agent,
    }
    await self.client_transaction.init(_TransactionSession(self), ct_headers)
    self._restore_cookies(cookies_backup)

  async def _get_user_state(self) -> str:
    data, _ = await self.request(
      "GET", V11Endpoints.USER_STATE, check_user_state=False, record_quota=False, headers=self._base_headers()
    )
    return str(data.get("user_state") or "normal") if isinstance(data, dict) else "normal"

  async def request(self, method: str, url: str, *, raise_exception: bool = True,
    check_user_state: bool = True, allow_404_refresh: bool = False,
    allow_login_fallback: bool = True, record_quota: bool = True, **kwargs: Any) -> tuple[Any, httpx.Response]:
    headers = dict(kwargs.pop("headers", {}) or {})
    refreshed_tx, verify_retries = False, 0
    while True:
      if self.stop_event is not None and self.stop_event.is_set():
        raise asyncio.CancelledError("收到停止指令")
      try:
        await self._ensure_transaction()
      except AccountLocked as exc:
        await self._handle_verification_pause(f"https://{DOMAIN}/account/access", "account_locked_redirect", self._sanitize(str(exc)), verify_retries)
        verify_retries += 1
        continue
      except InvalidSession:
        if allow_login_fallback and self.has_credential_auth and not self._login_attempted:
          await self.login()
          continue
        raise

      req_headers = dict(headers)
      csrf = self._get_csrf_token()
      if csrf and any(k.lower() == "x-csrf-token" for k in req_headers):
        req_headers = {k: v for k, v in req_headers.items() if k.lower() != "x-csrf-token"}
        req_headers["X-Csrf-Token"] = csrf
      req_headers["X-Client-Transaction-Id"] = self.client_transaction.generate_transaction_id(
        method=method.upper(), path=urlparse(url).path
      )
      prev_ct0 = self._get_csrf_token()
      response = await self._send(method, url, headers=req_headers, **kwargs)
      norm_headers = lowercase_headers(response.headers)
      self._response_headers = norm_headers
      rotated = remove_duplicate_ct0_cookie(self.http, self._curl_session, response.headers)
      cur_ct0 = self._get_csrf_token()
      if (rotated or (cur_ct0 and prev_ct0 and cur_ct0 != prev_ct0)) and self.has_cookie_auth:
        self._persist_current_cookies()
      if record_quota:
        self.quota_tracker.record_rate_limit(url, norm_headers, response.status_code)

      body_text = response.text or ""
      try:
        data: Any = response.json()
      except (json.JSONDecodeError, ValueError):
        data = body_text

      errors = data.get("errors") if isinstance(data, dict) else None
      if isinstance(errors, list) and errors:
        first = errors[0] if isinstance(errors[0], dict) else {}
        code, err_msg = first.get("code"), self._sanitize(str(first.get("message") or ""))
        if code in (37, 64) and "suspend" in err_msg.lower():
          raise AccountSuspended(f"X 账号已被封禁: {err_msg}", headers=norm_headers)
        if code == 326:
          await self._handle_verification_pause(
            f"https://{DOMAIN}/account/access", "account_locked_326",
            "X 账号触发安全验证或暂时锁定 (code 326)，请在浏览器打开验证页面完成后点击继续", verify_retries,
          )
          verify_retries += 1
          continue
        if code in _AUTH_ERROR_CODES:
          if allow_login_fallback and self.has_credential_auth and not self._login_attempted:
            await self.login()
            continue
          raise Unauthorized(f"Twitter 登录态已失效 (code {code}){f': {err_msg}' if err_msg else ''}", headers=norm_headers)

      challenge = detect_verification_challenge(response.status_code, norm_headers, body_text, url)
      if challenge is not None:
        await self._handle_verification_pause(*challenge, verify_retries)
        verify_retries += 1
        continue

      status = response.status_code
      if status == 404 and allow_404_refresh and not refreshed_tx:
        refreshed_tx = True
        self.refresh_transaction()
        continue

      if status >= 400 and raise_exception:
        safe_msg = f"status: {status}, message: {self._sanitize(body_text[:400])}"
        if status == 400:
          raise BadRequest(safe_msg, headers=norm_headers)
        if status == 401:
          if allow_login_fallback and self.has_credential_auth and not self._login_attempted:
            await self.login()
            continue
          raise Unauthorized("Twitter 接口鉴权失败 (HTTP 401)，请重新同步或粘贴 Cookies", headers=norm_headers)
        if status == 403:
          raise Forbidden(safe_msg, headers=norm_headers)
        if status == 404:
          raise NotFound(safe_msg, headers=norm_headers)
        if status == 408:
          raise RequestTimeout(safe_msg, headers=norm_headers)
        if status == 429:
          now_mono = time.monotonic()
          can_probe_state = (
            check_user_state
            and (
              self._last_user_state_check_mono <= 0.0
              or (now_mono - self._last_user_state_check_mono) >= _USER_STATE_PROBE_COOLDOWN_SEC
            )
          )
          if can_probe_state:
            self._last_user_state_check_mono = now_mono
            saved_headers = dict(self._response_headers or {})
            try:
              if await self._get_user_state() == "suspended":
                raise AccountSuspended(safe_msg, headers=norm_headers)
            except AccountSuspended:
              raise
            except Exception:
              pass
            finally:
              self._response_headers = saved_headers
          raise TooManyRequests(f"Twitter 请求触发频率限制 (HTTP 429): {urlparse(url).path}", headers=norm_headers)
        if 500 <= status < 600:
          raise ServerError(safe_msg, headers=norm_headers)
        raise TwiforkError(safe_msg, headers=norm_headers)
      return data, response

  async def v11_guest_activate(self) -> str:
    headers = self._base_headers()
    for h in ("X-Twitter-Active-User", "X-Twitter-Auth-Type", "X-Guest-Token"):
      headers.pop(h, None)
    data, _ = await self.request("POST", V11Endpoints.GUEST_ACTIVATE, headers=headers, data={}, allow_login_fallback=False)
    token = str((data or {}).get("guest_token") or "") if isinstance(data, dict) else ""
    if not token:
      raise Unauthorized("未能获取 X 访客令牌 (guest_token)")
    return token

  async def v11_sso_init(self, provider: str, guest_token: str) -> Any:
    headers = self._base_headers()
    headers["x-guest-token"] = guest_token
    headers.pop("X-Twitter-Active-User", None)
    headers.pop("X-Twitter-Auth-Type", None)
    data, _ = await self.request("POST", V11Endpoints.ONBOARDING_SSO_INIT, json={"provider": provider}, headers=headers, allow_login_fallback=False)
    return data

  async def v11_onboarding_task(self, guest_token: str, flow_token: str | None, subtask_inputs: list[dict[str, Any]] | None,
    *, data: dict[str, Any] | None = None, params: dict[str, Any] | None = None) -> tuple[Any, httpx.Response]:
    body = dict(data or {})
    if flow_token is not None:
      body["flow_token"] = flow_token
    if subtask_inputs is not None:
      body["subtask_inputs"] = subtask_inputs
    headers = {"x-guest-token": guest_token, "Authorization": f"Bearer {self._token}", "User-Agent": self._user_agent}
    csrf = self._get_csrf_token()
    if csrf:
      headers["x-csrf-token"] = csrf
      headers["x-twitter-auth-type"] = "OAuth2Session"
    return await self.request("POST", V11Endpoints.ONBOARDING_TASK, json=body, params=params, headers=headers, allow_login_fallback=False)

  async def login(self) -> dict[str, str]:
    """执行 twifork 账号密码登录流并持久化新 Cookies。"""
    self._login_attempted = True
    self.http.cookies.clear()
    orig_tx = self.client_transaction
    self.client_transaction = ClientTransaction(logged_out=True)
    try:
      result = await LoginFlow(self).run(
        auth_info_1=self._auth_info_1, auth_info_2=self._auth_info_2, password=self._password,
        totp_secret=self._totp_secret, code_callback=self._code_callback,
      )
      cookies = self.get_cookies()
      if "auth_token" in cookies and not cookies.get("ct0"):
        self._set_cookie("ct0", secrets.token_hex(16))
        cookies = self.get_cookies()
      uid = str(result.get("user_id") or extract_uid_from_cookies(cookies) or "").strip()
      if uid:
        self._user_id = uid
      if self._cookie_persister is not None and cookies:
        self._cookie_persister(cookies, uid, self._screen_name)
      return cookies
    finally:
      self.client_transaction = orig_tx
      self.client_transaction.reset()

  async def ensure_authenticated(self) -> None:
    """优先复用现有 Cookies；缺失时若配置了账号密码则尝试 twifork 登录。"""
    if self.has_cookie_auth:
      if not self._get_csrf_token():
        self._set_cookie("ct0", secrets.token_hex(16))
      return
    if self.has_credential_auth:
      await self.login()
      return
    raise Unauthorized("接口模式缺少有效的登录 Cookies 或账号密码，请在核心配置页同步/粘贴 Cookies 或填写登录信息")

  async def v11_settings(self) -> dict[str, Any]:
    data, _ = await self.request("GET", V11Endpoints.SETTINGS, headers=self._base_headers())
    return data if isinstance(data, dict) else {}

  async def resolve_self_account(self) -> tuple[str, str]:
    uid = str(self._user_id or extract_uid_from_cookies(self.get_cookies()) or "").strip()
    screen_name = self._screen_name
    if not screen_name:
      settings = await self.v11_settings()
      screen_name = str(settings.get("screen_name") or "").strip().lstrip("@")
      if screen_name:
        self._screen_name = screen_name
    if not uid and screen_name:
      user_res = await self.get_user_by_screen_name(screen_name)
      uid = str(user_res.get("rest_id") or "").strip()
    if uid:
      self._user_id = uid
    return uid, screen_name

  async def _gql_get(self, operation: str, variables: dict[str, Any], features: dict[str, bool],
    extra_params: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, str]]:
    params_obj: dict[str, Any] = {"variables": variables, "features": features}
    if extra_params:
      params_obj.update(extra_params)
    flat_params = flatten_params(params_obj)
    old_qid = self._gql_query_ids.get(operation, "")
    url = self._gql_url(operation)
    try:
      data, resp = await self.request("GET", url, params=flat_params, headers=self._base_headers(), allow_404_refresh=True)
    except NotFound:
      fresh = await self.refresh_gql_query_ids(target_ops=(operation,))
      new_qid = fresh.get(operation, "")
      if not new_qid or new_qid == old_qid:
        raise
      data, resp = await self.request(
        "GET", self._gql_url(operation), params=flat_params, headers=self._base_headers(), allow_404_refresh=False
      )
    return (data if isinstance(data, dict) else {}), lowercase_headers(resp.headers)

  async def graphql_mutation(self, operation: str, variables: dict[str, Any], *, default_query_id: str = "",
    referer: str | None = None) -> tuple[dict[str, Any], httpx.Response]:
    """发送带交易签名与 404 queryId 自动刷新的 GraphQL Mutation 请求。"""
    if default_query_id and operation not in self._gql_query_ids:
      self._gql_query_ids[operation] = default_query_id
    headers = self._base_headers()
    headers["Origin"] = f"https://{DOMAIN}"
    if referer:
      headers["Referer"] = referer
    old_qid = self._gql_query_ids.get(operation) or default_query_id
    url = self._gql_url(operation, default_query_id=default_query_id)
    try:
      data, resp = await self.request(
        "POST", url, json={"variables": variables, "queryId": old_qid}, headers=headers,
        allow_404_refresh=True, allow_login_fallback=False,
      )
    except NotFound:
      fresh = await self.refresh_gql_query_ids(target_ops=(operation,))
      new_qid = fresh.get(operation, "")
      if not new_qid or new_qid == old_qid:
        raise
      data, resp = await self.request(
        "POST", self._gql_url(operation, default_query_id=new_qid),
        json={"variables": variables, "queryId": new_qid}, headers=headers,
        allow_404_refresh=False, allow_login_fallback=False,
      )
    return (data if isinstance(data, dict) else {}), resp

  async def get_user_by_screen_name(self, screen_name: str) -> dict[str, Any]:
    clean = str(screen_name or "").strip().lstrip("@")
    if not clean:
      raise UserNotFound("用户名为空")
    payload, headers = await self._gql_get(
      "UserByScreenName", {"screen_name": clean, "withSafetyModeUserFields": False},
      USER_FEATURES, extra_params={"fieldToggles": {"withAuxiliaryUserLabels": False}},
    )
    if has_rate_limit_error(payload):
      self.quota_tracker.record_rate_limit(self._gql_url("UserByScreenName"), headers, 429)
      raise TooManyRequests(f"Twitter UserByScreenName 触发 GraphQL 限流 (code 88): @{clean}", headers=headers)
    data = payload.get("data") if isinstance(payload, dict) else {}
    user_res = (data.get("user") or {}).get("result") if isinstance(data, dict) else None
    if not isinstance(user_res, dict) or not user_res:
      raise UserNotFound(f"未找到用户 @{clean}")
    if user_res.get("__typename") == "UserUnavailable":
      raise UserUnavailable(str(user_res.get("message") or f"目标用户 @{clean} 不可用"))
    return user_res

  async def get_user_by_rest_id(self, user_id: str) -> dict[str, Any]:
    uid = str(user_id or "").strip()
    payload, headers = await self._gql_get("UserByRestId", {"userId": uid, "withSafetyModeUserFields": True}, USER_FEATURES)
    if has_rate_limit_error(payload):
      self.quota_tracker.record_rate_limit(self._gql_url("UserByRestId"), headers, 429)
      raise TooManyRequests(f"Twitter UserByRestId 触发 GraphQL 限流 (code 88): {uid}", headers=headers)
    user_res = ((payload.get("data") or {}).get("user") or {}).get("result")
    if not isinstance(user_res, dict) or not user_res:
      raise UserNotFound(f"未找到用户 ID {uid}")
    if user_res.get("__typename") == "UserUnavailable":
      raise UserUnavailable(str(user_res.get("message") or f"目标用户 {uid} 不可用"))
    return user_res

  async def _get_timeline(self, operation: str, user_id: str, cursor: str | None, count: int) -> tuple[dict[str, Any], dict[str, str]]:
    variables: dict[str, Any] = {
      "userId": str(user_id).strip(), "count": max(1, int(count)),
      "includePromotedContent": True, "withQuickPromoteEligibilityTweetFields": True,
      "withVoice": True, "withV2Timeline": True,
    }
    if cursor:
      variables["cursor"] = str(cursor)
    payload, headers = await self._gql_get(operation, variables, FEATURES)
    errors = fatal_errors(payload, "instructions")
    if errors:
      if has_rate_limit_error(payload):
        return payload, headers
      raise TwiforkError(self._sanitize(str(errors[0].get("message") or "获取时间线失败")), headers=headers)
    return payload, headers

  async def get_user_media_page(self, user_id: str, cursor: str | None = None, count: int = 20) -> tuple[dict[str, Any], dict[str, str]]:
    return await self._get_timeline("UserMedia", user_id, cursor, count)

  async def get_user_likes_page(self, user_id: str, cursor: str | None = None, count: int = 20) -> tuple[dict[str, Any], dict[str, str]]:
    return await self._get_timeline("Likes", user_id, cursor, count)

  async def close(self) -> None:
    if self._owns_curl and self._curl_session is not None:
      sess, self._curl_session = self._curl_session, None
      close_fn = getattr(sess, "close", None)
      if close_fn is not None:
        res = close_fn()
        if asyncio.iscoroutine(res):
          await res
    if self._owns_http and self._http_client is not None:
      client, self._http_client = self._http_client, None
      await client.aclose()

  async def __aenter__(self) -> "TwiforkClient":
    return self

  async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
    await self.close()


__all__ = ["TwiforkClient"]
