"""
Pixiv 元数据解析与记录构造模块 (plugins/pixiv/parser.py)。

职责：
1. HTML 清洗与 ISO 时间戳解析
2. 缩略图转原图 URL、404 扩展名回退目标生成、失效占位图过滤
3. 多语言标签列表解析与译名合并
4. 画师档案与作品入库记录载荷构建
"""

from __future__ import annotations

from datetime import datetime
import html as html_lib
import os
import re
from typing import Any

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = raw.replace("<br />", "\n").replace("<br/>", "\n").replace("<br>", "\n")
    text = _HTML_TAG_RE.sub("", text)
    return html_lib.unescape(text).strip()


def parse_iso_ts(val: str | None) -> int:
    if not val:
        return 0
    try:
        return int(datetime.fromisoformat(str(val).replace("Z", "+00:00")).timestamp())
    except Exception:
        return 0


def thumb_to_original_url(thumb_url: str) -> str:
    """将 Pixiv 列表接口返回的缩略图 URL 转换为原图 img-original URL。"""
    u = str(thumb_url or "").strip()
    if not u:
        return ""
    u = re.sub(r"/c/[^/]+/(?:custom-thumb|img-master)/", "/img-original/", u)
    u = re.sub(r"_(?:custom1200|square1200|master1200)(\.[A-Za-z0-9]+)$", r"\1", u)
    return u


def build_fallback_targets(
    primary_url: str,
    target_dir: str,
    pid: str,
    page_idx: int,
) -> tuple[str, str, list[tuple[str, str]]]:
    """构造主下载目标及 .jpg -> .png -> .gif 404 回退目标列表。"""
    clean_url = primary_url.split("?", 1)[0]
    base_url, ext = os.path.splitext(clean_url)
    ext_low = ext.lower() if ext.lower() in (".jpg", ".png", ".gif", ".webp") else ".jpg"
    primary_save = os.path.join(target_dir, f"{pid}_p{page_idx}{ext_low}")

    fallbacks: list[tuple[str, str]] = []
    for cand_ext in (".jpg", ".png", ".gif"):
        if cand_ext == ext_low:
            continue
        fallbacks.append(
            (f"{base_url}{cand_ext}", os.path.join(target_dir, f"{pid}_p{page_idx}{cand_ext}"))
        )
    return f"{base_url}{ext_low}", primary_save, fallbacks


def filter_bookmark_works(raw_works: list[Any]) -> list[dict[str, Any]]:
    """过滤已被删除或无权查看的占位作品 (limit_unknown_360)。"""
    out: list[dict[str, Any]] = []
    for w in raw_works or []:
        if not isinstance(w, dict):
            continue
        u = str(w.get("url") or "")
        if not u or "limit_unknown_360" in u:
            continue
        wid = str(w.get("id") or "").strip()
        if not wid:
            continue
        out.append(w)
    return out


def parse_pixiv_tags(
    raw_tags: Any,
    tag_translations: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """
    解析 Pixiv 标签列表（兼容 bookmarks 字符串数组与 illust.tags.tags 对象数组）及多语译名。
    """
    trans_map = tag_translations if isinstance(tag_translations, dict) else {}
    out: list[dict[str, str]] = []
    seen: set[str] = set()

    items: list[Any] = []
    if isinstance(raw_tags, dict) and isinstance(raw_tags.get("tags"), list):
        items = raw_tags["tags"]
    elif isinstance(raw_tags, list):
        items = raw_tags

    def _collect_tr(obj: Any, base_name: str) -> str:
        if not isinstance(obj, dict):
            return ""
        vals: list[str] = []
        seen_tr: set[str] = {base_name.lower()} if base_name else set()
        for k in ("zh", "zh_tw", "en"):
            v = str(obj.get(k) or "").strip()
            if v and v.lower() not in seen_tr:
                vals.append(v)
                seen_tr.add(v.lower())
        return " / ".join(vals)

    for it in items:
        if isinstance(it, str):
            name = it.strip()
            tr = _collect_tr(trans_map.get(name), name)
        elif isinstance(it, dict):
            name = str(it.get("tag") or it.get("name") or "").strip()
            tr_parts: list[str] = []
            seen_tr: set[str] = {name.lower()} if name else set()
            for candidate in (_collect_tr(it.get("translation"), name), _collect_tr(trans_map.get(name), name)):
                for seg in candidate.split("/"):
                    s = seg.strip()
                    if s and s.lower() not in seen_tr:
                        tr_parts.append(s)
                        seen_tr.add(s.lower())
            tr = " / ".join(tr_parts)
        else:
            continue
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append({"name": name, "translated_name": tr, "namespace": "hashtag"})
    return out


def build_creator_profile_payload(
    *,
    uid: str,
    display_name: str,
    body: dict[str, Any],
    library_path: str,
    folder_rel: str,
) -> dict[str, Any]:
    """根据 Pixiv `/ajax/user/{uid}?full=1` 响应构造 `creator_profile` 事件载荷。"""
    avatar_url = str(body.get("imageBig") or body.get("image") or "")
    bg = body.get("background") if isinstance(body.get("background"), dict) else {}
    banner_url = str(bg.get("url") or "")
    bio = strip_html(str(body.get("commentHtml") or body.get("comment") or ""))
    ext_urls: list[dict[str, str]] = []
    webpage = str(body.get("webpage") or "").strip()
    if webpage:
        ext_urls.append({"url": webpage, "expanded_url": webpage, "display_url": webpage})
    social = body.get("social") if isinstance(body.get("social"), dict) else {}
    for _, sobj in social.items():
        if isinstance(sobj, dict) and sobj.get("url"):
            su = str(sobj["url"])
            ext_urls.append({"url": su, "expanded_url": su, "display_url": su})

    return {
        "source": "pixiv",
        "external_id": uid,
        "handle": uid,
        "display_name": display_name,
        "bio": bio,
        "external_urls": ext_urls,
        "avatar_url": avatar_url,
        "banner_url": banner_url,
        "followers_count": int(body.get("following") or 0),
        "library_root": library_path,
        "folder_rel_path": folder_rel,
        "raw_profile": {
            "userId": uid,
            "name": display_name,
            "webpage": webpage,
        },
    }


def build_work_record(
    *,
    work: dict[str, Any],
    media_files: list[dict[str, Any]],
    uid: str,
    display_name: str,
    library_path: str,
    folder_rel: str,
    tag_translations: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], int]:
    """构造单条 Pixiv 作品入库记录，返回 `(record, tag_count)`。"""
    pid = str(work.get("id") or "")
    author_uid = str(work.get("userId") or uid)
    author_name = str(work.get("userName") or display_name)
    tags = parse_pixiv_tags(work.get("tags"), tag_translations)
    record = {
        "source": "pixiv",
        "work_id": pid,
        "source_url": f"https://www.pixiv.net/artworks/{pid}",
        "creator_handle": uid,
        "creator_display_name": display_name,
        "library_root": library_path,
        "folder_rel_path": folder_rel,
        "author_external_id": author_uid,
        "author_handle": author_uid,
        "author_name": author_name,
        "author_avatar_url": str(work.get("profileImageUrl") or ""),
        "title": str(work.get("title") or "").strip(),
        "content_text": strip_html(str(work.get("description") or "")),
        "tags": tags,
        "like_count": int(work.get("likeCount") or 0),
        "bookmark_count": int(work.get("bookmarkCount") or 0),
        "view_count": int(work.get("viewCount") or 0),
        "is_sensitive": int(work.get("xRestrict") or 0) > 0,
        "published_at": parse_iso_ts(work.get("createDate") or work.get("updateDate")),
        "extra_metadata": {
            "illustType": work.get("illustType"),
            "pageCount": work.get("pageCount"),
            "aiType": work.get("aiType"),
        },
        "media_files": media_files,
    }
    return record, len(tags)


_strip_html = strip_html
_parse_iso_ts = parse_iso_ts
