"""
Twitter / X GraphQL 时间线与推文媒体无损解析器 (plugins/twitter/graphql_parser.py)。
"""

from __future__ import annotations

import html
import json
from typing import Any

from utils import try_paths

try:
    from .graphql_models import (
        CapturedPacket,
        Media,
        PacketResult,
        _SKIP_ENTRY_PREFIXES,
        _extract_best_video_url,
        _extract_best_video_variant,
        _extract_media_dimensions,
        _format_image_url,
        _parse_twitter_created_at,
        _parse_user_profile_dict,
        _unwrap_tweet_result,
    )
except ImportError:
    from graphql_models import (
        CapturedPacket,
        Media,
        PacketResult,
        _SKIP_ENTRY_PREFIXES,
        _extract_best_video_url,
        _extract_best_video_variant,
        _extract_media_dimensions,
        _format_image_url,
        _parse_twitter_created_at,
        _parse_user_profile_dict,
        _unwrap_tweet_result,
    )

__all__ = [
    "CapturedPacket",
    "Media",
    "PacketResult",
    "_SKIP_ENTRY_PREFIXES",
    "_extract_best_video_url",
    "_extract_best_video_variant",
    "_extract_media_dimensions",
    "_format_image_url",
    "_parseMedia",
    "_parsePocket",
    "_parsePocketDetail",
    "_parse_twitter_created_at",
    "_parse_user_profile_dict",
    "_unwrap_tweet_result",
]


def _resolve_entry_id(raw_entry_id: Any, tweet_result: dict, legacy: dict) -> str | None:
    """优先使用与历史文件命名一致的 entryId 末尾推文 ID，否则回退至 rest_id / id_str。"""
    if isinstance(raw_entry_id, str) and raw_entry_id:
        candidate = raw_entry_id.split("-")[-1]
        if candidate.isdigit():
            return candidate
    fallback_id = tweet_result.get("rest_id") or legacy.get("id_str")
    if fallback_id:
        return str(fallback_id)
    if isinstance(raw_entry_id, str) and raw_entry_id:
        return raw_entry_id.split("-")[-1]
    return None


def _populate_media_attachments(like: Media, medias: list[Any]) -> set[str]:
    media_short_urls: set[str] = set()
    for media in medias:
        if not isinstance(media, dict):
            continue
        m_short = media.get("url")
        if isinstance(m_short, str) and m_short:
            media_short_urls.add(m_short)
        m_w, m_h = _extract_media_dimensions(media)
        m_alt = str(media.get("ext_alt_text") or "")
        m_raw_type = str(media.get("type") or "photo")

        if "video_info" in media and isinstance(media["video_info"], dict):
            vinfo = media["video_info"]
            video_url, bitrate = _extract_best_video_variant(vinfo)
            if video_url:
                like.videos.append(video_url)
                like.video_metas.append(
                    {
                        "original_url": video_url,
                        "media_type": "gif" if m_raw_type == "animated_gif" else "video",
                        "width": m_w,
                        "height": m_h,
                        "duration_ms": int(vinfo.get("duration_millis") or 0),
                        "bitrate": bitrate,
                        "alt_text": m_alt,
                    }
                )
        elif "media_url_https" in media and media["media_url_https"]:
            img_url = _format_image_url(media["media_url_https"])
            like.images.append(img_url)
            like.image_metas.append(
                {
                    "original_url": img_url,
                    "media_type": "image",
                    "width": m_w,
                    "height": m_h,
                    "duration_ms": 0,
                    "bitrate": 0,
                    "alt_text": m_alt,
                }
            )
    return media_short_urls


def _populate_text_and_tags(
    like: Media,
    tweet_result: dict,
    src_tweet: dict,
    legacy: dict,
    src_legacy: dict,
    media_short_urls: set[str],
) -> None:
    src_details = src_tweet.get("details") if isinstance(src_tweet.get("details"), dict) else {}
    details = tweet_result.get("details") if isinstance(tweet_result.get("details"), dict) else {}

    note_res = try_paths(src_tweet, ("note_tweet", "note_tweet_results", "result")) or try_paths(
        tweet_result, ("note_tweet", "note_tweet_results", "result")
    )
    if isinstance(note_res, dict) and isinstance(note_res.get("text"), str):
        raw_text = note_res["text"]
        note_entities = note_res.get("entity_set") if isinstance(note_res.get("entity_set"), dict) else {}
    else:
        raw_text = str(
            src_details.get("full_text")
            or src_legacy.get("full_text")
            or src_legacy.get("text")
            or details.get("full_text")
            or legacy.get("full_text")
            or ""
        )
        note_entities = {}

    url_entities: list[dict] = []
    for ent_src in (
        src_tweet.get("url_entities") or [],
        tweet_result.get("url_entities") or [],
        try_paths(src_legacy, ("entities", "urls")) or [],
        try_paths(legacy, ("entities", "urls")) or [],
        note_entities.get("urls") or [],
    ):
        if isinstance(ent_src, list):
            url_entities.extend(x for x in ent_src if isinstance(x, dict))

    expanded_urls: list[dict[str, str]] = []
    seen_expanded: set[str] = set()
    for uobj in url_entities:
        short_u = str(uobj.get("url") or "")
        exp_u = str(uobj.get("expanded_url") or short_u)
        disp_u = str(uobj.get("display_url") or exp_u)
        if short_u and exp_u:
            raw_text = raw_text.replace(short_u, exp_u)
        if exp_u and exp_u not in seen_expanded:
            seen_expanded.add(exp_u)
            expanded_urls.append({"url": short_u, "expanded_url": exp_u, "display_url": disp_u})

    for ms in media_short_urls:
        raw_text = raw_text.replace(ms, "")

    like.content_text = html.unescape(raw_text).strip()
    like.expanded_urls = expanded_urls

    hashtags: list[str] = []
    seen_tags: set[str] = set()
    for tag_src in (
        src_details.get("hashtag_entities") or [],
        details.get("hashtag_entities") or [],
        try_paths(src_legacy, ("entities", "hashtags")) or [],
        try_paths(legacy, ("entities", "hashtags")) or [],
        note_entities.get("hashtags") or [],
    ):
        if isinstance(tag_src, list):
            for tobj in tag_src:
                if isinstance(tobj, dict):
                    t_txt = str(tobj.get("text") or tobj.get("tag") or "").strip()
                    if t_txt and t_txt.lower() not in seen_tags:
                        seen_tags.add(t_txt.lower())
                        hashtags.append(t_txt)
    like.hashtags = hashtags


def _populate_author_and_metrics(
    like: Media,
    entry_id: str,
    tweet_result: dict,
    src_tweet: dict,
    src_legacy: dict,
    is_retweet: bool,
) -> None:
    src_counts = src_tweet.get("counts") if isinstance(src_tweet.get("counts"), dict) else {}
    src_details = src_tweet.get("details") if isinstance(src_tweet.get("details"), dict) else {}
    details = tweet_result.get("details") if isinstance(tweet_result.get("details"), dict) else {}

    author_user_res = try_paths(src_tweet, ("core", "user_results", "result")) or try_paths(
        tweet_result, ("core", "user_results", "result")
    )
    if isinstance(author_user_res, dict):
        like.author_external_id = str(author_user_res.get("rest_id") or src_legacy.get("user_id_str") or "")
        like.author_handle = str(
            try_paths(author_user_res, ("core", "screen_name"), ("legacy", "screen_name")) or ""
        )
        like.author_name = str(
            try_paths(author_user_res, ("core", "name"), ("legacy", "name")) or ""
        )
        ava = str(
            try_paths(author_user_res, ("avatar", "image_url"), ("legacy", "profile_image_url_https")) or ""
        )
        like.author_avatar_url = ava.replace("_normal.", "_400x400.").replace("_bigger.", "_400x400.")
    else:
        like.author_external_id = str(src_legacy.get("user_id_str") or "")

    like.lang = str(src_legacy.get("lang") or "")
    like.reply_count = int(src_counts.get("reply_count") or src_legacy.get("reply_count") or 0)
    like.retweet_count = int(src_counts.get("retweet_count") or src_legacy.get("retweet_count") or 0)
    like.like_count = int(src_counts.get("favorite_count") or src_legacy.get("favorite_count") or 0)
    like.bookmark_count = int(src_counts.get("bookmark_count") or src_legacy.get("bookmark_count") or 0)
    raw_views = try_paths(src_tweet, ("views", "count")) or try_paths(tweet_result, ("views", "count"))
    if raw_views is not None and str(raw_views).isdigit():
        like.view_count = int(raw_views)

    like.is_retweet = is_retweet
    quoted_id = (
        src_legacy.get("quoted_status_id_str")
        or try_paths(src_tweet, ("quoted_status_result", "result", "rest_id"))
        or try_paths(src_tweet, ("quoted_status_result", "result", "tweet", "rest_id"))
        or ""
    )
    like.quoted_work_id = str(quoted_id)
    like.is_sensitive = bool(src_legacy.get("possibly_sensitive", False))
    created_raw = (
        src_details.get("created_at_ms")
        or src_legacy.get("created_at")
        or details.get("created_at_ms")
    )
    like.published_at = _parse_twitter_created_at(created_raw, entry_id)
    like.extra_metadata = {
        "rest_id": str(src_tweet.get("rest_id") or entry_id),
        "conversation_id_str": str(src_legacy.get("conversation_id_str") or ""),
        "quote_count": int(src_counts.get("quote_count") or src_legacy.get("quote_count") or 0),
    }


def _parseMedia(dic) -> Media | None:
    if not isinstance(dic, dict):
        return None

    raw_entry_id = dic.get("entryId") or dic.get("entry_id") or ""
    if isinstance(raw_entry_id, str) and raw_entry_id.startswith(_SKIP_ENTRY_PREFIXES):
        return None

    tweet_result = try_paths(
        dic,
        ("item", "itemContent", "tweet_results", "result"),
        ("item", "item_content", "tweet_results", "result"),
        ("content", "itemContent", "tweet_results", "result"),
        ("content", "item_content", "tweet_results", "result"),
        ("itemContent", "tweet_results", "result"),
        ("item_content", "tweet_results", "result"),
    )
    tweet_result = _unwrap_tweet_result(tweet_result)
    if not isinstance(tweet_result, dict):
        return None

    legacy = tweet_result.get("legacy") if isinstance(tweet_result.get("legacy"), dict) else {}

    entry_id = _resolve_entry_id(raw_entry_id, tweet_result, legacy)
    if not entry_id:
        return None

    rt_result = _unwrap_tweet_result(
        try_paths(legacy, ("retweeted_status_result", "result"))
        or try_paths(tweet_result, ("retweeted_status_result", "result"))
    )
    is_retweet = isinstance(rt_result, dict)
    src_tweet = rt_result if is_retweet else tweet_result
    src_legacy = src_tweet.get("legacy") if isinstance(src_tweet.get("legacy"), dict) else legacy

    medias = (
        tweet_result.get("media_entities2")
        or try_paths(legacy, ("extended_entities", "media"), ("entities", "media"))
    )
    if not medias and is_retweet:
        medias = (
            src_tweet.get("media_entities2")
            or try_paths(src_legacy, ("extended_entities", "media"), ("entities", "media"))
        )
    if not isinstance(medias, list) or not medias:
        return None

    like = Media(entry_id)
    media_short_urls = _populate_media_attachments(like, medias)
    if not like.images and not like.videos:
        return None

    _populate_text_and_tags(like, tweet_result, src_tweet, legacy, src_legacy, media_short_urls)
    _populate_author_and_metrics(like, entry_id, tweet_result, src_tweet, src_legacy, is_retweet)
    return like


def _find_timeline_instructions(pocket: dict) -> list[Any] | None:
    """兼容旧版 V1 与新版 Relay V2 GraphQL 响应，定位时间线 instructions 列表。"""
    instructions = try_paths(
        pocket,
        ("data", "user", "result", "timeline", "timeline", "instructions"),
        ("data", "user", "result", "timeline_v2", "timeline", "instructions"),
        ("data", "user_result_by_rest_id", "result", "favorites_by_time_timeline_v2", "timeline", "instructions"),
        ("data", "user_result_by_rest_id", "result", "timeline", "timeline", "instructions"),
        ("data", "user_result_by_rest_id", "result", "timeline_v2", "timeline", "instructions"),
        ("data", "user_result_by_screen_name", "result", "profile_user_photo_timeline", "timeline", "instructions"),
        ("data", "user_result_by_screen_name", "result", "profile_user_video_timeline", "timeline", "instructions"),
        ("data", "user_result_by_screen_name", "result", "profile_user_media_timeline", "timeline", "instructions"),
        ("data", "user_result_by_screen_name", "result", "profile_timeline_v2", "timeline", "instructions"),
        ("data", "user_result_by_screen_name", "result", "timeline", "timeline", "instructions"),
        ("data", "user_result_by_screen_name", "result", "timeline_v2", "timeline", "instructions"),
        ("data", "search_by_raw_query", "search_timeline", "timeline", "instructions"),
    )
    if isinstance(instructions, list):
        return instructions

    data = pocket.get("data")
    if not isinstance(data, dict):
        return None
    for root_key in ("user_result_by_rest_id", "user_result_by_screen_name", "user", "user_results"):
        user_res = try_paths(data, (root_key, "result"))
        if not isinstance(user_res, dict):
            continue
        for val in user_res.values():
            if not isinstance(val, dict):
                continue
            cand = try_paths(val, ("timeline", "instructions"), ("instructions",))
            if isinstance(cand, list):
                return cand
    return None


def _parsePocketDetail(pocket) -> PacketResult:
    """完整解析 Twitter/X GraphQL 时间线响应（兼容所有 instructions 结构、替换游标与错误包）"""
    if isinstance(pocket, (bytes, bytearray)):
        try:
            pocket = json.loads(pocket.decode("utf-8", errors="ignore"))
        except Exception:
            return PacketResult()
    elif isinstance(pocket, str):
        try:
            pocket = json.loads(pocket)
        except Exception:
            return PacketResult()

    if not isinstance(pocket, dict):
        return PacketResult()

    graphql_errors: list[str] = []
    rate_limited = False
    raw_errors = pocket.get("errors")
    if isinstance(raw_errors, list):
        for err in raw_errors:
            if not isinstance(err, dict):
                continue
            code = err.get("code")
            msg = str(err.get("message") or "").strip()
            if code == 88 or "rate limit" in msg.lower():
                rate_limited = True
            label = f"[{code}] {msg}" if code is not None else msg
            if label:
                graphql_errors.append(label)

    user_result = try_paths(
        pocket,
        ("data", "user", "result"),
        ("data", "user_result_by_rest_id", "result"),
        ("data", "user_result_by_screen_name", "result"),
        ("data", "user_results", "result"),
    )
    if isinstance(user_result, dict) and user_result.get("__typename") == "UserUnavailable":
        return PacketResult(user_unavailable=True, rate_limited=rate_limited, graphql_errors=graphql_errors)

    instructions = _find_timeline_instructions(pocket)
    if not isinstance(instructions, list):
        return PacketResult(has_timeline=False, rate_limited=rate_limited, graphql_errors=graphql_errors)

    result = PacketResult(has_timeline=True, rate_limited=rate_limited, graphql_errors=graphql_errors)
    seen_ids: set[str] = set()

    def _collect(item: dict) -> None:
        result.raw_entry_count += 1
        parsed = _parseMedia(item)
        if parsed is not None and parsed.entryId not in seen_ids:
            seen_ids.add(parsed.entryId)
            result.medias.append(parsed)

    def _handle_entry(entry: dict) -> None:
        eid = entry.get("entryId") or entry.get("entry_id") or ""
        cursor_type = try_paths(
            entry,
            ("content", "cursorType"),
            ("content", "cursor_type"),
            ("content", "itemContent", "cursorType"),
            ("content", "itemContent", "cursor_type"),
            ("content", "item_content", "cursorType"),
            ("content", "item_content", "cursor_type"),
        )
        is_bottom_cursor = (
            (isinstance(eid, str) and eid.startswith("cursor-bottom-"))
            or cursor_type == "Bottom"
        )
        if is_bottom_cursor:
            cursor_val = try_paths(
                entry,
                ("content", "value"),
                ("content", "itemContent", "value"),
                ("content", "item_content", "value"),
            )
            if isinstance(cursor_val, str) and cursor_val:
                result.bottom_cursor = cursor_val
            return

        if (isinstance(eid, str) and eid.startswith(_SKIP_ENTRY_PREFIXES)) or cursor_type in (
            "Top",
            "Bottom",
            "Gap",
            "ShowMore",
            "ShowMoreThreads",
        ):
            return

        sub_items = try_paths(
            entry,
            ("content", "items"),
            ("content", "moduleItems"),
            ("content", "module_items"),
        )
        if isinstance(sub_items, list):
            for sub in sub_items:
                if isinstance(sub, dict):
                    _collect(sub)
        else:
            _collect(entry)

    for inst in instructions:
        if not isinstance(inst, dict):
            continue
        inst_type = inst.get("type") or inst.get("__typename")
        if inst_type == "TimelineTerminateTimeline":
            if inst.get("direction") in ("Bottom", "TopAndBottom", None):
                result.terminated = True
            continue
        entries = inst.get("entries")
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict):
                    _handle_entry(entry)
        module_items = inst.get("moduleItems") or inst.get("module_items")
        if isinstance(module_items, list):
            for item in module_items:
                if isinstance(item, dict):
                    _collect(item)
        single_entry = inst.get("entry")
        if isinstance(single_entry, dict):
            _handle_entry(single_entry)

    return result


def _parsePocket(pocket) -> list[Media]:
    """向后兼容的数据包解析接口"""
    return _parsePocketDetail(pocket).medias
