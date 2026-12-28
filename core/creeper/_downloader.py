import asyncio
import fnmatch
import os
import random
import time
from typing import Any
from urllib.parse import urlparse

import httpx
from httpx import Headers, Request, Response, Timeout, USE_CLIENT_DEFAULT

from . import settings
from ._log import logger
from ._resume import MAX_RESUME_CONTINUATIONS, ResumeDownloadState
from ._slot import Slot, _RETRYABLE_EXCEPTIONS, _has_h2

_CONNECT_FAILURE_EXCEPTIONS = (httpx.ConnectTimeout, httpx.ConnectError)


class Downloader(httpx.AsyncClient):
    """
    基于 asyncio 和 httpx 的高性能异步下载器：
    - 连接池复用 & 可选 HTTP/2
    - 按域名无轮询并发控制 + 单域名策略覆盖 + 自适应 429 退避
    - 自动指数退避重试
    - 流式原子落盘下载 + 404 后缀回退
    """

    def __init__(
        self,
        *args,
        host_policies: dict[str, dict[str, Any]] | None = None,
        default_headers: dict[str, str] | None = None,
        default_cookies: dict[str, str] | str | None = None,
        connect_retry_times: int | None = None,
        use_system_proxy: bool | None = None,
        **kwargs,
    ):
        has_custom_timeout = "timeout" in kwargs and kwargs.get("timeout") is not None
        kwargs.setdefault(
            "limits",
            httpx.Limits(
                max_connections=getattr(settings, "max_connections", 64),
                max_keepalive_connections=getattr(settings, "max_keepalive_connections", 32),
                keepalive_expiry=30.0,
            ),
        )
        kwargs.setdefault(
            "timeout",
            Timeout(
                connect=settings.connect_timeout,
                read=settings.read_timeout,
                write=settings.write_timeout,
                pool=settings.pool_timeout,
            ),
        )
        if "proxy" not in kwargs and getattr(settings, "proxy", None):
            kwargs["proxy"] = settings.proxy
        if kwargs.get("proxy"):
            kwargs.setdefault("trust_env", False)
        else:
            effective_use_sys = (
                bool(getattr(settings, "use_system_proxy", True))
                if use_system_proxy is None
                else bool(use_system_proxy)
            )
            kwargs.setdefault("trust_env", effective_use_sys)
        kwargs.setdefault("http2", _has_h2())
        kwargs.setdefault("follow_redirects", True)

        instance_headers: dict[str, str] = {
            str(k).lower(): str(v) for k, v in (default_headers or {}).items()
        }
        if isinstance(default_cookies, str) and default_cookies.strip():
            instance_headers.setdefault("cookie", default_cookies.strip())
        elif isinstance(default_cookies, dict) and default_cookies:
            cookie_str = "; ".join(f"{k}={v}" for k, v in default_cookies.items() if k)
            if cookie_str:
                instance_headers.setdefault("cookie", cookie_str)

        merged_headers: dict[str, str] = {
            str(k).lower(): str(v) for k, v in getattr(settings, "default_headers", {}).items()
        }
        merged_headers.update(instance_headers)
        if kwargs.get("headers") is not None:
            for k, v in Headers(kwargs["headers"]).items():
                merged_headers[str(k).lower()] = str(v)
        kwargs["headers"] = merged_headers

        super().__init__(*args, **kwargs)
        self._has_custom_timeout: bool = has_custom_timeout
        self._connect_retry_times: int | None = (
            max(0, int(connect_retry_times)) if connect_retry_times is not None else None
        )
        self.concurrency: int = 0
        self._slots: dict[str, Slot] = {}
        self._last_gc: float = time.monotonic()
        self._host_policies: dict[str, dict[str, Any]] = dict(host_policies or {})
        self._instance_headers: dict[str, str] = instance_headers

    def _match_host_policy(self, hostname: str) -> dict[str, Any]:
        if not self._host_policies:
            return {}
        low = (hostname or "").lower()
        if low in self._host_policies:
            return self._host_policies[low]
        for pattern, pol in self._host_policies.items():
            pat = pattern.lower()
            if pat != "__default__" and fnmatch.fnmatch(low, pat):
                return pol
        return self._host_policies.get("__default__", {})

    def _get_slot(self, hostname: str) -> Slot:
        key = hostname or "__default__"
        slot = self._slots.get(key)
        if slot is None:
            pol = self._match_host_policy(key)
            slot = Slot(
                key,
                concurrency_override=pol.get("concurrency"),
                delay_override=pol.get("delay"),
                delay_range=pol.get("delay_range"),
            )
            self._slots[key] = slot
        # 定期清理长时间空闲的 Slot，避免每次请求遍历
        now = time.monotonic()
        if now - self._last_gc > 30.0:
            self._last_gc = now
            for host, s in list(self._slots.items()):
                if host != key and s.is_idle():
                    self._slots.pop(host, None)
        return slot

    def _sync_timeout(self) -> Timeout:
        if self._has_custom_timeout:
            return self._timeout
        if not (
            self._timeout.connect == settings.connect_timeout
            and self._timeout.read == settings.read_timeout
            and self._timeout.write == settings.write_timeout
            and self._timeout.pool == settings.pool_timeout
        ):
            self._timeout = Timeout(
                connect=settings.connect_timeout,
                read=settings.read_timeout,
                write=settings.write_timeout,
                pool=settings.pool_timeout,
            )
        return self._timeout

    @property
    def timeout(self) -> Timeout:
        return self._sync_timeout()

    @timeout.setter
    def timeout(self, value) -> None:
        self._timeout = Timeout(value)
        self._has_custom_timeout = True

    def _apply_default_headers(self, request: Request) -> None:
        for source in (self._instance_headers, getattr(settings, "default_headers", {})):
            for k, v in source.items():
                kl = str(k).lower()
                if kl not in request.headers:
                    request.headers[k] = v
                elif kl == "user-agent" and str(request.headers.get("user-agent", "")).lower().startswith("python-httpx/"):
                    request.headers[k] = v

    @staticmethod
    def _calc_retry_wait(attempt: int, response: Response | None = None) -> float:
        if response is not None and response.status_code == 429:
            retry_after = response.headers.get("retry-after")
            if retry_after:
                try:
                    return max(0.5, min(float(retry_after), 120.0))
                except ValueError:
                    pass
        base = getattr(settings, "retry_backoff", 1.0)
        return base * (2 ** attempt) * random.uniform(0.8, 1.2)

    async def send(
        self,
        request: Request,
        *,
        stream: bool = False,
        auth=USE_CLIENT_DEFAULT,
        follow_redirects=USE_CLIENT_DEFAULT,
    ) -> Response:
        self._apply_default_headers(request)
        self._sync_timeout()
        parsed = urlparse(str(request.url))
        slot = self._get_slot(parsed.hostname or "")

        max_retries = max(0, int(getattr(settings, "retry_times", 0) or 0))
        retry_codes = set(getattr(settings, "retry_status_codes", [429, 500, 502, 503, 504]))

        self.concurrency += 1
        try:
            for attempt in range(max_retries + 1):
                try:
                    async with slot.acquire():
                        lease_id = await slot.wait_for_turn()
                        try:
                            response = await super().send(
                                request,
                                stream=stream,
                                auth=auth,
                                follow_redirects=follow_redirects,
                            )
                        finally:
                            if lease_id:
                                await slot.release_remote_lease(lease_id)
                except _RETRYABLE_EXCEPTIONS as ex:
                    if attempt >= max_retries:
                        raise
                    wait = self._calc_retry_wait(attempt)
                    logger.warning(
                        "Downloader",
                        "retry",
                        f"请求异常 <{ex.__class__.__name__}:{ex}>，{wait:.1f}s 后重试 ({attempt + 1}/{max_retries}): {request.url}",
                    )
                    await asyncio.sleep(wait)
                    continue

                if response.status_code in retry_codes and attempt < max_retries:
                    wait = self._calc_retry_wait(attempt, response)
                    if response.status_code == 429:
                        slot.set_backoff(wait)
                    await response.aclose()
                    logger.warning(
                        "Downloader",
                        "retry",
                        f"收到状态码 {response.status_code}，{wait:.1f}s 后重试 ({attempt + 1}/{max_retries}): {request.url}",
                    )
                    await asyncio.sleep(wait)
                    continue

                return response

            raise RuntimeError("Unreachable retry loop exit")
        finally:
            self.concurrency -= 1

    async def download_to_file(
        self,
        request: Request,
        save_path: str,
        *,
        follow_redirects=USE_CLIENT_DEFAULT,
    ) -> tuple[Response, int]:
        """
        流式原子下载到指定路径：
        - 仅在 HTTP 200/206 完整校验后原子替换目标文件，避免将错误页写成损坏媒体文件
        - 支持传输中途断流/超时自动保留 .part 并通过 Range: bytes=N- 断点续传
        """
        self._apply_default_headers(request)
        self._sync_timeout()
        parsed = urlparse(str(request.url))
        slot = self._get_slot(parsed.hostname or "")

        max_retries = max(0, int(getattr(settings, "retry_times", 0) or 0))
        retry_codes = set(getattr(settings, "retry_status_codes", [429, 500, 502, 503, 504]))
        chunk_size = int(getattr(settings, "stream_chunk_size", 262144))
        max_resume_hops = max(max_retries, MAX_RESUME_CONTINUATIONS) if max_retries > 0 else 0

        parent_dir = os.path.dirname(save_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        tmp_path = f"{save_path}.{id(request)}.part"

        state = ResumeDownloadState(request, tmp_path, save_path, chunk_size=chunk_size)
        no_progress_failures = 0
        resume_hops = 0

        self.concurrency += 1
        try:
            while True:
                response: Response | None = None
                retry_wait: float | None = None
                prev_resumed = state.resumed_bytes
                send_request, is_resuming = state.prepare_request()

                try:
                    async with slot.acquire():
                        lease_id = await slot.wait_for_turn()
                        try:
                            response = await super().send(
                                send_request,
                                stream=True,
                                follow_redirects=follow_redirects,
                            )
                        finally:
                            if lease_id:
                                await slot.release_remote_lease(lease_id)
                        try:
                            sc = response.status_code
                            if sc in retry_codes and no_progress_failures < max_retries:
                                retry_wait = self._calc_retry_wait(no_progress_failures, response)
                                no_progress_failures += 1
                                if sc == 429:
                                    slot.set_backoff(retry_wait)
                                logger.warning(
                                    "Downloader",
                                    "retry",
                                    f"收到状态码 {sc}，{retry_wait:.1f}s 后重试 ({no_progress_failures}/{max_retries}): {request.url}",
                                )
                            elif sc == 416 and is_resuming:
                                if state.expected_total is not None and state.resumed_bytes == state.expected_total:
                                    os.replace(tmp_path, save_path)
                                    response.status_code = 200
                                    return response, state.resumed_bytes
                                state.reset()
                                if no_progress_failures < max_retries:
                                    retry_wait = self._calc_retry_wait(no_progress_failures)
                                    no_progress_failures += 1
                                else:
                                    return response, 0
                            elif sc == 206 and is_resuming:
                                written = await state.write_206_response(response)
                                return response, written
                            elif sc != 200:
                                state.reset()
                                return response, 0
                            else:
                                written = await state.write_200_response(response)
                                return response, written
                        finally:
                            if response is not None:
                                await response.aclose()
                except _RETRYABLE_EXCEPTIONS as ex:
                    state.sync_disk_progress()
                    made_progress = state.resume_allowed and state.resumed_bytes > prev_resumed
                    if made_progress and resume_hops < max_resume_hops:
                        resume_hops += 1
                        wait = random.uniform(0.3, 0.7)
                        total_hint = f"/{state.expected_total}" if state.expected_total is not None else ""
                        logger.warning(
                            "Downloader",
                            "retry",
                            f"下载中断 <{ex.__class__.__name__}:{ex}>，已缓存 {state.resumed_bytes}{total_hint} B，{wait:.1f}s 后断点续传 ({resume_hops}/{max_resume_hops}): {request.url}",
                        )
                        await asyncio.sleep(wait)
                        continue

                    effective_max_retries = max_retries
                    if (
                        self._connect_retry_times is not None
                        and state.resumed_bytes == 0
                        and isinstance(ex, _CONNECT_FAILURE_EXCEPTIONS)
                    ):
                        effective_max_retries = min(max_retries, self._connect_retry_times)

                    if not made_progress and no_progress_failures < effective_max_retries:
                        wait = self._calc_retry_wait(no_progress_failures)
                        no_progress_failures += 1
                        if not (state.resume_allowed and state.resumed_bytes > 0):
                            state.reset()
                        hint = (
                            f"（将从 {state.resumed_bytes} B 断点续传）"
                            if (state.resume_allowed and state.resumed_bytes > 0)
                            else ""
                        )
                        logger.warning(
                            "Downloader",
                            "retry",
                            f"下载中断 <{ex.__class__.__name__}:{ex}>{hint}，{wait:.1f}s 后重试 ({no_progress_failures}/{effective_max_retries}): {request.url}",
                        )
                        await asyncio.sleep(wait)
                        continue

                    state.reset()
                    raise
                except BaseException:
                    state.reset()
                    raise

                if retry_wait is not None:
                    await asyncio.sleep(retry_wait)
                    continue
        finally:
            self.concurrency -= 1

    async def download_to_file_with_fallbacks(
        self,
        request: Request,
        save_path: str,
        fallback_targets: list[tuple[str, str]] | None = None,
        *,
        follow_redirects=USE_CLIENT_DEFAULT,
    ) -> tuple[Response, int, str | None]:
        """
        流式原子下载到指定路径；若主 URL 返回 404 且提供了 fallback_targets [(url, save_path), ...]，
        自动依次回退尝试，返回 (最终 Response, 写入字节数, 实际保存路径或 None)。
        """
        resp, written = await self.download_to_file(request, save_path, follow_redirects=follow_redirects)
        if resp.status_code == 200:
            return resp, written, save_path

        if resp.status_code == 404 and fallback_targets:
            for alt_url, alt_save_path in fallback_targets:
                alt_req = Request(
                    request.method,
                    alt_url,
                    headers=Headers(request.headers),
                )
                resp, written = await self.download_to_file(
                    alt_req, alt_save_path, follow_redirects=follow_redirects
                )
                if resp.status_code == 200:
                    return resp, written, alt_save_path
                if resp.status_code != 404:
                    break

        return resp, 0, None

    async def largefile(
        self,
        url,
        file_path,
        params=None,
        headers=None,
        cookies=None,
        timeout=None,
        follow_redirects=True,
        extensions=None,
    ) -> None:
        """
        流式下载大文件，成功不返回任何值，失败抛出异常
        """
        req = self.build_request(
            "GET",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            timeout=timeout,
            extensions=extensions,
        )
        res, _ = await self.download_to_file(req, file_path, follow_redirects=follow_redirects)
        if res.status_code != 200:
            raise RuntimeError(f"接收到异常状态码:{res.status_code}")

    def ok(self) -> bool:
        return self.concurrency < settings.concurrency
