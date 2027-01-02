"""Bilibili 插件核心协议 Hook：配置、Cookie、收藏夹同步、配置联动、在线操作与互动刷新 (plugins/bilibili/core_hooks.py)。"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import time
from typing import Any

from core.db.queries_audio import is_path_within_root
from core.db.sidecars import _is_safe_rel_path, read_folder_marker
from core.plugin_manager.hook_loader import MoveFavoriteContext, OnlineActionError, UnfavoriteContext
from core.plugin_sdk import resolve_plugin_library_path, sanitize_filename

from .api_client import BilibiliApiClient
from .config import PLUGIN_DIR, format_bilibili_cookie_status, inspect_bilibili_cookies, normalize_bilibili_config
from .endpoints import batch_deal_fav, fetch_fav_folders, fetch_nav, fetch_video_view
from .risk_control import BilibiliApiError, BilibiliAuthError, RiskCooldownError, VerificationRequiredError

_SPACE_URL_RE = re.compile(r"(?:https?://)?space\.bilibili\.com/(\d+)(?:[/?#\s]|$)", re.IGNORECASE)
_SPLIT_RE = re.compile(r"[\r\n,;，；\s]+")
_FAV_DIR_NAME = "收藏夹"


def _extract_uid(raw: str) -> str:
  text = str(raw or "").strip()
  if not text or text.startswith("#"):
    return ""
  return text if text.isdigit() else (m.group(1) if (m := _SPACE_URL_RE.search(text)) else "")


def _safe_int(val: Any, default: int = 0) -> int:
  if isinstance(val, bool) or val is None:
    return default
  try:
    return int(val)
  except (TypeError, ValueError):
    return default


def _cookie_key(cookie_str: str) -> str:
  return hashlib.sha256(str(cookie_str or "").encode("utf-8")).hexdigest()[:16]


def _extract_fav_media_id(info: dict[str, Any]) -> str:
  handle = str(info.get("handle") or "").strip()
  low = handle.lower()
  if low.startswith("fav_"):
    return handle[4:].strip()
  return handle[len("favorites_") :].strip() if low.startswith("favorites_") else ""


def _acquire_action_client(config: dict[str, Any], plugin_dir: Path, batch_stack: Any | None,
  batch_state: dict[str, Any] | None) -> tuple[BilibiliApiClient, bool]:
  data_dir = Path(plugin_dir) / "data" if plugin_dir else PLUGIN_DIR / "data"
  cookie_str = str((config.get("auth") or {}).get("cookies") or "")
  if batch_stack is not None and isinstance(batch_state, dict):
    key = ("bilibili_api_client", str(data_dir), _cookie_key(cookie_str))
    if (cached := batch_state.get(key)) is not None:
      return cached, False
    client = BilibiliApiClient(config, data_dir)

    async def _close_client(*_exc: Any) -> None:
      batch_state.pop(key, None)
      await client.aclose()

    batch_stack.push_async_exit(_close_client)
    batch_state[key] = client
    return client, False
  return BilibiliApiClient(config, data_dir), True


def _resolve_source_media_id(work_detail: dict[str, Any], config: dict[str, Any], plugin_dir: Path) -> str:
  ext_id = str(work_detail.get("creator_external_id") or "").strip()
  if ext_id.isdigit():
    return ext_id
  from_handle = _extract_fav_media_id({"handle": work_detail.get("creator_handle")})
  if from_handle.isdigit():
    return from_handle
  raw_folder_rel = str(work_detail.get("creator_folder_rel_path") or "")
  folder_rel = _is_safe_rel_path(raw_folder_rel)
  if folder_rel:
    lib_root = str(work_detail.get("library_root") or "").strip() or resolve_plugin_library_path(str(plugin_dir or PLUGIN_DIR), config)
    if lib_root:
      folder_abs = os.path.join(lib_root, *folder_rel.split("/"))
      if is_path_within_root(os.path.realpath(folder_abs), os.path.realpath(lib_root)):
        marker = read_folder_marker(folder_abs)
        if marker:
          m_ext = str(marker.get("external_id") or "").strip()
          if m_ext.isdigit():
            return m_ext
          if (m_handle := _extract_fav_media_id(marker)).isdigit():
            return m_handle
  return ""


async def _resolve_aid(client: BilibiliApiClient, work_detail: dict[str, Any]) -> int:
  em = work_detail.get("extra_metadata") if isinstance(work_detail.get("extra_metadata"), dict) else {}
  if (aid := _safe_int(em.get("aid"))) > 0:
    return aid
  bvid = str(work_detail.get("work_id") or "").strip()
  return _safe_int((await fetch_video_view(client, bvid)).get("aid")) if bvid else 0


def _desensitized_action_error(exc: BaseException, action_label: str) -> OnlineActionError:
  if isinstance(exc, VerificationRequiredError):
    return OnlineActionError(f"Bilibili 触发风控或人机验证，{action_label}已中止")
  if isinstance(exc, RiskCooldownError):
    return OnlineActionError(f"Bilibili 接口冷却中，请稍后重试{action_label}")
  if isinstance(exc, BilibiliAuthError):
    return OnlineActionError(f"Bilibili 登录态或 CSRF 无效，请重新同步 Cookie 后重试{action_label}")
  if isinstance(exc, BilibiliApiError):
    return OnlineActionError(f"Bilibili {action_label}失败 (code={exc.code}, status={exc.http_status})")
  return OnlineActionError(f"Bilibili {action_label}失败 ({type(exc).__name__})")


def normalize_config(merged: dict[str, Any], default_cfg: dict[str, Any]) -> dict[str, Any]:
  """归一化 Bilibili 配置并清洗目标 UP 主 UID 列表。"""
  out = normalize_bilibili_config(merged, default_cfg)
  cleaned: list[str] = []
  seen: set[str] = set()
  for entry in (out.get("targets") or {}).get("creators") or []:
    uid = _extract_uid(str(entry)) or str(entry).strip()
    if uid and uid not in seen:
      seen.add(uid)
      cleaned.append(uid)
  out["targets"] = {"creators": cleaned}
  return out


def inspect_cookies(cookie_str: str) -> dict[str, Any]:
  """检查 Cookie 中 SESSDATA / bili_jct / DedeUserID 状态。"""
  return inspect_bilibili_cookies(cookie_str)


def format_cookie_status(meta: dict[str, Any]) -> str:
  """格式化 Bilibili 登录态状态文案。"""
  return format_bilibili_cookie_status(meta)


async def verify_cookies_online(cookie_str: str, proxy: str | None = None, meta: dict[str, Any] | None = None, *,
  use_system_proxy: bool = True) -> dict[str, Any]:
  """调用 `/x/web-interface/nav` 在线校验 Bilibili 登录态。"""
  info = dict(meta) if isinstance(meta, dict) else inspect_bilibili_cookies(cookie_str)
  if info.get("logged_in"):
    cfg = {"auth": {"cookies": str(cookie_str or "").strip()}, "crawler": {"api_delay": 0.0, "api_impersonate": "chrome136"},
      "downloader": {"proxy": proxy, "use_system_proxy": use_system_proxy}}
    client = BilibiliApiClient(cfg, PLUGIN_DIR / "data")
    try:
      data = await fetch_nav(client, allow_guest_101=True)
      info["verified"], info["logged_in"] = True, bool(data.get("isLogin"))
      if info["logged_in"]:
        if data.get("mid"):
          info["uid"] = str(data["mid"])
        if data.get("uname"):
          info["account_name"] = str(data["uname"])
    except BilibiliAuthError:
      info["verified"], info["logged_in"] = True, False
    except (VerificationRequiredError, RiskCooldownError):
      info["verified"], info["verification_required"] = False, True
    except Exception:
      info["verified"] = False
    finally:
      await client.aclose()
  info["status_text"] = format_bilibili_cookie_status(info)
  return info


def apply_synced_cookies(cfg: dict[str, Any], cookie_str: str, meta: dict[str, Any]) -> dict[str, Any]:
  """生成同步 Cookie 后的配置补丁。"""
  del cfg
  patch: dict[str, Any] = {"cookies": str(cookie_str or "").strip(), "cookie_updated_at": int(time.time()),
    "account_status": str(meta.get("status_text") or format_bilibili_cookie_status(meta))}
  if meta.get("uid"):
    patch["uid"] = str(meta["uid"])
  if meta.get("account_name"):
    patch["account_name"] = str(meta["account_name"])
  return {"auth": patch}


async def sync_collects(config: dict[str, Any], plugin_dir: Path, *, timeout: float = 35.0,
  chrome_profile: str = "") -> dict[str, Any]:
  """同步当前账号创建的 Bilibili 自定义收藏夹列表。"""
  del timeout, chrome_profile
  cfg = config if isinstance(config, dict) else {}
  cookie_meta = inspect_bilibili_cookies(str((cfg.get("auth") or {}).get("cookies") or ""))
  if not cookie_meta.get("logged_in"):
    raise RuntimeError("同步 Bilibili 收藏夹需要有效的登录 Cookie")
  client = BilibiliApiClient(cfg, Path(plugin_dir) / "data")
  try:
    mid = str(cookie_meta.get("uid") or "").strip()
    if not mid:
      try:
        mid = str((await fetch_nav(client)).get("mid") or "").strip()
      except (VerificationRequiredError, BilibiliAuthError):
        raise
      except Exception:
        mid = ""
    if not mid:
      mid = str((cfg.get("auth") or {}).get("uid") or "").strip()
    if not mid:
      raise RuntimeError("未能获取当前登录账号 UID")
    raw_folders = await fetch_fav_folders(client, mid)
  except VerificationRequiredError:
    raise RuntimeError("Bilibili 触发人机验证，请完成验证并重新同步 Cookie 后重试") from None
  except BilibiliAuthError:
    raise RuntimeError("Bilibili 登录态已失效，请重新同步 Cookie") from None
  finally:
    await client.aclose()

  normalized: list[dict[str, Any]] = []
  seen: set[str] = set()
  for entry in raw_folders or []:
    fid = str(entry.get("id") or "").strip()
    if fid and fid not in seen:
      seen.add(fid)
      normalized.append({"id": fid, "name": str(entry.get("title") or fid).strip() or fid,
        "total_number": _safe_int(entry.get("media_count")), "cover_url": str(entry.get("cover") or "")})
  status_text = f"已获取 {len(normalized)} 个收藏夹分组" if normalized else "未发现创建的收藏夹分组"
  return {"collects": normalized, "status_text": status_text, "config_patch": {"crawler": {"known_collects": normalized}}}


async def resolve_targets(raw_text: str, config: dict[str, Any]) -> dict[str, Any]:
  """解析 UP 主空间链接或纯数字 UID 列表，保持顺序并去重。"""
  del config
  targets: list[str] = []
  resolved: list[dict[str, str]] = []
  failed: list[str] = []
  seen: set[str] = set()
  for token in _SPLIT_RE.split(str(raw_text or "").strip()):
    if not token:
      continue
    uid = _extract_uid(token)
    if not uid:
      failed.append(token)
    elif uid not in seen:
      seen.add(uid)
      targets.append(uid)
      resolved.append({"input": token, "target": uid, "label": f"UID:{uid}"})
  return {"targets": targets, "resolved": resolved, "failed": failed}


def inspect_crawl_readiness(config: dict[str, Any], *, cdp_connected: bool = False, chrome_probed: bool = False,
  target_kind: str = "") -> dict[str, Any]:
  """检查纯 API 抓取所需登录 Cookie 是否就绪。"""
  del cdp_connected, chrome_probed, target_kind
  info = inspect_bilibili_cookies(str(((config or {}).get("auth") or {}).get("cookies") or ""))
  if info.get("logged_in"):
    note = "" if info.get("has_bili_jct") else "（缺少 bili_jct，写操作不可用）"
    return {"ready": True, "auth_kind": "cookies", "reason": f"已配置 Bilibili 登录 Cookie{note}"}
  return {"ready": False, "auth_kind": "none", "reason": "需要包含 SESSDATA 的 Bilibili 登录 Cookie"}


def resolve_single_crawl_target(config: dict[str, Any], target_ref: dict[str, Any], *,
  creator_row: dict[str, Any] | None = None) -> dict[str, Any] | None:
  """将单个 UP 主或收藏夹引用解析为子进程 CLI token。"""
  ref_kind = str(target_ref.get("kind") or "").strip().lower()
  raw = str(target_ref.get("value") if target_ref.get("value") is not None else (creator_row.get("handle") if isinstance(creator_row, dict) else "")).strip()
  low = raw.lower()
  row_label = str(creator_row.get("display_name") or "").strip() if isinstance(creator_row, dict) else ""
  if ref_kind == "collection" or low == "favorites" or low.startswith(("fav_", "favorites_")):
    if not raw or low in ("favorites", "default"):
      return {"cli_token": "favorites", "dedup_key": "collection:favorites", "display_label": str(target_ref.get("label") or "").strip() or "收藏夹", "target_kind": "collection"}
    fid = _extract_fav_media_id({"handle": raw}) or raw
    known = ((config or {}).get("crawler") or {}).get("known_collects") or []
    known_name = next((str(x.get("name") or "") for x in known if isinstance(x, dict) and str(x.get("id") or "") == fid), "")
    token = f"favorites_{fid}"
    label = str(target_ref.get("label") or "").strip() or row_label or known_name or f"收藏夹 {fid}"
    return {"cli_token": token, "dedup_key": f"collection:{token}", "display_label": label, "target_kind": "collection"}
  uid = _extract_uid(raw) or raw
  if not uid:
    return None
  return {"cli_token": uid, "dedup_key": f"creator:{uid}", "display_label": str(target_ref.get("label") or "").strip() or row_label or f"UID:{uid}", "target_kind": "creator"}


def resolve_folder_role(creator_detail: dict[str, Any], config: dict[str, Any]) -> dict[str, bool]:
  """判定文件夹是否为收藏夹角色。"""
  del config
  handle = str(creator_detail.get("handle") or "").strip().lower()
  folder_rel = str(creator_detail.get("folder_rel_path") or "").replace("\\", "/").strip("/")
  is_fav = bool(
    str(creator_detail.get("group_type") or "").strip().lower() == "favorites"
    or str(creator_detail.get("group_name") or "").strip() == _FAV_DIR_NAME
    or handle.startswith(("fav_", "favorites_"))
    or folder_rel.startswith(f"{_FAV_DIR_NAME}/")
  )
  return {"is_likes_folder": is_fav}


def inspect_folder_config_link(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
  """检查指定文件夹是否与插件配置中的收藏夹或 UP 主监控列表绑定。"""
  cfg = config if isinstance(config, dict) else {}
  crawler = cfg.get("crawler") if isinstance(cfg.get("crawler"), dict) else {}
  targets = cfg.get("targets") if isinstance(cfg.get("targets"), dict) else {}
  if fid := _extract_fav_media_id(creator_info):
    disabled = {str(x).strip() for x in (crawler.get("disabled_collects_ids") or []) if str(x).strip()}
    active = bool(crawler.get("crawl_favorites", True)) and fid not in disabled
    return {"in_target_list": active, "summary": f"收藏夹同步 ({str(creator_info.get('display_name') or fid).strip()})" if active else "", "kind": "collect" if active else "none"}
  keys = {k for k in (str(creator_info.get("handle") or "").strip(), str(creator_info.get("external_id") or "").strip()) if k}
  for entry in targets.get("creators") or []:
    raw_e = str(entry or "").strip()
    if raw_e in keys or (_extract_uid(raw_e) or raw_e) in keys:
      return {"in_target_list": True, "summary": f"UP主监控列表 ({creator_info.get('display_name') or raw_e})", "kind": "creator"}
  return {"in_target_list": False, "summary": "", "kind": "none"}


def unlink_folder_from_config(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
  """将收藏夹加入禁用列表或从 UP 主监控列表移除，并返回可逆还原载荷。"""
  cfg = config if isinstance(config, dict) else {}
  crawler = cfg.get("crawler") if isinstance(cfg.get("crawler"), dict) else {}
  targets = cfg.get("targets") if isinstance(cfg.get("targets"), dict) else {}
  fid = _extract_fav_media_id(creator_info)
  label = str(creator_info.get("display_name") or fid or creator_info.get("handle") or "").strip()
  if fid:
    disabled = [str(x).strip() for x in (crawler.get("disabled_collects_ids") or []) if str(x).strip()]
    if fid in disabled:
      return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}
    disabled.append(fid)
    return {"changed": True, "config_patch": {"crawler": {"disabled_collects_ids": disabled}},
      "restore_payload": {"kind": "collect", "collect_id": fid, "label": label}, "summary": f"已取消勾选收藏夹「{label}」同步"}
  keys = {k for k in (str(creator_info.get("handle") or "").strip(), str(creator_info.get("external_id") or "").strip()) if k}
  kept, removed = [], []
  for entry in targets.get("creators") or []:
    raw_e = str(entry or "").strip()
    if raw_e in keys or (_extract_uid(raw_e) or raw_e) in keys:
      removed.append(raw_e)
    elif raw_e:
      kept.append(raw_e)
  if not removed:
    return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}
  return {"changed": True, "config_patch": {"targets": {"creators": kept}},
    "restore_payload": {"kind": "creator", "removed_entries": removed}, "summary": f"已从 UP 主监控列表移除 {label}"}


def relink_folder_to_config(restore_payload: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
  """根据还原载荷恢复收藏夹勾选或重新加入 UP 主监控列表。"""
  rp = restore_payload if isinstance(restore_payload, dict) else {}
  cfg = config if isinstance(config, dict) else {}
  crawler = cfg.get("crawler") if isinstance(cfg.get("crawler"), dict) else {}
  targets = cfg.get("targets") if isinstance(cfg.get("targets"), dict) else {}
  if str(rp.get("kind") or "").lower() == "collect" or rp.get("collect_id"):
    fid = str(rp.get("collect_id") or "").strip()
    disabled = [str(x).strip() for x in (crawler.get("disabled_collects_ids") or []) if str(x).strip()]
    if not fid or fid not in disabled:
      return {"changed": False, "config_patch": {}, "summary": ""}
    return {"changed": True, "config_patch": {"crawler": {"disabled_collects_ids": [x for x in disabled if x != fid]}},
      "summary": f"已重新启用收藏夹「{rp.get('label') or fid}」同步"}
  entries = [str(x).strip() for x in (rp.get("removed_entries") or []) if str(x).strip()]
  if entries:
    cur_list = [str(x).strip() for x in (targets.get("creators") or []) if str(x).strip()]
    seen = set(cur_list)
    added = [e for e in entries if e not in seen and not seen.add(e)]  # type: ignore[func-returns-value]
    if added:
      cur_list.extend(added)
      return {"changed": True, "config_patch": {"targets": {"creators": cur_list}}, "summary": f"已重新加入 UP 主监控列表 ({len(added)} 项)"}
  return {"changed": False, "config_patch": {}, "summary": ""}


def link_folder_to_config(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
  """幂等将现有文件夹加入监控列表或重新开启收藏夹同步。"""
  cfg = config if isinstance(config, dict) else {}
  fid = _extract_fav_media_id(creator_info)
  label = str(creator_info.get("display_name") or fid or creator_info.get("handle") or "").strip()
  if fid:
    crawler = cfg.get("crawler") if isinstance(cfg.get("crawler"), dict) else {}
    rl = relink_folder_to_config({"kind": "collect", "collect_id": fid, "label": label}, cfg)
    patch_cr = dict((rl.get("config_patch") or {}).get("crawler") or {})
    ch = bool(rl.get("changed"))
    summaries = [str(rl.get("summary") or "")] if ch and rl.get("summary") else []
    if not bool(crawler.get("crawl_favorites", True)):
      patch_cr["crawl_favorites"] = True
      ch = True
      summaries.insert(0, "已开启收藏夹同步")
    patch = {"crawler": patch_cr} if patch_cr else {}
    summary = "；".join(summaries) if summaries else f"收藏夹「{label}」已在同步中"
    return {"ok": True, "changed": ch, "already_linked": not ch, "config_patch": patch, "summary": summary}
  uid = _extract_uid(str(creator_info.get("external_id") or "")) or _extract_uid(str(creator_info.get("handle") or ""))
  if not uid:
    return {"ok": False, "changed": False, "already_linked": False, "config_patch": {}, "summary": "", "reason": "缺少有效的 UP 主 UID"}
  rl = relink_folder_to_config({"kind": "creator", "removed_entries": [uid]}, cfg)
  ch = bool(rl.get("changed"))
  return {"ok": True, "changed": ch, "already_linked": not ch, "config_patch": rl.get("config_patch") or {}, "summary": rl.get("summary") or f"已在 UP 主监控列表 ({label})"}


def list_favorite_folders(config: dict[str, Any], db_creators: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """合并配置已知收藏夹与本地库收藏夹（零网络阻塞，不写磁盘）。"""
  db_by_fid: dict[str, dict[str, Any]] = {}
  for c in db_creators or []:
    fid = _extract_fav_media_id(c) or (str(c.get("external_id") or "").strip() if str(c.get("group_type") or "") == "favorites" else "")
    if fid:
      db_by_fid[fid] = c
  entries: list[tuple[str, str, dict[str, Any] | None]] = []
  seen: set[str] = set()
  for item in (((config or {}).get("crawler") or {}).get("known_collects") or []):
    fid = str(item.get("id") or "").strip() if isinstance(item, dict) else ""
    if fid and fid not in seen:
      seen.add(fid)
      db_row = db_by_fid.get(fid)
      entries.append((fid, str(item.get("name") or (db_row.get("display_name") if db_row else "") or fid).strip(), db_row))
  for fid, db_row in db_by_fid.items():
    if fid not in seen:
      seen.add(fid)
      entries.append((fid, str(db_row.get("display_name") or fid).strip(), db_row))
  sanitized = [(fid, name, sanitize_filename(name, fallback=f"收藏夹_{fid}", max_len=80), db_row) for fid, name, db_row in entries]
  counts: dict[str, int] = {}
  for _, _, sname, _ in sanitized:
    counts[sname.lower()] = counts.get(sname.lower(), 0) + 1
  return [
    {
      "folder_id": fid, "name": name, "handle": f"fav_{fid}",
      "folder_rel_path": (str(db_row.get("folder_rel_path") or "").replace("\\", "/").strip("/") if db_row else "")
      or (f"{_FAV_DIR_NAME}/{sname}({fid})" if counts[sname.lower()] > 1 else f"{_FAV_DIR_NAME}/{sname}"),
      "external_id": fid, "group_name": _FAV_DIR_NAME, "group_type": "favorites", "favcat": -1, "favcat_name": name,
      "creator_id": _safe_int(db_row.get("id")) or None if db_row else None, "can_be_target": True,
      "work_count": _safe_int(db_row.get("work_count")) if db_row else 0,
    }
    for fid, name, sname, db_row in sanitized
  ]


async def unfavorite_work(work_detail: dict[str, Any], config: dict[str, Any], ctx: UnfavoriteContext) -> dict[str, Any]:
  """在线取消单个视频的收藏夹归属（批量复用同一 BilibiliApiClient）。"""
  bvid = str(work_detail.get("work_id") or "").strip()
  src_mid = _resolve_source_media_id(work_detail, config, ctx.plugin_dir)
  if not bvid or not src_mid:
    raise OnlineActionError("缺少有效的视频 BV 号或源收藏夹 ID")
  client, owned = _acquire_action_client(config, ctx.plugin_dir, ctx.batch_stack, ctx.batch_state)
  try:
    aid = await _resolve_aid(client, work_detail)
    if aid <= 0:
      raise OnlineActionError("未能解析视频 aid，取消收藏失败")
    await batch_deal_fav(client, aid, del_media_id=src_mid)
    return {"ok": True, "source": "bilibili", "work_id": bvid, "mode": "instant", "queued": False,
      "results": {"favorite": "removed"}, "message": "已从 Bilibili 收藏夹移除"}
  except OnlineActionError:
    raise
  except Exception as exc:
    raise _desensitized_action_error(exc, "取消收藏") from None
  finally:
    if owned:
      await client.aclose()


async def move_favorite_work(work_detail: dict[str, Any], target_folder: dict[str, Any], config: dict[str, Any],
  ctx: MoveFavoriteContext) -> dict[str, Any]:
  """在线原子移动视频至目标收藏夹（批量复用同一 BilibiliApiClient）。"""
  bvid = str(work_detail.get("work_id") or "").strip()
  src_mid = _resolve_source_media_id(work_detail, config, ctx.plugin_dir)
  dst_mid = str(target_folder.get("folder_id") or target_folder.get("external_id") or "").strip()
  dst_name = str(target_folder.get("name") or dst_mid).strip() or dst_mid
  if not bvid or not src_mid or not dst_mid:
    raise OnlineActionError("缺少有效的视频 BV 号或收藏夹 ID")
  client, owned = _acquire_action_client(config, ctx.plugin_dir, ctx.batch_stack, ctx.batch_state)
  try:
    aid = await _resolve_aid(client, work_detail)
    if aid <= 0:
      raise OnlineActionError("未能解析视频 aid，移动收藏夹失败")
    await batch_deal_fav(client, aid, add_media_id=dst_mid, del_media_id=src_mid)
    return {"ok": True, "source": "bilibili", "work_id": bvid, "mode": "instant", "queued": False,
      "message": f"已移动至收藏夹「{dst_name}」", "extra_metadata_patch": {"fav_fid": dst_mid, "fav_name": dst_name}}
  except OnlineActionError:
    raise
  except Exception as exc:
    raise _desensitized_action_error(exc, "移动收藏夹") from None
  finally:
    if owned:
      await client.aclose()


async def fetch_work_metrics(work_detail: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
  """按需拉取单作品最新播放/点赞/收藏/转发/评论及弹幕/投币扩展计数。"""
  bvid = str(work_detail.get("work_id") or "").strip()
  if not bvid:
    return {"ok": False, "error": "缺少视频 BV 号"}
  client = BilibiliApiClient(config if isinstance(config, dict) else {}, PLUGIN_DIR / "data")
  try:
    stat = (await fetch_video_view(client, bvid)).get("stat") or {}
    return {
      "ok": True,
      "metrics": {
        "view_count": _safe_int(stat.get("view")), "like_count": _safe_int(stat.get("like")),
        "bookmark_count": _safe_int(stat.get("favorite")), "retweet_count": _safe_int(stat.get("share")),
        "reply_count": _safe_int(stat.get("reply")),
      },
      "stats_extra": {"danmaku_count": _safe_int(stat.get("danmaku")), "coin_count": _safe_int(stat.get("coin"))},
    }
  except (VerificationRequiredError, RiskCooldownError):
    return {"ok": False, "error": "触发风控限制，已跳过互动数据刷新"}
  except BilibiliAuthError:
    return {"ok": False, "error": "登录态失效，请重新同步 Cookie"}
  except Exception as exc:
    return {"ok": False, "error": f"拉取失败 ({type(exc).__name__})"}
  finally:
    await client.aclose()


__all__ = [
  "apply_synced_cookies", "fetch_work_metrics", "format_cookie_status", "inspect_cookies",
  "inspect_crawl_readiness", "inspect_folder_config_link", "link_folder_to_config",
  "list_favorite_folders", "move_favorite_work", "normalize_config", "relink_folder_to_config",
  "resolve_folder_role", "resolve_single_crawl_target", "resolve_targets", "sync_collects",
  "unfavorite_work", "unlink_folder_from_config", "verify_cookies_online",
]
