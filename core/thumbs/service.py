"""异步高并发受控 WebP 缩略图与画师头像服务 (core/thumbs/service.py)。"""

from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import hashlib
import os
import re
import threading
import time
from typing import Any, Callable

from ..app_config import PROJECT_ROOT
from ..media_probe import classify_media_ext
from ..plugin_sdk import (
    build_httpx_proxy_kwargs,
    load_plugin_config,
    resolve_plugin_proxy_settings,
)
from .blob_cache import _SqliteBlobCache
from .encoders import (
    _encode_image_thumb_bytes_sync,
    _encode_square_avatar_bytes_sync,
    _encode_video_fallback_poster_bytes,
    _encode_video_thumb_bytes_async,
    _encode_video_thumb_with_status_async,
    _thumb_cache_key,
)


_SAFE_SOURCE_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


def _resolve_avatar_proxy_kwargs_sync(source: str) -> dict[str, Any]:
    """按画师所属插件配置解析远端头像代理参数；未找到插件时回退 Cats 全局配置。"""
    src = str(source or "").strip()
    plugin_cfg: dict[str, Any] | None = None
    if src and _SAFE_SOURCE_RE.match(src):
        plugin_dir = os.path.join(PROJECT_ROOT, "plugins", src)
        if os.path.isdir(plugin_dir):
            try:
                plugin_cfg = load_plugin_config(plugin_dir, project_root=PROJECT_ROOT)
            except Exception:
                plugin_cfg = None
    proxy, use_system_proxy = resolve_plugin_proxy_settings(plugin_cfg, project_root=PROJECT_ROOT)
    return build_httpx_proxy_kwargs(proxy, use_system_proxy)


def _is_aborted(abort_check: Callable[[], bool] | None) -> bool:
    if abort_check is None:
        return False
    try:
        return bool(abort_check())
    except Exception:
        return False


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    try:
        task.exception()
    except Exception:
        pass


class _InflightWaiter:
    """单个缩略图调用方的断连与优先级句柄。"""

    __slots__ = ("abort_check", "priority", "detached")

    def __init__(self, abort_check: Callable[[], bool] | None, priority: int) -> None:
        self.abort_check = abort_check
        self.priority = priority
        self.detached = False

    def is_aborted(self) -> bool:
        return self.detached or _is_aborted(self.abort_check)


class _InflightJob:
    """同一缓存键的共享后台编码任务与活跃等待者引用计数。"""

    __slots__ = ("key", "task", "waiters", "min_priority")

    def __init__(self, key: str) -> None:
        self.key = key
        self.task: asyncio.Task[bytes] | None = None
        self.waiters: set[_InflightWaiter] = set()
        self.min_priority: int = 2

    def add_waiter(self, waiter: _InflightWaiter) -> None:
        self.waiters.add(waiter)
        if waiter.priority < self.min_priority:
            self.min_priority = waiter.priority

    def remove_waiter(self, waiter: _InflightWaiter) -> bool:
        waiter.detached = True
        self.waiters.discard(waiter)
        return len(self.waiters) == 0

    def all_aborted(self) -> bool:
        if not self.waiters:
            return True
        return all(w.is_aborted() for w in self.waiters)


class _PriorityLifoGate:
    """优先级 + 后进先出（LIFO）异步并发门控：priority 越小越优先，同级最新请求优先出队，派发前自动剪枝已断连等待者。"""

    def __init__(self, limit: int):
        self._limit = max(1, int(limit))
        self._in_use = 0
        self._seq = 0
        self._waiters: list[
            tuple[int, int, asyncio.Future[None], Callable[[], bool] | None]
        ] = []

    def _prune_stale_waiters(self) -> None:
        if not self._waiters:
            return
        alive: list[tuple[int, int, asyncio.Future[None], Callable[[], bool] | None]] = []
        for prio, seq, fut, abort_check in self._waiters:
            if fut.done():
                continue
            if _is_aborted(abort_check):
                fut.cancel()
                continue
            alive.append((prio, seq, fut, abort_check))
        self._waiters = alive

    async def acquire(
        self,
        abort_check: Callable[[], bool] | None = None,
        priority: int = 0,
    ) -> None:
        if _is_aborted(abort_check):
            raise asyncio.CancelledError()
        if self._in_use < self._limit:
            self._in_use += 1
            return
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        self._seq += 1
        entry = (max(0, int(priority)), self._seq, fut, abort_check)
        self._waiters.append(entry)
        try:
            await fut
        except BaseException:
            if fut.done() and not fut.cancelled() and fut.exception() is None:
                self.release()
            else:
                try:
                    self._waiters.remove(entry)
                except ValueError:
                    pass
            raise

    def release(self) -> None:
        self._prune_stale_waiters()
        while self._waiters:
            best_idx = min(
                range(len(self._waiters)),
                key=lambda i: (self._waiters[i][0], -self._waiters[i][1]),
            )
            _, _, fut, abort_check = self._waiters.pop(best_idx)
            if fut.done():
                continue
            if _is_aborted(abort_check):
                fut.cancel()
                continue
            fut.set_result(None)
            return
        self._in_use = max(0, self._in_use - 1)

    @asynccontextmanager
    async def slot(
        self,
        abort_check: Callable[[], bool] | None = None,
        priority: int = 0,
    ):
        await self.acquire(abort_check=abort_check, priority=priority)
        try:
            yield
        finally:
            self.release()

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.release()


_LifoConcurrencyGate = _PriorityLifoGate


class ThumbnailService:
    """异步高并发受控 WebP 缩略图与头像单文件缓存服务。"""

    def __init__(
        self,
        thumbs_dir: str,
        avatars_dir: str,
        *,
        cache_db_path: str | None = None,
        max_workers: int | None = None,
        max_cache_mb: int = 1536,
    ):
        self.thumbs_dir = os.path.abspath(thumbs_dir)
        self.avatars_dir = os.path.abspath(avatars_dir)
        self.max_cache_bytes = max(0, int(max_cache_mb)) * 1024 * 1024
        if cache_db_path:
            self.cache_db_path = os.path.abspath(cache_db_path)
        else:
            parent_dir = os.path.dirname(self.thumbs_dir)
            self.cache_db_path = os.path.join(parent_dir, "thumbs_cache.db")
        self._store = _SqliteBlobCache(self.cache_db_path, max_thumb_bytes=self.max_cache_bytes)

        eff_workers = max_workers if max_workers is not None else min(12, max(8, os.cpu_count() or 8))
        self._sem = _PriorityLifoGate(eff_workers)
        video_limit = min(eff_workers, min(6, max(3, eff_workers // 2)))
        self._video_sem = _PriorityLifoGate(video_limit)
        self._cache_executor = ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="thumb-cache"
        )
        self._image_executor = ThreadPoolExecutor(
            max_workers=eff_workers, thread_name_prefix="thumb-img"
        )
        self._inflight: dict[str, _InflightJob] = {}
        self._avatar_fail_until: dict[str, float] = {}
        self._prewarm_pending: set[tuple[str, int, int]] = set()
        self._prewarm_queue: deque[tuple[tuple[str, int, int], dict[str, Any]]] = deque()
        self._prewarm_task: asyncio.Task[None] | None = None

    def enforce_cache_limit(self, max_bytes: int | None = None) -> dict[str, int]:
        limit = self.max_cache_bytes if max_bytes is None else max(0, int(max_bytes))
        return self._store.enforce_max_size(limit, kind="thumb")

    def close(self) -> None:
        if self._prewarm_task is not None and not self._prewarm_task.done():
            self._prewarm_task.cancel()
        self._prewarm_queue.clear(); self._prewarm_pending.clear()
        self._cache_executor.shutdown(wait=False, cancel_futures=True)
        self._image_executor.shutdown(wait=False, cancel_futures=True)
        self._store.close()

    def _read_legacy_file(self, legacy_path: str) -> bytes | None:
        if os.path.isfile(legacy_path):
            try:
                with open(legacy_path, "rb") as f:
                    data = f.read()
                if data:
                    return data
            except OSError:
                pass
        return None

    def make_video_fallback_poster(self, width: int = 1280, height: int = 720) -> bytes:
        return _encode_video_fallback_poster_bytes(width, height)

    async def _run_thumb_job(
        self,
        job: _InflightJob,
        full_media_path: str,
        *,
        media_type: str,
        target_height: int,
        width: int,
        height: int,
    ) -> tuple[bytes, bool]:
        loop = asyncio.get_running_loop()
        res: bytes | None = None
        is_fallback = False
        try:
            is_video = media_type == "video" or classify_media_ext(full_media_path) == "video"
            if is_video:
                # 死锁/饿死防线：视频任务必须先获取 _video_sem，再获取 _sem（严禁反向嵌套）
                async with self._video_sem.slot(
                    abort_check=job.all_aborted, priority=job.min_priority
                ):
                    async with self._sem.slot(
                        abort_check=job.all_aborted, priority=job.min_priority
                    ):
                        if job.all_aborted():
                            raise asyncio.CancelledError()
                        cached = await loop.run_in_executor(
                            self._cache_executor, self._store.get, job.key
                        )
                        if cached:
                            return cached, False
                        res, is_fallback = await _encode_video_thumb_with_status_async(
                            full_media_path,
                            target_height,
                            width,
                            height,
                            abort_check=job.all_aborted,
                        )
            else:
                async with self._sem.slot(
                    abort_check=job.all_aborted, priority=job.min_priority
                ):
                    if job.all_aborted():
                        raise asyncio.CancelledError()
                    cached = await loop.run_in_executor(
                        self._cache_executor, self._store.get, job.key
                    )
                    if cached:
                        return cached, False
                    res = await loop.run_in_executor(
                        self._image_executor,
                        _encode_image_thumb_bytes_sync,
                        full_media_path,
                        target_height,
                    )
            # 兜底占位图绝不落盘 thumbs_cache.db，避免永久毒化真实视频缩略图缓存
            if not is_fallback:
                # 缓存写回离槽：编码完成即释放并发槽，返回前仍确保落盘完成
                await loop.run_in_executor(
                    self._cache_executor, self._store.put, job.key, "thumb", res
                )
            return res, is_fallback
        finally:
            if self._inflight.get(job.key) is job:
                self._inflight.pop(job.key, None)

    async def _wait_for_inflight(
        self,
        job: _InflightJob,
        waiter: _InflightWaiter,
        *,
        poll_interval: float = 0.05,
    ) -> tuple[bytes, bool]:
        task = job.task
        assert task is not None
        try:
            while True:
                if _is_aborted(waiter.abort_check):
                    raise asyncio.CancelledError()
                if task.done():
                    return task.result()
                done, _ = await asyncio.wait({task}, timeout=poll_interval)
                if done:
                    return task.result()
        finally:
            empty = job.remove_waiter(waiter)
            if empty:
                if self._inflight.get(job.key) is job:
                    self._inflight.pop(job.key, None)
                if not task.done():
                    task.cancel()

    async def ensure_thumbnail_result(
        self,
        full_media_path: str,
        *,
        media_type: str = "image",
        target_height: int = 420,
        width: int = 1280,
        height: int = 720,
        file_size: int | None = None,
        file_mtime: int | None = None,
        priority: int = 0,
        abort_check: Callable[[], bool] | None = None,
    ) -> tuple[bytes, bool]:
        if _is_aborted(abort_check):
            raise asyncio.CancelledError()
        loop = asyncio.get_running_loop()
        eff_priority = min(2, max(0, int(priority)))

        if file_size and file_size > 0 and file_mtime and file_mtime > 0:
            key = _thumb_cache_key(
                full_media_path, target_height, file_size=file_size, file_mtime=file_mtime
            )
        else:
            key = await loop.run_in_executor(
                self._cache_executor, _thumb_cache_key, full_media_path, target_height
            )
        cached = await loop.run_in_executor(self._cache_executor, self._store.get, key)
        if cached:
            return cached, False

        # 兼容尚未执行迁移脚本的旧散文件目录：读到后直接顺手导入单库
        legacy_path = os.path.join(self.thumbs_dir, key[:2], f"{key}.webp")
        legacy_data = await loop.run_in_executor(
            self._cache_executor, self._read_legacy_file, legacy_path
        )
        if legacy_data:
            await loop.run_in_executor(
                self._cache_executor, self._store.put, key, "thumb", legacy_data
            )
            return legacy_data, False

        if _is_aborted(abort_check):
            raise asyncio.CancelledError()

        if not await loop.run_in_executor(
            self._cache_executor, os.path.isfile, full_media_path
        ):
            raise FileNotFoundError(full_media_path)

        for _attempt in range(2):
            if _is_aborted(abort_check):
                raise asyncio.CancelledError()
            waiter = _InflightWaiter(abort_check=abort_check, priority=eff_priority)
            existing_job = self._inflight.get(key)
            if existing_job is not None and existing_job.task is not None and not existing_job.task.done():
                existing_job.add_waiter(waiter)
                job = existing_job
            else:
                job = _InflightJob(key)
                job.add_waiter(waiter)
                job.task = asyncio.create_task(
                    self._run_thumb_job(
                        job,
                        full_media_path,
                        media_type=media_type,
                        target_height=target_height,
                        width=width,
                        height=height,
                    )
                )
                job.task.add_done_callback(_consume_task_exception)
                self._inflight[key] = job
            try:
                return await self._wait_for_inflight(job, waiter)
            except asyncio.CancelledError:
                if _is_aborted(abort_check):
                    raise
                # 仅因旧任务在所有等待者离开瞬间被取消且本请求仍活跃：重试一次接管生成
                if _attempt == 1:
                    raise
        raise asyncio.CancelledError()

    async def ensure_thumbnail_bytes(
        self,
        full_media_path: str,
        *,
        media_type: str = "image",
        target_height: int = 420,
        width: int = 1280,
        height: int = 720,
        file_size: int | None = None,
        file_mtime: int | None = None,
        priority: int = 0,
        abort_check: Callable[[], bool] | None = None,
    ) -> bytes:
        data, _is_fallback = await self.ensure_thumbnail_result(
            full_media_path,
            media_type=media_type,
            target_height=target_height,
            width=width,
            height=height,
            file_size=file_size,
            file_mtime=file_mtime,
            priority=priority,
            abort_check=abort_check,
        )
        return data

    async def ensure_creator_avatar_bytes(
        self,
        source: str,
        handle: str,
        *,
        avatar_url: str = "",
        fallback_image_path: str | None = None,
    ) -> bytes | None:
        loop = asyncio.get_running_loop()
        safe_key = hashlib.blake2b(f"{source}:{handle.lower()}".encode("utf-8"), digest_size=10).hexdigest()
        official_key = f"{source}_{safe_key}"
        fallback_key = f"{source}_{safe_key}_cover"

        cached = await loop.run_in_executor(self._cache_executor, self._store.get, official_key)
        if cached:
            return cached

        legacy_official = os.path.join(self.avatars_dir, f"{official_key}.webp")
        legacy_data = await loop.run_in_executor(
            self._cache_executor, self._read_legacy_file, legacy_official
        )
        if legacy_data:
            await loop.run_in_executor(
                self._cache_executor, self._store.put, official_key, "avatar", legacy_data
            )
            return legacy_data

        if avatar_url and avatar_url.startswith(("http://", "https://")):
            now_ts = time.monotonic()
            if now_ts < self._avatar_fail_until.get(safe_key, 0.0):
                avatar_url = ""
        if avatar_url and avatar_url.startswith(("http://", "https://")):
            hi_url = avatar_url.replace("_normal.", "_400x400.").replace("_bigger.", "_400x400.")
            try:
                import httpx

                req_headers: dict[str, str] = {}
                if source == "pixiv" or "pximg.net" in hi_url:
                    req_headers["Referer"] = "https://www.pixiv.net/"
                proxy_kwargs = await loop.run_in_executor(
                    self._cache_executor, _resolve_avatar_proxy_kwargs_sync, source
                )
                webp_bytes: bytes | None = None
                async with self._sem.slot(priority=1):
                    async with httpx.AsyncClient(
                        timeout=3.5,
                        follow_redirects=True,
                        headers=req_headers,
                        **proxy_kwargs,
                    ) as client:
                        resp = await client.get(hi_url)
                        if resp.status_code != 200 and hi_url != avatar_url:
                            resp = await client.get(avatar_url)
                        if resp.status_code == 200 and resp.content:
                            webp_bytes = await loop.run_in_executor(
                                self._image_executor,
                                _encode_square_avatar_bytes_sync,
                                resp.content,
                                160,
                            )
                if webp_bytes:
                    await loop.run_in_executor(
                        self._cache_executor, self._store.put, official_key, "avatar", webp_bytes
                    )
                    self._avatar_fail_until.pop(safe_key, None)
                    return webp_bytes
                self._avatar_fail_until[safe_key] = time.monotonic() + 300.0
            except Exception:
                self._avatar_fail_until[safe_key] = time.monotonic() + 300.0

        fb_cached = await loop.run_in_executor(self._cache_executor, self._store.get, fallback_key)
        if fb_cached:
            return fb_cached

        legacy_fb = os.path.join(self.avatars_dir, f"{fallback_key}.webp")
        legacy_fb_data = await loop.run_in_executor(
            self._cache_executor, self._read_legacy_file, legacy_fb
        )
        if legacy_fb_data:
            await loop.run_in_executor(
                self._cache_executor, self._store.put, fallback_key, "avatar", legacy_fb_data
            )
            return legacy_fb_data

        if fallback_image_path and await loop.run_in_executor(
            self._cache_executor, os.path.isfile, fallback_image_path
        ):
            try:
                async with self._sem.slot(priority=1):
                    webp_bytes = await loop.run_in_executor(
                        self._image_executor,
                        _encode_square_avatar_bytes_sync,
                        fallback_image_path,
                        160,
                    )
                await loop.run_in_executor(
                    self._cache_executor, self._store.put, fallback_key, "avatar", webp_bytes
                )
                return webp_bytes
            except Exception:
                return None

        return None

    def get_cache_stats(self) -> dict[str, Any]:
        st = self._store.stats()
        size_bytes = max(st["payload_bytes"], st["db_file_bytes"])
        return {
            "thumbs_dir": self.thumbs_dir,
            "avatars_dir": self.avatars_dir,
            "cache_db_path": self.cache_db_path,
            "file_count": st["count"],
            "size_bytes": size_bytes,
            "size_mb": round(size_bytes / (1024 * 1024), 2),
        }

    def schedule_prewarm(
        self, work_id: int, source: str, *, page_index: int = 0,
        full_media_path: str = "", media_type: str = "image", width: int = 0,
        height: int = 0, file_size: int | None = None,
        file_mtime: int | None = None, target_height: int = 420,
    ) -> bool:
        """投递有界、去重、最低优先级(priority=2)的后台缩略图预热任务。"""
        src, wid, pidx = str(source or "").strip().lower(), int(work_id or 0), max(0, int(page_index or 0))
        key = (src, wid, pidx)
        if not src or wid <= 0 or not full_media_path or key in self._prewarm_pending or len(self._prewarm_pending) >= 256:
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        self._prewarm_pending.add(key)
        self._prewarm_queue.append((key, {"full_media_path": full_media_path, "media_type": media_type, "target_height": int(target_height or 420), "width": int(width or 0), "height": int(height or 0), "file_size": int(file_size) if file_size else None, "file_mtime": int(file_mtime) if file_mtime else None}))
        if self._prewarm_task is None or self._prewarm_task.done():
            self._prewarm_task = loop.create_task(self._drain_prewarm_queue())
        return True

    async def _drain_prewarm_queue(self) -> None:
        while self._prewarm_queue:
            key, job = self._prewarm_queue.popleft()
            try:
                await self.ensure_thumbnail_bytes(priority=2, **job)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            finally:
                self._prewarm_pending.discard(key)

    async def prewarm_files(
        self,
        media_jobs: list[dict[str, Any]],
        avatar_jobs: list[dict[str, Any]],
        *,
        max_concurrency: int = 2,
        stop_event: threading.Event | None = None,
    ) -> dict[str, int]:
        """低并发预热首屏缩略图与画师头像至单文件 SQLite 缓存。"""
        sem = asyncio.Semaphore(max(1, max_concurrency))
        warmed_thumbs = 0
        warmed_avatars = 0

        async def _warm_media(job: dict[str, Any]) -> None:
            nonlocal warmed_thumbs
            if stop_event is not None and stop_event.is_set():
                return
            fp = str(job.get("full_path") or "")
            if not fp:
                return
            async with sem:
                if stop_event is not None and stop_event.is_set():
                    return
                try:
                    await self.ensure_thumbnail_bytes(
                        fp,
                        media_type=str(job.get("media_type") or "image"),
                        target_height=int(job.get("target_height") or 420),
                        width=int(job.get("width") or 0),
                        height=int(job.get("height") or 0),
                        file_size=int(job.get("file_size") or 0) or None,
                        file_mtime=int(job.get("file_mtime") or 0) or None,
                    )
                    warmed_thumbs += 1
                except Exception:
                    pass

        async def _warm_avatar(job: dict[str, Any]) -> None:
            nonlocal warmed_avatars
            if stop_event is not None and stop_event.is_set():
                return
            src = str(job.get("source") or "")
            handle = str(job.get("handle") or "")
            if not src or not handle:
                return
            async with sem:
                if stop_event is not None and stop_event.is_set():
                    return
                try:
                    data = await self.ensure_creator_avatar_bytes(
                        src,
                        handle,
                        avatar_url=str(job.get("avatar_url") or ""),
                        fallback_image_path=job.get("fallback_image_path"),
                    )
                    if data:
                        warmed_avatars += 1
                except Exception:
                    pass

        tasks = [_warm_media(j) for j in media_jobs] + [_warm_avatar(j) for j in avatar_jobs]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return {"thumbs": warmed_thumbs, "avatars": warmed_avatars}
