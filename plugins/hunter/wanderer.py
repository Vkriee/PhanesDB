"""
多图站合规漫游与暂存下载器 (plugins/hunter/wanderer.py)。

特性：
- 通过 plugins/hunter/sources/ 可插拔图源适配器注册表调度 Pixiv / Danbooru 及未来扩展站点
- 接入 plugins/hunter/tag_resolver.py 三级联动双图站标签解析，记录各站点实际编译检索词供日志展示
- 自动接入 core/creeper/_ratelimit_client.py 跨子进程按域名限速与 429 冷却协调
- 429 退避期间回调 on_cooldown(sec) 驱动哈基米进入 chewing_gum 状态
- 审核阶段仅保存已下载的高清预览字节至 staging/，不提前下载原图；入库/收藏时再按需调用 download_candidate_original()
"""

from __future__ import annotations

import asyncio
import os
import random
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from core.creeper._ratelimit_client import get_remote_ratelimit_client
from .sources import (
    GENERIC_BOORU_TAGS,
    IMAGE_EXTS,
    BooruCandidate,
    build_pixiv_headers,
    get_source,
    load_pixiv_cookies,
)
from .sources.danbooru import parse_danbooru_posts as _parse_danbooru_posts
from .tag_resolver import TagResolver, default_tag_resolver

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DEFAULT_UA = "PhanesDB-Hunter/1.0 (+https://github.com/phanesdb)"


class BooruWanderer:
    """多图站异步漫游器（委托至可插拔 SOURCE_REGISTRY + 跨子进程限速协调器）。"""

    def __init__(
        self,
        sources_cfg: dict[str, Any] | None = None,
        *,
        auth_cfg: dict[str, Any] | None = None,
        on_cooldown: Callable[[float], None] | None = None,
        pixiv_cookies: str | None = None,
        tag_resolver: TagResolver | None = None,
    ):
        self.cfg = sources_cfg or {}
        self.auth_cfg = auth_cfg or {}
        self.on_cooldown = on_cooldown
        self._rl = get_remote_ratelimit_client()
        self._danbooru_alias_cache: dict[str, str] = {}
        self.tag_resolver: TagResolver = tag_resolver or default_tag_resolver()
        self.pixiv_cookies: str = (
            str(pixiv_cookies).strip()
            if pixiv_cookies is not None
            else load_pixiv_cookies(_PROJECT_ROOT)
        )
        self.last_site_queries: dict[str, str] = {}
        self._query_total_pages: dict[str, int] = {}
        self._visited_pages: dict[str, set[int]] = {}
        self._exhausted_sites: set[str] = set()
        self.total_bytes: int = 0
        self.downloaded_files: int = 0
        self.failed_requests: int = 0

    @staticmethod
    def _page_pool_key(site: str, query_str: str) -> str:
        return f"{str(site or '').strip().lower()}:{str(query_str or '').strip().lower()}"

    def get_cached_total_pages(self, site: str, query_str: str) -> int | None:
        return self._query_total_pages.get(self._page_pool_key(site, query_str))

    def set_total_pages(self, site: str, query_str: str, total_pages: int) -> None:
        key = self._page_pool_key(site, query_str)
        self._query_total_pages[key] = max(0, int(total_pages))

    def mark_site_exhausted(self, site: str) -> None:
        s = str(site or "").strip().lower()
        if s:
            self._exhausted_sites.add(s)

    def clear_site_exhausted(self, site: str) -> None:
        s = str(site or "").strip().lower()
        if s:
            self._exhausted_sites.discard(s)

    def clear_exhausted_sites(self) -> None:
        self._exhausted_sites.clear()

    def is_site_exhausted(self, site: str) -> bool:
        return str(site or "").strip().lower() in self._exhausted_sites

    def mark_page_visited(self, site: str, query_str: str, page: int) -> None:
        p = int(page)
        if p <= 0:
            return
        key = self._page_pool_key(site, query_str)
        self._visited_pages.setdefault(key, set()).add(p)

    def pick_random_page(self, site: str, query_str: str, total_pages: int) -> int | None:
        """基于站点返回的精确总页数，在 [1, total_pages] 内无放回随机抽取未访问页码。"""
        tp = int(total_pages)
        if tp <= 0:
            return None
        key = self._page_pool_key(site, query_str)
        self._query_total_pages[key] = tp
        visited = self._visited_pages.setdefault(key, set())
        valid_visited = {p for p in visited if 1 <= p <= tp}
        if len(valid_visited) >= tp:
            return None
        if len(valid_visited) < int(tp * 0.7):
            for _ in range(32):
                cand = random.randint(1, tp)
                if cand not in valid_visited:
                    visited.add(cand)
                    return cand
        remaining = [p for p in range(1, tp + 1) if p not in valid_visited]
        if not remaining:
            return None
        picked = random.choice(remaining)
        visited.add(picked)
        return picked

    def load_page_state(self, state: Any) -> None:
        if not isinstance(state, dict):
            return
        raw_totals = state.get("totals")
        if isinstance(raw_totals, dict):
            for k, v in raw_totals.items():
                try:
                    self._query_total_pages[str(k)] = max(0, int(v))
                except (TypeError, ValueError):
                    pass
        raw_visited = state.get("visited")
        if isinstance(raw_visited, dict):
            for k, arr in raw_visited.items():
                if isinstance(arr, list):
                    pages = set()
                    for item in arr:
                        try:
                            p = int(item)
                            if p > 0:
                                pages.add(p)
                        except (TypeError, ValueError):
                            pass
                    if pages:
                        self._visited_pages[str(k)] = pages

    def export_page_state(self, *, max_queries: int = 64, max_pages_per_query: int = 400) -> dict[str, Any]:
        keys = list(self._query_total_pages.keys())[-max_queries:]
        totals = {k: int(self._query_total_pages[k]) for k in keys}
        visited: dict[str, list[int]] = {}
        for k in keys:
            vs = self._visited_pages.get(k)
            if vs:
                visited[k] = sorted(vs)[-max_pages_per_query:]
        return {"totals": totals, "visited": visited}

    async def _throttled_get(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        auth: tuple[str, str] | None = None,
        headers: dict[str, str] | None = None,
        delay: float = 0.8,
        concurrency: int = 2,
    ) -> httpx.Response | None:
        host = (urlparse(url).hostname or "").lower()
        lease_id: str | None = None
        if self._rl and host:
            ticket = await self._rl.acquire(host, delay=delay, concurrency=concurrency)
            if ticket:
                wait_s = float(ticket.get("wait") or 0.0)
                lease_id = ticket.get("lease_id")
                if wait_s > 0.05:
                    if wait_s >= 2.0 and self.on_cooldown:
                        self.on_cooldown(wait_s)
                    await asyncio.sleep(min(wait_s, 60.0))
        try:
            resp = await client.get(url, params=params, auth=auth, headers=headers)
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After") or 12.0)
                retry_after = max(3.0, min(retry_after, 60.0))
                if self._rl and host:
                    await self._rl.report_backoff(host, retry_after)
                if self.on_cooldown:
                    self.on_cooldown(retry_after)
                await asyncio.sleep(retry_after)
                return None
            if resp.status_code != 200:
                self.failed_requests += 1
                return None
            if resp.content:
                self.total_bytes += len(resp.content)
            return resp
        except Exception:
            self.failed_requests += 1
            return None
        finally:
            if self._rl and host and lease_id:
                await self._rl.release(host, lease_id)

    async def fetch_page(
        self,
        client: httpx.AsyncClient,
        site: str,
        *,
        positive_tags: list[str],
        negative_tags: list[str],
        page: int = 1,
        limit: int = 24,
        session_lexicon: dict[str, Any] | None = None,
        random_page: bool = False,
    ) -> list[BooruCandidate]:
        site_key = str(site or "").lower().strip()
        adapter = get_source(site_key)
        if adapter is None:
            return []
        try:
            items, compiled_query = await adapter.fetch_page(
                self,
                client,
                positive_tags=positive_tags,
                negative_tags=negative_tags,
                page=page,
                limit=limit,
                resolver=self.tag_resolver,
                session_lexicon=session_lexicon,
                random_page=random_page,
            )
        except TypeError:
            items, compiled_query = await adapter.fetch_page(
                self,
                client,
                positive_tags=positive_tags,
                negative_tags=negative_tags,
                page=page,
                limit=limit,
                resolver=self.tag_resolver,
                session_lexicon=session_lexicon,
            )
        if compiled_query:
            self.last_site_queries[site_key] = compiled_query
        return items

    async def download_bytes(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        delay: float = 0.08,
        concurrency: int = 6,
    ) -> bytes | None:
        req_headers = headers
        host = (urlparse(url).hostname or "").lower()
        if req_headers is None and ("pximg.net" in host or "pixiv.net" in host):
            req_headers = build_pixiv_headers(self.pixiv_cookies, accept_json=False)
        resp = await self._throttled_get(
            client, url, headers=req_headers, delay=delay, concurrency=concurrency
        )
        if resp is None or not resp.content:
            return None
        self.downloaded_files += 1
        return resp.content

    def save_preview_to_staging(
        self,
        cand: BooruCandidate,
        raw_bytes: bytes,
        staging_dir: str,
        *,
        score: float | None = None,
    ) -> str | None:
        """将已下载的高清晰度压缩图以站点热度为前缀原子落盘至 staging/，不提前下载原图。"""
        if not raw_bytes:
            return None
        os.makedirs(staging_dir, exist_ok=True)
        # 根据魔数识别扩展名
        ext = ".jpg"
        if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            ext = ".png"
        elif raw_bytes.startswith((b"GIF87a", b"GIF89a")):
            ext = ".gif"
        elif raw_bytes.startswith(b"RIFF") and raw_bytes[8:12] == b"WEBP":
            ext = ".webp"
        if score is not None:
            fname = f"{int(round(float(score)))}_{cand.source_site}_{cand.source_work_id}_preview{ext}"
        else:
            fname = f"{cand.source_site}_{cand.source_work_id}_preview{ext}"
        final_path = os.path.join(staging_dir, fname)
        part_path = final_path + ".part"
        with open(part_path, "wb") as f:
            f.write(raw_bytes)
        os.replace(part_path, final_path)
        return final_path

    async def download_candidate_original(
        self,
        client: httpx.AsyncClient,
        cand: BooruCandidate,
    ) -> tuple[bytes | None, str]:
        """按站点适配器下载单张候选原图（仅用户显式入库/收藏时按需调用）。"""
        adapter = get_source(cand.source_site)
        if adapter is not None:
            return await adapter.download_original(self, client, cand)
        data = await self.download_bytes(client, cand.original_url)
        return data, cand.ext or ".jpg"


__all__ = [
    "BooruCandidate",
    "BooruWanderer",
    "DEFAULT_UA",
    "GENERIC_BOORU_TAGS",
    "IMAGE_EXTS",
    "_parse_danbooru_posts",
]
