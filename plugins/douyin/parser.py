"""抖音 Web API 响应解析器：账号资料、收藏夹列表与 4 类作品归一化 (plugins/douyin/parser.py)。"""

from __future__ import annotations

from typing import Any

try:
    from .models import (
        AwemePageResult,
        DouyinAudioItem,
        DouyinCollection,
        DouyinMediaItem,
        DouyinProfile,
        DouyinWork,
    )
    from .stream_selector import (
        clean_urls,
        detect_audio_ext,
        extract_companion_audio,
        extract_image_urls,
        infer_image_ext,
        select_video_stream,
    )
except ImportError:
    from models import (
        AwemePageResult,
        DouyinAudioItem,
        DouyinCollection,
        DouyinMediaItem,
        DouyinProfile,
        DouyinWork,
    )
    from stream_selector import (
        clean_urls,
        detect_audio_ext,
        extract_companion_audio,
        extract_image_urls,
        infer_image_ext,
        select_video_stream,
    )

__all__ = [
    "AwemePageResult",
    "DouyinAudioItem",
    "DouyinCollection",
    "DouyinMediaItem",
    "DouyinProfile",
    "DouyinWork",
    "detect_audio_ext",
    "extract_companion_audio",
    "extract_image_urls",
    "infer_image_ext",
    "parse_aweme_item",
    "parse_aweme_list_response",
    "parse_collects_list",
    "parse_other_profile",
    "parse_self_profile",
    "select_video_stream",
]


def _first_avatar_url(user: dict[str, Any]) -> str:
    for key in ("avatar_larger", "avatar_medium", "avatar_thumb"):
        block = user.get(key)
        if isinstance(block, dict):
            urls = clean_urls(block.get("url_list"))
            if urls:
                return urls[0]
    return ""


def _extract_hashtags(aweme: dict[str, Any]) -> list[str]:
    tags: list[str] = []
    seen: set[str] = set()
    for te in aweme.get("text_extra") or []:
        if not isinstance(te, dict) or int(te.get("type", -1)) != 1:
            continue
        name = str(te.get("hashtag_name") or "").strip().lstrip("#")
        if name and name.lower() not in seen:
            seen.add(name.lower())
            tags.append(name)
    return tags


def parse_aweme_item(
    aweme: dict[str, Any],
    *,
    video_quality: str = "orig",
    allow_quality_downgrade: bool = True,
) -> DouyinWork | None:
    """将单条抖音 aweme JSON 解析为结构化 DouyinWork；无有效视觉媒体的占位项返回 None。"""
    if not isinstance(aweme, dict):
        return None
    aweme_id = str(aweme.get("aweme_id") or "").strip()
    if not aweme_id:
        return None

    aweme_type = int(aweme.get("aweme_type") or 0)
    media_type = int(aweme.get("media_type") or 0)
    raw_images = aweme.get("images")
    images = [im for im in raw_images if isinstance(im, dict)] if isinstance(raw_images, list) else []
    video = aweme.get("video") if isinstance(aweme.get("video"), dict) else {}

    media_items: list[DouyinMediaItem] = []
    if images:
        has_live = any(
            isinstance(im.get("video"), dict)
            and select_video_stream(im.get("video"), video_quality, allow_downgrade=allow_quality_downgrade)
            for im in images
        )
        post_type = "live_images" if has_live else "images"
        for im in images:
            im_video = im.get("video") if isinstance(im.get("video"), dict) else None
            clip_raw = im.get("clip_type")
            clip_type = int(clip_raw) if clip_raw is not None and str(clip_raw).lstrip("-").isdigit() else None
            if im_video is not None:
                stream = select_video_stream(im_video, video_quality, allow_downgrade=allow_quality_downgrade)
                if stream:
                    media_items.append(
                        DouyinMediaItem(
                            index=len(media_items),
                            media_type="video",
                            urls=stream["urls"],
                            ext="mp4",
                            width=int(stream.get("width") or im.get("width") or 0),
                            height=int(stream.get("height") or im.get("height") or 0),
                            duration_ms=int(stream.get("duration_ms") or 0),
                            bitrate=int(stream.get("bitrate") or 0),
                            clip_type=clip_type,
                        )
                    )
                    continue
            img_urls = extract_image_urls(im)
            if img_urls:
                media_items.append(
                    DouyinMediaItem(
                        index=len(media_items),
                        media_type="image",
                        urls=img_urls,
                        ext=infer_image_ext(img_urls[0], default="webp"),
                        width=int(im.get("width") or 0),
                        height=int(im.get("height") or 0),
                        clip_type=clip_type,
                    )
                )
    elif aweme_type == 163 or (media_type == 43 and not (video.get("bit_rate") or [])):
        post_type = "text"
        cover_urls: list[str] = []
        cover_w, cover_h = int(video.get("width") or 0), int(video.get("height") or 0)
        for ckey in ("cover", "origin_cover"):
            cblock = video.get(ckey)
            if isinstance(cblock, dict):
                c_urls = clean_urls(cblock.get("url_list"))
                if c_urls:
                    cover_urls.extend(u for u in c_urls if u not in cover_urls)
                    cover_w = cover_w or int(cblock.get("width") or 0)
                    cover_h = cover_h or int(cblock.get("height") or 0)
        if cover_urls:
            media_items.append(
                DouyinMediaItem(
                    index=0,
                    media_type="image",
                    urls=cover_urls,
                    ext=infer_image_ext(cover_urls[0], default="jpg"),
                    width=cover_w,
                    height=cover_h,
                )
            )
    else:
        post_type = "video"
        stream = select_video_stream(video, video_quality, allow_downgrade=allow_quality_downgrade)
        if stream:
            media_items.append(
                DouyinMediaItem(
                    index=0,
                    media_type="video",
                    urls=stream["urls"],
                    ext="mp4",
                    width=int(stream.get("width") or 0),
                    height=int(stream.get("height") or 0),
                    duration_ms=int(stream.get("duration_ms") or 0),
                    bitrate=int(stream.get("bitrate") or 0),
                )
            )

    if not media_items:
        return None

    desc = str(aweme.get("desc") or "").strip()
    item_title = str(aweme.get("item_title") or "").strip()
    preview_title = str(aweme.get("preview_title") or "").strip()
    content_text = desc or preview_title or item_title
    if item_title and item_title not in desc:
        title = item_title[:100]
    elif content_text:
        title = content_text.splitlines()[0].strip()[:64]
    else:
        title = ""

    author = aweme.get("author") if isinstance(aweme.get("author"), dict) else {}
    stats = aweme.get("statistics") if isinstance(aweme.get("statistics"), dict) else {}
    source_url = (
        f"https://www.douyin.com/video/{aweme_id}"
        if post_type == "video"
        else f"https://www.douyin.com/note/{aweme_id}"
    )

    return DouyinWork(
        aweme_id=aweme_id,
        aweme_type=aweme_type,
        media_type=media_type,
        post_type=post_type,
        is_top=bool(int(aweme.get("is_top") or 0)),
        create_time=int(aweme.get("create_time") or 0),
        title=title,
        content_text=content_text,
        tags=_extract_hashtags(aweme),
        source_url=source_url,
        author_uid=str(author.get("uid") or "").strip(),
        author_sec_uid=str(author.get("sec_uid") or "").strip(),
        author_name=str(author.get("nickname") or "").strip(),
        author_avatar_url=_first_avatar_url(author),
        like_count=int(stats.get("digg_count") or 0),
        comment_count=int(stats.get("comment_count") or 0),
        collect_count=int(stats.get("collect_count") or 0),
        share_count=int(stats.get("share_count") or 0),
        play_count=int(stats.get("play_count") or 0),
        media_items=media_items,
        audio=extract_companion_audio(aweme, post_type),
    )


def parse_self_profile(body: dict[str, Any] | None) -> DouyinProfile | None:
    if not isinstance(body, dict) or int(body.get("status_code", -1)) != 0:
        return None
    user = body.get("user")
    if not isinstance(user, dict):
        return None
    collect_count = 0
    ucc = body.get("user_collect_count")
    if isinstance(ucc, dict):
        for it in ucc.get("collect_count_list") or []:
            if isinstance(it, dict) and int(it.get("item_type") or 0) == 2:
                collect_count = int(it.get("collect_count") or 0)
                break
    return DouyinProfile(
        uid=str(user.get("uid") or "").strip(),
        sec_uid=str(user.get("sec_uid") or "").strip(),
        nickname=str(user.get("nickname") or "").strip(),
        unique_id=str(user.get("unique_id") or "").strip(),
        bio=str(user.get("signature") or "").strip(),
        avatar_url=_first_avatar_url(user),
        followers_count=int(user.get("follower_count") or 0),
        following_count=int(user.get("following_count") or 0),
        aweme_count=int(user.get("aweme_count") or 0),
        collect_count=collect_count,
        raw_profile=user,
    )


def parse_other_profile(body: dict[str, Any] | None) -> DouyinProfile | None:
    if not isinstance(body, dict) or int(body.get("status_code", -1)) != 0:
        return None
    user = body.get("user")
    if not isinstance(user, dict):
        return None
    return DouyinProfile(
        uid=str(user.get("uid") or "").strip(),
        sec_uid=str(user.get("sec_uid") or "").strip(),
        nickname=str(user.get("nickname") or "").strip(),
        unique_id=str(user.get("unique_id") or "").strip(),
        bio=str(user.get("signature") or "").strip(),
        avatar_url=_first_avatar_url(user),
        followers_count=int(user.get("follower_count") or 0),
        following_count=int(user.get("following_count") or 0),
        aweme_count=int(user.get("aweme_count") or 0),
        raw_profile=user,
    )


def parse_collects_list(body: dict[str, Any] | None) -> tuple[list[DouyinCollection], bool, int]:
    """解析 GET /aweme/v1/web/collects/list/，返回 (collections, has_more, next_cursor)。"""
    if not isinstance(body, dict) or int(body.get("status_code", -1)) != 0:
        return [], False, 0
    raw_list = body.get("collects_list") or []
    out: list[DouyinCollection] = []
    seen: set[str] = set()
    for item in raw_list if isinstance(raw_list, list) else []:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("collects_id_str") or item.get("collects_id") or "").strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        cover_block = item.get("collects_cover") if isinstance(item.get("collects_cover"), dict) else {}
        cover_urls = clean_urls(cover_block.get("url_list"))
        out.append(
            DouyinCollection(
                collects_id=cid,
                name=str(item.get("collects_name") or cid).strip() or cid,
                total_number=int(item.get("total_number") or 0),
                cover_url=cover_urls[0] if cover_urls else "",
                last_collect_time=int(item.get("last_collect_time") or 0),
            )
        )
    return out, bool(body.get("has_more")), int(body.get("cursor") or 0)


def parse_aweme_list_response(
    body: dict[str, Any] | None,
    *,
    video_quality: str = "orig",
    allow_quality_downgrade: bool = True,
) -> AwemePageResult:
    """统一解析 collects/video/list、aweme/listcollection 与 aweme/post 列表响应。"""
    if not isinstance(body, dict):
        return AwemePageResult(ok=False, status_code=-1, status_msg="响应体为空或非 JSON")
    sc_raw = body.get("status_code")
    status_code = int(sc_raw) if sc_raw is not None and str(sc_raw).lstrip("-").isdigit() else -1
    status_msg = str(body.get("status_msg") or "").strip()
    if status_code != 0:
        return AwemePageResult(ok=False, status_code=status_code, status_msg=status_msg)

    raw_awemes = body.get("aweme_list")
    aweme_list = raw_awemes if isinstance(raw_awemes, list) else []
    works = [
        w
        for item in aweme_list
        if (w := parse_aweme_item(item, video_quality=video_quality, allow_quality_downgrade=allow_quality_downgrade))
        is not None
    ]
    raw_cursor = body.get("max_cursor") if "max_cursor" in body else body.get("cursor", 0)
    try:
        cursor = int(raw_cursor or 0)
    except (TypeError, ValueError):
        cursor = 0

    return AwemePageResult(
        ok=True,
        status_code=0,
        status_msg=status_msg,
        works=works,
        raw_count=len(aweme_list),
        has_more=bool(body.get("has_more")),
        cursor=cursor,
        uid=str(body.get("uid") or "").strip(),
        sec_uid=str(body.get("sec_uid") or "").strip(),
    )
