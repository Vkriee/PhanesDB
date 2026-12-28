"""
哈基米图源适配器抽象基类与能力声明 (plugins/hunter/sources/base.py)。

后续新增任意图站（如 Gelbooru / Konachan / Zerochan / Twitter / E-Hentai 等）：
只需在 plugins/hunter/sources/ 下新建一个适配器并继承 BaseHuntSource，
声明自身支持的方言族（dialects）与查询能力（SiteCapabilities），
实现 fetch_page()（以及可选的 download_original()）并注册至 SOURCE_REGISTRY，
无需修改 AI 提示词、标签解析器、过滤管线或前端界面。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
import itertools
import os
from typing import Any
from urllib.parse import urlparse

import httpx

from ..tag_resolver import TagResolver

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}

GENERIC_BOORU_TAGS: set[str] = {
    "1girl",
    "1boy",
    "solo",
    "highres",
    "absurdres",
    "commentary_request",
    "translated",
}


@dataclass(frozen=True)
class SiteCapabilities:
    """图站标签检索能力声明。"""

    dialects: tuple[str, ...] = ("danbooru",)
    supports_or: bool = False
    supports_negation: bool = False
    max_query_tags: int = 4
    default_min_score: int = 0


@dataclass
class BooruCandidate:
    source_site: str
    source_work_id: str
    source_url: str
    title: str
    artist_name: str
    preview_url: str
    original_url: str
    tags: list[str]
    score: int
    width: int
    height: int
    published_at: int
    ext: str = ".jpg"
    review_url: str = ""


def parse_ext(url: str) -> str:
    path = urlparse(url).path.lower()
    _, ext = os.path.splitext(path)
    return ext if ext in IMAGE_EXTS else ".jpg"


def parse_iso_ts(raw: Any) -> int:
    if isinstance(raw, (int, float)):
        return int(raw)
    s = str(raw or "").strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except Exception:
        return 0


def select_positive_tag_pair(tags: list[str], page: int = 1) -> tuple[list[str], int]:
    """
    无论用户输入多少正向标签，单次站点检索最多只取两项的组合（C(n, 2) 轮询），
    并自动换算当前组合对应的站点翻页号，避免多标签交集导致结果骤减或跳过首页。
    """
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in tags or []:
        t = str(raw or "").strip().lstrip("#").strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            cleaned.append(t)
    if not cleaned:
        return [], max(1, int(page or 1))

    pool = [t for t in cleaned if t.lower() not in GENERIC_BOORU_TAGS] or cleaned
    p0 = max(1, int(page or 1)) - 1
    if len(pool) <= 2:
        return pool, p0 + 1

    pairs = list(itertools.combinations(pool, 2))
    pair_idx = p0 % len(pairs)
    site_page = (p0 // len(pairs)) + 1
    return list(pairs[pair_idx]), site_page


class BaseHuntSource(ABC):
    """统一可插拔图源适配器基类。"""

    site_id: str = ""
    capabilities: SiteCapabilities = SiteCapabilities()

    def compile_primary_terms(
        self,
        tags: list[str],
        resolver: TagResolver,
        session_lexicon: dict[str, Any] | None = None,
        *,
        include_fallback: bool = False,
        max_terms_per_concept: int = 1,
    ) -> list[list[str]]:
        """将概念标签列表按本站点声明的方言族编译为每概念的严格同义词组列表。"""
        groups: list[list[str]] = []
        seen_first: set[str] = set()
        for raw_t in tags or []:
            t = str(raw_t or "").strip().lstrip("#").strip()
            if not t:
                continue
            terms = resolver.resolve_for_dialects(
                t,
                self.capabilities.dialects,
                session_lexicon=session_lexicon,
                include_fallback=include_fallback,
                max_terms=max_terms_per_concept,
            )
            if not terms:
                continue
            head = terms[0].lower()
            if head in seen_first:
                continue
            seen_first.add(head)
            groups.append(terms)
        return groups

    @abstractmethod
    async def fetch_page(
        self,
        wanderer: Any,
        client: httpx.AsyncClient,
        *,
        positive_tags: list[str],
        negative_tags: list[str],
        page: int = 1,
        limit: int = 24,
        resolver: TagResolver,
        session_lexicon: dict[str, Any] | None = None,
    ) -> tuple[list[BooruCandidate], str]:
        """拉取单页候选，返回 (candidates, compiled_query_string)。"""
        raise NotImplementedError

    async def download_original(
        self,
        wanderer: Any,
        client: httpx.AsyncClient,
        cand: BooruCandidate,
    ) -> tuple[bytes | None, str]:
        """下载单张候选原图（仅用户显式入库/收藏时按需调用）。"""
        url = str(cand.original_url or "").strip()
        if not url:
            return None, cand.ext or ".jpg"
        data = await wanderer.download_bytes(client, url)
        return data, cand.ext or parse_ext(url)
