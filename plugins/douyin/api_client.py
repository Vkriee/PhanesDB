"""抖音 Web API 异步客户端与人机验证暂停恢复控制器。"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Callable
from urllib.parse import urlencode

import httpx

from core.plugin_sdk import build_httpx_proxy_kwargs

try:
    from .abogus import DEFAULT_USER_AGENT, generate_abogus, generate_ms_token, generate_verify_fp
    from .models import DouyinCollection
    from .parser import parse_collects_list
except ImportError:
    from abogus import DEFAULT_USER_AGENT, generate_abogus, generate_ms_token, generate_verify_fp
    from models import DouyinCollection
    from parser import parse_collects_list

DOUYIN_API_BASE = "https://www.douyin.com"
DOUYIN_FAV_PAGE_URL = "https://www.douyin.com/user/self?showTab=favorite_collection"

_SESSION_COOKIE_KEYS = ("sessionid", "sessionid_ss", "sid_tt", "uid_tt", "uid_tt_ss")
_SENSITIVE_COOKIE_KEYS = (
    "sessionid", "sessionid_ss", "sid_tt", "sid_guard", "uid_tt", "uid_tt_ss",
    "odin_tt", "msToken", "s_v_web_id", "ttwid", "passport_csrf_token", "passport_auth_status",
)
_CHALLENGE_TEXT_MARKERS = (
    "<html", "<!doctype html", "verifycenter", "captcha", "secsdk", "baxia", "x-vc-bdturing",
)
_CHALLENGE_MSG_MARKERS = ("captcha", "verify", "verify_fp", "验证", "风控", "人机", "滑动", "安全")
_RISK_STATUS_CODES = frozenset({10000, 2154, 10101, 10102})
_CHROME_VER_RE = re.compile(r"Chrome/([\d.]+)")


class DouyinAuthError(RuntimeError):
    """抖音登录态失效或未认证异常（例如 HTTP 401 或 status_code == 8）。"""


class DouyinVerificationRequiredError(RuntimeError):
    """抖音触发人机验证 / 风控质询异常（绝不自动绕过或求解）。"""

    def __init__(self, *, url: str, reason: str, message: str) -> None:
        super().__init__(message)
        self.url = str(url or DOUYIN_FAV_PAGE_URL)
        self.reason = str(reason or "verification_required")
        self.message = str(message or "抖音触发人机验证，请在浏览器完成验证后重试")


def parse_cookie_string(cookie_str: str) -> dict[str, str]:
    """将 Cookie 请求头字符串解析为字典（保序去空）。"""
    out: dict[str, str] = {}
    for chunk in str(cookie_str or "").split(";"):
        part = chunk.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        if k.strip():
            out[k.strip()] = v.strip()
    return out


def inspect_douyin_cookies(cookie_str: str) -> dict[str, Any]:
    """安全检查抖音 Cookie 是否包含登录会话（绝不返回任何明文 Cookie 值）。"""
    parsed = parse_cookie_string(cookie_str)
    has_session = any(bool(parsed.get(k)) for k in _SESSION_COOKIE_KEYS)
    return {
        "logged_in": bool(has_session),
        "cookie_count": len(parsed),
        "uid": "",
        "has_session": bool(has_session),
    }


def sanitize_error_text(text: str, cookie_str: str = "") -> str:
    """脱敏报错或日志文本，防止 Cookie / sessionid / msToken / odin_tt 明文泄露。"""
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
        cleaned = re.sub(
            rf"(?i)\b{re.escape(key)}\s*=\s*[^;\s,'\"]+",
            f"{key}=[REDACTED]",
            cleaned,
        )
    return cleaned


def _extract_chrome_version(user_agent: str) -> str:
    m = _CHROME_VER_RE.search(str(user_agent or ""))
    return m.group(1) if m else "131.0.0.0"


def _is_loopback_url(base_url: str) -> bool:
    low = str(base_url or "").lower()
    return "127.0.0.1" in low or "localhost" in low or "[::1]" in low


def _parse_mutation_result(status: int, body: dict[str, Any] | None, err: str) -> tuple[bool, int, str]:
    if status == 200 and isinstance(body, dict) and int(body.get("status_code", -1)) == 0:
        return True, 0, ""
    sc = int(body.get("status_code", -1)) if isinstance(body, dict) else -1
    msg = (
        str(body.get("status_msg") or err or f"HTTP {status}")
        if isinstance(body, dict)
        else (err or f"HTTP {status}")
    )
    return False, sc, msg


def _classify_response(
    status_code: int,
    text: str,
    headers: httpx.Headers | dict[str, str] | None = None,
) -> tuple[str, dict[str, Any] | None, str]:
    """识别抖音响应类别：ok / auth / verify / http_error / json_error。"""
    if status_code == 401:
        return "auth", None, "http_401"
    if status_code in (403, 444):
        return "verify", None, f"http_{status_code}"
    if headers:
        lower_hdrs = {str(k).lower(): str(v) for k, v in headers.items()}
        if "bdturing-verify" in lower_hdrs or "x-vc-bdturing-parameters" in lower_hdrs:
            return "verify", None, "verify_header"

    stripped = str(text or "").strip()
    if status_code == 200 and not stripped:
        return "verify", None, "empty_response"
    if status_code != 200:
        low = stripped.lower()
        if any(m in low for m in _CHALLENGE_TEXT_MARKERS):
            return "verify", None, f"http_{status_code}_challenge"
        return "http_error", None, f"http_{status_code}"

    try:
        data = json.loads(stripped)
    except Exception:
        low = stripped.lower()
        if any(m in low for m in _CHALLENGE_TEXT_MARKERS):
            return "verify", None, "html_challenge"
        return "json_error", None, "invalid_json"
    if not isinstance(data, dict):
        return "json_error", None, "non_object_json"

    sc_raw = data.get("status_code")
    sc = int(sc_raw) if sc_raw is not None and str(sc_raw).lstrip("-").isdigit() else None
    msg_low = str(data.get("status_msg") or "").strip().lower()
    if sc == 8:
        return "auth", data, "login_expired"
    if data.get("verify_data") or data.get("verify_center_decision_conf"):
        return "verify", data, "verify_data"
    if sc in _RISK_STATUS_CODES:
        return "verify", data, f"risk_code_{sc}"
    if sc is not None and sc != 0 and any(m in msg_low for m in _CHALLENGE_MSG_MARKERS):
        return "verify", data, f"captcha_status_{sc}"
    return "ok", data, ""


class DouyinApiClient:
    """抖音 Web API 异步请求客户端（支持代理配置、a_bogus 签名与人机验证人工接管）。"""

    def __init__(
        self,
        cookie_str: str = "",
        *,
        proxy: str | None = None,
        use_system_proxy: bool = True,
        api_delay: float = 1.2,
        user_agent: str = DEFAULT_USER_AGENT,
        base_url: str = DOUYIN_API_BASE,
        http_client: httpx.AsyncClient | None = None,
        resume_event: asyncio.Event | None = None,
        stop_event: asyncio.Event | None = None,
        cookie_reloader: Callable[[], str] | None = None,
        event_emitter: Callable[[str, dict[str, Any]], None] | None = None,
        max_verification_retries: int = 5,
        timeout: float = 20.0,
    ) -> None:
        self._proxy = str(proxy).strip() if (proxy and str(proxy).strip()) else None
        self._use_system_proxy = bool(use_system_proxy)
        self._api_delay = max(0.0, float(api_delay))
        self.user_agent = str(user_agent or DEFAULT_USER_AGENT)
        self._base_url = str(base_url or DOUYIN_API_BASE).rstrip("/")
        self._http_client: httpx.AsyncClient | None = http_client
        self._owns_client = http_client is None
        self._resume_event = resume_event
        self._stop_event = stop_event
        self._cookie_reloader = cookie_reloader
        self._event_emitter = event_emitter
        self._max_verification_retries = max(1, int(max_verification_retries))
        self._timeout = max(3.0, float(timeout))
        self._last_request_at = 0.0
        self._pace_lock = asyncio.Lock()
        self._cookie_str = ""
        self._cookies: dict[str, str] = {}
        self._ms_token = ""
        self._verify_fp = ""
        self._update_cookies(cookie_str)

    def _update_cookies(self, cookie_str: str) -> None:
        raw = str(cookie_str or "").strip()
        self._cookie_str = raw
        self._cookies = parse_cookie_string(raw)
        self._ms_token = self._cookies.get("msToken") or generate_ms_token(126)
        self._verify_fp = self._cookies.get("s_v_web_id") or generate_verify_fp()

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            proxy_kwargs = build_httpx_proxy_kwargs(
                self._proxy, self._use_system_proxy, is_loopback=_is_loopback_url(self._base_url),
            )
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(
                    connect=min(8.0, self._timeout), read=self._timeout,
                    write=min(10.0, self._timeout), pool=self._timeout,
                ),
                http2=False,
                follow_redirects=True,
                **proxy_kwargs,
            )
            self._owns_client = True
        return self._http_client

    async def aclose(self) -> None:
        if self._owns_client and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    async def __aenter__(self) -> "DouyinApiClient":
        self._ensure_client()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    def _common_params(self) -> dict[str, str]:
        chrome_ver = _extract_chrome_version(self.user_agent)
        return {
            "device_platform": "webapp", "aid": "6383", "channel": "channel_pc_web",
            "update_version_code": "170400", "pc_client_type": "1",
            "version_code": "290100", "version_name": "29.1.0", "cookie_enabled": "true",
            "screen_width": "1920", "screen_height": "1080",
            "browser_language": "zh-CN", "browser_platform": "Win32",
            "browser_name": "Chrome", "browser_version": chrome_ver, "browser_online": "true",
            "engine_name": "Blink", "engine_version": chrome_ver,
            "os_name": "Windows", "os_version": "10",
            "verifyFp": self._verify_fp, "fp": self._verify_fp, "msToken": self._ms_token,
        }

    def _build_headers(self, *, method: str, referer: str | None = None, has_form: bool = False) -> dict[str, str]:
        headers: dict[str, str] = {
            "User-Agent": self.user_agent,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": referer or f"{DOUYIN_API_BASE}/",
            "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin",
        }
        if method.upper() == "POST":
            headers["Origin"] = DOUYIN_API_BASE
            if has_form:
                headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        if self._cookie_str:
            headers["Cookie"] = self._cookie_str
        return headers

    def _build_signed_url(self, path: str, params: dict[str, Any] | None = None, *, body_str: str = "") -> str:
        merged = self._common_params()
        for k, v in (params or {}).items():
            if v is not None:
                merged[str(k)] = str(v)
        base_qs = urlencode(merged)
        abogus = generate_abogus(base_qs, body_str, self.user_agent)
        clean_path = path if path.startswith("/") else f"/{path}"
        return f"{self._base_url}{clean_path}?{base_qs}&{urlencode({'a_bogus': abogus})}"

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._event_emitter is not None:
            try:
                self._event_emitter(event_type, payload)
            except Exception:
                pass

    async def _pace(self) -> None:
        if self._api_delay <= 0:
            return
        async with self._pace_lock:
            wait_sec = self._api_delay - (time.monotonic() - self._last_request_at)
            if self._last_request_at > 0 and wait_sec > 0:
                if self._stop_event is not None:
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=wait_sec)
                        raise asyncio.CancelledError("stop_requested")
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(wait_sec)
            self._last_request_at = time.monotonic()

    async def _wait_for_human_verification(self, *, page_url: str, reason: str, message: str) -> None:
        """发出 verification_required 事件并等待用户自行完成验证后发 RESUME 或 STOP。"""
        safe_msg = sanitize_error_text(message, self._cookie_str)
        if self._resume_event is None:
            raise DouyinVerificationRequiredError(url=page_url, reason=reason, message=safe_msg)

        self._resume_event.clear()
        self._emit("verification_required", {
            "source": "douyin", "url": page_url, "reason": reason,
            "message": safe_msg, "supports_cookie_sync": True,
        })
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
                if isinstance(reloaded, str):
                    self._update_cookies(reloaded)
            except Exception:
                pass

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        form_data: dict[str, Any] | None = None,
        verify_url: str = DOUYIN_FAV_PAGE_URL,
        referer: str | None = None,
    ) -> tuple[int, dict[str, Any] | None, str]:
        m_upper = method.strip().upper()
        body_str = urlencode(form_data) if (m_upper == "POST" and form_data) else ""
        client = self._ensure_client()

        for attempt in range(self._max_verification_retries + 1):
            await self._pace()
            url = self._build_signed_url(path, params, body_str=body_str)
            headers = self._build_headers(method=m_upper, referer=referer, has_form=bool(body_str))
            try:
                resp = await (
                    client.post(url, headers=headers, content=body_str or None)
                    if m_upper == "POST"
                    else client.get(url, headers=headers)
                )
            except asyncio.CancelledError:
                raise
            except httpx.HTTPError as ex:
                return 0, None, sanitize_error_text(f"network_error:{type(ex).__name__}", self._cookie_str)

            kind, data, reason = _classify_response(resp.status_code, resp.text, resp.headers)
            if kind == "ok":
                return 200, data, ""
            if kind == "auth":
                raise DouyinAuthError(
                    sanitize_error_text(f"抖音登录态已失效 ({reason})，请重新同步或粘贴 Cookie", self._cookie_str)
                )
            if kind == "verify":
                msg = f"抖音触发风控/人机验证 ({reason})，请在浏览器打开 {verify_url} 手动完成验证后继续"
                if attempt >= self._max_verification_retries:
                    raise DouyinVerificationRequiredError(
                        url=verify_url, reason=reason, message=sanitize_error_text(msg, self._cookie_str),
                    )
                await self._wait_for_human_verification(page_url=verify_url, reason=reason, message=msg)
                continue
            return resp.status_code, None, sanitize_error_text(reason, self._cookie_str)

        return 0, None, "verification_retry_exhausted"

    async def get_self_profile(self) -> tuple[int, dict[str, Any] | None, str]:
        return await self._request_json("GET", "/aweme/v1/web/user/profile/self/", verify_url=DOUYIN_FAV_PAGE_URL)

    async def get_other_profile(self, sec_user_id: str) -> tuple[int, dict[str, Any] | None, str]:
        uid = str(sec_user_id or "").strip()
        page_url = f"{DOUYIN_API_BASE}/user/{uid}" if uid else DOUYIN_API_BASE
        return await self._request_json(
            "GET", "/aweme/v1/web/user/profile/other/",
            params={"sec_user_id": uid}, verify_url=page_url, referer=page_url,
        )

    async def get_aweme_post_page(
        self, sec_user_id: str, *, max_cursor: int = 0, count: int = 18,
    ) -> tuple[int, dict[str, Any] | None, str]:
        uid = str(sec_user_id or "").strip()
        page_url = f"{DOUYIN_API_BASE}/user/{uid}" if uid else DOUYIN_API_BASE
        return await self._request_json(
            "GET", "/aweme/v1/web/aweme/post/",
            params={"sec_user_id": uid, "max_cursor": int(max_cursor), "count": int(count)},
            verify_url=page_url, referer=page_url,
        )

    async def get_listcollection_page(
        self, *, cursor: int = 0, count: int = 20,
    ) -> tuple[int, dict[str, Any] | None, str]:
        return await self._request_json(
            "GET", "/aweme/v1/web/aweme/listcollection/",
            params={"cursor": int(cursor), "count": int(count)},
            verify_url=DOUYIN_FAV_PAGE_URL, referer=DOUYIN_FAV_PAGE_URL,
        )

    async def get_collects_list_page(
        self, *, cursor: int = 0, count: int = 10,
    ) -> tuple[int, dict[str, Any] | None, str]:
        return await self._request_json(
            "GET", "/aweme/v1/web/collects/list/",
            params={"cursor": int(cursor), "count": int(count)},
            verify_url=DOUYIN_FAV_PAGE_URL, referer=DOUYIN_FAV_PAGE_URL,
        )

    async def fetch_all_collections(self, *, max_pages: int = 30) -> list[DouyinCollection]:
        """分页拉取当前登录账号的全部自定义收藏夹分组。"""
        all_cols: list[DouyinCollection] = []
        seen: set[str] = set()
        cursor = 0
        for _ in range(max_pages):
            status, body, _err = await self.get_collects_list_page(cursor=cursor, count=10)
            if status != 200 or body is None:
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

    async def get_collects_video_list_page(
        self, collects_id: str, *, cursor: int = 0, count: int = 10,
    ) -> tuple[int, dict[str, Any] | None, str]:
        return await self._request_json(
            "GET", "/aweme/v1/web/collects/video/list/",
            params={"collects_id": str(collects_id), "cursor": int(cursor), "count": int(count)},
            verify_url=DOUYIN_FAV_PAGE_URL, referer=DOUYIN_FAV_PAGE_URL,
        )

    async def uncollect_aweme(
        self, aweme_id: str, *, aweme_type: int = 0, uid: str = "",
    ) -> tuple[bool, int, str]:
        """取消收藏作品（POST /aweme/v1/web/aweme/collect/ action=0）。"""
        params: dict[str, Any] = {"uid": str(uid)} if uid else {}
        status, body, err = await self._request_json(
            "POST", "/aweme/v1/web/aweme/collect/", params=params,
            form_data={"action": "0", "aweme_id": str(aweme_id), "aweme_type": str(int(aweme_type or 0))},
            verify_url=DOUYIN_FAV_PAGE_URL, referer=DOUYIN_FAV_PAGE_URL,
        )
        return _parse_mutation_result(status, body, err)

    async def move_aweme_to_collect(
        self, aweme_id: str, *, to_collects_id: str, to_collects_name: str, from_collects_id: str = "",
    ) -> tuple[bool, int, str]:
        """移入目标收藏夹（POST /aweme/v1/web/collects/video/move/）。"""
        params: dict[str, Any] = {
            "collects_name": str(to_collects_name or to_collects_id),
            "item_ids": str(aweme_id), "item_type": "2",
            "move_collects_list": str(to_collects_id),
            "to_collects_id": str(to_collects_id), "update_collects_sort": "true",
        }
        if from_collects_id and str(from_collects_id) != str(to_collects_id):
            params["from_collects_id"] = str(from_collects_id)
        status, body, err = await self._request_json(
            "POST", "/aweme/v1/web/collects/video/move/", params=params,
            verify_url=DOUYIN_FAV_PAGE_URL, referer=DOUYIN_FAV_PAGE_URL,
        )
        return _parse_mutation_result(status, body, err)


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
