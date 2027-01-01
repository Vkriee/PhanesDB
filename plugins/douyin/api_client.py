"""抖音 Web API 异步客户端：动态凭证交换、受保护接口调用与人工验证暂停恢复。"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import random
import re
import time
from typing import Any, Callable
import urllib.parse

import httpx

try:
  from .api_auth import (DOUYIN_API_BASE, DouyinAuthState, build_csrf_head_headers, build_mssdk_headers,
    build_platform_params, build_xhr_headers, inspect_douyin_cookies, parse_cookie_string, sanitize_error_text)
  from .api_security import build_dtrait_blob, build_mstoken_report_body, build_session_dtrait
  from .api_sign import (ABogusSigner, DEFAULT_USER_AGENT, generate_a_bogus, generate_fake_webid,
    generate_fallback_ms_token, is_websign_protected, sign_web_url, splice_url)
  from .api_transport import (DOUYIN_FAV_PAGE_URL, DouyinAuthError, DouyinHttpTransport,
    DouyinVerificationRequiredError, classify_response, parse_mutation_result)
  from .models import DouyinCollection, DouyinProfile
  from .parser import parse_collects_list
except ImportError:
  from api_auth import (DOUYIN_API_BASE, DouyinAuthState, build_csrf_head_headers, build_mssdk_headers,
    build_platform_params, build_xhr_headers, inspect_douyin_cookies, parse_cookie_string, sanitize_error_text)
  from api_security import build_dtrait_blob, build_mstoken_report_body, build_session_dtrait
  from api_sign import (ABogusSigner, DEFAULT_USER_AGENT, generate_a_bogus, generate_fake_webid,
    generate_fallback_ms_token, is_websign_protected, sign_web_url, splice_url)
  from api_transport import (DOUYIN_FAV_PAGE_URL, DouyinAuthError, DouyinHttpTransport,
    DouyinVerificationRequiredError, classify_response, parse_mutation_result)
  from models import DouyinCollection, DouyinProfile
  from parser import parse_collects_list

_MSSDK_TOKEN_URL = "https://mssdk.bytedance.com/web/r/token?ms_appid=6383"
_CREATOR_USER_INFO_URL = "https://creator.douyin.com/web/api/media/user/info/"
_MS_TOKEN_TTL_SEC = 600.0
_CSRF_TOKEN_TTL_SEC = 1800.0
_WEBID_FAIL_COOLDOWN_SEC = 60.0
_MD5_HEX_RE = re.compile(r"^[0-9a-f]{32}$")


def _clean_valid_uid(raw: Any) -> str:
  val = str(raw or "").strip()
  return "" if val in ("", "0") else val


class DouyinApiClient:
  """抖音 Web API 异步请求客户端（组合 Chrome 传输层、动态凭证与验证交接控制器）。"""

  def __init__(self, cookie_str: str = "", *, proxy: str | None = None, use_system_proxy: bool = True,
    api_delay: float = 1.2, user_agent: str = DEFAULT_USER_AGENT, base_url: str = DOUYIN_API_BASE,
    http_client: httpx.AsyncClient | None = None, resume_event: asyncio.Event | None = None,
    stop_event: asyncio.Event | None = None, cookie_reloader: Callable[[], str] | None = None,
    event_emitter: Callable[[str, dict[str, Any]], None] | None = None, max_verification_retries: int = 5,
    max_transient_retries: int = 2, timeout: float = 20.0) -> None:
    self._api_delay = max(0.0, float(api_delay))
    self.user_agent = str(user_agent or DEFAULT_USER_AGENT)
    self._base_url = str(base_url or DOUYIN_API_BASE).rstrip("/")
    self._timeout = max(3.0, float(timeout))
    self._transport = DouyinHttpTransport(
      base_url=self._base_url, proxy=proxy, use_system_proxy=use_system_proxy, timeout=self._timeout, http_client=http_client
    )
    self._resume_event = resume_event
    self._stop_event = stop_event
    self._cookie_reloader = cookie_reloader
    self._event_emitter = event_emitter
    self._max_verification_retries = max(1, int(max_verification_retries))
    self._max_transient_retries = max(0, int(max_transient_retries))
    self._last_request_at = 0.0
    self._pace_lock = asyncio.Lock()
    self._bootstrap_lock = asyncio.Lock()
    self._verify_lock = asyncio.Lock()

    self._auth = DouyinAuthState(cookie_str)
    self._signer = ABogusSigner(fixed=False, ua=self.user_agent) if self.user_agent != DEFAULT_USER_AGENT else None
    self._ms_token = ""
    self._ms_token_ts = 0.0
    self._webid = ""
    self._webid_fallback = ""
    self._webid_fail_ts = 0.0
    self._uid = ""
    self._sec_uid = ""
    self._csrf_token = ""
    self._csrf_token_ts = 0.0
    self._dtrait_blob = ""
    self._dtrait_material: tuple[str, bytes] | None = None
    self._verify_generation = 0

  def _sanitize(self, text: str) -> str:
    return sanitize_error_text(text, self._auth.all_sensitive_cookie_str())

  def _ensure_curl_session(self) -> Any:
    return self._transport.ensure_curl_session()

  def _reset_session_tokens(self) -> None:
    self._ms_token = ""
    self._ms_token_ts = 0.0
    self._webid = ""
    self._webid_fallback = ""
    self._webid_fail_ts = 0.0
    self._csrf_token = ""
    self._csrf_token_ts = 0.0
    self._dtrait_material = None

  async def aclose(self) -> None:
    await self._transport.aclose()

  async def __aenter__(self) -> "DouyinApiClient":
    return self

  async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
    await self.aclose()

  async def _sleep_interruptible(self, delay_sec: float) -> None:
    if delay_sec <= 0:
      return
    if self._stop_event is not None:
      try:
        await asyncio.wait_for(self._stop_event.wait(), timeout=delay_sec)
        raise asyncio.CancelledError("stop_requested")
      except asyncio.TimeoutError:
        return
    await asyncio.sleep(delay_sec)

  async def _pace(self) -> None:
    if self._api_delay <= 0:
      return
    async with self._pace_lock:
      jittered = random.uniform(self._api_delay * 0.85, self._api_delay * 1.15)
      wait_sec = jittered - (time.monotonic() - self._last_request_at)
      if self._last_request_at > 0 and wait_sec > 0:
        await self._sleep_interruptible(wait_sec)
      self._last_request_at = time.monotonic()

  async def _ensure_ms_token(self) -> str:
    now = time.monotonic()
    if self._ms_token and (now - self._ms_token_ts < _MS_TOKEN_TTL_SEC):
      return self._ms_token
    async with self._bootstrap_lock:
      now = time.monotonic()
      if self._ms_token and (now - self._ms_token_ts < _MS_TOKEN_TTL_SEC):
        return self._ms_token
      token = ""
      try:
        url = _MSSDK_TOKEN_URL + (f"&msToken={urllib.parse.quote(self._ms_token, safe='')}" if self._ms_token else "")
        resp = await self._transport.send(
          "POST", url, headers=build_mssdk_headers(user_agent=self.user_agent), content=build_mstoken_report_body(),
          timeout=min(15.0, self._timeout),
        )
        token = resp.headers.get("x-ms-token", "").strip() or str(resp.cookies.get("msToken") or "").strip()
        if not token:
          m = re.search(r"msToken=([^;]+)", resp.headers.get("set-cookie", ""))
          token = m.group(1).strip() if m else ""
      except asyncio.CancelledError:
        raise
      except Exception:
        token = ""
      self._ms_token = token or self._ms_token or self._auth.initial_ms_token or generate_fallback_ms_token(107)
      self._ms_token_ts = time.monotonic()
      return self._ms_token

  async def _ensure_webid(self) -> str:
    if self._webid:
      return self._webid
    now = time.monotonic()
    if self._webid_fallback and (now - self._webid_fail_ts < _WEBID_FAIL_COOLDOWN_SEC):
      return self._webid_fallback
    async with self._bootstrap_lock:
      if self._webid:
        return self._webid
      now = time.monotonic()
      if self._webid_fallback and (now - self._webid_fail_ts < _WEBID_FAIL_COOLDOWN_SEC):
        return self._webid_fallback
      try:
        status, body, _err = await self._request_query_user(pause_on_verify=False, allow_errors=True)
        if status == 200 and isinstance(body, dict):
          wid = str(body.get("id") or "").strip()
          uid = _clean_valid_uid(body.get("user_uid"))
          if uid and not self._uid:
            self._uid = uid
          if wid:
            self._webid = wid
            self._webid_fallback = ""
            self._webid_fail_ts = 0.0
            return wid
      except asyncio.CancelledError:
        raise
      except Exception:
        pass
      self._webid_fallback = generate_fake_webid()
      self._webid_fail_ts = time.monotonic()
      return self._webid_fallback

  async def _ensure_csrf_token(self, *, force_refresh: bool = False) -> str:
    now = time.monotonic()
    if not force_refresh and self._csrf_token and (now - self._csrf_token_ts < _CSRF_TOKEN_TTL_SEC):
      return self._csrf_token
    async with self._bootstrap_lock:
      now = time.monotonic()
      if not force_refresh and self._csrf_token and (now - self._csrf_token_ts < _CSRF_TOKEN_TTL_SEC):
        return self._csrf_token
      try:
        url = f"{self._base_url}/service/2/abtest_config/"
        resp = await self._transport.send(
          "HEAD", url,
          headers=build_csrf_head_headers(self._auth.cookie_header(), origin=self._base_url, user_agent=self.user_agent),
          timeout=min(10.0, self._timeout),
        )
        self._auth.merge_response_cookies(resp.cookies)
        parts = resp.headers.get("x-ware-csrf-token", "").split(",")
        if len(parts) > 1 and parts[1].strip():
          self._csrf_token = parts[1].strip()
          self._csrf_token_ts = time.monotonic()
      except asyncio.CancelledError:
        raise
      except Exception:
        pass
      return self._csrf_token

  def _build_dtrait_header(self, api_path: str) -> str:
    if not self._dtrait_blob:
      self._dtrait_blob = build_dtrait_blob()
    res = build_session_dtrait(
      api_path, self._dtrait_blob, session_material=self._dtrait_material, return_material=True
    )
    assert isinstance(res, tuple)
    header, self._dtrait_material = res
    return header

  def _build_signed_url(self, method: str, path: str, params: dict[str, Any], *, body_str: str = "",
    post_abogus_params: dict[str, Any] | None = None, apply_websign: bool | None = None) -> str:
    clean_path = path if path.startswith("/") else f"/{path}"
    base_qs = splice_url(params)
    abogus = (
      self._signer.sign_query(base_qs, body_str, host="www.douyin.com")
      if self._signer is not None
      else generate_a_bogus(base_qs, body_str, host="www.douyin.com")
    )
    full_qs = f"{base_qs}&a_bogus={urllib.parse.quote(abogus, safe='')}"
    if post_abogus_params:
      tail = splice_url(post_abogus_params)
      if tail:
        full_qs = f"{full_qs}&{tail}"
    url = f"{self._base_url}{clean_path}?{full_qs}"
    need_websign = is_websign_protected(clean_path, method) if apply_websign is None else bool(apply_websign)
    return sign_web_url(url, uifid=self._auth.uifid) if need_websign else url

  def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
    if self._event_emitter is not None:
      try:
        self._event_emitter(event_type, payload)
      except Exception:
        pass

  async def _wait_for_human_verification(self, *, page_url: str, reason: str, message: str) -> None:
    """发出 verification_required 事件并加锁等待用户完成验证后发 RESUME 或 STOP。"""
    safe_msg = self._sanitize(message)
    if self._resume_event is None:
      raise DouyinVerificationRequiredError(url=page_url, reason=reason, message=safe_msg)

    gen_before = self._verify_generation
    async with self._verify_lock:
      if self._verify_generation != gen_before:
        return
      self._resume_event.clear()
      self._emit(
        "verification_required",
        {"source": "douyin", "url": page_url, "reason": reason, "message": safe_msg, "supports_cookie_sync": True},
      )
      resume_task = asyncio.create_task(self._resume_event.wait())
      tasks: list[asyncio.Task[Any]] = [resume_task]
      stop_task: asyncio.Task[Any] | None = None
      if self._stop_event is not None:
        stop_task = asyncio.create_task(self._stop_event.wait())
        tasks.append(stop_task)
      try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
          t.cancel()
        if pending:
          await asyncio.gather(*pending, return_exceptions=True)
        if stop_task is not None and stop_task in done:
          raise asyncio.CancelledError("stop_requested_during_verification")
      except BaseException:
        for t in tasks:
          if not t.done():
            t.cancel()
        raise

      self._resume_event.clear()
      if self._cookie_reloader is not None:
        try:
          reloaded = self._cookie_reloader()
          if isinstance(reloaded, str) and reloaded.strip():
            self._auth.update(reloaded)
        except Exception:
          pass
      self._reset_session_tokens()
      self._verify_generation += 1

  async def _request_json(self, method: str, path: str, *, build_url: Callable[[], Any],
    form_body: str = "", verify_url: str = DOUYIN_FAV_PAGE_URL, referer: str | None = None,
    build_extra_headers: Callable[[], Any] | None = None, pause_on_verify: bool = True,
    allow_errors: bool = False) -> tuple[int, dict[str, Any] | None, str]:
    m_upper = method.strip().upper()
    verify_attempt = 0
    transient_attempt = 0

    while True:
      await self._pace()
      url_res = build_url()
      url = await url_res if inspect.isawaitable(url_res) else str(url_res)
      extra_hdrs: dict[str, str] = {}
      if build_extra_headers is not None:
        eh_res = build_extra_headers()
        extra_hdrs = await eh_res if inspect.isawaitable(eh_res) else dict(eh_res or {})
      headers = build_xhr_headers(
        m_upper,
        referer=referer or f"{self._base_url}/",
        uifid=self._auth.uifid,
        cookie_str=self._auth.cookie_header(),
        has_form=bool(form_body),
        csrf_token=extra_hdrs.get("csrf_token", ""),
        session_dtrait=extra_hdrs.get("session_dtrait", ""),
        origin=self._base_url,
        user_agent=self.user_agent,
      )
      try:
        resp = await self._transport.send(m_upper, url, headers=headers, content=form_body or None)
      except asyncio.CancelledError:
        raise
      except Exception as ex:
        if transient_attempt < self._max_transient_retries:
          transient_attempt += 1
          await self._sleep_interruptible(0.0 if self._api_delay == 0 else 0.35 * transient_attempt)
          continue
        return 0, None, self._sanitize(f"network_error:{type(ex).__name__}")

      self._auth.merge_response_cookies(resp.cookies)
      kind, data, reason = classify_response(resp.status_code, resp.text, resp.headers)
      if kind == "ok":
        return 200, data, ""
      if kind in ("transient", "rate_limit"):
        if transient_attempt < self._max_transient_retries:
          transient_attempt += 1
          backoff = 0.0 if self._api_delay == 0 else (0.5 * transient_attempt if kind == "transient" else 1.2 * transient_attempt)
          await self._sleep_interruptible(backoff)
          continue
        return resp.status_code, None, self._sanitize(reason)
      if kind == "auth":
        if allow_errors:
          return resp.status_code, data, self._sanitize(reason)
        raise DouyinAuthError(
          self._sanitize(f"抖音登录态已失效 ({reason})，请重新同步或粘贴 Cookie")
        )
      if kind == "verify":
        if allow_errors:
          return resp.status_code, data, self._sanitize(reason)
        msg = f"抖音触发风控/人机验证 ({reason})，请在浏览器打开 {verify_url} 手动完成验证后继续"
        if not pause_on_verify or verify_attempt >= self._max_verification_retries:
          raise DouyinVerificationRequiredError(
            url=verify_url, reason=reason, message=self._sanitize(msg)
          )
        verify_attempt += 1
        await self._wait_for_human_verification(page_url=verify_url, reason=reason, message=msg)
        continue
      return resp.status_code, None, self._sanitize(reason)

  async def _request_query_user(self, *, pause_on_verify: bool = True,
    allow_errors: bool = False) -> tuple[int, dict[str, Any] | None, str]:
    wid = self._webid or generate_fake_webid()

    def _url() -> str:
      params: dict[str, Any] = {"publish_video_strategy_type": "2"}
      params.update(build_platform_params(webid=wid, uifid=self._auth.uifid, verify_fp=self._auth.verify_fp))
      return self._build_signed_url("GET", "/aweme/v1/web/query/user/", params, apply_websign=False)

    return await self._request_json(
      "GET", "/aweme/v1/web/query/user/", build_url=_url, verify_url=DOUYIN_FAV_PAGE_URL,
      referer=f"{self._base_url}/", pause_on_verify=pause_on_verify, allow_errors=allow_errors,
    )

  async def get_self_account(self, *, pause_on_verify: bool = True) -> DouyinProfile | None:
    """使用实测可用的 query/user + creator user/info 校验登录态并获取当前账号信息。"""
    status, body, _err = await self._request_query_user(pause_on_verify=pause_on_verify)
    if status != 200 or not isinstance(body, dict):
      return None
    uid = _clean_valid_uid(body.get("user_uid"))
    wid = str(body.get("id") or "").strip()
    if wid:
      self._webid = wid
    if uid:
      self._uid = uid

    sec_uid, nickname, avatar_url = "", "", ""
    creator_auth_failed = False
    creator_empty_ok = False
    try:
      headers = {
        "accept": "application/json, text/plain, */*",
        "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
        "referer": "https://creator.douyin.com/creator-micro/home",
        "user-agent": self.user_agent,
        "cookie": self._auth.cookie_header(),
      }
      resp = await self._transport.send("GET", _CREATOR_USER_INFO_URL, headers=headers, timeout=min(10.0, self._timeout))
      if resp.status_code == 401:
        creator_auth_failed = True
      elif resp.status_code == 200 and resp.text.lstrip().startswith("{"):
        cdata = json.loads(resp.text) or {}
        sc_raw = cdata.get("status_code") if isinstance(cdata, dict) else None
        if sc_raw is not None and str(sc_raw).lstrip("-").isdigit() and int(sc_raw) == 8:
          creator_auth_failed = True
        user = (cdata.get("user") or {}) if isinstance(cdata, dict) else {}
        if isinstance(user, dict) and user:
          sec_uid = str(user.get("sec_uid") or "").strip()
          nickname = str(user.get("nickname") or "").strip()
          avatar_url = str(user.get("avatar_url") or "").strip()
          uid = uid or _clean_valid_uid(user.get("uid"))
        elif not creator_auth_failed:
          creator_empty_ok = True
    except asyncio.CancelledError:
      raise
    except Exception:
      pass

    if sec_uid:
      self._sec_uid = sec_uid
    if uid:
      self._uid = uid
    if not (uid or sec_uid or nickname):
      if creator_auth_failed or (wid and creator_empty_ok):
        raise DouyinAuthError(self._sanitize("抖音登录态已失效 (empty_account)，请重新同步或粘贴 Cookie"))
      return None
    return DouyinProfile(uid=uid, sec_uid=sec_uid, nickname=nickname, avatar_url=avatar_url)

  async def get_aweme_post_page(self, sec_user_id: str, *, max_cursor: int = 0,
    count: int = 18) -> tuple[int, dict[str, Any] | None, str]:
    uid = str(sec_user_id or "").strip()
    page_url = f"{self._base_url}/user/{uid}" if uid else self._base_url
    from_user_page = "0" if (self._sec_uid and self._sec_uid == uid) else "1"

    async def _url() -> str:
      webid, ms_token = await self._ensure_webid(), await self._ensure_ms_token()
      params: dict[str, Any] = {
        "device_platform": "webapp", "aid": "6383", "channel": "channel_pc_web",
        "sec_user_id": uid, "max_cursor": str(int(max_cursor)), "locate_query": "false",
        "show_live_replay_strategy": "1", "need_time_list": "1" if int(max_cursor) == 0 else "0",
        "time_list_query": "0", "whale_cut_token": "", "cut_version": "1",
        "count": str(int(count)), "publish_video_strategy_type": "2", "from_user_page": from_user_page,
      }
      plat = build_platform_params(
        webid=webid, uifid=self._auth.uifid, verify_fp="", round_trip_time="0",
        version_code="290100", version_name="29.1.0", include_verify_fp=False,
      )
      for k in ("device_platform", "aid", "channel"):
        plat.pop(k, None)
      params.update(plat)
      params["msToken"] = ms_token
      tail = {"verifyFp": self._auth.verify_fp, "fp": self._auth.verify_fp} if self._auth.verify_fp else None
      return self._build_signed_url("GET", "/aweme/v1/web/aweme/post/", params, post_abogus_params=tail)

    return await self._request_json("GET", "/aweme/v1/web/aweme/post/", build_url=_url, verify_url=page_url, referer=page_url)

  async def _get_collection_endpoint_page(self, path: str, extra: dict[str, Any]) -> tuple[int, dict[str, Any] | None, str]:
    async def _url() -> str:
      webid, ms_token = await self._ensure_webid(), await self._ensure_ms_token()
      params: dict[str, Any] = {"device_platform": "webapp", "aid": "6383", "channel": "channel_pc_web"}
      params.update(extra)
      plat = build_platform_params(webid=webid, uifid=self._auth.uifid, verify_fp=self._auth.verify_fp)
      for k in ("device_platform", "aid", "channel"):
        plat.pop(k, None)
      params.update(plat)
      params["msToken"] = ms_token
      return self._build_signed_url("GET", path, params)

    return await self._request_json("GET", path, build_url=_url, verify_url=DOUYIN_FAV_PAGE_URL, referer=DOUYIN_FAV_PAGE_URL)

  async def get_listcollection_page(self, *, cursor: int = 0, count: int = 20) -> tuple[int, dict[str, Any] | None, str]:
    return await self._get_collection_endpoint_page(
      "/aweme/v1/web/aweme/listcollection/", {"cursor": str(int(cursor)), "count": str(int(count))}
    )

  async def get_collects_list_page(self, *, cursor: int = 0, count: int = 20) -> tuple[int, dict[str, Any] | None, str]:
    return await self._get_collection_endpoint_page(
      "/aweme/v1/web/collects/list/", {"cursor": str(int(cursor)), "count": str(int(count))}
    )

  async def fetch_all_collections(self, *, max_pages: int = 30,
    raise_on_error: bool = True) -> list[DouyinCollection]:
    """完整分页拉取当前账号的全部自定义收藏夹分组（遇错误默认抛异常，防覆盖/漏抓）。"""
    all_cols: list[DouyinCollection] = []
    seen: set[str] = set()
    cursor = 0
    for page_idx in range(max_pages):
      status, body, err = await self.get_collects_list_page(cursor=cursor, count=20)
      if status != 200 or body is None:
        if raise_on_error:
          raise RuntimeError(self._sanitize(f"获取抖音收藏夹分组失败 (第 {page_idx + 1} 页, HTTP {status}, {err or '未知错误'})"))
        break
      sc_raw = body.get("status_code", -1)
      sc = int(sc_raw) if sc_raw is not None and str(sc_raw).lstrip("-").isdigit() else -1
      if sc != 0:
        if raise_on_error:
          smsg = str(body.get("status_msg") or "").strip()
          suffix = f": {smsg}" if smsg else ""
          raise RuntimeError(self._sanitize(f"获取抖音收藏夹分组失败 (第 {page_idx + 1} 页, status_code={sc}{suffix})"))
        break
      cols, has_more, next_cursor = parse_collects_list(body)
      for c in cols:
        if c.collects_id not in seen:
          seen.add(c.collects_id)
          all_cols.append(c)
      if not has_more or next_cursor <= cursor:
        break
      cursor = next_cursor
    return all_cols

  async def get_collects_video_list_page(self, collects_id: str, *, cursor: int = 0,
    count: int = 20) -> tuple[int, dict[str, Any] | None, str]:
    return await self._get_collection_endpoint_page(
      "/aweme/v1/web/collects/video/list/",
      {"collects_id": str(collects_id), "cursor": str(int(cursor)), "count": str(int(count))},
    )

  async def _post_mutation_with_csrf_retry(self, api_path: str, *, build_url: Callable[[], Any],
    form_body: str = "", referer: str, pause_on_verify: bool = True) -> tuple[bool, int, str]:
    for attempt in range(2):
      force_csrf = attempt > 0

      async def _extra_hdrs(force: bool = force_csrf) -> dict[str, str]:
        return {
          "csrf_token": await self._ensure_csrf_token(force_refresh=force),
          "session_dtrait": self._build_dtrait_header(api_path),
        }

      status, body, err = await self._request_json(
        "POST", api_path, build_url=build_url, form_body=form_body, verify_url=DOUYIN_FAV_PAGE_URL,
        referer=referer, build_extra_headers=_extra_hdrs, pause_on_verify=pause_on_verify,
      )
      ok, sc, msg = parse_mutation_result(status, body, err)
      if not ok and attempt == 0 and status == 200 and self._csrf_token and "csrf" in msg.lower():
        self._csrf_token = ""
        self._csrf_token_ts = 0.0
        continue
      return ok, sc, msg
    return False, -1, "csrf_retry_exhausted"

  async def uncollect_aweme(self, aweme_id: str, *, aweme_type: int = 0, uid: str = "",
    pause_on_verify: bool = True) -> tuple[bool, int, str]:
    """取消收藏作品（POST /aweme/v1/web/aweme/collect/ action=0，携带 CSRF 与 dtrait）。"""
    api_path = "/aweme/v1/web/aweme/collect/"
    body_str = splice_url({"action": "0", "aweme_id": str(aweme_id), "aweme_type": str(int(aweme_type or 0))})

    async def _url() -> str:
      webid, ms_token = await self._ensure_webid(), await self._ensure_ms_token()
      raw_uid = str(uid or self._uid or "").strip()
      uid_md5 = raw_uid.lower() if _MD5_HEX_RE.match(raw_uid.lower()) else (hashlib.md5(raw_uid.encode("utf-8")).hexdigest() if raw_uid else "")
      params = build_platform_params(webid=webid, uifid=self._auth.uifid, verify_fp=self._auth.verify_fp)
      params["msToken"] = ms_token
      return self._build_signed_url(
        "POST", api_path, params, body_str=body_str, post_abogus_params={"uid": uid_md5} if uid_md5 else None,
        apply_websign=False,
      )

    return await self._post_mutation_with_csrf_retry(
      api_path, build_url=_url, form_body=body_str, referer=f"{self._base_url}/?recommend=1",
      pause_on_verify=pause_on_verify,
    )

  async def move_aweme_to_collect(self, aweme_id: str, *, to_collects_id: str, to_collects_name: str,
    from_collects_id: str = "", pause_on_verify: bool = True) -> tuple[bool, int, str]:
    """移入目标收藏夹（POST /aweme/v1/web/collects/video/move/，携带 CSRF 与 dtrait）。"""
    api_path = "/aweme/v1/web/collects/video/move/"

    async def _url() -> str:
      webid, ms_token = await self._ensure_webid(), await self._ensure_ms_token()
      params = build_platform_params(
        webid=webid, uifid=self._auth.uifid, verify_fp=self._auth.verify_fp, round_trip_time="50"
      )
      params.update({
        "collects_name": str(to_collects_name or to_collects_id), "item_ids": str(aweme_id), "item_type": "2",
        "move_collects_list": str(to_collects_id), "to_collects_id": str(to_collects_id),
        "update_collects_sort": "true",
      })
      if from_collects_id and str(from_collects_id) != str(to_collects_id):
        params["from_collects_id"] = str(from_collects_id)
      params["msToken"] = ms_token
      return self._build_signed_url("POST", api_path, params, apply_websign=False)

    return await self._post_mutation_with_csrf_retry(
      api_path, build_url=_url, referer=DOUYIN_FAV_PAGE_URL, pause_on_verify=pause_on_verify,
    )


__all__ = [
  "DOUYIN_API_BASE",
  "DOUYIN_FAV_PAGE_URL",
  "DouyinApiClient",
  "DouyinAuthError",
  "DouyinVerificationRequiredError",
  "inspect_douyin_cookies",
  "parse_cookie_string",
  "sanitize_error_text",
]
