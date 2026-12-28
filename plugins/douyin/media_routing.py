"""抖音媒体请求入队、原画 302 解析、坏节点 120s 短期熔断与 line=1/备用回退路由 (plugins/douyin/media_routing.py)。"""

from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from core.creeper import Request, Response, logger

try:
    from . import media_serializer as _ms, stream_selector as _ss
    from .library_index import Library
except ImportError:
    import media_serializer as _ms  # type: ignore[no-redef]
    import stream_selector as _ss  # type: ignore[no-redef]
    from library_index import Library  # type: ignore[no-redef]

MAX_ORIGINAL_REDIRECT_HOPS = 3
BAD_HOST_WINDOW_SEC = 60.0
BAD_HOST_FAILURE_THRESHOLD = 2
BAD_HOST_COOLDOWN_SEC = 120.0

_LINE0_RE = re.compile(r"([?&])line=0(?=&|$)")
_CONNECT_FAIL_TYPES = (httpx.ConnectTimeout, httpx.ConnectError)


class _BadHostTracker:
    """进程内存级坏 CDN 域名短期熔断器：60s 内累计 ≥2 次建连失败，标记不健康 120s。"""

    def __init__(self) -> None:
        self._failures: dict[str, list[float]] = {}
        self._cooldown_until: dict[str, float] = {}

    @staticmethod
    def _host(url: str) -> str:
        return (urlparse(str(url or "").strip()).hostname or "").lower()

    def is_unhealthy(self, url: str, *, now: float | None = None) -> bool:
        host = self._host(url)
        if not host:
            return False
        t = time.monotonic() if now is None else now
        until = self._cooldown_until.get(host, 0.0)
        if until > t:
            return True
        if until > 0.0:
            self._cooldown_until.pop(host, None)
        return False

    def record_connect_failure(self, url: str, *, now: float | None = None) -> tuple[str, bool]:
        host = self._host(url)
        if not host:
            return "", False
        t = time.monotonic() if now is None else now
        cutoff = t - BAD_HOST_WINDOW_SEC
        recent = [ts for ts in self._failures.get(host, []) if ts >= cutoff]
        recent.append(t)
        self._failures[host] = recent
        if len(recent) >= BAD_HOST_FAILURE_THRESHOLD:
            was_cooling = self._cooldown_until.get(host, 0.0) > t
            self._cooldown_until[host] = t + BAD_HOST_COOLDOWN_SEC
            return host, not was_cooling
        return host, False

    def record_success(self, url: str) -> None:
        host = self._host(url)
        if not host:
            return
        self._failures.pop(host, None)
        self._cooldown_until.pop(host, None)

    def reset(self) -> None:
        self._failures.clear()
        self._cooldown_until.clear()


_bad_host_tracker = _BadHostTracker()


def is_host_unhealthy(url: str, *, now: float | None = None) -> bool:
    return _bad_host_tracker.is_unhealthy(url, now=now)


def record_host_connect_failure(url: str, *, exc: Exception | None = None, now: float | None = None) -> bool:
    """仅记录 ConnectTimeout / ConnectError 建连失败；新进入冷却时返回 True。"""
    if exc is not None and not isinstance(exc, _CONNECT_FAIL_TYPES):
        return False
    host, newly_tripped = _bad_host_tracker.record_connect_failure(url, now=now)
    if newly_tripped and host:
        logger.warning(
            "DouyinCDN",
            "circuit_breaker",
            f"节点 {host} 在 {int(BAD_HOST_WINDOW_SEC)}s 内连续建连失败，标记临时不健康 {int(BAD_HOST_COOLDOWN_SEC)}s",
        )
    return newly_tripped


def record_host_success(url: str) -> None:
    _bad_host_tracker.record_success(url)


def reset_host_health() -> None:
    _bad_host_tracker.reset()


def build_alt_original_play_url(orig_url: str) -> str:
    """将原画 302 端点的 line=0 切换为 line=1；已非 line=0 时返回空串。"""
    u = str(orig_url or "").strip()
    if not u or not _ss.is_original_play_url(u):
        return ""
    if _LINE0_RE.search(u):
        return _LINE0_RE.sub(r"\g<1>line=1", u, count=1)
    if "line=" in u:
        return ""
    sep = "&" if "?" in u else "?"
    return f"{u}{sep}line=1"


def enqueue_spider_request(spider: Any, req: Request, *, front: bool = False) -> None:
    if front:
        try:
            spider.enqueue_request(req, front=True)
            return
        except TypeError:
            pass
    spider.enqueue_request(req)


def enqueue_media_request(
    spider: Any,
    url: str,
    meta: dict[str, Any],
    *,
    resolve_original: bool | None = None,
    front: bool = False,
    include_referer: bool = True,
) -> None:
    use_resolve = _ss.is_original_play_url(url) if resolve_original is None else resolve_original
    if use_resolve:
        cb = getattr(spider, "resolve_original_play", None)
        if callable(cb):
            req_meta = dict(meta)
            if not req_meta.get("orig_play_url") and _ss.is_original_play_url(url):
                req_meta["orig_play_url"] = url
            enqueue_spider_request(
                spider,
                Request(
                    "GET",
                    url,
                    callback=cb,
                    exception_callback=spider.on_download_error,
                    save_path=None,
                    stream=True,
                    follow_redirects=False,
                    headers=_ms.build_original_play_headers(),
                    meta=req_meta,
                ),
                front=front,
            )
            return
    enqueue_spider_request(
        spider,
        Request(
            "GET",
            url,
            callback=spider.save_media,
            exception_callback=spider.on_download_error,
            save_path=meta["save_path"],
            headers=_ms.build_cdn_headers(include_referer=include_referer),
            meta=meta,
        ),
        front=front,
    )


def retry_original_play_alt_line(spider: Any, meta: dict[str, Any], reason: str) -> bool:
    """原画 line=0 线路失败或命中冷却节点时，队首优先切换同 vid 的 line=1 原画线路。"""
    if meta.get("tried_alt_line"):
        return False
    alt_url = build_alt_original_play_url(str(meta.get("orig_play_url") or ""))
    if not alt_url:
        return False
    next_meta = dict(meta)
    next_meta["tried_alt_line"] = True
    next_meta["url"] = alt_url
    for k in ("redirect_hops", "is_original_cdn", "tried_no_referer", "tried_mime_type"):
        next_meta.pop(k, None)
    logger.warning(
        spider.name,
        "retry",
        f"原画主线路失败 ({reason})，切换 line=1 原画线路重试: {meta.get('filename') or meta.get('work_id')}",
    )
    enqueue_media_request(spider, alt_url, next_meta, resolve_original=True, front=True)
    return True


def retry_original_cdn_without_referer(spider: Any, request: Request, meta: dict[str, Any]) -> bool:
    """原画 302 直链遇 403 时，队首优先尝试不带 Referer 重试一次。"""
    if not meta.get("is_original_cdn") or meta.get("tried_no_referer"):
        return False
    retry_url = str(meta.get("url") or request.request.url)
    retry_meta = dict(meta)
    retry_meta["tried_no_referer"] = True
    logger.warning(
        spider.name,
        "retry",
        f"原画直链返回 HTTP 403，尝试无 Referer 重试: {meta.get('filename') or meta.get('work_id')}",
    )
    enqueue_media_request(
        spider, retry_url, retry_meta, resolve_original=False, front=True, include_referer=False
    )
    return True


def retry_original_cdn_with_mime_type(
    spider: Any,
    meta: dict[str, Any],
    *,
    fallback_url: str,
    content_type: str,
    filename: str,
) -> bool:
    """原画 302 直链返回非视频 Content-Type 时，补齐 mime_type=video_mp4 队首重试一次。"""
    if not meta.get("is_original_cdn") or meta.get("tried_mime_type"):
        return False
    cur_url = str(meta.get("url") or fallback_url or "")
    patched_url = _ss.ensure_video_mime_type(cur_url)
    if not patched_url or patched_url == cur_url:
        return False
    retry_meta = dict(meta)
    retry_meta["url"] = patched_url
    retry_meta["tried_mime_type"] = True
    logger.warning(
        spider.name,
        "retry",
        f"原画直链响应类型异常 ({content_type})，补齐 mime_type=video_mp4 重试: {filename}",
    )
    enqueue_media_request(
        spider,
        patched_url,
        retry_meta,
        resolve_original=False,
        front=True,
        include_referer=not bool(meta.get("tried_no_referer")),
    )
    return True


def enqueue_fallback_if_available(spider: Any, meta: dict[str, Any], reason: str) -> bool:
    fallbacks = list(meta.get("fallback_urls") or [])
    if not fallbacks:
        return False
    # 优先挑选非冷却的健康备用节点；若全部处于冷却，则保底放行首个节点防误杀
    pick_idx = 0
    for idx, candidate in enumerate(fallbacks):
        if not is_host_unhealthy(candidate):
            pick_idx = idx
            break
    next_url = fallbacks.pop(pick_idx)
    next_meta = dict(meta)
    next_meta["fallback_urls"] = fallbacks
    next_meta["url"] = next_url
    for k in ("redirect_hops", "is_original_cdn", "tried_no_referer", "tried_mime_type"):
        next_meta.pop(k, None)
    logger.warning(
        spider.name,
        "retry",
        f"主节点下载失败 ({reason})，切换备用 CDN 重试: {meta.get('filename') or meta.get('work_id')}",
    )
    enqueue_media_request(spider, next_url, next_meta, front=True)
    return True


async def resolve_original_play_response(spider: Any, request: Request, response: Response) -> None:
    """解析抖音原画 302 端点（最多 3 跳）：保留原始签名直链并队首优先入队下载，命中坏节点 0s 快切。"""
    meta = response.meta
    status = int(response.response.status_code)
    hops = int(meta.get("redirect_hops") or 0)
    current_url = str(response.response.url or request.request.url)
    hit_hop_limit = False

    if 300 <= status < 400:
        loc = str(response.response.headers.get("location") or "").strip()
        if loc:
            next_url = _ss.to_https(urljoin(current_url, loc))
            if next_url.startswith(("http://", "https://")):
                if _ss.is_play_redirect_url(next_url):
                    if hops + 1 < MAX_ORIGINAL_REDIRECT_HOPS:
                        next_meta = dict(meta)
                        next_meta["redirect_hops"] = hops + 1
                        enqueue_media_request(spider, next_url, next_meta, resolve_original=True, front=True)
                        return
                    hit_hop_limit = True
                else:
                    if is_host_unhealthy(next_url):
                        bad_host = (urlparse(next_url).hostname or "").lower()
                        if retry_original_play_alt_line(spider, meta, f"命中冷却节点 {bad_host}"):
                            return
                        if enqueue_fallback_if_available(spider, meta, f"命中冷却节点 {bad_host}"):
                            return
                    next_meta = dict(meta)
                    next_meta["url"] = next_url
                    next_meta["is_original_cdn"] = True
                    for k in ("redirect_hops", "tried_no_referer", "tried_mime_type"):
                        next_meta.pop(k, None)
                    enqueue_media_request(spider, next_url, next_meta, resolve_original=False, front=True)
                    return

    if not hit_hop_limit and retry_original_play_alt_line(spider, meta, f"原画 302 解析失败 (HTTP {status})"):
        return
    if enqueue_fallback_if_available(spider, meta, f"原画 302 解析失败 (HTTP {status})"):
        return
    _ms.settle_failed_media(spider, meta, Library)
    spider.stats["failed"] += 1
    logger.error(
        spider.name,
        "download",
        f"原画 302 解析失败 (HTTP {status}) 且无备用节点: {meta.get('filename') or meta.get('work_id')}",
    )
