"""
哈基米图源适配器注册表 (plugins/hunter/sources/__init__.py)。
"""

from __future__ import annotations

from .base import BaseHuntSource, BooruCandidate, GENERIC_BOORU_TAGS, IMAGE_EXTS, SiteCapabilities
from .danbooru import DanbooruSource
from .pixiv import (
    PIXIV_REFERER,
    PIXIV_UA,
    PixivSource,
    build_pixiv_headers,
    compile_pixiv_query_word,
    download_pixiv_original,
    load_pixiv_cookies,
    parse_pixiv_search_items,
)

SOURCE_REGISTRY: dict[str, BaseHuntSource] = {}


def register_source(source: BaseHuntSource) -> None:
    sid = str(source.site_id or "").strip().lower()
    if sid:
        SOURCE_REGISTRY[sid] = source


def get_source(site_id: str) -> BaseHuntSource | None:
    return SOURCE_REGISTRY.get(str(site_id or "").strip().lower())


def list_sources() -> list[str]:
    return list(SOURCE_REGISTRY.keys())


register_source(PixivSource())
register_source(DanbooruSource())

__all__ = [
    "BaseHuntSource",
    "BooruCandidate",
    "SiteCapabilities",
    "GENERIC_BOORU_TAGS",
    "IMAGE_EXTS",
    "DanbooruSource",
    "PixivSource",
    "PIXIV_UA",
    "PIXIV_REFERER",
    "load_pixiv_cookies",
    "build_pixiv_headers",
    "compile_pixiv_query_word",
    "parse_pixiv_search_items",
    "download_pixiv_original",
    "SOURCE_REGISTRY",
    "register_source",
    "get_source",
    "list_sources",
]
