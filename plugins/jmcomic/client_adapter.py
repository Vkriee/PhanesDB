"""JMComic 同步客户端异步适配器与错误分级 (plugins/jmcomic/client_adapter.py)。

职责：
1. 将同步阻塞的 `jmcomic`（JmOption / JmApiClient / JmHtmlClient）封装为全异步接口（`asyncio.to_thread`）
2. 强制禁用 jmcomic 默认 stdout 日志，防止污染 `@@EVENT@@` JSON 协议流
3. 支持域名自动探测 + 手动覆盖、代理透传、建连/读流超时分离与重试控制
4. 严格错误分级：区分不可重试错误（认证失败、404/本子下架）与可重试错误（429 退避、超时、5xx）
"""

from __future__ import annotations

import asyncio
import random
import re
import sys
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from jmcomic import JmAlbumDetail, JmFavoritePage, JmPhotoDetail, JmSearchPage

from core.cookie_sync.cdp import parse_cookie_string

from .config import (
    DEFAULT_FAV_DIR_NAME,
    DEFAULT_FAV_FID,
    apply_jmcomic_network_fallback,
    normalize_domain_list,
    redact_secrets,
)

_HTTP_STATUS_RE = re.compile(r"(?:http\s*状态码|status[_\s]*code|http)\s*[=:]?\s*(\d{3})", re.IGNORECASE)
_AUTH_HINTS = (
    "密码",
    "登录失败",
    "登入失敗",
    "登入失败",
    "未登录",
    "未登入",
    "请先登录",
    "avs",
    "invalid username",
    "invalid password",
    "wrong password",
    "unauthorized",
    "login fail",
    "account",
    "帳號",
    "账号",
)
_RATE_LIMIT_HINTS = ("429", "too many requests", "rate limit", "频繁", "頻繁", "限流")
_NOT_FOUND_HINTS = ("404", "not found", "不存在", "已下架", "已删除", "已刪除", "missing album", "missing photo")


class JmClientError(RuntimeError):
    """JMComic 客户端统一异常基类（所有消息均已脱敏）。"""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        status_code: int | None = None,
        is_rate_limit: bool = False,
        is_auth_error: bool = False,
        is_not_found: bool = False,
    ) -> None:
        super().__init__(message)
        self.retryable = bool(retryable)
        self.status_code = status_code
        self.is_rate_limit = bool(is_rate_limit)
        self.is_auth_error = bool(is_auth_error)
        self.is_not_found = bool(is_not_found)


class JmAuthError(JmClientError):
    """账号密码错误或登录态失效（不可重试，快速失败）。"""

    def __init__(self, message: str, *, status_code: int | None = 401) -> None:
        super().__init__(message, retryable=False, status_code=status_code, is_auth_error=True)


class JmNotFoundError(JmClientError):
    """目标本子或章节不存在/已下架（不可重试）。"""

    def __init__(self, message: str, *, status_code: int | None = 404) -> None:
        super().__init__(message, retryable=False, status_code=status_code, is_not_found=True)


class JmRateLimitError(JmClientError):
    """远端返回 429 或触发频率限制（可重试，需指数退避）。"""

    def __init__(self, message: str, *, status_code: int | None = 429) -> None:
        super().__init__(message, retryable=True, status_code=status_code, is_rate_limit=True)


class JmTransientError(JmClientError):
    """瞬时网络超时、5xx 或单节点故障（可重试）。"""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message, retryable=True, status_code=status_code)


def _extract_status_code(exc: BaseException) -> int | None:
    for attr in ("http_code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and 100 <= val <= 599:
            return val
    ctx = getattr(exc, "context", None)
    if isinstance(ctx, dict):
        resp = ctx.get("resp")
        for attr in ("http_code", "status_code"):
            val = getattr(resp, attr, None)
            if isinstance(val, int) and 100 <= val <= 599:
                return val
    m = _HTTP_STATUS_RE.search(str(exc or ""))
    if m:
        try:
            code = int(m.group(1))
            if 100 <= code <= 599:
                return code
        except ValueError:
            pass
    return None


def classify_jm_exception(
    exc: BaseException,
    *,
    cfg: dict[str, Any] | None = None,
    during_login: bool = False,
) -> JmClientError:
    """将底层 jmcomic / 网络异常分类为明确的 JmClientError 子类并脱敏。"""
    if isinstance(exc, JmClientError):
        return exc

    safe_msg = redact_secrets(str(exc or exc.__class__.__name__), cfg)
    low = safe_msg.lower()
    code = _extract_status_code(exc)

    jm_mod = sys.modules.get("jmcomic")
    if jm_mod is not None:
        if isinstance(exc, getattr(jm_mod, "AuthExpiredException", ())):
            return JmAuthError(f"JMComic 登录态已失效: {safe_msg}", status_code=code or 401)
        if isinstance(exc, getattr(jm_mod, "MissingAlbumPhotoException", ())):
            return JmNotFoundError(f"本子或章节不存在: {safe_msg}", status_code=code or 404)

    if code == 429 or any(h in low for h in _RATE_LIMIT_HINTS):
        return JmRateLimitError(f"触发 JMComic 频率限制 (429): {safe_msg}", status_code=429)

    if code == 404 or any(h in low for h in _NOT_FOUND_HINTS):
        return JmNotFoundError(f"目标资源不存在或已下架: {safe_msg}", status_code=404)

    if code in (401, 403) and (during_login or any(h in low for h in _AUTH_HINTS)):
        return JmAuthError(f"JMComic 认证失败: {safe_msg}", status_code=code)

    if during_login and any(h in low for h in _AUTH_HINTS):
        return JmAuthError(f"JMComic 登录失败: {safe_msg}", status_code=code or 401)

    if any(h in low for h in ("登录失败", "登入失敗", "未登录", "未登入", "请先登录", "wrong password", "invalid password")):
        return JmAuthError(f"JMComic 认证失败: {safe_msg}", status_code=code or 401)

    retry_exc = (TimeoutError, OSError)
    if jm_mod is not None:
        retry_exc = (
            getattr(jm_mod, "RequestRetryAllFailException", TimeoutError),
            getattr(jm_mod, "ResponseUnexpectedException", TimeoutError),
            TimeoutError,
            OSError,
        )
    if isinstance(exc, retry_exc):
        return JmTransientError(safe_msg, status_code=code)

    if code is not None and 500 <= code <= 599:
        return JmTransientError(safe_msg, status_code=code)

    return JmTransientError(safe_msg, status_code=code)


PHANES_POSTMAN_KEY = "phanes_curl_cffi"
_POSTMAN_CLS: type[Any] | None = None


def _get_postman_cls() -> type[Any]:
    global _POSTMAN_CLS
    if _POSTMAN_CLS is not None:
        return _POSTMAN_CLS
    from jmcomic.common import CurlCffiPostman

    class PhanesCurlCffiPostman(CurlCffiPostman):
        """兼容 curl_cffi 的 Postman：将 Session 级参数（如 trust_env）路由至 Session.__init__，
        避免透传给 Session.request() 触发 TypeError。"""

        postman_key = PHANES_POSTMAN_KEY

        def _request(self, method: str, url: str, **kwargs: Any) -> Any:
            from curl_cffi import requests as curl_requests

            req_kwargs = self.before_request(kwargs)
            trust_env = req_kwargs.pop("trust_env", True)
            thread = req_kwargs.pop("thread", None)
            curl_options = req_kwargs.pop("curl_options", None)
            debug = req_kwargs.pop("debug", None)

            session_kwargs: dict[str, Any] = {"trust_env": bool(trust_env)}
            if thread is not None:
                session_kwargs["thread"] = thread
            if curl_options is not None:
                session_kwargs["curl_options"] = curl_options
            if debug is not None:
                session_kwargs["debug"] = bool(debug)

            with curl_requests.Session(**session_kwargs) as session:
                return session.request(method=method, url=url, **req_kwargs)

        def get(self, url: str, **kwargs: Any) -> Any:
            return self._request("GET", url, **kwargs)

        def post(self, url: str, **kwargs: Any) -> Any:
            return self._request("POST", url, **kwargs)

    PhanesCurlCffiPostman.__qualname__ = "PhanesCurlCffiPostman"
    _POSTMAN_CLS = PhanesCurlCffiPostman
    return PhanesCurlCffiPostman


def __getattr__(name: str) -> Any:
    if name == "PhanesCurlCffiPostman":
        return _get_postman_cls()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _ensure_postman_registered() -> None:
    from jmcomic.common import Postmans

    postman_cls = _get_postman_cls()
    if Postmans.impl_clazz_dict.get(PHANES_POSTMAN_KEY) is not postman_cls:
        Postmans.register(postman_cls)


def build_jm_option_dict(cfg: dict[str, Any]) -> dict[str, Any]:
    """根据插件配置构建 `JmOption.construct(...)` 所需字典（关闭 stdout 日志、分离建连/读流超时）。"""
    _ensure_postman_registered()
    effective = apply_jmcomic_network_fallback(cfg)
    crawler_cfg = effective.get("crawler") if isinstance(effective.get("crawler"), dict) else {}
    net_cfg = effective.get("network") if isinstance(effective.get("network"), dict) else {}
    auth_cfg = effective.get("auth") if isinstance(effective.get("auth"), dict) else {}

    impl = str(crawler_cfg.get("client_impl") or "api").strip().lower()
    if impl not in ("api", "html"):
        impl = "api"

    api_domains = normalize_domain_list(net_cfg.get("api_domains"))
    html_domains = normalize_domain_list(net_cfg.get("html_domains"))
    domain_cfg: dict[str, list[str]] = {
        "api": api_domains,
        "html": html_domains,
    }

    connect_timeout = max(2.0, float(net_cfg.get("connect_timeout") or 10.0))
    read_timeout = max(5.0, float(net_cfg.get("read_timeout") or 30.0))
    retry_times = max(0, int(3 if net_cfg.get("retry_times") is None else net_cfg.get("retry_times")))

    proxy = str(net_cfg.get("proxy") or "").strip()
    use_system_proxy = bool(True if net_cfg.get("use_system_proxy") is None else net_cfg.get("use_system_proxy"))
    meta_data: dict[str, Any] = {
        "impersonate": "chrome",
        "timeout": (connect_timeout, read_timeout),
    }

    if proxy:
        meta_data["proxies"] = {"http": proxy, "https": proxy}
        meta_data["trust_env"] = False
    elif not use_system_proxy:
        # 显式置 None 覆盖 JmOption.default_dict() 自动注入的系统代理字典
        meta_data["proxies"] = None
        meta_data["trust_env"] = False
    else:
        meta_data["trust_env"] = True

    cookie_str = str(auth_cfg.get("cookies") or "").strip()
    parsed_cookies = parse_cookie_string(cookie_str) if cookie_str else {}
    if parsed_cookies:
        meta_data["cookies"] = parsed_cookies

    auth_dict: dict[str, Any] = {}
    username = str(auth_cfg.get("username") or "").strip()
    if username:
        auth_dict["username"] = username
    if parsed_cookies:
        auth_dict["cookies"] = parsed_cookies

    return {
        "log": False,
        "auth": auth_dict,
        "client": {
            "impl": impl,
            "domain": domain_cfg,
            "retry_times": retry_times,
            "postman": {
                "type": PHANES_POSTMAN_KEY,
                "meta_data": meta_data,
            },
        },
    }


async def _cancellable_sleep(seconds: float, stop_event: asyncio.Event | None = None) -> None:
    if seconds <= 0:
        return
    if stop_event is None:
        await asyncio.sleep(seconds)
        return
    if stop_event.is_set():
        raise asyncio.CancelledError("收到 STOP 信号")
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        raise asyncio.CancelledError("收到 STOP 信号")
    except asyncio.TimeoutError:
        return


class JmClientAdapter:
    """JMComic 异步客户端适配器：封装鉴权、收藏夹同步、元数据读取与原图字节拉取。"""

    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        client: Any = None,
        client_factory: Callable[[dict[str, Any]], Any] | None = None,
        stop_event: asyncio.Event | None = None,
        max_app_retries: int | None = None,
        rate_limit_base_delay: float = 2.0,
        transient_base_delay: float = 1.0,
    ) -> None:
        self.cfg: dict[str, Any] = apply_jmcomic_network_fallback(cfg)
        self._client: Any = client
        self._html_client: Any = None
        self._client_factory = client_factory
        self._has_injected_client: bool = client is not None or client_factory is not None
        self._stop_event = stop_event
        self._login_lock = asyncio.Lock()
        self._logged_in: bool = False
        self._account_name: str = ""
        self._account_uid: str = ""

        crawler_cfg = self.cfg.get("crawler") if isinstance(self.cfg.get("crawler"), dict) else {}
        net_cfg = self.cfg.get("network") if isinstance(self.cfg.get("network"), dict) else {}
        self.impl: str = str(crawler_cfg.get("client_impl") or "api").strip().lower()
        if self.impl not in ("api", "html"):
            self.impl = "api"
        self.api_delay_min: float = max(0.0, float(crawler_cfg.get("api_delay_min") or 0.0))
        self.api_delay_max: float = max(self.api_delay_min, float(crawler_cfg.get("api_delay_max") or 0.0))
        if max_app_retries is not None:
            self.max_app_retries = max(0, int(max_app_retries))
        else:
            self.max_app_retries = max(0, min(5, int(net_cfg.get("retry_times") or 3)))
        self.rate_limit_base_delay = max(0.01, float(rate_limit_base_delay))
        self.transient_base_delay = max(0.01, float(transient_base_delay))

    @property
    def account_name(self) -> str:
        return self._account_name

    @property
    def account_uid(self) -> str:
        return self._account_uid

    def has_credentials(self) -> bool:
        auth = self.cfg.get("auth") if isinstance(self.cfg.get("auth"), dict) else {}
        username = str(auth.get("username") or "").strip()
        password = str(auth.get("password") or "").strip()
        cookies = str(auth.get("cookies") or "").strip()
        return bool((username and password) or cookies)

    def _ensure_client_sync(self) -> Any:
        if self._client is not None:
            return self._client
        if self._client_factory is not None:
            self._client = self._client_factory(self.cfg)
            return self._client
        import jmcomic
        from jmcomic import JmOption

        jmcomic.disable_jm_log()
        opt_dict = build_jm_option_dict(self.cfg)
        option = JmOption.construct(opt_dict)
        self._client = option.new_jm_client()
        return self._client

    async def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
        return await asyncio.to_thread(self._ensure_client_sync)

    def _ensure_html_client_sync(self) -> Any:
        if self._html_client is not None:
            return self._html_client
        if self._has_injected_client:
            return None
        import jmcomic
        from jmcomic import JmOption

        jmcomic.disable_jm_log()
        opt_dict = build_jm_option_dict(self.cfg)
        opt_dict["client"]["impl"] = "html"
        opt_dict["client"]["retry_times"] = min(1, int(opt_dict["client"].get("retry_times") or 0))
        option = JmOption.construct(opt_dict)
        self._html_client = option.new_jm_client()
        return self._html_client

    async def _ensure_html_client(self) -> Any:
        if self._html_client is not None:
            return self._html_client
        return await asyncio.to_thread(self._ensure_html_client_sync)

    async def pace_api(self) -> None:
        if self.api_delay_max <= 0:
            return
        delay = random.uniform(self.api_delay_min, self.api_delay_max)
        await _cancellable_sleep(delay, self._stop_event)

    async def _call_with_retry(
        self,
        fn: Callable[[], Any],
        *,
        during_login: bool = False,
        max_retries: int | None = None,
    ) -> Any:
        retries = self.max_app_retries if max_retries is None else max(0, int(max_retries))
        last_err: JmClientError | None = None

        for attempt in range(retries + 1):
            if self._stop_event is not None and self._stop_event.is_set():
                raise asyncio.CancelledError("收到 STOP 信号")
            try:
                return await asyncio.to_thread(fn)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                err = classify_jm_exception(exc, cfg=self.cfg, during_login=during_login)
                last_err = err
                if not err.retryable or attempt >= retries:
                    raise err from exc

                if err.is_rate_limit:
                    backoff = self.rate_limit_base_delay * (2 ** attempt) + random.uniform(0.0, 0.5)
                else:
                    backoff = self.transient_base_delay * (2 ** attempt) + random.uniform(0.0, 0.3)
                backoff = min(backoff, 30.0)
                await _cancellable_sleep(backoff, self._stop_event)

        if last_err is not None:
            raise last_err
        raise JmTransientError("JMComic 请求失败")

    async def ensure_logged_in(self, *, force: bool = False) -> dict[str, Any]:
        """确保客户端已登录：优先账号密码登录，留空密码时允许复用 AVS Cookie。"""
        async with self._login_lock:
            if self._logged_in and not force:
                return {
                    "logged_in": True,
                    "username": self._account_name,
                    "uid": self._account_uid,
                }

            auth = self.cfg.get("auth") if isinstance(self.cfg.get("auth"), dict) else {}
            username = str(auth.get("username") or "").strip()
            password = str(auth.get("password") or "").strip()
            cookie_str = str(auth.get("cookies") or "").strip()
            parsed_cookies = parse_cookie_string(cookie_str) if cookie_str else {}

            client = await self._ensure_client()

            if username and password:
                resp = await self._call_with_retry(
                    lambda: client.login(username, password),
                    during_login=True,
                )
                uid = ""
                uname = username
                res_data = getattr(resp, "res_data", None)
                if isinstance(res_data, dict):
                    uid = str(res_data.get("uid") or "").strip()
                    uname = str(res_data.get("username") or username).strip() or username
                elif hasattr(client, "_user_id") and getattr(client, "_user_id", None):
                    uid = str(getattr(client, "_user_id")).strip()
                self._account_name = uname
                self._account_uid = uid
                self._logged_in = True
                return {"logged_in": True, "username": uname, "uid": uid}

            if parsed_cookies.get("AVS"):
                self._account_name = username or "Cookie 会话"
                self._account_uid = ""
                self._logged_in = True
                return {"logged_in": True, "username": self._account_name, "uid": ""}

            raise JmAuthError("未配置 JMComic 账号密码或有效 AVS Cookie")

    async def get_favorite_page(
        self,
        *,
        folder_id: str = DEFAULT_FAV_FID,
        page: int = 1,
    ) -> JmFavoritePage:
        client = await self._ensure_client()
        fid = str(folder_id or DEFAULT_FAV_FID).strip() or DEFAULT_FAV_FID
        pnum = max(1, int(page))
        auth = self.cfg.get("auth") if isinstance(self.cfg.get("auth"), dict) else {}
        username = self._account_name or str(auth.get("username") or "").strip()

        def _fetch() -> JmFavoritePage:
            return client.favorite_folder(page=pnum, folder_id=fid, username=username)

        return await self._call_with_retry(_fetch)

    async def list_favorite_folders(self, *, fetch_custom_totals: bool = True) -> list[dict[str, Any]]:
        """拉取账号全部分组列表（包含默认收藏夹 FID='0' 与全部自定义分组）。"""
        await self.ensure_logged_in()
        root_page = await self.get_favorite_page(folder_id=DEFAULT_FAV_FID, page=1)
        root_total = int(getattr(root_page, "total", 0) or 0)

        collects: list[dict[str, Any]] = [
            {
                "id": DEFAULT_FAV_FID,
                "name": DEFAULT_FAV_DIR_NAME,
                "total_number": root_total,
                "cover_url": "",
            }
        ]
        seen: set[str] = {DEFAULT_FAV_FID}

        raw_folders = getattr(root_page, "folder_list", None) or []
        custom_entries: list[tuple[str, str]] = []
        for item in raw_folders:
            if not isinstance(item, dict):
                continue
            fid = str(item.get("FID") or item.get("fid") or item.get("id") or "").strip()
            fname = str(item.get("name") or "").strip() or f"收藏夹_{fid}"
            if not fid or fid in seen:
                continue
            seen.add(fid)
            custom_entries.append((fid, fname))

        should_probe_totals = fetch_custom_totals and len(custom_entries) <= 15
        for fid, fname in custom_entries:
            total_num = 0
            if should_probe_totals:
                try:
                    sub_page = await self.get_favorite_page(folder_id=fid, page=1)
                    total_num = int(getattr(sub_page, "total", 0) or 0)
                except Exception:
                    total_num = 0
            collects.append(
                {
                    "id": fid,
                    "name": fname,
                    "total_number": total_num,
                    "cover_url": "",
                }
            )

        return collects

    async def get_album_detail(self, album_id: str) -> JmAlbumDetail:
        client = await self._ensure_client()
        aid = str(album_id).strip()
        return await self._call_with_retry(lambda: client.get_album_detail(aid))

    async def search_author(
        self,
        author_query: str,
        *,
        page: int = 1,
        order_by: str = "mr",
    ) -> JmSearchPage:
        """按作者名检索 JMComic 作品分页（免登录可用，支持 API/HTML 双端）。"""
        client = await self._ensure_client()
        query = str(author_query or "").strip()
        pnum = max(1, int(page))
        order = str(order_by or "mr").strip() or "mr"

        def _search() -> JmSearchPage:
            try:
                return client.search_author(query, page=pnum, order_by=order)
            except TypeError:
                return client.search_author(query, page=pnum)

        return await self._call_with_retry(_search)

    async def search_author_html(
        self,
        author_query: str,
        *,
        page: int = 1,
        order_by: str = "mr",
    ) -> JmSearchPage | None:
        """通过 HTML 网页端按作者名整页检索作品（用于 API 模式下低请求量批量补齐 tags）。"""
        if self.impl == "html":
            return await self.search_author(author_query, page=page, order_by=order_by)
        html_client = await self._ensure_html_client()
        if html_client is None:
            return None
        query = str(author_query or "").strip()
        pnum = max(1, int(page))
        order = str(order_by or "mr").strip() or "mr"

        def _search() -> JmSearchPage:
            try:
                return html_client.search_author(query, page=pnum, order_by=order)
            except TypeError:
                return html_client.search_author(query, page=pnum)

        return await self._call_with_retry(_search, max_retries=1)

    async def get_photo_detail(
        self,
        photo_id: str,
        *,
        fetch_album: bool = False,
        fetch_scramble_id: bool = True,
    ) -> JmPhotoDetail:
        client = await self._ensure_client()
        pid = str(photo_id).strip()
        return await self._call_with_retry(
            lambda: client.get_photo_detail(
                pid,
                fetch_album=fetch_album,
                fetch_scramble_id=fetch_scramble_id,
            )
        )

    async def download_image_bytes(self, image_url: str) -> bytes:
        """拉取单张原图原始字节（校验 HTTP 200 与非空响应；429/5xx/超时可重试）。"""
        client = await self._ensure_client()
        url = str(image_url or "").strip()
        if not url:
            raise JmNotFoundError("图片下载 URL 为空")

        def _fetch_img() -> bytes:
            resp = client.get_jm_image(url)
            http_code = getattr(resp, "http_code", None)
            if http_code is None:
                http_code = getattr(resp, "status_code", 200)
            code_int = int(http_code or 0)
            if code_int == 429:
                raise JmRateLimitError(f"图片 CDN 限流 (429): {url}", status_code=429)
            if code_int == 404:
                raise JmNotFoundError(f"图片不存在 (404): {url}", status_code=404)
            if code_int != 200:
                raise JmTransientError(f"图片下载返回异常 HTTP {code_int}", status_code=code_int)

            content = getattr(resp, "content", b"")
            if not isinstance(content, (bytes, bytearray)) or len(content) == 0:
                raise JmTransientError("图片响应内容为空 (0 bytes)", status_code=code_int)
            return bytes(content)

        return await self._call_with_retry(_fetch_img)

    async def delete_favorite_album(self, album_id: str, *, folder_id: str = DEFAULT_FAV_FID) -> Any:
        await self.ensure_logged_in()
        client = await self._ensure_client()
        aid = str(album_id).strip()
        fid = str(folder_id or DEFAULT_FAV_FID).strip() or DEFAULT_FAV_FID

        def _do_del() -> Any:
            try:
                return client.delete_favorite_album(aid, folder_id=fid)
            except TypeError:
                return client.delete_favorite_album(aid)

        return await self._call_with_retry(_do_del, max_retries=1)

    async def move_favorite_album(self, album_id: str, *, folder_id: str) -> Any:
        await self.ensure_logged_in()
        client = await self._ensure_client()
        aid = str(album_id).strip()
        fid = str(folder_id or "").strip()
        if not fid or fid == DEFAULT_FAV_FID:
            raise JmClientError("JMComic 服务端不支持直接移动到「全部收藏」，请选择自定义收藏夹分组")
        username = self._account_name or str((self._cfg.get("auth") or {}).get("username") or "").strip()

        def _do_move() -> Any:
            try:
                return client.move_favorite_album(aid, fid, username=username)
            except TypeError:
                return client.move_favorite_album(aid, fid)

        return await self._call_with_retry(_do_move, max_retries=1)

    async def add_and_move_favorite_album(self, album_id: str, *, folder_id: str) -> Any:
        """将未关联在线收藏夹的本子加入账号收藏并移入目标自定义收藏夹（两步拆解保证幂等可重试）。"""
        await self.ensure_logged_in()
        client = await self._ensure_client()
        aid = str(album_id).strip()
        fid = str(folder_id or "").strip()
        if not fid or fid == DEFAULT_FAV_FID:
            raise JmClientError("JMComic 服务端不支持直接移动到「全部收藏」，请选择自定义收藏夹分组")

        def _do_add() -> Any:
            try:
                return client.add_favorite_album(aid, folder_id=DEFAULT_FAV_FID)
            except TypeError:
                return client.add_favorite_album(aid)

        try:
            # 移动端 /favorite 为非幂等 Toggle 写接口，强制 max_retries=0 禁止超时重发二次翻转
            await self._call_with_retry(_do_add, max_retries=0)
        except JmClientError as exc:
            if not _is_already_favorited_error(exc):
                raise

        return await self.move_favorite_album(aid, folder_id=fid)


def _is_already_favorited_error(exc: Exception) -> bool:
    """识别远端已收藏导致的预期回滚或重复提示；若自动回滚本身失败则严禁吞错。"""
    msg = str(exc or "")
    if "自动回滚失败" in msg:
        return False
    low = msg.lower()
    if "期望 [add]" in msg and "实际为 [remove]" in msg:
        return True
    return any(
        hint in low
        for hint in (
            "已在收藏",
            "已在最愛",
            "已加入收藏",
            "already in favorite",
            "already favorited",
        )
    )
