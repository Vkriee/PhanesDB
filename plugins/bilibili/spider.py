"""Bilibili 爬虫任务编排：收藏夹与 UP 主投稿采集、伴随资产落盘与人工验证暂停恢复 (plugins/bilibili/spider.py)。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any, Awaitable, Callable

from core.db.sidecars import SIDECARS_DIR_NAME, SUBTITLE_LAN_RE
from core.plugin_sdk import emit_event, get_spider_blacklisted_ids, resolve_plugin_library_path

from .api_client import BilibiliApiClient
from .config import CODEC_PREF_TO_ID, QUALITY_TO_QN, load_bilibili_config
from .endpoints import (
  batch_deal_fav, fetch_danmaku, fetch_fav_folders, fetch_fav_resources, fetch_hot_comments, fetch_nav,
  fetch_playurl, fetch_subtitles, fetch_up_card, fetch_up_videos, fetch_video_tags, fetch_video_view,
)
from .library_index import BilibiliLibraryIndex, resolve_fav_folder_path, resolve_up_folder_path
from .local_favorites import LOCAL_FAVORITES_NAME, flush_folder_unfavorites
from .media_downloader import BilibiliMediaDownloader
from .risk_control import BilibiliApiError, BilibiliAuthError, RiskCooldownError, VerificationRequiredError

_SPACE_MID_RE = re.compile(r"space\.bilibili\.com/(\d+)", re.IGNORECASE)
_COVER_CANDIDATES = ("cover.jpg", "cover.jpeg", "cover.png", "cover.webp")
_VERIFY_URL = "https://www.bilibili.com/"
_logger = logging.getLogger(__name__)


def _read_json_dict(path: Path) -> dict[str, Any] | None:
  try:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else None
  except Exception:
    return None


def _parse_up_mid(raw: str) -> str:
  text = str(raw or "").strip()
  if not text:
    return ""
  return text if text.isdigit() else (m.group(1) if (m := _SPACE_MID_RE.search(text)) else "")


def _atomic_write_json(path: Path, payload: Any) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
  try:
    with open(tmp, "w", encoding="utf-8") as fp:
      json.dump(payload, fp, ensure_ascii=False, separators=(",", ":"))
      fp.flush()
    os.replace(tmp, path)
  except BaseException:
    if tmp.exists():
      try:
        tmp.unlink()
      except OSError:
        pass
    raise


def _to_rel_path(library_root: Path, abs_path: Path) -> str:
  return os.path.relpath(os.path.abspath(abs_path), os.path.abspath(library_root)).replace("\\", "/")


def _safe_int(val: Any, default: int = 0) -> int:
  if isinstance(val, bool) or val is None:
    return default
  try:
    return int(val)
  except (TypeError, ValueError):
    return default


def _build_local_cover_meta(library_root: Path, sc_dir: Path, cover_info: dict[str, Any] | None = None) -> dict[str, Any] | None:
  if isinstance(cover_info, dict) and cover_info.get("path") and (cp := Path(str(cover_info["path"]))).is_file():
    return {
      "rel_path": _to_rel_path(library_root, cp), "width": _safe_int(cover_info.get("width")),
      "height": _safe_int(cover_info.get("height")), "file_size": _safe_int(cover_info.get("file_size"), int(cp.stat().st_size)),
    }
  for fname in _COVER_CANDIDATES:
    if (fp := sc_dir / fname).is_file():
      return {"rel_path": _to_rel_path(library_root, fp), "file_size": int(fp.stat().st_size)}
  return None


class BilibiliSpider:
  """协调收藏夹与指定 UP 主的增量/遍历采集，支持人机验证暂停等待与 Cookie 热重载。"""

  def __init__(
    self, config: dict[str, Any], plugin_dir: str | os.PathLike[str], *,
    mode: str = "update", single_creator: str | None = None, max_pages: int | None = None,
    client: BilibiliApiClient | None = None, downloader: BilibiliMediaDownloader | None = None,
    emitter: Callable[[str, dict[str, Any]], None] | None = None,
    resume_event: asyncio.Event | None = None, stop_event: asyncio.Event | None = None,
    db_path: str | None = None,
  ) -> None:
    self.config = dict(config or {})
    self.plugin_dir = Path(plugin_dir)
    self.data_dir = self.plugin_dir / "data"
    self.mode = str(mode or "update").strip().lower()
    self.single_creator = str(single_creator or "").strip() or None
    self.max_pages = max(1, int(max_pages)) if max_pages is not None else None
    self._emitter = emitter or emit_event
    self._resume_event = resume_event
    self._stop_event = stop_event
    self.library_root = Path(resolve_plugin_library_path(str(self.plugin_dir), self.config))
    self._blacklisted_ids = get_spider_blacklisted_ids(self, db_path=db_path or str(self.data_dir / "library.db"), source="bilibili", include_trashed=True)
    self._owns_client = client is None
    self._client: BilibiliApiClient = client or BilibiliApiClient(self.config, self.data_dir)
    self._owns_downloader = downloader is None
    self._downloader: BilibiliMediaDownloader = downloader or BilibiliMediaDownloader(self.config, self._client)
    self._library_index = BilibiliLibraryIndex(self.library_root)
    self._used_fav_names: dict[str, str] = {}
    self._resolved_aids: dict[str, int] = {}
    self._pending_unfav_path = self.data_dir / "pending_unfavorite.json"
    self.stats: dict[str, Any] = {
      "tweets": 0, "tags": 0, "downloaded": 0, "copied": 0, "skipped": 0, "failed": 0,
      "bytes": 0, "active_target": "", "active_page": 0, "completed_users": 0,
    }

  def _add_bytes(self, n: int) -> None:
    if n > 0:
      self.stats["bytes"] += int(n)

  def _crawler_cfg(self) -> dict[str, Any]:
    return self.config.get("crawler") if isinstance(self.config.get("crawler"), dict) else {}

  async def _await_verification_resume(self) -> bool:
    self._emitter("verification_required", {
      "url": _VERIFY_URL, "reason": "risk_control",
      "message": "Bilibili 触发人机验证，请在浏览器完成验证并同步 Cookie 后点击继续",
      "supports_cookie_sync": True,
    })
    if self._resume_event is None:
      return False
    waiters = [asyncio.create_task(self._resume_event.wait())]
    stop_task = asyncio.create_task(self._stop_event.wait()) if self._stop_event is not None else None
    if stop_task is not None:
      waiters.append(stop_task)
    try:
      done, pending = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
      for p in pending:
        p.cancel()
      if pending:
        await asyncio.gather(*pending, return_exceptions=True)
      if stop_task is not None and stop_task in done:
        return False
      self._resume_event.clear()
      fresh_cfg = load_bilibili_config(self.plugin_dir)
      self._client.reload_cookies(str((fresh_cfg.get("auth") or {}).get("cookies") or ""))
      self.config = fresh_cfg
      return True
    except asyncio.CancelledError:
      for w in waiters:
        if not w.done():
          w.cancel()
      raise

  async def _call_guarded(self, coro_factory: Callable[[], Awaitable[Any]]) -> Any:
    while True:
      if self._stop_event is not None and self._stop_event.is_set():
        raise asyncio.CancelledError("停止信号已触发")
      try:
        return await coro_factory()
      except VerificationRequiredError:
        if not await self._await_verification_resume():
          raise
      except BilibiliAuthError as exc:
        self._emitter("auth_error", {"kind": "cookie", "reason": "login_expired", "message": str(exc) or "Bilibili 登录态已失效，请重新同步 Cookie"})
        raise

  async def run(self) -> dict[str, Any]:
    """执行本轮 Bilibili 采集任务并返回汇总统计。"""
    try:
      await self._call_guarded(lambda: self._client.ensure_web_device())
      cr = self._crawler_cfg()
      targets = self.config.get("targets") if isinstance(self.config.get("targets"), dict) else {}
      if self.single_creator:
        low = self.single_creator.lower()
        if low == "favorites":
          await self._crawl_favorites(only_media_id=None)
        elif low.startswith("favorites_"):
          await self._crawl_favorites(only_media_id=self.single_creator[len("favorites_") :].strip())
        elif low.startswith("fav_"):
          await self._crawl_favorites(only_media_id=self.single_creator[len("fav_") :].strip())
        elif mid := _parse_up_mid(self.single_creator):
          await self._crawl_up_creator(mid)
      else:
        should_fav = bool(cr.get("crawl_favorites", True)) and not (self.mode == "traverse" and bool(cr.get("traverse_skip_favorites", False)))
        if should_fav:
          await self._crawl_favorites(only_media_id=None)
        for raw_up in targets.get("creators") or []:
          if mid := _parse_up_mid(str(raw_up)):
            await self._crawl_up_creator(mid)
    except (BilibiliAuthError, VerificationRequiredError):
      pass
    finally:
      if self._owns_downloader:
        await self._downloader.aclose()
      if self._owns_client:
        await self._client.aclose()
    return dict(self.stats)

  async def _crawl_target_pages(
    self,
    fetch_page: Callable[[int], Awaitable[dict[str, Any]]],
    folder_abs: Path,
    folder_rel: str,
    creator_meta: dict[str, str],
    *,
    local_fav_media_id: str | None = None,
  ) -> list[dict[str, Any]]:
    stop_limit = _safe_int(self._crawler_cfg().get("update_stop_consecutive"), 5)
    consecutive, pn = 0, 1
    local_fav_items: list[dict[str, Any]] = []
    while self.max_pages is None or pn <= self.max_pages:
      self.stats["active_page"] = pn
      page_res = await self._call_guarded(lambda p=pn: fetch_page(p))
      items = page_res.get("items") or []
      if not items:
        break
      stop_early = False
      for item in items:
        bvid = str(item.get("bvid") or "").strip()
        if not bvid:
          continue
        status = await self._process_video(bvid, folder_abs, folder_rel, creator_meta)
        if local_fav_media_id and status in ("downloaded", "copied", "existing"):
          aid = _safe_int(item.get("id")) or self._resolved_aids.get(bvid, 0)
          local_fav_items.append({"media_id": local_fav_media_id, "bvid": bvid, "aid": aid})
          consecutive = 0
        elif status in ("existing", "blacklisted"):
          consecutive += 1
          if self.mode == "update" and consecutive >= stop_limit:
            stop_early = True
            break
        else:
          consecutive = 0
      if stop_early or not page_res.get("has_more"):
        break
      pn += 1
    self.stats["completed_users"] += 1
    return local_fav_items

  async def _resolve_aid_for_unfav(self, bvid: str) -> int:
    cached = self._resolved_aids.get(bvid, 0)
    if cached > 0:
      return cached
    view = await self._call_guarded(lambda: fetch_video_view(self._client, bvid))
    aid = _safe_int(view.get("aid"))
    if aid > 0:
      self._resolved_aids[bvid] = aid
    return aid

  async def _crawl_favorites(self, *, only_media_id: str | None) -> None:
    nav = await self._call_guarded(lambda: fetch_nav(self._client))
    my_mid = str(nav.get("mid") or (self.config.get("auth") or {}).get("uid") or "").strip()
    if not my_mid:
      return
    folders = await self._call_guarded(lambda: fetch_fav_folders(self._client, my_mid))
    cr = self._crawler_cfg()
    disabled = {str(x).strip() for x in (cr.get("disabled_collects_ids") or []) if str(x).strip()}
    local_fav_enabled = bool(cr.get("enable_local_favorites", False))
    for folder in folders:
      media_id = str(folder.get("id") or "").strip()
      if not media_id or (only_media_id and media_id != only_media_id) or (not only_media_id and media_id in disabled):
        continue
      title = str(folder.get("title") or f"收藏夹_{media_id}").strip()
      is_local_fav = local_fav_enabled and title == LOCAL_FAVORITES_NAME and media_id not in disabled
      folder_abs, folder_rel = resolve_fav_folder_path(self.library_root, media_id, title, used_names=self._used_fav_names)
      handle = f"fav_{media_id}"
      self.stats["active_target"] = title
      self._emitter("creator_profile", {
        "source": "bilibili", "handle": handle, "display_name": title, "external_id": media_id,
        "library_root": os.path.abspath(self.library_root), "folder_rel_path": folder_rel,
        "group_name": "收藏夹", "group_type": "favorites", "favcat_name": title,
      })
      creator_meta = {"handle": handle, "display_name": title, "external_id": media_id, "group_name": "收藏夹", "group_type": "favorites", "favcat_name": title}
      local_fav_items = await self._crawl_target_pages(
        lambda p, m=media_id: fetch_fav_resources(self._client, m, pn=p, ps=20),
        folder_abs, folder_rel, creator_meta,
        local_fav_media_id=(media_id if is_local_fav else None),
      )
      if is_local_fav:
        await flush_folder_unfavorites(
          media_id,
          local_fav_items,
          pending_path=self._pending_unfav_path,
          resolve_aid=self._resolve_aid_for_unfav,
          unfavorite_one=lambda aid, mid: self._call_guarded(lambda: batch_deal_fav(self._client, aid, del_media_id=mid)),
        )

  async def _crawl_up_creator(self, mid: str) -> None:
    card_resp = await self._call_guarded(lambda: fetch_up_card(self._client, mid))
    card = card_resp.get("card") if isinstance(card_resp.get("card"), dict) else card_resp
    name = str(card.get("name") or mid).strip()
    folder_abs, folder_rel = resolve_up_folder_path(self.library_root, mid, name)
    self.stats["active_target"] = name
    self._emitter("creator_profile", {
      "source": "bilibili", "handle": mid, "display_name": name, "external_id": mid,
      "bio": str(card.get("sign") or ""), "avatar_url": str(card.get("face") or ""),
      "followers_count": _safe_int(card.get("fans")), "following_count": _safe_int(card.get("attention")),
      "library_root": os.path.abspath(self.library_root), "folder_rel_path": folder_rel,
    })
    await self._crawl_target_pages(
      lambda p: fetch_up_videos(self._client, mid, pn=p, ps=30),
      folder_abs, folder_rel, {"handle": mid, "display_name": name, "external_id": mid},
    )

  async def _save_part_sidecars(self, aid: int, cid: int, idx: int, dur_ms: int, sc_dir: Path, part_entry: dict[str, Any]) -> None:
    cr = self._crawler_cfg()
    if bool(cr.get("download_danmaku", True)):
      try:
        dm_res = await self._call_guarded(lambda: fetch_danmaku(self._client, cid, dur_ms))
        dm_items = dm_res.get("items") if isinstance(dm_res, dict) else []
        dm_path = sc_dir / f"p{idx:03d}.danmaku.json"
        _atomic_write_json(dm_path, {"v": 1, "items": dm_items})
        part_entry["danmaku_rel_path"] = _to_rel_path(self.library_root, dm_path)
        part_entry["danmaku_count"] = len(dm_items)
      except (BilibiliAuthError, VerificationRequiredError):
        raise
      except (BilibiliApiError, RiskCooldownError, ValueError):
        pass
    if bool(cr.get("download_subtitles", True)):
      try:
        subs = await self._call_guarded(lambda: fetch_subtitles(self._client, aid, cid))
        sub_entries: list[dict[str, Any]] = []
        for sub in subs or []:
          lan = str(sub.get("lan") or "").strip()
          if not SUBTITLE_LAN_RE.match(lan):
            continue
          sub_path = sc_dir / f"p{idx:03d}.sub.{lan}.json"
          is_ai = bool(sub.get("ai_type"))
          lan_doc = str(sub.get("lan_doc") or lan)
          _atomic_write_json(sub_path, {"v": 1, "lan": lan, "lan_doc": lan_doc, "is_ai": is_ai, "cues": list(sub.get("cues") or [])})
          sub_entries.append({"lan": lan, "lan_doc": lan_doc, "is_ai": is_ai, "rel_path": _to_rel_path(self.library_root, sub_path)})
        if sub_entries:
          part_entry["subtitles"] = sub_entries
      except (BilibiliAuthError, VerificationRequiredError):
        raise
      except (BilibiliApiError, RiskCooldownError):
        pass

  async def _save_comments_sidecar(self, aid: int, sc_dir: Path) -> dict[str, Any] | None:
    cr = self._crawler_cfg()
    if not bool(cr.get("download_comments", True)):
      return None
    try:
      max_pages = max(1, min(10, _safe_int(cr.get("comments_max_pages"), 3)))
      cm = await self._call_guarded(lambda: fetch_hot_comments(self._client, aid, max_pages=max_pages))
      replies = list(cm.get("replies") or cm.get("items") or [])
      fetched_at = _safe_int(cm.get("fetched_at"), int(time.time()))
      total_count = _safe_int(cm.get("total_count"), len(replies))
      cm_path = sc_dir / "comments.json"
      _atomic_write_json(cm_path, {"v": 1, "total_count": total_count, "fetched_at": fetched_at, "pinned": cm.get("pinned"), "items": replies})
      return {"rel_path": _to_rel_path(self.library_root, cm_path), "total_count": total_count, "archived_count": len(replies), "fetched_at": fetched_at}
    except (BilibiliAuthError, VerificationRequiredError):
      raise
    except (BilibiliApiError, RiskCooldownError):
      return None

  async def _process_video(self, bvid: str, folder_abs: Path, folder_rel: str, creator_meta: dict[str, str]) -> str:
    if bvid in self._blacklisted_ids:
      self.stats["skipped"] += 1
      return "blacklisted"
    if self._library_index.has_work_in_folder(bvid, folder_abs):
      self.stats["skipped"] += 1
      return "existing"
    try:
      reused = self._library_index.try_reuse_work(bvid, folder_abs)
      if reused is not None and not reused.get("already_in_place"):
        return await self._emit_reused_work(bvid, folder_abs, folder_rel, creator_meta, reused)
      return await self._download_fresh_video(bvid, folder_abs, folder_rel, creator_meta)
    except (BilibiliAuthError, VerificationRequiredError, asyncio.CancelledError):
      raise
    except (BilibiliApiError, RiskCooldownError, RuntimeError, OSError) as exc:
      _logger.warning("跳过异常视频 %s: %s", bvid, exc)
      self.stats["failed"] += 1
      return "failed"

  async def _download_fresh_video(self, bvid: str, folder_abs: Path, folder_rel: str, creator_meta: dict[str, str]) -> str:
    view = await self._call_guarded(lambda: fetch_video_view(self._client, bvid))
    aid = _safe_int(view.get("aid"))
    if aid <= 0:
      self.stats["failed"] += 1
      return "failed"
    self._resolved_aids[bvid] = aid
    try:
      tags = await self._call_guarded(lambda: fetch_video_tags(self._client, bvid))
    except (BilibiliAuthError, VerificationRequiredError):
      raise
    except (BilibiliApiError, RiskCooldownError):
      tags = []

    sc_dir = folder_abs / SIDECARS_DIR_NAME / bvid
    # 严格先下载封面再抓取视频分 P 与伴随资产
    cover_meta = _build_local_cover_meta(self.library_root, sc_dir, await self._downloader.download_cover(str(view.get("pic") or ""), sc_dir))
    cr = self._crawler_cfg()
    target_qn = QUALITY_TO_QN.get(str(cr.get("video_quality") or "4k").lower(), 120)
    codec_pref = str(cr.get("video_codec") or "avc").lower()
    codec_pref = codec_pref if codec_pref in CODEC_PREF_TO_ID else "avc"
    allow_downgrade = bool(cr.get("allow_quality_downgrade", True))

    videos_map: dict[int, Path] = {}
    media_files: list[dict[str, Any]] = []
    parts_meta: list[dict[str, Any]] = []
    total_duration_ms = 0
    for idx, page in enumerate(view.get("pages") if isinstance(view.get("pages"), list) else []):
      cid = _safe_int(page.get("cid"))
      dur_ms = max(0, _safe_int(page.get("duration")) * 1000)
      total_duration_ms += dur_ms
      if cid <= 0:
        continue
      fetch_p = lambda c=cid: self._call_guarded(lambda: fetch_playurl(self._client, bvid, c, target_qn=target_qn, codec_pref=codec_pref, allow_downgrade=allow_downgrade))
      dst_mp4 = folder_abs / f"{bvid}-{idx}.mp4"
      dl_res = await self._downloader.download_part_video(bvid, cid, dst_mp4, playurl_data=await fetch_p(), refresh_playurl=fetch_p, on_bytes=self._add_bytes)
      videos_map[idx] = dst_mp4
      part_entry: dict[str, Any] = {"index": idx, "cid": cid, "title": str(page.get("part") or f"P{idx + 1}"), "duration_ms": dur_ms}
      await self._save_part_sidecars(aid, cid, idx, dur_ms, sc_dir, part_entry)
      parts_meta.append(part_entry)
      dim = page.get("dimension") if isinstance(page.get("dimension"), dict) else {}
      media_files.append({
        "media_index": idx, "rel_path": f"{folder_rel}/{bvid}-{idx}.mp4", "original_url": f"https://www.bilibili.com/video/{bvid}",
        "media_type": "video", "width": _safe_int(dim.get("width")), "height": _safe_int(dim.get("height")),
        "duration_ms": dur_ms, "file_size": _safe_int(dl_res.get("size")),
      })
    if not media_files:
      self.stats["failed"] += 1
      return "failed"

    comments_meta = await self._save_comments_sidecar(aid, sc_dir)
    self._library_index.register_work(bvid, folder_abs, videos_map, sc_dir if sc_dir.is_dir() else None)
    self._emit_work_batch(bvid, view, tags, folder_rel, creator_meta, media_files, cover_meta, parts_meta, comments_meta, total_duration_ms)
    self.stats["downloaded"] += 1
    self.stats["tweets"] += 1
    self.stats["tags"] += len(tags)
    return "downloaded"

  def _reconcile_reused_sidecars(self, sc_dir: Path, pages: list[dict[str, Any]], reused_videos: dict[int, Any]) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    parts_meta: list[dict[str, Any]] = []
    indices = sorted(set(reused_videos) | set(range(len(pages))))
    for idx in indices:
      page = pages[idx] if 0 <= idx < len(pages) and isinstance(pages[idx], dict) else {}
      part_entry: dict[str, Any] = {"index": idx, "cid": _safe_int(page.get("cid")), "title": str(page.get("part") or f"P{idx + 1}"), "duration_ms": _safe_int(page.get("duration")) * 1000}
      dm_path = sc_dir / f"p{idx:03d}.danmaku.json"
      if dm_path.is_file():
        part_entry["danmaku_rel_path"] = _to_rel_path(self.library_root, dm_path)
        if (dm_data := _read_json_dict(dm_path)) is not None and isinstance(dm_data.get("items"), list):
          part_entry["danmaku_count"] = len(dm_data["items"])
      sub_entries: list[dict[str, Any]] = []
      if sc_dir.is_dir():
        prefix = f"p{idx:03d}.sub."
        for sp in sorted(sc_dir.glob(f"{prefix}*.json")):
          lan = sp.name[len(prefix) : -5]
          if not SUBTITLE_LAN_RE.match(lan):
            continue
          sub_data = _read_json_dict(sp) or {}
          sub_entries.append({"lan": lan, "lan_doc": str(sub_data.get("lan_doc") or lan), "is_ai": bool(sub_data.get("is_ai")), "rel_path": _to_rel_path(self.library_root, sp)})
      if sub_entries:
        part_entry["subtitles"] = sub_entries
      parts_meta.append(part_entry)
    comments_meta: dict[str, Any] | None = None
    cm_path = sc_dir / "comments.json"
    if cm_path.is_file():
      cm_data = _read_json_dict(cm_path) or {}
      items = cm_data.get("items") if isinstance(cm_data.get("items"), list) else []
      comments_meta = {"rel_path": _to_rel_path(self.library_root, cm_path), "total_count": _safe_int(cm_data.get("total_count"), len(items)), "archived_count": len(items), "fetched_at": _safe_int(cm_data.get("fetched_at"))}
    return parts_meta, comments_meta

  async def _emit_reused_work(self, bvid: str, folder_abs: Path, folder_rel: str, creator_meta: dict[str, str], reused: dict[str, Any]) -> str:
    view = await self._call_guarded(lambda: fetch_video_view(self._client, bvid))
    if (reused_aid := _safe_int(view.get("aid"))) > 0:
      self._resolved_aids[bvid] = reused_aid
    sc_dir = folder_abs / SIDECARS_DIR_NAME / bvid
    cover_meta = _build_local_cover_meta(self.library_root, sc_dir)
    pages = view.get("pages") if isinstance(view.get("pages"), list) else []
    reused_videos = reused.get("videos") or {}
    media_files: list[dict[str, Any]] = []
    for idx, vpath in sorted(reused_videos.items()):
      page = pages[idx] if 0 <= idx < len(pages) and isinstance(pages[idx], dict) else {}
      dim = page.get("dimension") if isinstance(page.get("dimension"), dict) else {}
      media_files.append({
        "media_index": idx, "rel_path": f"{folder_rel}/{Path(vpath).name}", "original_url": f"https://www.bilibili.com/video/{bvid}",
        "media_type": "video", "width": _safe_int(dim.get("width")), "height": _safe_int(dim.get("height")),
        "duration_ms": _safe_int(page.get("duration")) * 1000, "file_size": int(Path(vpath).stat().st_size) if Path(vpath).is_file() else 0,
      })
    parts_meta, comments_meta = self._reconcile_reused_sidecars(sc_dir, pages, reused_videos)
    total_dur = sum(_safe_int(p.get("duration")) * 1000 for p in pages if isinstance(p, dict))
    self._emit_work_batch(bvid, view, [], folder_rel, creator_meta, media_files, cover_meta, parts_meta, comments_meta, total_dur)
    self.stats["copied"] += 1
    self.stats["tweets"] += 1
    return "copied"

  def _emit_work_batch(
    self, bvid: str, view: dict[str, Any], tags: list[str], folder_rel: str, creator_meta: dict[str, str],
    media_files: list[dict[str, Any]], cover_meta: dict[str, Any] | None, parts_meta: list[dict[str, Any]],
    comments_meta: dict[str, Any] | None, total_duration_ms: int,
  ) -> None:
    stat = view.get("stat") if isinstance(view.get("stat"), dict) else {}
    owner = view.get("owner") if isinstance(view.get("owner"), dict) else {}
    extra_meta: dict[str, Any] = {
      "aid": _safe_int(view.get("aid")), "parts": parts_meta,
      "stats_extra": {"danmaku_count": _safe_int(stat.get("danmaku")), "coin_count": _safe_int(stat.get("coin"))},
      "total_duration_ms": max(0, int(total_duration_ms)), "download_completed": True,
    }
    if cover_meta:
      extra_meta["cover"] = cover_meta
    if comments_meta:
      extra_meta["comments"] = comments_meta
    payload: dict[str, Any] = {
      "source": "bilibili", "work_id": bvid, "source_url": f"https://www.bilibili.com/video/{bvid}",
      "creator_handle": creator_meta["handle"], "creator_display_name": creator_meta["display_name"],
      "creator_external_id": creator_meta["external_id"], "library_root": os.path.abspath(self.library_root),
      "folder_rel_path": folder_rel, "author_external_id": str(owner.get("mid") or creator_meta["external_id"]),
      "author_handle": str(owner.get("mid") or creator_meta["external_id"]),
      "author_name": str(owner.get("name") or creator_meta["display_name"]),
      "author_avatar_url": str(owner.get("face") or ""), "title": str(view.get("title") or bvid),
      "content_text": str(view.get("desc") or ""), "expanded_urls": [], "tags": [{"name": t} for t in tags],
      "lang": "zh", "reply_count": _safe_int(stat.get("reply")), "retweet_count": _safe_int(stat.get("share")),
      "like_count": _safe_int(stat.get("like")), "bookmark_count": _safe_int(stat.get("favorite")),
      "view_count": _safe_int(stat.get("view")), "is_retweet": False, "quoted_work_id": "", "is_sensitive": False,
      "published_at": _safe_int(view.get("pubdate")), "extra_metadata": extra_meta, "media_files": media_files,
    }
    for opt_k in ("group_name", "group_type", "favcat_name"):
      if creator_meta.get(opt_k):
        payload[f"creator_{opt_k}"] = creator_meta[opt_k]
    self._emitter("works_batch", {"items": [payload]})
