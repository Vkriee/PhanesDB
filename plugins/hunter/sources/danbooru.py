"""Danbooru 图源适配器 (plugins/hunter/sources/danbooru.py)。"""

from __future__ import annotations

import asyncio
import itertools
import math
from typing import Any

import httpx

from ..tag_resolver import TagResolver
from .base import (
    GENERIC_BOORU_TAGS,
    IMAGE_EXTS,
    BaseHuntSource,
    BooruCandidate,
    SiteCapabilities,
    parse_iso_ts,
    select_positive_tag_pair,
)

# Danbooru 分级降级分数门槛：先搜高分，搜完当前分数所有标签页后再逐级降级，16 分搜完后停止
DANBOORU_SCORE_TIERS: tuple[int, ...] = (256, 128, 64, 32, 16)


def parse_danbooru_posts(raw_list: Any) -> list[BooruCandidate]:
    out: list[BooruCandidate] = []
    if not isinstance(raw_list, list):
        return out
    for it in raw_list:
        if not isinstance(it, dict):
            continue
        pid = str(it.get("id") or "").strip()
        file_url = str(it.get("file_url") or it.get("large_file_url") or "").strip()
        compressed_url = str(it.get("large_file_url") or file_url).strip()
        if not pid or not file_url:
            continue
        ext = "." + str(it.get("file_ext") or "").lower().lstrip(".")
        if ext not in IMAGE_EXTS:
            continue
        tags = str(it.get("tag_string") or "").split()
        artist = str(it.get("tag_string_artist") or "").split()
        artist_name = artist[0] if artist else "danbooru"
        out.append(
            BooruCandidate(
                source_site="danbooru",
                source_work_id=pid,
                source_url=f"https://danbooru.donmai.us/posts/{pid}",
                title=f"danbooru_{pid}",
                artist_name=artist_name,
                preview_url=compressed_url,
                original_url=file_url,
                tags=tags,
                score=int(it.get("score") or 0),
                width=int(it.get("image_width") or 0),
                height=int(it.get("image_height") or 0),
                published_at=parse_iso_ts(it.get("created_at")),
                ext=ext,
                review_url=compressed_url,
            )
        )
    return out


class DanbooruSource(BaseHuntSource):
    site_id = "danbooru"
    capabilities = SiteCapabilities(
        dialects=("danbooru",),
        supports_or=False,
        supports_negation=False,
        max_query_tags=3,
        default_min_score=0,
    )

    async def _resolve_aliases(
        self,
        wanderer: Any,
        client: httpx.AsyncClient,
        tags: list[str],
        *,
        auth: tuple[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> list[str]:
        cache: dict[str, str] | None = getattr(wanderer, "_danbooru_alias_cache", None)
        if cache is None:
            cache = {}
            wanderer._danbooru_alias_cache = cache

        cleaned = [raw_t.lower().strip().replace(" ", "_") for raw_t in tags if raw_t and raw_t.strip()]
        missing = list(dict.fromkeys(t for t in cleaned if t not in cache))

        if missing:
            sem = asyncio.Semaphore(4)

            async def _lookup_one(t: str) -> tuple[str, str]:
                mapped = t
                async with sem:
                    resp = await wanderer._throttled_get(
                        client,
                        "https://danbooru.donmai.us/tag_aliases.json",
                        params={"search[antecedent_name]": t, "search[status]": "active", "limit": 1},
                        auth=auth,
                        headers=headers,
                        delay=0.15,
                        concurrency=4,
                    )
                if resp is not None:
                    try:
                        arr = resp.json()
                        if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                            cons = str(arr[0].get("consequent_name") or "").strip().lower()
                            if cons:
                                mapped = cons
                    except Exception:
                        pass
                return t, mapped

            pairs = await asyncio.gather(*(_lookup_one(t) for t in missing))
            for orig_t, mapped_t in pairs:
                cache[orig_t] = mapped_t

        resolved: list[str] = []
        seen: set[str] = set()
        for t in cleaned:
            mapped = cache.get(t, t)
            if mapped and mapped not in seen:
                seen.add(mapped)
                resolved.append(mapped)
        return resolved

    async def _fetch_total_count(
        self,
        wanderer: Any,
        client: httpx.AsyncClient,
        query_str: str,
        *,
        auth: tuple[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> int | None:
        resp = await wanderer._throttled_get(
            client,
            "https://danbooru.donmai.us/counts/posts.json",
            params={"tags": query_str},
            auth=auth,
            headers=headers,
            delay=0.25,
            concurrency=2,
        )
        if resp is None:
            return None
        try:
            data = resp.json()
            if isinstance(data, dict):
                counts = data.get("counts")
                if isinstance(counts, dict) and counts.get("posts") is not None:
                    return max(0, int(counts["posts"]))
        except Exception:
            pass
        return None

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
        random_page: bool = False,
    ) -> tuple[list[BooruCandidate], str]:
        user = str(wanderer.cfg.get("danbooru_username") or "").strip()
        key = str(wanderer.cfg.get("danbooru_api_key") or "").strip()
        auth = (user, key) if (user and key) else None
        cookie_str = str(wanderer.auth_cfg.get("cookies") or "").strip()
        req_headers = {"Cookie": cookie_str} if (not auth and cookie_str) else None

        groups = self.compile_primary_terms(
            positive_tags,
            resolver,
            session_lexicon=session_lexicon,
            include_fallback=False,
            max_terms_per_concept=1,
        )
        raw_pos = [g[0] for g in groups if g]
        resolved_pos = await self._resolve_aliases(
            wanderer, client, raw_pos, auth=auth, headers=req_headers
        )
        if not resolved_pos:
            if hasattr(wanderer, "mark_site_exhausted"):
                wanderer.mark_site_exhausted("danbooru")
            return [], ""

        # 计算所有候选正向标签组合（单次最多 2 个正向标签，加上 score:>={tier} 共最多 3 个标签）
        pool = [t for t in resolved_pos if t.lower() not in GENERIC_BOORU_TAGS] or list(resolved_pos)
        if len(pool) <= 2:
            all_pairs: list[list[str]] = [list(pool)]
        else:
            all_pairs = [list(p) for p in itertools.combinations(pool, 2)]

        if random_page and hasattr(wanderer, "pick_random_page"):
            start_idx = (max(1, int(page or 1)) - 1) % len(all_pairs)
            ordered_pairs = all_pairs[start_idx:] + all_pairs[:start_idx]
            last_query_str = ""
            for tier in DANBOORU_SCORE_TIERS:
                score_tag = f"score:>={tier}"
                for pair in ordered_pairs:
                    query_str = " ".join([*pair[:2], score_tag])
                    last_query_str = query_str
                    cached_tp = wanderer.get_cached_total_pages("danbooru", query_str)
                    if cached_tp is None:
                        total = await self._fetch_total_count(
                            wanderer, client, query_str, auth=auth, headers=req_headers
                        )
                        if total is None:
                            cached_tp = 1
                        elif total <= 0:
                            cached_tp = 0
                        else:
                            cached_tp = min(1000, max(1, math.ceil(total / max(1, limit))))
                        wanderer.set_total_pages("danbooru", query_str, cached_tp)
                    picked = wanderer.pick_random_page("danbooru", query_str, cached_tp)
                    if picked is None:
                        continue
                    if hasattr(wanderer, "clear_site_exhausted"):
                        wanderer.clear_site_exhausted("danbooru")
                    resp = await wanderer._throttled_get(
                        client,
                        "https://danbooru.donmai.us/posts.json",
                        params={"tags": query_str, "page": picked, "limit": limit},
                        auth=auth,
                        headers=req_headers,
                        delay=1.0,
                    )
                    items = parse_danbooru_posts(resp.json()) if resp is not None else []
                    return items, query_str
            # 16 分及以上的全部标签页均已搜索完毕，标记站点耗尽并保留最后尝试的检索词供日志展示
            if hasattr(wanderer, "mark_site_exhausted"):
                wanderer.mark_site_exhausted("danbooru")
            return [], last_query_str

        pair_pos, site_page = select_positive_tag_pair(resolved_pos, page)
        if not pair_pos:
            return [], ""

        last_query_str = ""
        for tier in DANBOORU_SCORE_TIERS:
            query_str = " ".join([*pair_pos[:2], f"score:>={tier}"])
            last_query_str = query_str
            resp = await wanderer._throttled_get(
                client,
                "https://danbooru.donmai.us/posts.json",
                params={"tags": query_str, "page": site_page, "limit": limit},
                auth=auth,
                headers=req_headers,
                delay=1.0,
            )
            items = parse_danbooru_posts(resp.json()) if resp is not None else []
            if items or site_page > 1:
                return items, query_str
        return [], last_query_str
