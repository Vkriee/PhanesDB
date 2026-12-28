"""
Twitter / X GraphQL 数据模型与基础字段解析辅助 (plugins/twitter/graphql_models.py)。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import email.utils
import html
from typing import Any

import config
from utils import try_paths

_SKIP_ENTRY_PREFIXES = (
    "cursor-top-",
    "cursor-bottom-",
    "who-to-follow-",
    "promoted-",
    "promotedTweet-",
)


class Media:
    __slots__ = (
        "entryId",
        "images",
        "videos",
        "image_metas",
        "video_metas",
        "content_text",
        "expanded_urls",
        "hashtags",
        "lang",
        "reply_count",
        "retweet_count",
        "like_count",
        "bookmark_count",
        "view_count",
        "is_retweet",
        "quoted_work_id",
        "is_sensitive",
        "published_at",
        "author_external_id",
        "author_handle",
        "author_name",
        "author_avatar_url",
        "extra_metadata",
    )

    def __init__(self, entryId: str | None = None):
        self.entryId = entryId
        self.images: list[str] = []
        self.videos: list[str] = []
        self.image_metas: list[dict[str, Any]] = []
        self.video_metas: list[dict[str, Any]] = []
        self.content_text: str = ""
        self.expanded_urls: list[dict[str, str]] = []
        self.hashtags: list[str] = []
        self.lang: str = ""
        self.reply_count: int = 0
        self.retweet_count: int = 0
        self.like_count: int = 0
        self.bookmark_count: int = 0
        self.view_count: int = 0
        self.is_retweet: bool = False
        self.quoted_work_id: str = ""
        self.is_sensitive: bool = False
        self.published_at: int = 0
        self.author_external_id: str = ""
        self.author_handle: str = ""
        self.author_name: str = ""
        self.author_avatar_url: str = ""
        self.extra_metadata: dict[str, Any] = {}

    def __repr__(self) -> str:
        return self.__str__()

    def __str__(self) -> str:
        return f"(Media Object, entryId={self.entryId}, images={self.images}, videos={self.videos})"


@dataclass
class PacketResult:
    medias: list[Media] = field(default_factory=list)
    raw_entry_count: int = 0
    bottom_cursor: str | None = None
    user_unavailable: bool = False
    terminated: bool = False
    has_timeline: bool = False
    rate_limited: bool = False
    graphql_errors: list[str] = field(default_factory=list)


@dataclass
class CapturedPacket:
    url: str
    status: int | None
    headers: dict[str, str]
    body: Any
    error: str | None = None


def _extract_best_video_variant(video_info: dict) -> tuple[str | None, int]:
    """从 video_info.variants 中筛选 video/mp4 并选取码率最高的直链与 bitrate"""
    variants = video_info.get("variants")
    if not isinstance(variants, list) or not variants:
        return None, 0

    mp4_variants = [
        v
        for v in variants
        if isinstance(v, dict)
        and v.get("url")
        and (v.get("content_type") == "video/mp4" or ".mp4" in v.get("url", ""))
    ]
    if not mp4_variants:
        return None, 0
    best = max(mp4_variants, key=lambda v: v.get("bitrate", 0) or 0)
    return best["url"], int(best.get("bitrate") or 0)


def _extract_best_video_url(video_info: dict) -> str | None:
    """从 video_info.variants 中筛选 video/mp4 并选取码率最高的直链，避免误取 .m3u8 播放列表"""
    url, _ = _extract_best_video_variant(video_info)
    return url


def _format_image_url(raw_url: str) -> str:
    """安全构造原图/高分辨率图片链接，避免 str.replace 误替换域名或路径"""
    if not raw_url:
        return raw_url
    if "?" in raw_url:
        return raw_url
    last_segment = raw_url.rsplit("/", 1)[-1]
    if "." not in last_segment:
        return raw_url
    base, ext = raw_url.rsplit(".", 1)
    quality = getattr(config, "image_quality", "orig") or "orig"
    return f"{base}?format={ext}&name={quality}"


def _unwrap_tweet_result(result: dict | None) -> dict | None:
    if not isinstance(result, dict):
        return None
    if isinstance(result.get("tweet"), dict):
        return result["tweet"]
    return result


def _parse_twitter_created_at(
    created_at: str | int | float | None, fallback_entry_id: str | None = None
) -> int:
    if isinstance(created_at, (int, float)) and not isinstance(created_at, bool) and created_at > 0:
        val = int(created_at)
        return val // 1000 if val >= 10_000_000_000 else val
    if created_at and isinstance(created_at, str):
        raw = created_at.strip()
        if raw.isdigit():
            val = int(raw)
            if val > 0:
                return val // 1000 if val >= 10_000_000_000 else val
        try:
            dt = email.utils.parsedate_to_datetime(raw)
            if dt is not None:
                return int(dt.timestamp())
        except Exception:
            pass
    if fallback_entry_id and fallback_entry_id.isdigit():
        try:
            val = int(fallback_entry_id)
            if val >= 20_000_000_000_000:
                return int(((val >> 22) + 1288834974657) // 1000)
        except Exception:
            pass
    return 0


def _parse_user_profile_dict(user_res: dict | None) -> dict[str, Any] | None:
    """从 GraphQL User 节点无损提取完整创作者档案（展开 bio 与主页全部 t.co 外链）"""
    if not isinstance(user_res, dict) or user_res.get("__typename") == "UserUnavailable":
        return None
    legacy = user_res.get("legacy") if isinstance(user_res.get("legacy"), dict) else {}
    screen_name = try_paths(user_res, ("core", "screen_name"), ("legacy", "screen_name")) or ""
    display_name = try_paths(user_res, ("core", "name"), ("legacy", "name")) or ""
    if not screen_name and not display_name:
        return None

    bio_raw = (
        try_paths(user_res, ("profile_bio", "description"), ("legacy", "description"))
        or ""
    )
    ext_urls: list[dict[str, str]] = []
    seen_exp: set[str] = set()

    for url_list in (
        try_paths(user_res, ("profile_bio", "entities", "description", "urls")) or [],
        try_paths(user_res, ("profile_bio", "entities", "url", "urls")) or [],
        try_paths(legacy, ("entities", "description", "urls")) or [],
        try_paths(legacy, ("entities", "url", "urls")) or [],
    ):
        if not isinstance(url_list, list):
            continue
        for uobj in url_list:
            if not isinstance(uobj, dict):
                continue
            short_u = str(uobj.get("url") or "")
            exp_u = str(uobj.get("expanded_url") or short_u)
            disp_u = str(uobj.get("display_url") or exp_u)
            if short_u and exp_u and short_u in bio_raw:
                bio_raw = bio_raw.replace(short_u, exp_u)
            if exp_u and exp_u not in seen_exp:
                seen_exp.add(exp_u)
                ext_urls.append({"url": short_u, "expanded_url": exp_u, "display_url": disp_u})

    bio_clean = html.unescape(bio_raw).strip()
    avatar_raw = str(
        try_paths(user_res, ("avatar", "image_url"), ("legacy", "profile_image_url_https")) or ""
    )
    avatar_hi = avatar_raw.replace("_normal.", "_400x400.").replace("_bigger.", "_400x400.")
    banner_url = str(
        try_paths(user_res, ("banner", "image_url"), ("legacy", "profile_banner_url")) or ""
    )

    followers_raw = try_paths(
        user_res,
        ("relationship_counts", "followers"),
        ("legacy", "followers_count"),
    )
    following_raw = try_paths(
        user_res,
        ("relationship_counts", "following"),
        ("legacy", "friends_count"),
    )
    statuses_raw = try_paths(user_res, ("tweet_counts", "tweets"), ("legacy", "statuses_count"))
    media_raw = try_paths(user_res, ("tweet_counts", "media_tweets"), ("legacy", "media_count"))

    return {
        "source": "twitter",
        "external_id": str(user_res.get("rest_id") or ""),
        "handle": str(screen_name),
        "display_name": str(display_name or screen_name),
        "bio": bio_clean,
        "external_urls": ext_urls,
        "avatar_url": avatar_hi,
        "banner_url": banner_url,
        "followers_count": int(followers_raw or 0),
        "following_count": int(following_raw or 0),
        "raw_profile": {
            "rest_id": user_res.get("rest_id"),
            "location": try_paths(user_res, ("location", "location"), ("legacy", "location")),
            "created_at": try_paths(
                user_res,
                ("core", "created_at"),
                ("core", "created_at_ms"),
                ("legacy", "created_at"),
            ),
            "statuses_count": statuses_raw,
            "media_count": media_raw,
            "favourites_count": legacy.get("favourites_count"),
        },
    }


def _extract_media_dimensions(media_dict: dict) -> tuple[int, int]:
    w = try_paths(media_dict, ("original_info", "width")) or try_paths(media_dict, ("sizes", "large", "w")) or 0
    h = try_paths(media_dict, ("original_info", "height")) or try_paths(media_dict, ("sizes", "large", "h")) or 0
    return int(w or 0), int(h or 0)
