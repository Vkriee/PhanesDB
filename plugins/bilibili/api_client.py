"""Bilibili 异步 API 客户端：传输指纹模拟、代理解析、限速协调、WBI 重签与风控熔断 (plugins/bilibili/api_client.py)。"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlencode, urlparse, urlunparse

import httpx

from core.creeper._ratelimit_client import get_remote_ratelimit_client
from core.plugin_sdk import resolve_plugin_proxy_settings

from .config import parse_cookie_header
from .risk_control import (
  RISK_API_CODES, RISK_HTTP_STATUSES, ApiRiskControl, BilibiliApiError,
  RiskCooldownError, VerificationRequiredError, compute_backoff_delay,
  find_v_voucher, parse_api_code, parse_retry_after,
)
from .wbi import WbiSigner
from .web_device import WebDeviceIdentity, WebDeviceManager

DEFAULT_CHROME_UA = (
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)
DEFAULT_REFERER = "https://www.bilibili.com/"
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
TRANSIENT_HTTP_STATUSES: frozenset[int] = frozenset({500, 502, 503, 504})
MAX_GET_RETRIES = 3


def _is_loopback_host(host: str) -> bool:
  clean = str(host or "").strip().strip("[]").lower()
  if not clean:
    return False
  if clean == "localhost" or clean.endswith(".localhost"):
    return True
  try:
    return ipaddress.ip_address(clean).is_loopback
  except ValueError:
    return False


def _append_encoded_query(url: str, encoded_query: str) -> str:
  if not encoded_query:
    return url
  parsed = urlparse(url)
  merged = f"{parsed.query}&{encoded_query}" if parsed.query else encoded_query
  return urlunparse(parsed._replace(query=merged))


def _lowercase_headers(headers: Mapping[str, Any] | None) -> dict[str, str]:
  return {str(k).lower(): str(v) for k, v in (headers or {}).items() if v is not None}


def _format_cookies(cookies: Mapping[str, str]) -> str:
  return "; ".join(f"{k}={v}" for k, v in cookies.items() if k)


def _get_transient_exceptions() -> tuple[type[BaseException], ...]:
  excs: list[type[BaseException]] = [TimeoutError, OSError, httpx.TransportError]
  try:
    from curl_cffi.requests.errors import RequestsError

    excs.append(RequestsError)
  except Exception:
    pass
  return tuple(excs)


def _parse_json_payload(content: bytes, text: str) -> tuple[bool, Any]:
  try:
    raw = content.decode("utf-8", errors="replace") if content else text
    return (True, json.loads(raw)) if raw else (False, None)
  except (ValueError, TypeError):
    return False, None


def _extract_api_code(payload: dict[str, Any] | None) -> int | None:
  return parse_api_code(payload.get("code")) if isinstance(payload, dict) else None


def _parse_content_length(headers: Mapping[str, str]) -> int | None:
  raw = headers.get("content-length")
  try:
    val = int(str(raw).strip()) if raw is not None else -1
    return val if val >= 0 else None
  except ValueError:
    return None


async def _read_capped_body(resp: Any, status: int, headers: Mapping[str, str], max_bytes: int | None) -> bytes:
  if status in RISK_HTTP_STATUSES or status in TRANSIENT_HTTP_STATUSES:
    return b""
  err_msg = f"响应体积超过上限 {max_bytes} 字节"
  cl = _parse_content_length(headers)
  if max_bytes is not None and cl is not None and cl > max_bytes:
    raise BilibiliApiError(-1, err_msg, http_status=status)
  aiter = getattr(resp, "aiter_bytes", None) if hasattr(resp, "aiter_bytes") else getattr(resp, "aiter_content", None)
  if callable(aiter):
    buf = bytearray()
    async for chunk in aiter():
      if not chunk:
        continue
      raw = bytes(chunk) if isinstance(chunk, (bytes, bytearray)) else str(chunk).encode("utf-8")
      if max_bytes is not None and len(buf) + len(raw) > max_bytes:
        raise BilibiliApiError(-1, err_msg, http_status=status)
      buf.extend(raw)
    return bytes(buf)
  raw = getattr(resp, "content", b"")
  content = bytes(raw) if isinstance(raw, (bytes, bytearray)) else str(raw or "").encode("utf-8")
  if max_bytes is not None and len(content) > max_bytes:
    raise BilibiliApiError(-1, err_msg, http_status=status)
  return content


class BilibiliApiClient:
  """支持 curl_cffi 指纹模拟、WBI 单次重签与端点风控冷却的 Bilibili Web API 客户端。"""

  def __init__(
    self, config: dict[str, Any], data_dir: str | os.PathLike[str],
    *, session_factory: Callable[..., Any] | None = None,
  ) -> None:
    self._config = dict(config or {})
    self._data_dir = Path(data_dir)
    self._session_factory = session_factory
    cr = self._config.get("crawler") if isinstance(self._config.get("crawler"), dict) else {}
    dl = self._config.get("downloader") if isinstance(self._config.get("downloader"), dict) else {}
    auth = self._config.get("auth") if isinstance(self._config.get("auth"), dict) else {}

    imp_raw = cr.get("api_impersonate")
    self._impersonate = "chrome136" if imp_raw is None else str(imp_raw).strip().lower()
    delay_raw = cr.get("api_delay")
    try:
      self._api_delay = max(0.0, float(delay_raw)) if delay_raw is not None else 1.0
    except (TypeError, ValueError):
      self._api_delay = 1.0
    self._connect_timeout = self._parse_num(dl.get("connect_timeout"), 10.0, 1.0)
    self._read_timeout = self._parse_num(dl.get("read_timeout"), 20.0, 1.0)
    self._api_concurrency = max(1, min(4, int(self._parse_num(dl.get("concurrency"), 2.0, 1.0))))

    self._proxy, self._use_system_proxy = resolve_plugin_proxy_settings(self._config)
    self._account_cookies: dict[str, str] = parse_cookie_header(str(auth.get("cookies") or ""))
    self.web_device = WebDeviceManager(self._data_dir)
    self.wbi = WbiSigner()
    self.risk = ApiRiskControl()

    self._external_session: Any = None
    self._loopback_session: Any = None
    self._session_lock = asyncio.Lock()
    self._host_locks: dict[str, asyncio.Lock] = {}
    self._last_request_at: dict[str, float] = {}
    self._transient_excs = _get_transient_exceptions()

  @staticmethod
  def _parse_num(val: Any, default: float, low: float) -> float:
    try:
      return max(low, float(val if val not in (None, "") else default))
    except (TypeError, ValueError):
      return default

  @property
  def bili_jct(self) -> str:
    return self._account_cookies.get("bili_jct", "")

  @property
  def has_sessdata(self) -> bool:
    return bool(self._account_cookies.get("SESSDATA"))

  def reload_cookies(self, cookie_str: str) -> None:
    """重载账号登录 Cookies，保持独立持久化 Web 设备身份不变。"""
    self._account_cookies = parse_cookie_header(cookie_str)

  async def __aenter__(self) -> BilibiliApiClient:
    return self

  async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
    await self.aclose()

  async def aclose(self) -> None:
    """关闭外部与回环 HTTP 会话。"""
    sessions = (self._external_session, self._loopback_session)
    self._external_session = None
    self._loopback_session = None
    for sess in sessions:
      close_fn = getattr(sess, "aclose", None) or getattr(sess, "close", None) if sess else None
      if close_fn is None:
        continue
      try:
        res = close_fn()
        if asyncio.iscoroutine(res):
          await res
      except Exception:
        pass

  async def _get_session(self, is_loopback: bool) -> Any:
    cached = self._loopback_session if is_loopback else self._external_session
    if cached is not None:
      return cached
    async with self._session_lock:
      cached = self._loopback_session if is_loopback else self._external_session
      if cached is not None:
        return cached
      proxy = None if is_loopback else self._proxy
      trust_env = False if is_loopback else (False if proxy else bool(self._use_system_proxy))
      if self._session_factory is not None:
        kw: dict[str, Any] = {"allow_redirects": False, "timeout": (self._connect_timeout, self._read_timeout), "trust_env": trust_env}
        if self._impersonate:
          kw["impersonate"] = self._impersonate
        if proxy:
          kw["proxy"] = proxy
        sess = self._session_factory(**kw)
      elif self._impersonate:
        from curl_cffi.requests import AsyncSession

        kw = {
          "impersonate": self._impersonate, "allow_redirects": False,
          "timeout": (self._connect_timeout, self._read_timeout),
          "trust_env": trust_env, "retry": 0, "discard_cookies": True,
        }
        if proxy:
          kw["proxy"] = proxy
        sess = AsyncSession(**kw)
      else:
        hkw: dict[str, Any] = {
          "follow_redirects": False, "trust_env": trust_env,
          "timeout": httpx.Timeout(connect=self._connect_timeout, read=self._read_timeout, write=self._read_timeout, pool=self._connect_timeout),
        }
        if proxy:
          hkw["proxy"] = proxy
        sess = httpx.AsyncClient(**hkw)
      if is_loopback:
        self._loopback_session = sess
      else:
        self._external_session = sess
      return sess

  def _build_headers(
    self, *, accept: str, referer: str | None = None, origin: str | None = None,
    include_cookies: bool = True, explicit_cookies: Mapping[str, str] | None = None,
    extra_headers: Mapping[str, str] | None = None,
  ) -> dict[str, str]:
    headers: dict[str, str] = {"User-Agent": DEFAULT_CHROME_UA, "Accept": accept, "Referer": DEFAULT_REFERER if referer is None else referer}
    if origin:
      headers["Origin"] = origin
    if extra_headers:
      lower_map = {k.lower(): k for k in headers}
      for k, v in extra_headers.items():
        if v is None:
          continue
        old = lower_map.get(k.lower())
        if old and old != k:
          del headers[old]
        headers[str(k)] = str(v)
        lower_map[k.lower()] = str(k)
    if explicit_cookies is not None:
      cookie_hdr = _format_cookies(explicit_cookies)
    elif include_cookies:
      merged = dict(self._account_cookies)
      dev = self.web_device.load()
      if dev is not None:
        merged.update(dev.to_cookies())
      cookie_hdr = _format_cookies(merged)
    else:
      cookie_hdr = ""
    if cookie_hdr:
      headers["Cookie"] = cookie_hdr
    return headers

  async def _acquire_pacing(self, host: str) -> tuple[Any, str | None]:
    remote = get_remote_ratelimit_client()
    if remote is not None and host and not _is_loopback_host(host):
      while True:
        res = await remote.acquire(host, delay=self._api_delay, concurrency=self._api_concurrency)
        if res is None:
          break
        if res.get("granted"):
          lid = res.get("lease_id")
          return remote, (str(lid) if lid else None)
        await asyncio.sleep(max(0.05, float(res.get("wait_sec") or 0.15)))
    if self._api_delay <= 0.0:
      return None, None
    lock = self._host_locks.setdefault(host, asyncio.Lock())
    loop = asyncio.get_running_loop()
    async with lock:
      last = self._last_request_at.get(host, 0.0)
      if last > 0.0 and (wait := last + self._api_delay - loop.time()) > 0.0:
        await asyncio.sleep(wait)
      self._last_request_at[host] = loop.time()
    return None, None

  def _report_remote_backoff(self, host: str, headers: Mapping[str, str], exc: BaseException) -> None:
    if not host or _is_loopback_host(host):
      return
    remote = get_remote_ratelimit_client()
    if remote is not None:
      wait_sec = getattr(exc, "wait_sec", None)
      sec = float(wait_sec) if wait_sec is not None else parse_retry_after(headers.get("retry-after"))
      remote.report_backoff_soon(host, max(0.0, sec))

  async def _raw_request(self, method: str, url: str, **kwargs: Any) -> tuple[int, dict[str, str], bytes, str]:
    host = (urlparse(url).hostname or "").lower()
    session = await self._get_session(_is_loopback_host(host))
    remote, lease_id = await self._acquire_pacing(host)
    try:
      resp = await session.request(method, url, **kwargs)
    finally:
      if remote is not None and lease_id:
        await remote.release(host, lease_id)
      if isinstance(session, httpx.AsyncClient):
        session.cookies.clear()
    status = int(getattr(resp, "status_code", 0) or 0)
    headers = _lowercase_headers(getattr(resp, "headers", None))
    raw = getattr(resp, "content", b"")
    content = bytes(raw) if isinstance(raw, (bytes, bytearray)) else str(raw or "").encode("utf-8")
    text = getattr(resp, "text", "")
    return status, headers, content, text if isinstance(text, str) else content.decode("utf-8", errors="replace")

  async def _raw_stream_bytes(
    self, method: str, url: str, *, max_bytes: int | None = None, **kwargs: Any,
  ) -> tuple[int, dict[str, str], bytes]:
    host = (urlparse(url).hostname or "").lower()
    session = await self._get_session(_is_loopback_host(host))
    remote, lease_id = await self._acquire_pacing(host)
    try:
      stream_fn = getattr(session, "stream", None)
      if callable(stream_fn):
        async with stream_fn(method, url, **kwargs) as resp:
          status, headers = int(getattr(resp, "status_code", 0) or 0), _lowercase_headers(getattr(resp, "headers", None))
          return status, headers, await _read_capped_body(resp, status, headers, max_bytes)
      resp = await session.request(method, url, **kwargs)
      try:
        status, headers = int(getattr(resp, "status_code", 0) or 0), _lowercase_headers(getattr(resp, "headers", None))
        return status, headers, await _read_capped_body(resp, status, headers, max_bytes)
      finally:
        if callable(aclose := getattr(resp, "aclose", None)):
          await aclose()
    finally:
      if remote is not None and lease_id:
        await remote.release(host, lease_id)
      if isinstance(session, httpx.AsyncClient):
        session.cookies.clear()

  async def _fetch_nav_for_wbi(self) -> dict[str, Any]:
    return await self.get_json(NAV_URL, wbi=False, referer=DEFAULT_REFERER, allow_guest_101=True, include_cookies=True)

  async def ensure_web_device(self) -> WebDeviceIdentity:
    """单飞确保独立持久化 Web 设备身份已就绪。"""

    async def _device_fetcher(
      method: str, url: str, *, json: dict[str, Any] | None = None, cookies: dict[str, str] | None = None,
    ) -> dict[str, Any]:
      parsed = urlparse(url)
      host, path = (parsed.hostname or "").lower(), parsed.path or "/"
      self.risk.check_cooldown(host, path)
      headers = self._build_headers(
        accept="application/json, text/plain, */*", referer=DEFAULT_REFERER,
        origin=DEFAULT_REFERER.rstrip("/") if method.upper() == "POST" else None,
        include_cookies=False, explicit_cookies=cookies,
      )
      req_kw: dict[str, Any] = {"headers": headers}
      if json is not None:
        req_kw["json"] = json
      status, resp_headers, content, text = await self._raw_request(method, url, **req_kw)
      ok_json, payload = _parse_json_payload(content, text)
      self.risk.classify_response(status, payload if ok_json else None, resp_headers, host=host, path=path)
      if not ok_json or not isinstance(payload, dict):
        raise BilibiliApiError(status, "设备指纹接口返回非 JSON 数据", http_status=status)
      return payload

    return await self.web_device.ensure_device(_device_fetcher)

  async def get_json(
    self, url: str, *, params: Mapping[str, Any] | None = None, wbi: bool = False,
    referer: str | None = None, allow_guest_101: bool = False, include_cookies: bool = True,
  ) -> dict[str, Any]:
    """发送 GET JSON 请求；仅瞬态网络/5xx 最多重试 3 次，WBI `-403` 仅重签重试 1 次。"""
    parsed = urlparse(url)
    host, path = (parsed.hostname or "").lower(), parsed.path or "/"
    base_params = {str(k): v for k, v in (params or {}).items() if v is not None}
    wbi_retried = False
    net_attempt = 0

    while True:
      self.risk.check_cooldown(host, path)
      if wbi:
        mixin_key = await self.wbi.get_mixin_key(self._fetch_nav_for_wbi)
        signed = self.wbi.sign_params(base_params, mixin_key)
        target_url = _append_encoded_query(url, urlencode(list(signed.items())))
      else:
        target_url = _append_encoded_query(url, urlencode([(k, str(v)) for k, v in base_params.items()]))
      headers = self._build_headers(accept="application/json, text/plain, */*", referer=referer, include_cookies=include_cookies)
      try:
        status, resp_headers, content, text = await self._raw_request("GET", target_url, headers=headers)
      except self._transient_excs:
        if net_attempt < MAX_GET_RETRIES:
          await asyncio.sleep(compute_backoff_delay(net_attempt))
          net_attempt += 1
          continue
        raise

      ok_json, payload = _parse_json_payload(content, text)
      payload_dict = payload if (ok_json and isinstance(payload, dict)) else None
      api_code = _extract_api_code(payload_dict)
      if (
        wbi and not wbi_retried and status < 400 and status not in RISK_HTTP_STATUSES
        and payload_dict is not None and api_code == -403 and not find_v_voucher(payload_dict)
      ):
        wbi_retried = True
        self.wbi.invalidate()
        continue
      if (
        status in TRANSIENT_HTTP_STATUSES
        and not find_v_voucher(payload_dict)
        and (api_code is None or api_code not in RISK_API_CODES)
        and net_attempt < MAX_GET_RETRIES
      ):
        await asyncio.sleep(compute_backoff_delay(net_attempt))
        net_attempt += 1
        continue
      try:
        self.risk.classify_response(status, payload_dict, resp_headers, host=host, path=path, allow_guest_101=allow_guest_101)
      except (VerificationRequiredError, RiskCooldownError) as exc:
        self._report_remote_backoff(host, resp_headers, exc)
        raise
      if payload_dict is None:
        raise BilibiliApiError(status, "响应非合法 JSON 对象", http_status=status)
      return payload_dict

  async def get_bytes(
    self, url: str, *, params: Mapping[str, Any] | None = None, headers: Mapping[str, str] | None = None,
    referer: str | None = None, include_cookies: bool = True, max_bytes: int | None = None,
  ) -> tuple[int, dict[str, str], bytes]:
    """发送 GET 二进制请求；仅瞬态网络/5xx 重试，412/429 记录冷却并抛异常。"""
    parsed = urlparse(url)
    host, path = (parsed.hostname or "").lower(), parsed.path or "/"
    target_url = _append_encoded_query(url, urlencode([(str(k), str(v)) for k, v in (params or {}).items() if v is not None]))
    req_headers = self._build_headers(
      accept="application/octet-stream, */*", referer=referer, include_cookies=include_cookies, extra_headers=headers,
    )
    net_attempt = 0
    while True:
      self.risk.check_cooldown(host, path)
      try:
        status, resp_headers, content = await self._raw_stream_bytes("GET", target_url, max_bytes=max_bytes, headers=req_headers)
      except self._transient_excs:
        if net_attempt < MAX_GET_RETRIES:
          await asyncio.sleep(compute_backoff_delay(net_attempt))
          net_attempt += 1
          continue
        raise
      if status in RISK_HTTP_STATUSES:
        try:
          self.risk.classify_response(status, None, resp_headers, host=host, path=path)
        except VerificationRequiredError as exc:
          self._report_remote_backoff(host, resp_headers, exc)
          raise
      if status in TRANSIENT_HTTP_STATUSES and net_attempt < MAX_GET_RETRIES:
        await asyncio.sleep(compute_backoff_delay(net_attempt))
        net_attempt += 1
        continue
      return status, resp_headers, content

  async def post_form(
    self, url: str, data: Mapping[str, Any], *, referer: str | None = None, origin: str = "https://www.bilibili.com",
  ) -> dict[str, Any]:
    """发送 POST Form 写请求；任何失败均绝不重试，防止产生重复副作用。"""
    parsed = urlparse(url)
    host, path = (parsed.hostname or "").lower(), parsed.path or "/"
    self.risk.check_cooldown(host, path)
    headers = self._build_headers(
      accept="application/json, text/plain, */*", referer=referer or DEFAULT_REFERER, origin=origin,
      include_cookies=True, extra_headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
    )
    form_data = {str(k): str(v) for k, v in (data or {}).items() if v is not None}
    status, resp_headers, content, text = await self._raw_request("POST", url, headers=headers, data=form_data)
    ok_json, payload = _parse_json_payload(content, text)
    payload_dict = payload if (ok_json and isinstance(payload, dict)) else None
    try:
      self.risk.classify_response(status, payload_dict, resp_headers, host=host, path=path)
    except (VerificationRequiredError, RiskCooldownError) as exc:
      self._report_remote_backoff(host, resp_headers, exc)
      raise
    if payload_dict is None:
      raise BilibiliApiError(status, "写接口响应非合法 JSON 对象", http_status=status)
    return payload_dict
