"""
Pixiv 图源适配器 (plugins/hunter/sources/pixiv.py)。

特性：
- 声明方言族 ("pixiv",) 与 supports_or=True
- 主查询组仅对每个概念使用【严格同义词】拼装 Pixiv 原生 OR 语法（例如 `(白髪 OR 白发) ロリ`）
- 无结果时自动依次降级：缩减核心词 -> 启用近义词 fallback.pixiv 扩词（如 `銀髪`）
- 自动复用 plugins/pixiv/config.json 登录态 Cookies，携带 Referer 防盗链
- 原图下载仅在用户入库/收藏时按需调用，支持 .jpg/.png/.gif 自动回退与 /pages 直链兜底
"""

from __future__ import annotations

import asyncio
import itertools
import json
import math
import os
import re
from typing import Any
from urllib.parse import quote

import httpx

from ..tag_resolver import TagResolver, default_tag_resolver
from .base import (
    GENERIC_BOORU_TAGS,
    BaseHuntSource,
    BooruCandidate,
    SiteCapabilities,
    parse_iso_ts,
    select_positive_tag_pair,
)

PIXIV_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/136.0.0.0 Safari/537.36"
)
PIXIV_REFERER = "https://www.pixiv.net/"


def load_pixiv_cookies(project_root: str) -> str:
    cfg_path = os.path.join(project_root, "plugins", "pixiv", "config.json")
    if not os.path.isfile(cfg_path):
        return ""
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return str(((data.get("auth") or {}).get("cookies")) or "").strip()
    except Exception:
        return ""


def build_pixiv_headers(cookies: str = "", *, accept_json: bool = False) -> dict[str, str]:
    headers = {
        "User-Agent": PIXIV_UA,
        "Referer": PIXIV_REFERER,
    }
    if accept_json:
        headers["Accept"] = "application/json"
    if cookies:
        headers["Cookie"] = cookies
    return headers


def _format_pixiv_or_clause(terms: list[str]) -> str:
    cleaned = [t.strip() for t in terms if t and t.strip()]
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return cleaned[0]
    return "(" + " OR ".join(cleaned) + ")"


def compile_pixiv_query_word(
    positive_tags: list[str],
    negative_tags: list[str],
    *,
    resolver: TagResolver | None = None,
    session_lexicon: dict[str, Any] | None = None,
    include_fallback: bool = False,
    max_concepts: int = 2,
) -> str:
    """编译 Pixiv 检索词：最多两项正向概念的严格同义词 OR 组（负面标签仅作第一道本地初筛，不拼入检索式）。"""
    _ = negative_tags
    r = resolver or default_tag_resolver()
    cap = min(2, max(1, int(max_concepts or 2)))
    ordered_pos = [
        t for t in (positive_tags or []) if str(t).strip() and str(t).strip().lower() not in GENERIC_BOORU_TAGS
    ]
    if not ordered_pos:
        ordered_pos = [t for t in (positive_tags or []) if str(t).strip()]

    clauses: list[str] = []
    seen_clause: set[str] = set()
    for t in ordered_pos:
        if len(clauses) >= cap:
            break
        terms = r.resolve_for_dialects(
            t,
            ("pixiv",),
            session_lexicon=session_lexicon,
            include_fallback=include_fallback,
            max_terms=3 if include_fallback else 2,
        )
        clause = _format_pixiv_or_clause(terms)
        if clause and clause.lower() not in seen_clause:
            seen_clause.add(clause.lower())
            clauses.append(clause)

    if not clauses:
        return ""

    return " ".join(clauses).strip()


def _thumb_to_review_url(thumb_url: str) -> str:
    """将 Pixiv 搜索列表返回的缩略图 URL 统一转换为 1200px 清晰压缩图 (img-master)。"""
    u = str(thumb_url or "").strip()
    if not u:
        return ""
    u = re.sub(r"/c/[^/]+/(?:custom-thumb|img-master)/", "/img-master/", u)
    u = re.sub(r"_(?:custom1200|square1200|master1200)\.[A-Za-z0-9]+$", "_master1200.jpg", u)
    return u


def _thumb_to_original_url(thumb_url: str) -> str:
    u = str(thumb_url or "").strip()
    if not u:
        return ""
    u = re.sub(r"/c/[^/]+/(?:custom-thumb|img-master)/", "/img-original/", u)
    u = re.sub(r"_(?:custom1200|square1200|master1200)(\.[A-Za-z0-9]+)$", r"\1", u)
    return u


def parse_pixiv_search_items(
    body: Any,
    *,
    filter_ai: bool = True,
    candidate_cls: Any = BooruCandidate,
) -> list[Any]:
    if not isinstance(body, dict):
        return []
    container = body.get("illustManga") or body.get("illust") or {}
    raw_list = container.get("data") if isinstance(container, dict) else []
    if not isinstance(raw_list, list):
        return []

    out: list[Any] = []
    for it in raw_list:
        if not isinstance(it, dict) or it.get("isAdContainer"):
            continue
        if int(it.get("illustType") or 0) == 2:
            continue
        if filter_ai and int(it.get("aiType") or 0) == 2:
            continue

        pid = str(it.get("id") or "").strip()
        thumb_url = str(it.get("url") or "").strip()
        if not pid or not thumb_url:
            continue

        compressed_url = _thumb_to_review_url(thumb_url)
        orig_url = _thumb_to_original_url(thumb_url)
        ext = os.path.splitext(orig_url.split("?", 1)[0])[1].lower()
        if ext not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
            ext = ".jpg"

        raw_tags = it.get("tags") or []
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]
        artist_name = str(it.get("userName") or "pixiv").strip() or "pixiv"
        title = str(it.get("title") or f"pixiv_{pid}").strip() or f"pixiv_{pid}"

        raw_like = it.get("likeCount") if it.get("likeCount") is not None else it.get("like_count")
        try:
            like_count = max(0, int(raw_like)) if raw_like is not None else 0
        except (TypeError, ValueError):
            like_count = 0

        out.append(
            candidate_cls(
                source_site="pixiv",
                source_work_id=pid,
                source_url=f"https://www.pixiv.net/artworks/{pid}",
                title=title,
                artist_name=artist_name,
                preview_url=compressed_url or orig_url,
                original_url=orig_url,
                tags=tags,
                score=like_count,
                width=int(it.get("width") or 0),
                height=int(it.get("height") or 0),
                published_at=parse_iso_ts(it.get("createDate")),
                ext=ext,
                review_url=compressed_url or orig_url,
            )
        )
    return out


async def download_pixiv_original(
    wanderer: Any,
    client: httpx.AsyncClient,
    cand: Any,
    cookies: str = "",
) -> tuple[bytes | None, str]:
    img_headers = build_pixiv_headers(cookies, accept_json=False)
    base_url = str(cand.original_url or "").strip()
    cur_ext = str(getattr(cand, "ext", "") or ".jpg").lower()

    if base_url:
        data = await wanderer.download_bytes(client, base_url, headers=img_headers)
        if data:
            return data, cur_ext

        stem, old_ext = os.path.splitext(base_url)
        for alt_ext in (".png", ".jpg", ".gif"):
            if alt_ext == old_ext.lower():
                continue
            data = await wanderer.download_bytes(client, stem + alt_ext, headers=img_headers)
            if data:
                return data, alt_ext

    pid = str(cand.source_work_id or "").strip()
    if pid and cookies:
        pages_url = f"https://www.pixiv.net/ajax/illust/{pid}/pages?lang=zh"
        resp = await wanderer._throttled_get(
            client,
            pages_url,
            headers=build_pixiv_headers(cookies, accept_json=True),
            delay=0.4,
            concurrency=2,
        )
        if resp is not None:
            try:
                body = (resp.json() or {}).get("body") or []
                if isinstance(body, list) and body and isinstance(body[0], dict):
                    real_url = str(((body[0].get("urls") or {}).get("original")) or "").strip()
                    if real_url:
                        data = await wanderer.download_bytes(client, real_url, headers=img_headers)
                        if data:
                            ext = os.path.splitext(real_url.split("?", 1)[0])[1].lower() or ".jpg"
                            return data, ext
            except Exception:
                pass

    return None, cur_ext


class PixivSource(BaseHuntSource):
    site_id = "pixiv"
    capabilities = SiteCapabilities(
        dialects=("pixiv",),
        supports_or=True,
        supports_negation=False,
        max_query_tags=2,
        default_min_score=100,
    )

    async def _enrich_like_counts(
        self,
        wanderer: Any,
        client: httpx.AsyncClient,
        items: list[BooruCandidate],
        headers: dict[str, str],
    ) -> None:
        """为搜索列表未携带 likeCount 的 Pixiv 候选补查作品详情点赞数并缓存。"""
        if not items:
            return
        cache: dict[str, int] | None = getattr(wanderer, "_pixiv_like_cache", None)
        if cache is None:
            cache = {}
            wanderer._pixiv_like_cache = cache

        need_fetch: list[BooruCandidate] = []
        for cand in items:
            if int(cand.score or 0) > 0:
                cache[cand.source_work_id] = int(cand.score)
                continue
            cached = cache.get(cand.source_work_id)
            if cached is not None:
                cand.score = cached
            else:
                need_fetch.append(cand)

        if not need_fetch:
            return

        sem = asyncio.Semaphore(4)

        async def _fetch_one(cand: BooruCandidate) -> None:
            pid = str(cand.source_work_id or "").strip()
            if not pid:
                return
            async with sem:
                resp = await wanderer._throttled_get(
                    client,
                    f"https://www.pixiv.net/ajax/illust/{pid}",
                    params={"lang": "zh"},
                    headers=headers,
                    delay=0.15,
                    concurrency=4,
                )
            likes = 0
            if resp is not None:
                try:
                    payload = resp.json()
                    body = payload.get("body") if isinstance(payload, dict) else None
                    if isinstance(body, dict):
                        raw = body.get("likeCount")
                        if raw is None:
                            raw = body.get("bookmarkCount")
                        if raw is not None:
                            likes = max(0, int(raw))
                except Exception:
                    likes = 0
            cache[pid] = likes
            cand.score = likes

        await asyncio.gather(*(_fetch_one(c) for c in need_fetch))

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
        cookies = str(getattr(wanderer, "pixiv_cookies", "") or "").strip()
        if not cookies:
            if hasattr(wanderer, "mark_site_exhausted"):
                wanderer.mark_site_exhausted("pixiv")
            return [], ""
        cfg = getattr(wanderer, "cfg", None) or {}
        filter_ai = bool(cfg.get("pixiv_filter_ai", True))

        cleaned_pos = [str(t).strip() for t in (positive_tags or []) if str(t).strip()]
        if not cleaned_pos:
            if hasattr(wanderer, "mark_site_exhausted"):
                wanderer.mark_site_exhausted("pixiv")
            return [], ""

        headers = build_pixiv_headers(cookies, accept_json=True)

        async def _query_word(word: str, req_page: int) -> tuple[list[BooruCandidate], int | None]:
            if not word:
                return [], None
            url = f"https://www.pixiv.net/ajax/search/artworks/{quote(word, safe='')}"
            params = {
                "word": word,
                "order": "date_d",
                "mode": "all",
                "p": max(1, int(req_page)),
                "s_mode": "s_tag",
                "type": "illust_and_ugoira",
                "lang": "zh",
            }
            if filter_ai:
                params["ai_type"] = "1"
            resp = await wanderer._throttled_get(
                client,
                url,
                params=params,
                headers=headers,
                delay=0.9,
                concurrency=2,
            )
            if resp is None:
                return [], None
            try:
                payload = resp.json()
            except Exception:
                return [], None
            if not isinstance(payload, dict) or payload.get("error"):
                return [], None
            body = payload.get("body")
            total_count: int | None = None
            if isinstance(body, dict):
                container = body.get("illustManga") or body.get("illust") or {}
                if isinstance(container, dict) and container.get("total") is not None:
                    try:
                        total_count = max(0, int(container.get("total")))
                    except (TypeError, ValueError):
                        total_count = None
            items = parse_pixiv_search_items(
                body,
                filter_ai=filter_ai,
                candidate_cls=BooruCandidate,
            )
            return items[:limit], total_count

        async def _fetch_word_with_random(word: str, cur_site_page: int) -> tuple[list[BooruCandidate], str]:
            """返回 (items, status)：status 为 'fetched' / 'empty_zero' / 'exhausted'。"""
            if not word:
                return [], "empty_zero"
            if random_page and hasattr(wanderer, "pick_random_page"):
                cached_tp = wanderer.get_cached_total_pages("pixiv", word)
                if cached_tp is not None:
                    if cached_tp <= 0:
                        return [], "empty_zero"
                    picked = wanderer.pick_random_page("pixiv", word, cached_tp)
                    if picked is None:
                        return [], "exhausted"
                    items, total_count = await _query_word(word, picked)
                    if total_count is not None:
                        new_tp = min(1000, math.ceil(total_count / 60)) if total_count > 0 else 0
                        wanderer.set_total_pages("pixiv", word, new_tp)
                    return items, "fetched"
                items, total_count = await _query_word(word, 1)
                if total_count is not None:
                    tp = min(1000, math.ceil(total_count / 60)) if total_count > 0 else 0
                    wanderer.set_total_pages("pixiv", word, tp)
                    wanderer.mark_page_visited("pixiv", word, 1)
                elif items:
                    wanderer.mark_page_visited("pixiv", word, 1)
                return items, "fetched"
            items, _ = await _query_word(word, cur_site_page)
            return items, "fetched"

        async def _run_pair(pair_pos: list[str], cur_site_page: int) -> tuple[list[BooruCandidate], str, bool]:
            """对单个正向标签组合依次尝试主查询与降级词；返回 (items, used_word, did_fetch)。"""
            primary_word = compile_pixiv_query_word(
                pair_pos, [], resolver=resolver, session_lexicon=session_lexicon,
                include_fallback=False, max_concepts=2,
            )
            if not primary_word:
                return [], "", False
            used_word = primary_word
            items, status = await _fetch_word_with_random(primary_word, cur_site_page)
            did_fetch = status == "fetched"

            if not items and status != "exhausted":
                fb_word = compile_pixiv_query_word(
                    pair_pos, [], resolver=resolver, session_lexicon=session_lexicon,
                    include_fallback=True, max_concepts=2,
                )
                if fb_word and fb_word != used_word:
                    used_word = fb_word
                    items, status = await _fetch_word_with_random(fb_word, cur_site_page)
                    did_fetch = did_fetch or (status == "fetched")

            if not items and status != "exhausted" and (random_page or cur_site_page == 1) and len(pair_pos) >= 2:
                single_word = compile_pixiv_query_word(
                    [pair_pos[0]], [], resolver=resolver, session_lexicon=session_lexicon,
                    include_fallback=True, max_concepts=1,
                )
                if single_word and single_word != used_word:
                    used_word = single_word
                    items, status = await _fetch_word_with_random(single_word, cur_site_page)
                    did_fetch = did_fetch or (status == "fetched")
            return items, used_word, did_fetch

        if random_page and hasattr(wanderer, "pick_random_page"):
            pool = [t for t in cleaned_pos if t.lower() not in GENERIC_BOORU_TAGS] or cleaned_pos
            all_pairs = [list(pool)] if len(pool) <= 2 else [list(p) for p in itertools.combinations(pool, 2)]
            start_idx = (max(1, int(page or 1)) - 1) % len(all_pairs)
            for pair_pos in all_pairs[start_idx:] + all_pairs[:start_idx]:
                items, used_word, did_fetch = await _run_pair(pair_pos, 1)
                if not did_fetch:
                    continue
                if hasattr(wanderer, "clear_site_exhausted"):
                    wanderer.clear_site_exhausted("pixiv")
                if items:
                    await self._enrich_like_counts(wanderer, client, items, headers)
                return items, used_word
            if hasattr(wanderer, "mark_site_exhausted"):
                wanderer.mark_site_exhausted("pixiv")
            return [], ""

        pair_pos, site_page = select_positive_tag_pair(cleaned_pos, page)
        if not pair_pos:
            return [], ""
        items, used_word, _ = await _run_pair(pair_pos, site_page)
        if items:
            await self._enrich_like_counts(wanderer, client, items, headers)
        return items, used_word

    async def download_original(
        self,
        wanderer: Any,
        client: httpx.AsyncClient,
        cand: BooruCandidate,
    ) -> tuple[bytes | None, str]:
        cookies = str(getattr(wanderer, "pixiv_cookies", "") or "").strip()
        return await download_pixiv_original(wanderer, client, cand, cookies=cookies)
