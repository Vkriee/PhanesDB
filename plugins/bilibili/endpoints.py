"""Bilibili Web API 端点封装：登录、收藏夹、UP 主投稿、流地址、字幕、弹幕与热评 (plugins/bilibili/endpoints.py)。"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
from typing import Any
from urllib.parse import urlparse, urlunparse

from .api_client import BilibiliApiClient, _parse_json_payload
from .config import CODEC_PREF_TO_ID
from .danmaku_codec import (
  decode_dm_seg_reply,
  decode_dm_xml,
  normalize_comments_archive,
  parse_subtitle_body,
  thin_danmaku_items,
)
from .risk_control import BilibiliApiError, BilibiliAuthError, RiskCooldownError, VerificationRequiredError

API_BASE = "https://api.bilibili.com"
WEB_ORIGIN = "https://www.bilibili.com"
COMMENT_XML_BASE = "https://comment.bilibili.com"
MAX_DM_SEGMENT_BYTES = 8 * 1024 * 1024
MAX_SUBTITLE_BYTES = 4 * 1024 * 1024
MAX_VIDEO_TAGS = 100
_AAC_PRIORITY: dict[int, int] = {30280: 0, 30232: 1, 30216: 2}
_FATAL_FALLBACK_EXCS = (VerificationRequiredError, RiskCooldownError, BilibiliAuthError)


def _playurl_web_context() -> dict[str, str]:
  return {
    "gaia_source": "pre-load", "isGaiaAvoided": "true", "web_location": "1315873",
    "dm_img_list": "[]",
    "dm_img_str": base64.b64encode(os.urandom(24)).decode("ascii").rstrip("="),
    "dm_cover_img_str": base64.b64encode(os.urandom(48)).decode("ascii").rstrip("="),
    "dm_img_inter": '{"ds":[],"wh":[0,0,0],"of":[0,0,0]}',
    "voice_balance": "1", "cur_language": "", "cur_production_type": "0", "client_attr": "1",
  }


def _parse_duration_sec(val: Any) -> int:
  if isinstance(val, bool) or val is None:
    return 0
  if isinstance(val, (int, float)):
    return max(0, int(val))
  text = str(val).strip()
  if not text:
    return 0
  if text.isdigit():
    return int(text)
  parts = text.split(":")
  if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
    return 0
  total = 0
  for part in parts:
    total = total * 60 + int(part)
  return total


def _is_allowed_subtitle_url(url: str) -> str:
  raw = str(url or "").strip()
  if not raw:
    return ""
  if raw.startswith("//"):
    raw = f"https:{raw}"
  parsed = urlparse(raw)
  if parsed.scheme not in ("https", "http") or parsed.username or parsed.password or parsed.port not in (None, 80, 443):
    return ""
  host = (parsed.hostname or "").lower().rstrip(".")
  if not host:
    return ""
  try:
    ipaddress.ip_address(host)
    return ""
  except ValueError:
    pass
  if not (host.endswith(".hdslb.com") or host.endswith(".bilibili.com")):
    return ""
  return urlunparse(parsed._replace(scheme="https"))


def _is_preview_playurl(data: dict[str, Any]) -> bool:
  return bool(data.get("is_preview")) or any("试看" in str(d or "") for d in (data.get("accept_description") or []))


def _stream_url(stream: dict[str, Any]) -> str:
  return str(stream.get("baseUrl") or stream.get("base_url") or "")


def _merge_dash_videos(primary: list[dict[str, Any]], extra: list[dict[str, Any]]) -> list[dict[str, Any]]:
  seen: set[tuple[int, int, str]] = set()
  merged: list[dict[str, Any]] = []
  for item in (*(primary or []), *(extra or [])):
    if not isinstance(item, dict):
      continue
    key = (int(item.get("id") or 0), int(item.get("codecid") or 0), _stream_url(item))
    if key not in seen:
      seen.add(key)
      merged.append(item)
  return merged


def _select_video_stream(
  videos: list[dict[str, Any]], target_qn: int, codec_pref: str, allow_downgrade: bool,
) -> dict[str, Any] | None:
  if not videos:
    return None
  pref_cid = CODEC_PREF_TO_ID.get(str(codec_pref or "avc").strip().lower(), 7)
  _rank = lambda v: (int(v.get("id") or 0), 1 if int(v.get("codecid") or 0) == pref_cid else 0, int(v.get("bandwidth") or 0))
  exact = [v for v in videos if int(v.get("id") or 0) == target_qn]
  if exact:
    return max(exact, key=_rank)
  if not allow_downgrade:
    return None
  lower = [v for v in videos if int(v.get("id") or 0) <= target_qn]
  if lower:
    return max(lower, key=_rank)
  return min(videos, key=lambda v: (int(v.get("id") or 0), -_rank(v)[1], -_rank(v)[2]))


def _extract_dash_audios(dash: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
  candidates: list[dict[str, Any]] = [x for x in (dash.get("audio") or []) if isinstance(x, dict)]
  flac = dash.get("flac")
  if isinstance(flac, dict) and isinstance(flac.get("audio"), dict):
    candidates.append(flac["audio"])
  dolby = dash.get("dolby")
  dolby_type = int(dolby.get("type") or 0) if isinstance(dolby, dict) else 0
  if isinstance(dolby, dict):
    da = dolby.get("audio")
    candidates.extend(x for x in (da if isinstance(da, list) else [da]) if isinstance(x, dict))

  seen: set[tuple[int, str]] = set()
  unique: list[dict[str, Any]] = []
  for item in candidates:
    key = (int(item.get("id") or 0), _stream_url(item))
    if key not in seen:
      seen.add(key)
      unique.append(item)

  def _audio_key(item: dict[str, Any]) -> tuple[int, int, int]:
    aid = int(item.get("id") or 0)
    bw = -int(item.get("bandwidth") or 0)
    return (0, _AAC_PRIORITY[aid], bw) if aid in _AAC_PRIORITY else (1, bw, -aid)

  unique.sort(key=_audio_key)
  return unique, (not unique and dolby_type == 0)


def _annotate_fav_folders(raw_list: list[Any]) -> list[dict[str, Any]]:
  out: list[dict[str, Any]] = []
  for entry in raw_list or []:
    if not isinstance(entry, dict):
      continue
    attr = int(entry.get("attr") or 0)
    out.append({**entry, "is_private": (attr & 1) != 0, "is_default": (attr & 2) == 0})
  return out


async def fetch_nav(client: BilibiliApiClient, *, allow_guest_101: bool = False) -> dict[str, Any]:
  """拉取 `/x/web-interface/nav` 登录态与 WBI 密钥素材。"""
  payload = await client.get_json(f"{API_BASE}/x/web-interface/nav", referer=f"{WEB_ORIGIN}/", allow_guest_101=allow_guest_101)
  return payload["data"] if isinstance(payload.get("data"), dict) else {}


async def fetch_fav_folders(client: BilibiliApiClient, up_mid: str) -> list[dict[str, Any]]:
  """拉取用户创建的收藏夹列表，异常时回退 `list-all` 并标注私密/默认标志。"""
  mid = str(up_mid or "").strip()
  referer = f"https://space.bilibili.com/{mid}/favlist"
  folders: list[dict[str, Any]] = []
  try:
    pn = 1
    while True:
      payload = await client.get_json(
        f"{API_BASE}/x/v3/fav/folder/created/list", params={"up_mid": mid, "pn": str(pn), "ps": "20"}, referer=referer,
      )
      data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
      batch = _annotate_fav_folders(data.get("list") or [])
      folders.extend(batch)
      if not batch or not data.get("has_more"):
        break
      pn += 1
    return folders
  except _FATAL_FALLBACK_EXCS:
    raise
  except BilibiliApiError:
    payload = await client.get_json(f"{API_BASE}/x/v3/fav/folder/created/list-all", params={"up_mid": mid}, referer=referer)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    return _annotate_fav_folders(data.get("list") or [])


async def fetch_fav_resources(client: BilibiliApiClient, media_id: str, pn: int = 1, ps: int = 20) -> dict[str, Any]:
  """拉取单个收藏夹分页视频条目，过滤失效/非视频条目并补齐 `has_more` 推断。"""
  mid = str(media_id or "").strip()
  payload = await client.get_json(
    f"{API_BASE}/x/v3/fav/resource/list",
    params={
      "media_id": mid, "pn": str(pn), "ps": str(ps),
      "keyword": "", "order": "mtime", "type": "0", "tid": "0", "platform": "web",
    },
    referer=f"{WEB_ORIGIN}/medialist/detail/ml{mid}",
  )
  data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
  info = data.get("info") if isinstance(data.get("info"), dict) else {}
  items: list[dict[str, Any]] = []
  for raw in data.get("medias") or []:
    if not isinstance(raw, dict):
      continue
    bvid, title = str(raw.get("bvid") or "").strip(), str(raw.get("title") or "").strip()
    if not bvid or title == "已失效视频" or (int(raw.get("attr") or 0) & 1) != 0 or int(raw.get("type") or 0) != 2:
      continue
    items.append(raw)
  has_more = bool(data["has_more"]) if ("has_more" in data and data.get("has_more") is not None) else (int(pn) * int(ps)) < int(info.get("media_count") or 0)
  return {"info": info, "items": items, "has_more": has_more}


async def batch_deal_fav(
  client: BilibiliApiClient, aid: int | str, *, add_media_id: str = "", del_media_id: str = "",
) -> dict[str, Any]:
  """在线取消收藏或原子移动收藏夹（POST 零重试，必须携带 `bili_jct` CSRF）。"""
  csrf = client.bili_jct
  if not csrf:
    raise BilibiliAuthError(-111, "缺少 bili_jct，无法执行收藏夹写操作")
  return await client.post_form(
    f"{API_BASE}/x/v3/fav/resource/batch-deal",
    {"resources": f"{aid}:2", "add_media_ids": str(add_media_id or ""), "del_media_ids": str(del_media_id or ""), "csrf": csrf},
    referer=f"{WEB_ORIGIN}/", origin=WEB_ORIGIN,
  )


async def fetch_up_card(client: BilibiliApiClient, mid: str) -> dict[str, Any]:
  """拉取 UP 主空间资料卡片。"""
  clean_mid = str(mid or "").strip()
  payload = await client.get_json(
    f"{API_BASE}/x/web-interface/card", params={"mid": clean_mid, "photo": "true"},
    referer=f"https://space.bilibili.com/{clean_mid}/dynamic",
  )
  return payload["data"] if isinstance(payload.get("data"), dict) else {}


async def fetch_up_videos(client: BilibiliApiClient, mid: str, pn: int = 1, ps: int = 30) -> dict[str, Any]:
  """通过 WBI 接口拉取 UP 主投稿分页，并归一化时长秒数。"""
  clean_mid = str(mid or "").strip()
  payload = await client.get_json(
    f"{API_BASE}/x/space/wbi/arc/search",
    params={
      "mid": clean_mid, "pn": str(pn), "ps": str(ps),
      "tid": "0", "order": "pubdate", "keyword": "", "web_location": "1550101",
    },
    wbi=True, referer=f"https://space.bilibili.com/{clean_mid}/video",
  )
  data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
  list_obj = data.get("list") if isinstance(data.get("list"), dict) else {}
  page_obj = data.get("page") if isinstance(data.get("page"), dict) else {}
  items = [{**r, "duration_sec": _parse_duration_sec(r.get("length"))} for r in (list_obj.get("vlist") or []) if isinstance(r, dict)]
  total = int(page_obj.get("count") or 0)
  return {"items": items, "total": total, "has_more": (int(pn) * int(ps)) < total}


async def fetch_video_view(client: BilibiliApiClient, bvid: str) -> dict[str, Any]:
  """拉取稿件详情与分 P 列表。"""
  clean_bvid = str(bvid or "").strip()
  payload = await client.get_json(
    f"{API_BASE}/x/web-interface/view", params={"bvid": clean_bvid}, referer=f"{WEB_ORIGIN}/video/{clean_bvid}",
  )
  return payload["data"] if isinstance(payload.get("data"), dict) else {}


async def fetch_video_tags(client: BilibiliApiClient, bvid: str) -> list[str]:
  """拉取稿件标签（去重且上限 100 条）。"""
  clean_bvid = str(bvid or "").strip()
  payload = await client.get_json(
    f"{API_BASE}/x/tag/archive/tags", params={"bvid": clean_bvid}, referer=f"{WEB_ORIGIN}/video/{clean_bvid}",
  )
  tags: list[str] = []
  seen: set[str] = set()
  for entry in payload.get("data") or []:
    name = str(entry.get("tag_name") or "").strip() if isinstance(entry, dict) else ""
    if name and name not in seen:
      seen.add(name)
      tags.append(name)
      if len(tags) >= MAX_VIDEO_TAGS:
        break
  return tags


async def fetch_playurl(
  client: BilibiliApiClient, bvid: str, cid: int, *,
  target_qn: int = 120, codec_pref: str = "avc", allow_downgrade: bool = True,
) -> dict[str, Any]:
  """拉取 DASH/durl 流地址；首探 `qn=129`，缺失目标档位时补查合并，拒试看并优先 AAC。"""
  clean_bvid = str(bvid or "").strip()
  referer = f"{WEB_ORIGIN}/video/{clean_bvid}"

  async def _query(qn: int) -> dict[str, Any]:
    params = {"bvid": clean_bvid, "cid": str(int(cid)), "qn": str(int(qn)), "fnver": "0", "fnval": "4048", "fourk": "1", **_playurl_web_context()}
    resp = await client.get_json(f"{API_BASE}/x/player/wbi/playurl", params=params, wbi=True, referer=referer)
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    if _is_preview_playurl(data):
      raise BilibiliApiError(-403, "视频为试看片段，已拒绝下载")
    return data

  primary = await _query(129)
  dash = primary.get("dash") if isinstance(primary.get("dash"), dict) else {}
  videos = _merge_dash_videos(dash.get("video") or [], [])
  audios, is_silent = _extract_dash_audios(dash)
  accept_quality = [int(q) for q in (primary.get("accept_quality") or []) if str(q).isdigit()]

  if not any(int(v.get("id") or 0) == target_qn for v in videos) and target_qn != 129 and (not accept_quality or target_qn in accept_quality):
    extra_dash = (await _query(target_qn)).get("dash")
    if isinstance(extra_dash, dict):
      videos = _merge_dash_videos(videos, extra_dash.get("video") or [])
      extra_audios, extra_silent = _extract_dash_audios(extra_dash)
      if extra_audios:
        audios, is_silent = _extract_dash_audios({"audio": audios + extra_audios, "dolby": {"type": 0 if (is_silent and extra_silent) else 1}})

  durl_list = [x for x in (primary.get("durl") or []) if isinstance(x, dict)]
  selected = _select_video_stream(videos, target_qn, codec_pref, allow_downgrade) if videos else None
  return {
    "mode": "dash" if videos else "durl",
    "qn": int(selected.get("id") or 0) if selected else int(primary.get("quality") or 0),
    "quality": int(primary.get("quality") or 0), "accept_quality": accept_quality,
    "video": selected, "videos": videos, "audios": audios, "audio": audios[0] if audios else None,
    "is_silent": is_silent if videos else False, "durl": durl_list,
    "support_formats": primary.get("support_formats") or [],
  }


async def fetch_subtitles(client: BilibiliApiClient, aid: int, cid: int) -> list[dict[str, Any]]:
  """拉取并解析稿件分 P 字幕，严格校验 CDN 域名且剥离 Cookie。"""
  payload = await client.get_json(f"{API_BASE}/x/player/wbi/v2", params={"aid": str(int(aid)), "cid": str(int(cid))}, wbi=True, referer=f"{WEB_ORIGIN}/")
  data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
  sub_wrap = data.get("subtitle") if isinstance(data.get("subtitle"), dict) else {}
  results: list[dict[str, Any]] = []
  for entry in sub_wrap.get("subtitles") or []:
    norm_url = _is_allowed_subtitle_url(str(entry.get("subtitle_url") or "")) if isinstance(entry, dict) else ""
    if not norm_url:
      continue
    status, _, raw = await client.get_bytes(norm_url, include_cookies=False, referer=f"{WEB_ORIGIN}/", max_bytes=MAX_SUBTITLE_BYTES)
    if status != 200 or not raw:
      continue
    try:
      sub_json = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
      continue
    cues = parse_subtitle_body(sub_json.get("body") or []) if isinstance(sub_json, dict) else []
    if cues:
      results.append({
        "lan": str(entry.get("lan") or ""), "lan_doc": str(entry.get("lan_doc") or ""),
        "ai_type": int(entry.get("ai_type") or 0), "ai_status": int(entry.get("ai_status") or 0), "cues": cues,
      })
  return results


async def fetch_danmaku(client: BilibiliApiClient, cid: int, duration_ms: int) -> dict[str, Any]:
  """拉取分段 Protobuf 弹幕并抽稀；分段不可用或解码失败时回退 XML。"""
  clean_cid = int(cid)
  seg_count = max(1, min(120, (max(0, int(duration_ms)) + 359999) // 360000))
  all_items: list[list[Any]] = []
  try:
    for idx in range(1, seg_count + 1):
      status, resp_headers, raw = await client.get_bytes(
        f"{API_BASE}/x/v2/dm/web/seg.so",
        params={"type": "1", "oid": str(clean_cid), "segment_index": str(idx)},
        headers={"Accept": "application/octet-stream"}, referer=f"{WEB_ORIGIN}/", max_bytes=MAX_DM_SEGMENT_BYTES,
      )
      if status != 200:
        raise BilibiliApiError(status, f"弹幕分段请求失败 ({status})", http_status=status)
      raw_ctype = next((str(v) for k, v in (resp_headers or {}).items() if str(k).lower() == "content-type"), "")
      ctype = raw_ctype.split(";", 1)[0].strip().lower()
      if "json" in ctype or raw.lstrip().startswith(b"{"):
        ok_json, payload = _parse_json_payload(raw, "")
        if ok_json and isinstance(payload, dict):
          dm_host = (urlparse(API_BASE).hostname or "api.bilibili.com").lower()
          try:
            client.risk.classify_response(status, payload, resp_headers, host=dm_host, path="/x/v2/dm/web/seg.so")
          except (VerificationRequiredError, RiskCooldownError) as exc:
            client._report_remote_backoff(dm_host, resp_headers or {}, exc)
            raise
      all_items.extend(decode_dm_seg_reply(raw))
    return {"source": "seg", "segment_count": seg_count, "items": thin_danmaku_items(all_items)}
  except _FATAL_FALLBACK_EXCS:
    raise
  except (BilibiliApiError, ValueError):
    status, _, raw = await client.get_bytes(
      f"{COMMENT_XML_BASE}/{clean_cid}.xml", include_cookies=False, referer=f"{WEB_ORIGIN}/", max_bytes=MAX_DM_SEGMENT_BYTES,
    )
    if status != 200 or not raw:
      return {"source": "xml", "segment_count": 0, "items": []}
    try:
      xml_items = decode_dm_xml(raw.decode("utf-8", errors="replace"))
    except ValueError:
      xml_items = []
    return {"source": "xml", "segment_count": 1, "items": thin_danmaku_items(xml_items)}


async def fetch_hot_comments(client: BilibiliApiClient, aid: int, *, max_pages: int = 3) -> dict[str, Any]:
  """拉取热门评论分页（含置顶与 1 层楼中楼），使用紧凑 JSON 序列化 `pagination_str`。"""
  pages, clean_aid = max(1, min(10, int(max_pages))), int(aid)
  cursor, total_count = "", 0
  pinned_raw: dict[str, Any] | None = None
  all_replies: list[dict[str, Any]] = []
  for page_idx in range(pages):
    pag_str = json.dumps({"offset": cursor}, separators=(",", ":"), ensure_ascii=False)
    payload = await client.get_json(
      f"{API_BASE}/x/v2/reply/wbi/main",
      params={
        "oid": str(clean_aid), "type": "1", "mode": "3",
        "pagination_str": pag_str, "ps": "20", "plat": "1", "web_location": "1315875",
      },
      wbi=True, referer=f"{WEB_ORIGIN}/",
    )
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    cur_obj = data.get("cursor") if isinstance(data.get("cursor"), dict) else {}
    if page_idx == 0:
      total_count = int(cur_obj.get("all_count") or 0)
      top_obj = data.get("top") if isinstance(data.get("top"), dict) else {}
      if isinstance(top_obj.get("upper"), dict):
        pinned_raw = top_obj["upper"]
      elif (top_list := data.get("top_replies") or []) and isinstance(top_list[0], dict):
        pinned_raw = top_list[0]
    all_replies.extend(r for r in (data.get("replies") or []) if isinstance(r, dict))
    pag_reply = cur_obj.get("pagination_reply") if isinstance(cur_obj.get("pagination_reply"), dict) else {}
    next_cursor = str(pag_reply.get("next_offset") or "")
    if bool(cur_obj.get("is_end")) or not next_cursor or next_cursor == cursor:
      break
    cursor = next_cursor
  return normalize_comments_archive(pinned_raw, all_replies, total_count)
