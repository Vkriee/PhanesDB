"""Twitter/X GraphQL 接口客户端与人工验证交接。"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Callable

import httpx

from core.cookie_sync.cdp import parse_cookie_string
from core.plugin_sdk import build_httpx_proxy_kwargs

try:
    from .core_hooks import _DEFAULT_UA, _X_PUBLIC_BEARER, _X_QUERY_IDS, _refresh_x_query_ids
    from .rate_pacing import ArtistSwitchPacer, TwitterQuotaTracker
except ImportError:
    from core_hooks import _DEFAULT_UA, _X_PUBLIC_BEARER, _X_QUERY_IDS, _refresh_x_query_ids
    from rate_pacing import ArtistSwitchPacer, TwitterQuotaTracker

__all__ = ["TwitterApiClient", "TwitterAuthError", "TwitterRateLimitError", "TwitterVerificationRequiredError"]

_AUTH_ERROR_CODES = frozenset({32, 64, 89, 215})
_VERIFICATION_ERROR_CODES = frozenset({326})
_RATE_LIMIT_ERROR_CODES = frozenset({88})
_MAX_VERIFICATION_RETRIES = 5

_CHALLENGE_KEYWORDS = (
    "arkose", "captcha", "cf-challenge", "cf-turnstile", "challenge-platform",
    "cloudflare", "just a moment", "attention required", "verify you are human",
    "account/access", "temporarily locked", "unlock your account",
)
_SET_COOKIE_CT0_RE = re.compile(r"^\s*ct0=([^;]*)", re.IGNORECASE)
_BEARER_SCRUB_RE = re.compile(r"Bearer\s+[A-Za-z0-9%._-]+", re.IGNORECASE)
_SECRET_KV_SCRUB_RE = re.compile(r"(auth_token|ct0|cookie)\s*[:=]\s*[^\s;,\"']+", re.IGNORECASE)

_USER_BY_SCREEN_NAME_FEATURES: dict[str, bool] = {
    "hidden_profile_subscriptions_enabled": True,
    "profile_label_improvements_pcf_label_in_post_enabled": True,
    "responsive_web_profile_redirect_enabled": False,
    "rweb_tipjar_consumption_enabled": True,
    "verified_phone_label_enabled": False,
    "subscriptions_verification_info_is_identity_verified_enabled": True,
    "subscriptions_verification_info_verified_since_enabled": True,
    "highlights_tweets_tab_ui_enabled": True,
    "responsive_web_twitter_article_notes_tab_enabled": True,
    "subscriptions_feature_can_gift_premium": True,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "responsive_web_graphql_timeline_navigation_enabled": True,
}
_USER_BY_SCREEN_NAME_FIELD_TOGGLES: dict[str, bool] = {"withAuxiliaryUserLabels": True}

_TIMELINE_FEATURES: dict[str, bool] = {
    "rweb_video_screen_enabled": False,
    "profile_label_improvements_pcf_label_in_post_enabled": True,
    "responsive_web_profile_redirect_enabled": False,
    "rweb_tipjar_consumption_enabled": True,
    "verified_phone_label_enabled": False,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "responsive_web_graphql_timeline_navigation_enabled": True,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "premium_content_api_read_enabled": False,
    "communities_web_enable_tweet_community_results_fetch": True,
    "c9s_tweet_anatomy_moderator_badge_enabled": True,
    "responsive_web_grok_analyze_button_fetch_trends_enabled": False,
    "responsive_web_grok_analyze_post_followups_enabled": False,
    "responsive_web_jetfuel_frame": False,
    "responsive_web_grok_share_attachment_enabled": True,
    "articles_preview_enabled": True,
    "responsive_web_edit_tweet_api_enabled": True,
    "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
    "view_counts_everywhere_api_enabled": True,
    "longform_notetweets_consumption_enabled": True,
    "responsive_web_twitter_article_tweet_consumption_enabled": True,
    "tweet_awards_web_tipping_enabled": False,
    "responsive_web_grok_show_grok_translated_post": False,
    "responsive_web_grok_analysis_button_from_backend": False,
    "creator_subscriptions_quote_tweet_preview_enabled": False,
    "freedom_of_speech_not_reach_fetch_enabled": True,
    "standardized_nudges_misinfo": True,
    "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
    "longform_notetweets_rich_text_read_enabled": True,
    "longform_notetweets_inline_media_enabled": True,
    "responsive_web_grok_image_annotation_enabled": True,
    "responsive_web_enhance_cards_enabled": False,
}
_TIMELINE_FIELD_TOGGLES: dict[str, bool] = {"withArticlePlainText": False}


class TwitterAuthError(RuntimeError):
    """Twitter / X 纯登录态或鉴权失效异常（HTTP 401 / GraphQL 32, 64, 89, 215）。"""


class TwitterRateLimitError(RuntimeError):
    """Twitter / X 触发速率限制异常（HTTP 429）。"""

    def __init__(self, message: str, *, wait_sec: float = 60.0, headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.wait_sec = max(1.0, float(wait_sec))
        self.headers: dict[str, str] = dict(headers or {})


class TwitterVerificationRequiredError(RuntimeError):
    """Twitter / X 触发人工验证挑战且无法自动等待恢复时抛出。"""

    def __init__(self, url: str, reason: str, message: str) -> None:
        super().__init__(message)
        self.url = str(url or "").strip()
        self.reason = str(reason or "").strip()
        self.message = str(message or "").strip()


def _sanitize_text(text: str, *, cookie_map: dict[str, str] | None = None) -> str:
    """脱敏错误文本，确保 Cookie、auth_token、ct0 与 Bearer 永不外泄。"""
    out = _BEARER_SCRUB_RE.sub("Bearer [REDACTED]", str(text or ""))
    out = _SECRET_KV_SCRUB_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", out)
    if cookie_map:
        for secret_key in ("auth_token", "ct0"):
            val = str(cookie_map.get(secret_key) or "").strip()
            if len(val) >= 6:
                out = out.replace(val, "[REDACTED]")
    return out


def _lowercase_headers(headers: Any) -> dict[str, str]:
    try:
        return {str(k).lower(): str(v) for k, v in headers.items()}
    except Exception:
        return {}


def _extract_rotated_ct0(headers: Any) -> str | None:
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


def _parse_graphql_errors(payload: dict[str, Any] | None) -> tuple[set[int], list[str]]:
    raw_errors = payload.get("errors") if isinstance(payload, dict) else None
    if not isinstance(raw_errors, list):
        return set(), []
    codes: set[int] = set()
    messages: list[str] = []
    for err in raw_errors:
        if not isinstance(err, dict):
            continue
        if err.get("code") is not None:
            try:
                codes.add(int(err["code"]))
            except (TypeError, ValueError):
                pass
        msg = str(err.get("message") or "").strip()
        if msg:
            messages.append(msg)
    return codes, messages


def _is_html_body(body_text: str, norm_headers: dict[str, str]) -> bool:
    if "text/html" in norm_headers.get("content-type", "").lower():
        return True
    head = body_text.lstrip()[:256].lower()
    return head.startswith("<!doctype html") or head.startswith("<html")


def _detect_verification_challenge(
    status_code: int,
    norm_headers: dict[str, str],
    body_text: str,
    payload: dict[str, Any] | None,
    fallback_url: str,
) -> tuple[str, str, str] | None:
    """检测 Arkose / Cloudflare / 326 锁定等人机验证拦截（严禁绕过）。"""
    codes, _ = _parse_graphql_errors(payload)
    if codes & _VERIFICATION_ERROR_CODES:
        return (
            "https://x.com/account/access",
            "account_locked_326",
            "X 账号触发安全验证或暂时锁定 (code 326)，请在浏览器打开验证页面完成后点击继续",
        )
    lower_body = body_text[:4096].lower()
    cf_mitigated = norm_headers.get("cf-mitigated", "").strip().lower()
    has_kw = any(kw in lower_body for kw in _CHALLENGE_KEYWORDS)
    if status_code == 403 and (cf_mitigated or has_kw):
        is_cf = bool(cf_mitigated) or any(k in lower_body for k in ("cloudflare", "cf-turnstile", "cf-challenge"))
        if is_cf:
            return (
                fallback_url or "https://x.com/account/access",
                "cloudflare_challenge",
                "X 接口触发 Cloudflare 人机验证，请在浏览器完成验证或重新同步 Cookies 后点击继续",
            )
        target = "https://x.com/account/access" if ("arkose" in lower_body or "account/access" in lower_body) else (fallback_url or "https://x.com/account/access")
        return (target, "human_verification_required", "X 接口触发人机验证拦截，请在浏览器完成验证或重新同步 Cookies 后点击继续")
    if _is_html_body(body_text, norm_headers) and (status_code in (403, 503) or has_kw):
        target = "https://x.com/account/access" if ("account/access" in lower_body or "arkose" in lower_body) else (fallback_url or "https://x.com/account/access")
        return (target, "html_challenge", "X 返回了人机验证页面，请在浏览器完成验证或重新同步 Cookies 后点击继续")
    return None


def _compute_429_wait_sec(norm_headers: dict[str, str], default_sec: float = 60.0) -> float:
    rst_raw = norm_headers.get("x-rate-limit-reset")
    if rst_raw:
        try:
            wait = float(rst_raw) - time.time() + 3.0
            if wait > 0:
                return min(900.0, max(5.0, wait))
        except ValueError:
            pass
    return default_sec


def _extract_user_result(payload: dict[str, Any] | None) -> dict[str, Any]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return {}
    for key in ("user", "user_result_by_rest_id", "user_result_by_screen_name", "user_results"):
        node = data.get(key)
        if isinstance(node, dict) and isinstance(node.get("result"), dict):
            return node["result"]
    return {}


class TwitterApiClient:
    """基于 httpx 的 Twitter / X GraphQL 异步客户端，支持配额平滑、ct0 轮换与人工验证暂停。"""

    def __init__(
        self,
        cookie_str: str = "",
        *,
        proxy: str | None = None,
        use_system_proxy: bool = True,
        timeout: float = 25.0,
        quota_tracker: TwitterQuotaTracker | None = None,
        switch_pacer: ArtistSwitchPacer | None = None,
        http_client: httpx.AsyncClient | None = None,
        resume_event: asyncio.Event | None = None,
        stop_event: asyncio.Event | None = None,
        cookie_reloader: Callable[[], str] | None = None,
        query_id_refresher: Callable[[httpx.AsyncClient, str], Any] | None = None,
        emit_fn: Callable[[str, dict[str, Any]], None] | None = None,
        query_ids: dict[str, str] | None = None,
    ) -> None:
        self._proxy = str(proxy).strip() if proxy else None
        self._use_system_proxy = bool(use_system_proxy)
        self._timeout = float(timeout)
        self.quota_tracker = quota_tracker or TwitterQuotaTracker()
        self.switch_pacer = switch_pacer or ArtistSwitchPacer(self.quota_tracker)
        self._http_client = http_client
        self._owns_client = http_client is None
        self.resume_event = resume_event
        self.stop_event = stop_event
        self._cookie_reloader = cookie_reloader
        self._query_id_refresher = query_id_refresher
        self._emit_fn = emit_fn
        self._query_ids: dict[str, str] | None = dict(query_ids) if query_ids is not None else None
        self._cookie_map: dict[str, str] = {}
        self._ct0: str = ""
        self.update_cookies(cookie_str)

    @property
    def ct0(self) -> str:
        return self._ct0

    @property
    def has_valid_auth(self) -> bool:
        return bool(self._cookie_map.get("auth_token") and self._ct0)

    def update_cookies(self, cookie_str: str) -> None:
        parsed = parse_cookie_string(str(cookie_str or "").strip())
        self._cookie_map = {k.strip(): v.strip() for k, v in parsed.items() if k.strip()}
        self._ct0 = self._cookie_map.get("ct0", "").strip()

    def _build_cookie_header(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self._cookie_map.items() if v)

    def _build_headers(self, *, referer: str = "https://x.com/") -> dict[str, str]:
        return {
            "User-Agent": _DEFAULT_UA,
            "Authorization": f"Bearer {_X_PUBLIC_BEARER}",
            "x-csrf-token": self._ct0,
            "x-twitter-auth-type": "OAuth2Session",
            "x-twitter-active-user": "yes",
            "x-twitter-client-language": "en",
            "Accept": "application/json",
            "Referer": referer or "https://x.com/",
            "Cookie": self._build_cookie_header(),
        }

    def _get_query_id(self, operation: str) -> str:
        if self._query_ids is not None and operation in self._query_ids:
            return self._query_ids[operation]
        return _X_QUERY_IDS[operation]

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            kwargs: dict[str, Any] = {
                "timeout": self._timeout,
                "follow_redirects": True,
                **build_httpx_proxy_kwargs(self._proxy, self._use_system_proxy),
            }
            self._http_client = httpx.AsyncClient(**kwargs)
            self._owns_client = True
        return self._http_client

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._emit_fn is not None:
            try:
                self._emit_fn(event_type, payload)
            except Exception:
                pass

    def _capture_rotated_ct0(self, headers: Any) -> None:
        new_ct0 = _extract_rotated_ct0(headers)
        if new_ct0 and new_ct0 != self._ct0:
            self._cookie_map["ct0"] = new_ct0
            self._ct0 = new_ct0

    async def _wait_for_resume(self) -> bool:
        assert self.resume_event is not None
        if self.stop_event is None:
            await self.resume_event.wait()
            return True
        if self.stop_event.is_set():
            return False
        r_task = asyncio.create_task(self.resume_event.wait())
        s_task = asyncio.create_task(self.stop_event.wait())
        try:
            done, pending = await asyncio.wait({r_task, s_task}, return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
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
            raise TwitterVerificationRequiredError(ch_url, ch_reason, ch_msg)
        if retries >= _MAX_VERIFICATION_RETRIES:
            raise TwitterVerificationRequiredError(ch_url, ch_reason, f"{ch_msg}（已达重试上限 {_MAX_VERIFICATION_RETRIES} 次）")
        self.resume_event.clear()
        self._emit("verification_required", {"url": ch_url, "reason": ch_reason, "message": ch_msg, "supports_cookie_sync": True})
        if not await self._wait_for_resume():
            raise asyncio.CancelledError("收到停止指令，已取消人工验证等待")
        if self._cookie_reloader is not None:
            reloaded = self._cookie_reloader()
            if isinstance(reloaded, str) and reloaded.strip():
                self.update_cookies(reloaded)

    async def _request_graphql(
        self,
        operation: str,
        *,
        variables: dict[str, Any],
        features: dict[str, bool],
        field_toggles: dict[str, bool] | None = None,
        referer: str = "https://x.com/",
        fallback_url: str = "",
    ) -> tuple[dict[str, Any], dict[str, str]]:
        client = self._ensure_client()
        refreshed_qid = False
        verify_retries = 0
        while True:
            if self.stop_event is not None and self.stop_event.is_set():
                raise asyncio.CancelledError("收到停止指令")
            url = f"https://x.com/i/api/graphql/{self._get_query_id(operation)}/{operation}"
            params: dict[str, str] = {
                "variables": json.dumps(variables, separators=(",", ":")),
                "features": json.dumps(features, separators=(",", ":")),
            }
            if field_toggles is not None:
                params["fieldToggles"] = json.dumps(field_toggles, separators=(",", ":"))
            resp = await client.get(url, params=params, headers=self._build_headers(referer=referer))
            norm_headers = _lowercase_headers(resp.headers)
            self._capture_rotated_ct0(resp.headers)
            self.quota_tracker.record_rate_limit(url, norm_headers, resp.status_code)
            if resp.status_code == 404 and not refreshed_qid:
                refreshed_qid = True
                if await (self._query_id_refresher or _refresh_x_query_ids)(client, self._build_cookie_header()):
                    continue
            body_text = resp.text or ""
            payload: dict[str, Any] | None = None
            if body_text.lstrip().startswith(("{", "[")):
                try:
                    parsed_json = json.loads(body_text)
                    payload = parsed_json if isinstance(parsed_json, dict) else None
                except ValueError:
                    payload = None
            challenge = _detect_verification_challenge(resp.status_code, norm_headers, body_text, payload, fallback_url or referer)
            if challenge is not None:
                await self._handle_verification_pause(*challenge, verify_retries)
                verify_retries += 1
                continue
            if resp.status_code == 401:
                raise TwitterAuthError("Twitter 接口鉴权失败 (HTTP 401)，请重新同步或粘贴 Cookies")
            if resp.status_code == 429:
                raise TwitterRateLimitError(f"Twitter {operation} 触发频率限制 (HTTP 429)", wait_sec=_compute_429_wait_sec(norm_headers), headers=norm_headers)
            codes, err_msgs = _parse_graphql_errors(payload)
            if codes & _AUTH_ERROR_CODES:
                safe = _sanitize_text("; ".join(err_msgs), cookie_map=self._cookie_map)
                raise TwitterAuthError(f"Twitter 登录态已失效 (code {sorted(codes & _AUTH_ERROR_CODES)}){f': {safe}' if safe else ''}，请重新同步 Cookies")
            if resp.status_code != 200:
                safe = _sanitize_text(err_msgs[0] if err_msgs else "", cookie_map=self._cookie_map)
                raise RuntimeError(f"Twitter {operation} 请求失败 (HTTP {resp.status_code}){f': {safe}' if safe else ''}")
            if codes & _RATE_LIMIT_ERROR_CODES:
                self.quota_tracker.record_rate_limit(url, norm_headers, 429)
            return payload if payload is not None else {}, norm_headers

    async def fetch_user_by_screen_name(self, screen_name: str) -> dict[str, Any]:
        clean = str(screen_name or "").strip().lstrip("@")
        if not clean:
            return {}
        profile_url = f"https://x.com/{clean}"
        payload, _ = await self._request_graphql(
            "UserByScreenName",
            variables={"screen_name": clean, "withSafetyModeUserFields": True},
            features=_USER_BY_SCREEN_NAME_FEATURES,
            field_toggles=_USER_BY_SCREEN_NAME_FIELD_TOGGLES,
            referer=profile_url,
            fallback_url=profile_url,
        )
        return _extract_user_result(payload)

    async def _fetch_timeline(self, operation: str, user_id: str, cursor: str | None, count: int) -> tuple[dict[str, Any], dict[str, str]]:
        variables: dict[str, Any] = {
            "userId": str(user_id).strip(),
            "count": max(1, int(count)),
            "includePromotedContent": False,
            "withClientEventToken": False,
            "withBirdwatchNotes": False,
            "withVoice": True,
            "withV2Timeline": True,
        }
        if cursor:
            variables["cursor"] = str(cursor)
        return await self._request_graphql(operation, variables=variables, features=_TIMELINE_FEATURES, field_toggles=_TIMELINE_FIELD_TOGGLES, referer="https://x.com/", fallback_url="https://x.com/home")

    async def fetch_user_media_page(self, user_id: str, cursor: str | None = None, count: int = 20) -> tuple[dict[str, Any], dict[str, str]]:
        return await self._fetch_timeline("UserMedia", user_id, cursor, count)

    async def fetch_likes_page(self, user_id: str, cursor: str | None = None, count: int = 20) -> tuple[dict[str, Any], dict[str, str]]:
        return await self._fetch_timeline("Likes", user_id, cursor, count)

    async def close(self) -> None:
        if self._owns_client and self._http_client is not None:
            client, self._http_client = self._http_client, None
            await client.aclose()

    async def __aenter__(self) -> "TwitterApiClient":
        self._ensure_client()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()
