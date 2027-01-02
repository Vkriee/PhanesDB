"""Bilibili 插件配置加载、归一化、Cookie 解析与画质/编码映射 (plugins/bilibili/config.py)。"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

from core.plugin_sdk import (
  load_plugin_config,
  normalize_bool,
  normalize_optional_bool,
)

PLUGIN_DIR = Path(__file__).resolve().parent

QUALITY_TO_QN: dict[str, int] = {
  "4k": 120,
  "1080p60": 116,
  "1080p+": 112,
  "1080p": 80,
  "720p": 64,
  "480p": 32,
}

CODEC_PREF_TO_ID: dict[str, int] = {
  "avc": 7,
  "hevc": 12,
  "av1": 13,
}

_VALID_IMPERSONATES: frozenset[str] = frozenset({"chrome136", "chrome124", ""})
_VALID_MODES: frozenset[str] = frozenset({"update", "traverse"})


def _clamp_int(val: Any, default: int, low: int, high: int) -> int:
  if isinstance(val, bool) or val is None:
    return default
  try:
    num = int(val)
  except (TypeError, ValueError):
    return default
  return max(low, min(high, num))


def _clamp_float(val: Any, default: float, low: float, high: float) -> float:
  if isinstance(val, bool) or val is None:
    return default
  try:
    num = float(val)
  except (TypeError, ValueError):
    return default
  return max(low, min(high, num))


def _optional_float(val: Any, low: float, high: float) -> float | None:
  if val is None or isinstance(val, bool):
    return None
  if isinstance(val, str) and not val.strip():
    return None
  try:
    num = float(val)
  except (TypeError, ValueError):
    return None
  return max(low, min(high, num))


def _optional_int(val: Any, low: int, high: int) -> int | None:
  if val is None or isinstance(val, bool):
    return None
  if isinstance(val, str) and not val.strip():
    return None
  try:
    num = int(val)
  except (TypeError, ValueError):
    return None
  return max(low, min(high, num))


def normalize_bilibili_config(
  merged: dict[str, Any] | None,
  default_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """归一化 Bilibili 插件配置，确保枚举、范围与类型边界安全可靠。"""
  base = copy.deepcopy(default_cfg) if isinstance(default_cfg, dict) else {}
  raw = copy.deepcopy(merged) if isinstance(merged, dict) else {}

  run_mode = str(raw.get("run_mode") or base.get("run_mode") or "update").strip().lower()
  if run_mode not in _VALID_MODES:
    run_mode = "update"

  raw_paths = raw.get("paths") if isinstance(raw.get("paths"), dict) else {}
  base_paths = base.get("paths") if isinstance(base.get("paths"), dict) else {}
  paths = {
    "library_path": str(raw_paths.get("library_path") or base_paths.get("library_path") or "").strip(),
  }

  raw_targets = raw.get("targets") if isinstance(raw.get("targets"), dict) else {}
  creators: list[str] = []
  seen_creators: set[str] = set()
  for entry in raw_targets.get("creators") or []:
    text = str(entry or "").strip()
    if text and text not in seen_creators:
      seen_creators.add(text)
      creators.append(text)
  targets = {"creators": creators}

  raw_auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
  base_auth = base.get("auth") if isinstance(base.get("auth"), dict) else {}
  auth = {
    "uid": str(raw_auth.get("uid") or base_auth.get("uid") or "").strip(),
    "account_name": str(raw_auth.get("account_name") or base_auth.get("account_name") or "").strip(),
    "account_status": str(raw_auth.get("account_status") or base_auth.get("account_status") or "未登录").strip(),
    "cookies": str(raw_auth.get("cookies") or base_auth.get("cookies") or "").strip(),
    "cookie_updated_at": _clamp_int(
      raw_auth.get("cookie_updated_at"),
      _clamp_int(base_auth.get("cookie_updated_at"), 0, 0, 10_000_000_000),
      0,
      10_000_000_000,
    ),
  }

  raw_cr = raw.get("crawler") if isinstance(raw.get("crawler"), dict) else {}
  base_cr = base.get("crawler") if isinstance(base.get("crawler"), dict) else {}

  disabled_ids: list[str] = []
  seen_disabled: set[str] = set()
  for cid in raw_cr.get("disabled_collects_ids") or []:
    val = str(cid or "").strip()
    if val and val not in seen_disabled:
      seen_disabled.add(val)
      disabled_ids.append(val)

  known_collects = [dict(c) for c in (raw_cr.get("known_collects") or []) if isinstance(c, dict)]

  vq = str(raw_cr.get("video_quality") or base_cr.get("video_quality") or "4k").strip().lower()
  if vq not in QUALITY_TO_QN:
    vq = str(base_cr.get("video_quality") or "4k").strip().lower()
  if vq not in QUALITY_TO_QN:
    vq = "4k"

  vc = str(raw_cr.get("video_codec") or base_cr.get("video_codec") or "avc").strip().lower()
  if vc not in CODEC_PREF_TO_ID:
    vc = str(base_cr.get("video_codec") or "avc").strip().lower()
  if vc not in CODEC_PREF_TO_ID:
    vc = "avc"

  imp_raw = raw_cr.get("api_impersonate")
  if imp_raw is None:
    imp = str(base_cr.get("api_impersonate") or "chrome136").strip().lower()
  else:
    imp = str(imp_raw).strip().lower()
  if imp not in _VALID_IMPERSONATES:
    imp = "chrome136"

  crawler = {
    "auto_run_update_on_startup": normalize_bool(
      raw_cr.get("auto_run_update_on_startup"),
      normalize_bool(base_cr.get("auto_run_update_on_startup"), False),
    ),
    "crawl_favorites": normalize_bool(
      raw_cr.get("crawl_favorites"),
      normalize_bool(base_cr.get("crawl_favorites"), True),
    ),
    "traverse_skip_favorites": normalize_bool(
      raw_cr.get("traverse_skip_favorites"),
      normalize_bool(base_cr.get("traverse_skip_favorites"), False),
    ),
    "enable_local_favorites": normalize_bool(
      raw_cr.get("enable_local_favorites"),
      normalize_bool(base_cr.get("enable_local_favorites"), False),
    ),
    "disabled_collects_ids": disabled_ids,
    "known_collects": known_collects,
    "download_danmaku": normalize_bool(
      raw_cr.get("download_danmaku"),
      normalize_bool(base_cr.get("download_danmaku"), True),
    ),
    "download_subtitles": normalize_bool(
      raw_cr.get("download_subtitles"),
      normalize_bool(base_cr.get("download_subtitles"), True),
    ),
    "download_comments": normalize_bool(
      raw_cr.get("download_comments"),
      normalize_bool(base_cr.get("download_comments"), True),
    ),
    "comments_max_pages": _clamp_int(
      raw_cr.get("comments_max_pages"),
      _clamp_int(base_cr.get("comments_max_pages"), 3, 1, 10),
      1,
      10,
    ),
    "video_quality": vq,
    "video_codec": vc,
    "allow_quality_downgrade": normalize_bool(
      raw_cr.get("allow_quality_downgrade"),
      normalize_bool(base_cr.get("allow_quality_downgrade"), True),
    ),
    "api_impersonate": imp,
    "api_delay": _clamp_float(
      raw_cr.get("api_delay"),
      _clamp_float(base_cr.get("api_delay"), 1.0, 0.2, 15.0),
      0.2,
      15.0,
    ),
    "update_stop_consecutive": _clamp_int(
      raw_cr.get("update_stop_consecutive"),
      _clamp_int(base_cr.get("update_stop_consecutive"), 5, 1, 50),
      1,
      50,
    ),
  }

  raw_dl = raw.get("downloader") if isinstance(raw.get("downloader"), dict) else {}
  base_dl = base.get("downloader") if isinstance(base.get("downloader"), dict) else {}
  raw_proxy = raw_dl.get("proxy")
  proxy = str(raw_proxy).strip() if (raw_proxy is not None and str(raw_proxy).strip()) else None

  downloader = {
    "concurrency": _clamp_int(
      raw_dl.get("concurrency"),
      _clamp_int(base_dl.get("concurrency"), 2, 1, 4),
      1,
      4,
    ),
    "mux_concurrency": _clamp_int(
      raw_dl.get("mux_concurrency"),
      _clamp_int(base_dl.get("mux_concurrency"), 2, 1, 4),
      1,
      4,
    ),
    "connect_timeout": _optional_float(raw_dl.get("connect_timeout"), 1.0, 120.0),
    "read_timeout": _optional_float(raw_dl.get("read_timeout"), 1.0, 300.0),
    "retry_times": _optional_int(raw_dl.get("retry_times"), 0, 10),
    "use_system_proxy": normalize_optional_bool(raw_dl.get("use_system_proxy")),
    "proxy": proxy,
  }

  return {
    "run_mode": run_mode,
    "paths": paths,
    "targets": targets,
    "auth": auth,
    "crawler": crawler,
    "downloader": downloader,
  }


def load_bilibili_config(plugin_dir: str | os.PathLike[str] = PLUGIN_DIR) -> dict[str, Any]:
  """读取并归一化 Bilibili 插件配置（自动合并 default_config.json、config.json 与全局配置）。"""
  pdir = os.fspath(plugin_dir)
  default_cfg: dict[str, Any] = {}
  default_path = os.path.join(pdir, "default_config.json")
  if os.path.isfile(default_path):
    try:
      with open(default_path, "r", encoding="utf-8") as f:
        loaded = json.load(f)
      if isinstance(loaded, dict):
        default_cfg = loaded
    except Exception:
      pass
  merged = load_plugin_config(pdir)
  return normalize_bilibili_config(merged, default_cfg)


def parse_cookie_header(cookie_str: str) -> dict[str, str]:
  """解析 HTTP Cookie 请求头字符串为有序键值字典。"""
  cookies: dict[str, str] = {}
  raw = str(cookie_str or "").strip()
  if not raw:
    return cookies
  if raw.lower().startswith("cookie:"):
    raw = raw.split(":", 1)[1].strip()
  for part in raw.split(";"):
    segment = part.strip()
    if not segment or "=" not in segment:
      continue
    key, val = segment.split("=", 1)
    key = key.strip()
    val = val.strip()
    if key:
      cookies[key] = val
  return cookies


def inspect_bilibili_cookies(cookie_str: str) -> dict[str, Any]:
  """检查 Bilibili Cookie 中的 SESSDATA、bili_jct 与 DedeUserID 登录状态。"""
  parsed = parse_cookie_header(cookie_str)
  sessdata = parsed.get("SESSDATA", "")
  bili_jct = parsed.get("bili_jct", "")
  dede_uid = parsed.get("DedeUserID", "")
  uid = dede_uid if dede_uid.isdigit() else ""
  has_sessdata = bool(sessdata)
  has_bili_jct = bool(bili_jct)
  return {
    "logged_in": has_sessdata,
    "has_sessdata": has_sessdata,
    "has_bili_jct": has_bili_jct,
    "uid": uid,
    "cookie_count": len(parsed),
  }


def format_bilibili_cookie_status(meta: dict[str, Any]) -> str:
  """将 Bilibili Cookie 检查元数据格式化为可读状态文案。"""
  if not isinstance(meta, dict) or not meta.get("logged_in"):
    return "未检测到有效 SESSDATA 登录态"
  uid = str(meta.get("uid") or "").strip()
  acct = str(meta.get("account_name") or "").strip()
  if acct and uid:
    base = f"已登录 {acct} (UID {uid})"
  elif acct:
    base = f"已登录 {acct}"
  elif uid:
    base = f"已登录 UID {uid}"
  else:
    base = "已登录"
  if not meta.get("has_bili_jct"):
    return f"{base}（缺少 bili_jct，写操作不可用）"
  return base
