"""抖音视频画质档位筛选、无水印原图提取与伴随音频容器探测 (plugins/douyin/stream_selector.py)。

严格遵循 docs/douyin-protocol-spec.md 第三、四节规则。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

try:
    from .models import DouyinAudioItem
except ImportError:
    from models import DouyinAudioItem

ORIGINAL_PLAY_ENDPOINT = "https://aweme.snssdk.com/aweme/v1/play/"
_PLAY_REDIRECT_HOSTS = frozenset({"aweme.snssdk.com", "www.douyin.com", "www.iesdouyin.com"})


def to_https(url: str) -> str:
    """将 http:// 升级为 https://，其余地址原样返回。"""
    val = str(url or "").strip()
    if not val:
        return ""
    if val[:7].lower() == "http://":
        return "https://" + val[7:]
    return val


def ensure_video_mime_type(url: str) -> str:
    """安全补齐抖音 CDN 视频直链的 mime_type=video_mp4 参数（纯字符串拼接，不重写签名查询串）。"""
    val = str(url or "").strip()
    if not val or not val[:8].lower().startswith(("http://", "https://")):
        return val
    hash_idx = val.find("#")
    base = val if hash_idx == -1 else val[:hash_idx]
    fragment = "" if hash_idx == -1 else val[hash_idx:]
    q_idx = base.find("?")
    if q_idx != -1:
        for pair in base[q_idx + 1 :].split("&"):
            raw_key = pair.split("=", 1)[0]
            try:
                key = unquote(raw_key)
            except Exception:
                key = raw_key
            if key == "mime_type":
                return val
        return f"{base}&mime_type=video_mp4{fragment}"
    return f"{base}?mime_type=video_mp4{fragment}"


def is_original_play_url(url: str) -> bool:
    """判断 URL 是否为抖音原画 302 播放端点。"""
    parsed = urlparse(str(url or "").strip())
    return (parsed.hostname or "").lower() == "aweme.snssdk.com" and parsed.path.startswith("/aweme/v1/play")


def is_play_redirect_url(url: str) -> bool:
    """判断 URL 是否仍为需要继续追踪 302 的抖音播放重定向端点。"""
    parsed = urlparse(str(url or "").strip())
    return (parsed.hostname or "").lower() in _PLAY_REDIRECT_HOSTS and "/aweme/v1/play" in parsed.path


def is_valid_video_content_type(content_type: str, *, allow_empty: bool = False) -> bool:
    """校验视频响应 Content-Type 是否为合法视频或二进制流。"""
    ct = str(content_type or "").split(";", 1)[0].strip().lower()
    if not ct:
        return allow_empty
    return ("video" in ct) or ("octet-stream" in ct)


def _clean_vid(raw: Any) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    low = val.lower()
    if low.startswith(("http://", "https://", "//")) or "/" in val or any(ch.isspace() for ch in val):
        return ""
    return val


def extract_video_id(video: dict[str, Any] | None) -> str:
    """从 video 对象提取视频主 vid（play_addr.uri -> play_addr_h264.uri -> playAddr[0].uri -> video.uri -> url_list video_id）。"""
    if not isinstance(video, dict):
        return ""

    for key in ("play_addr", "play_addr_h264"):
        pa = video.get(key)
        if isinstance(pa, dict):
            vid = _clean_vid(pa.get("uri"))
            if vid:
                return vid

    play_addr_camel = video.get("playAddr")
    if isinstance(play_addr_camel, list) and play_addr_camel and isinstance(play_addr_camel[0], dict):
        vid = _clean_vid(play_addr_camel[0].get("uri"))
        if vid:
            return vid

    vid = _clean_vid(video.get("uri"))
    if vid:
        return vid

    for key in ("play_addr", "play_addr_h264"):
        pa = video.get(key)
        if not isinstance(pa, dict):
            continue
        for raw_u in pa.get("url_list") or []:
            u = str(raw_u or "").strip()
            if "/aweme/v1/play" not in u:
                continue
            qs = parse_qs(urlparse(u).query)
            for candidate in qs.get("video_id") or []:
                vid = _clean_vid(candidate)
                if vid:
                    return vid
    return ""


def build_original_play_url(vid: str, ratio: str = "default") -> str:
    """构造抖音原画 302 播放端点地址。"""
    clean = _clean_vid(vid)
    if not clean:
        return ""
    safe_ratio = quote(str(ratio or "default").strip() or "default", safe="")
    return f"{ORIGINAL_PLAY_ENDPOINT}?video_id={quote(clean, safe='')}&ratio={safe_ratio}&line=0"


def normalize_video_url(url: str) -> str:
    """归一化视频直链：playwm -> play、升级 HTTPS，并对非原画端点安全补齐 mime_type=video_mp4。"""
    u = to_https(str(url or "").strip().replace("playwm", "play"))
    if not u or not u[:8].lower().startswith(("http://", "https://")):
        return ""
    if is_original_play_url(u):
        return u
    return ensure_video_mime_type(u)


def clean_urls(raw_list: Any, *, exclude_water: bool = False, force_https: bool = False) -> list[str]:
    if not isinstance(raw_list, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        u = str(item or "").strip()
        if not u or not u.startswith(("http://", "https://")):
            continue
        if force_https:
            u = to_https(u)
        if exclude_water and "water" in u.lower():
            continue
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _clean_video_urls(raw_list: Any) -> list[str]:
    if not isinstance(raw_list, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        u = normalize_video_url(str(item or ""))
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _prioritize_vod_urls(urls: list[str]) -> list[str]:
    """视频节点优先请求 douyinvod.com 直链，其余节点按原序回退。"""
    direct = [u for u in urls if "douyinvod.com" in (urlparse(u).hostname or "").lower()]
    others = [u for u in urls if u not in direct]
    return direct + others


def infer_image_ext(url: str, default: str = "jpg") -> str:
    """从图片 URL 路径推断扩展名（webp / jpg / png）。"""
    path = urlparse(str(url or "")).path.lower()
    if path.endswith(".webp"):
        return "webp"
    if path.endswith(".png"):
        return "png"
    if path.endswith((".jpeg", ".jpg")):
        return "jpg"
    return default


def detect_audio_ext(
    url: str = "",
    content_type: str = "",
    head_bytes: bytes = b"",
    default: str = "mp3",
) -> str:
    """按 URL 后缀 -> 响应 Content-Type -> 文件头魔数判定伴随音频真实后缀（.mp3 / .m4a）。"""
    path = urlparse(str(url or "")).path.lower()
    if path.endswith(".m4a"):
        return "m4a"
    if path.endswith(".mp3"):
        return "mp3"

    ct = str(content_type or "").split(";", 1)[0].strip().lower()
    if ct in ("audio/mp4", "audio/x-m4a", "audio/aac", "video/mp4"):
        return "m4a"
    if ct in ("audio/mpeg", "audio/mp3"):
        return "mp3"

    head = bytes(head_bytes[:16]) if head_bytes else b""
    if b"ftyp" in head:
        return "m4a"
    if head.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
        return "mp3"

    return default


def _res_tier(short_side: int) -> int:
    if short_side >= 1800:
        return 2160
    if short_side >= 1300:
        return 1440
    if short_side >= 950:
        return 1080
    if short_side >= 650:
        return 720
    return 540


def select_video_stream(
    video: dict[str, Any] | None,
    quality: str = "orig",
    *,
    allow_downgrade: bool = True,
) -> dict[str, Any] | None:
    """
    筛选单条完整音视频封装 MP4 流：
    1. 强制过滤 format == "dash"（无音轨纯视频分片）；
    2. 按 orig / 1080p / 720p / 540p 档位择优；allow_downgrade=False 时禁止降级至更低清晰度；
    3. orig 档位提取主 vid 优先拼装 aweme.snssdk.com/aweme/v1/play/ 原画 302 端点：
       - allow_downgrade=True：原最高画质 bit_rate / play_addr 节点紧随其后作为回退链；
       - allow_downgrade=False：仅保留原画 302 端点，禁止下载失败时回退压缩转码流；
    4. bit_rate 为空时兜底 video.play_addr / video.play_addr_h264（或仅凭 vid 原画兜底）。
    """
    if not isinstance(video, dict):
        return None

    v_width = int(video.get("width") or 0)
    v_height = int(video.get("height") or 0)
    duration_ms = int(video.get("duration") or 0)
    q_norm = str(quality or "orig").strip().lower()
    target_map = {"1080p": 1080, "720p": 720, "540p": 540}

    candidates: list[dict[str, Any]] = []
    for entry in video.get("bit_rate") or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("format") or "mp4").strip().lower() == "dash":
            continue
        pa = entry.get("play_addr")
        if not isinstance(pa, dict):
            continue
        urls = _prioritize_vod_urls(_clean_video_urls(pa.get("url_list")))
        if not urls:
            continue
        w = int(pa.get("width") or v_width or 0)
        h = int(pa.get("height") or v_height or 0)
        short_side = min(w, h) if (w > 0 and h > 0) else max(w, h)
        tier = _res_tier(short_side) if short_side > 0 else 540
        candidates.append(
            {
                "urls": urls,
                "width": w,
                "height": h,
                "short_side": short_side,
                "tier": tier,
                "fps": int(entry.get("FPS") or 30),
                "bitrate": int(entry.get("bit_rate") or 0),
                "is_h264": 1 if int(entry.get("is_h265") or 0) == 0 else 0,
                "duration_ms": duration_ms,
                "gear_name": str(entry.get("gear_name") or ""),
                "quality_type": int(entry.get("quality_type") or 0),
            }
        )

    chosen: dict[str, Any] | None = None
    if candidates:
        if q_norm in target_map:
            cap = target_map[q_norm]
            if allow_downgrade:
                under_or_eq = [c for c in candidates if c["tier"] <= cap]
                if under_or_eq:
                    chosen = max(
                        under_or_eq,
                        key=lambda c: (c["tier"], c["is_h264"], 1 if c["fps"] >= 55 else 0, c["bitrate"]),
                    )
                else:
                    chosen = max(
                        candidates,
                        key=lambda c: (-c["tier"], c["is_h264"], 1 if c["fps"] >= 55 else 0, c["bitrate"]),
                    )
            else:
                at_or_above = [c for c in candidates if c["tier"] >= cap]
                if at_or_above:
                    chosen = max(
                        at_or_above,
                        key=lambda c: (-c["tier"], c["is_h264"], 1 if c["fps"] >= 55 else 0, c["bitrate"]),
                    )
        else:
            chosen = max(
                candidates,
                key=lambda c: (
                    c["tier"],
                    c["short_side"],
                    1 if c["fps"] >= 55 else 0,
                    c["is_h264"] if c["tier"] <= 1080 else 0,
                    c["bitrate"],
                ),
            )
    else:
        for key in ("play_addr", "play_addr_h264"):
            pa = video.get(key)
            if not isinstance(pa, dict):
                continue
            urls = _prioritize_vod_urls(_clean_video_urls(pa.get("url_list")))
            if urls:
                w = int(pa.get("width") or v_width or 0)
                h = int(pa.get("height") or v_height or 0)
                if not allow_downgrade and q_norm in target_map:
                    short_side = min(w, h) if (w > 0 and h > 0) else max(w, h)
                    tier = _res_tier(short_side) if short_side > 0 else 540
                    if tier < target_map[q_norm]:
                        continue
                chosen = {
                    "urls": urls,
                    "width": w,
                    "height": h,
                    "duration_ms": duration_ms,
                    "bitrate": 0,
                }
                break

    if q_norm == "orig":
        orig_url = build_original_play_url(extract_video_id(video))
        if orig_url:
            if chosen is None:
                return {
                    "urls": [orig_url],
                    "width": v_width,
                    "height": v_height,
                    "duration_ms": duration_ms,
                    "bitrate": 0,
                    "gear_name": "original",
                }
            result = dict(chosen)
            if not allow_downgrade:
                result["urls"] = [orig_url]
                result["gear_name"] = "original"
                return result
            merged = [orig_url]
            for u in chosen["urls"]:
                if u not in merged:
                    merged.append(u)
            for key in ("play_addr", "play_addr_h264"):
                pa = video.get(key)
                if not isinstance(pa, dict):
                    continue
                for u in _prioritize_vod_urls(_clean_video_urls(pa.get("url_list"))):
                    if u not in merged:
                        merged.append(u)
            result["urls"] = merged
            return result

    return chosen


def extract_image_urls(img: dict[str, Any] | None) -> list[str]:
    """
    提取无水印原图 URL 列表（严禁命中 ~tplv-dy-water-v2 烧录水印地址）：
    1. watermark_free_download_url_list
    2. url_list
    3. 仅前两者为空时回退不含 water 的 download_url_list
    """
    if not isinstance(img, dict):
        return []
    wf = clean_urls(img.get("watermark_free_download_url_list"), exclude_water=True, force_https=True)
    if wf:
        return wf
    main = clean_urls(img.get("url_list"), exclude_water=True, force_https=True)
    if main:
        return main
    return clean_urls(img.get("download_url_list"), exclude_water=True, force_https=True)


def extract_companion_audio(aweme: dict[str, Any], post_type: str) -> DouyinAudioItem | None:
    """仅为图文 / 图文视频 / 纯文字作品提取伴随音频（常规视频音轨已在 MP4 内）。"""
    if post_type not in ("images", "live_images", "text"):
        return None
    music = aweme.get("music") if isinstance(aweme.get("music"), dict) else {}
    video = aweme.get("video") if isinstance(aweme.get("video"), dict) else {}

    urls: list[str] = []
    seen: set[str] = set()
    play_url = music.get("play_url") if isinstance(music.get("play_url"), dict) else {}
    video_pa = video.get("play_addr") if isinstance(video.get("play_addr"), dict) else {}
    for candidate in (clean_urls(play_url.get("url_list")), clean_urls(video_pa.get("url_list"))):
        for u in candidate:
            if u not in seen:
                seen.add(u)
                urls.append(u)
    if not urls:
        return None

    path0 = urlparse(urls[0]).path.lower()
    ext_hint = "m4a" if path0.endswith(".m4a") else ("mp3" if path0.endswith(".mp3") else "")
    duration_sec = int(music.get("duration") or 0)
    return DouyinAudioItem(
        urls=urls,
        title=str(music.get("title") or "").strip(),
        author=str(music.get("author") or "").strip(),
        duration_ms=max(0, duration_sec * 1000),
        ext_hint=ext_hint,
    )
