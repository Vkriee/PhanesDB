"""抖音插件核心数据模型定义 (plugins/douyin/models.py)。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class DouyinProfile:
    uid: str = ""
    sec_uid: str = ""
    nickname: str = ""
    unique_id: str = ""
    bio: str = ""
    avatar_url: str = ""
    followers_count: int = 0
    following_count: int = 0
    aweme_count: int = 0
    collect_count: int = 0
    raw_profile: dict[str, Any] = field(default_factory=dict)


@dataclass
class DouyinCollection:
    collects_id: str
    name: str
    total_number: int = 0
    cover_url: str = ""
    last_collect_time: int = 0


@dataclass
class DouyinMediaItem:
    index: int
    media_type: str  # "image" | "video"
    urls: list[str]
    ext: str  # "mp4" | "webp" | "jpg" | "png"
    width: int = 0
    height: int = 0
    duration_ms: int = 0
    bitrate: int = 0
    clip_type: int | None = None


@dataclass
class DouyinAudioItem:
    urls: list[str]
    title: str = ""
    author: str = ""
    duration_ms: int = 0
    ext_hint: str = ""  # "mp3" | "m4a" | ""


@dataclass
class DouyinWork:
    aweme_id: str
    aweme_type: int
    media_type: int
    post_type: str  # "video" | "images" | "live_images" | "text"
    is_top: bool = False
    create_time: int = 0
    title: str = ""
    content_text: str = ""
    tags: list[str] = field(default_factory=list)
    source_url: str = ""
    author_uid: str = ""
    author_sec_uid: str = ""
    author_name: str = ""
    author_avatar_url: str = ""
    like_count: int = 0
    comment_count: int = 0
    collect_count: int = 0
    share_count: int = 0
    play_count: int = 0
    media_items: list[DouyinMediaItem] = field(default_factory=list)
    audio: DouyinAudioItem | None = None


@dataclass
class AwemePageResult:
    ok: bool
    status_code: int
    status_msg: str = ""
    works: list[DouyinWork] = field(default_factory=list)
    raw_count: int = 0
    has_more: bool = False
    cursor: int = 0
    uid: str = ""
    sec_uid: str = ""
