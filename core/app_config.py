"""
GUI 全局应用配置与退出状态持久化模块 (与具体网站爬虫配置彻底分离)。

负责管理：
1. 应用全局设置（主题、动效与悬浮气泡开关、启动恢复上次栏目开关、删除确认权限、数据库与缩略图缓存路径）
2. 退出状态记忆（上次所在一级/二级栏目、选中的 Cats 插件或画师文件夹、侧栏 ☰ 展开/收起状态、侧栏宽度、下拉树展开状态、窗口位置与尺寸）
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import threading
from typing import Any

from .chrome_profiles import sanitize_chrome_profile_dir

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
SETTINGS_PATH = os.path.join(DATA_DIR, "app_settings.json")
DEFAULT_SETTINGS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "default_app_settings.json")
SECRET_MASK_SENTINEL = "••••••••"

DEFAULT_STORAGE_REL: dict[str, str] = {"db_path": "plugins/twitter/data/twitter.db",
  "thumbs_db_path": "data/thumbs_cache.db", "thumbs_dir": "data/thumbs", "avatars_dir": "data/avatars"}

_LEGACY_STORAGE_SUFFIXES: dict[str, tuple[str, ...]] = {
  "db_path": ("plugins/twitter/data/twitter.db", "data/mediahub.db"), "thumbs_db_path": ("data/thumbs_cache.db",),
  "thumbs_dir": ("data/thumbs",), "avatars_dir": ("data/avatars",)}

DEFAULT_LONG_VIDEO_CONFIG: dict[str, Any] = {
  "volume": 0.85,
  "muted": False,
  "playback_rate": 1.0,
  "loop": False,
  "danmaku_enabled": True,
  "danmaku_opacity": 0.85,
  "danmaku_font_size": 22,
  "danmaku_area": 0.5,
  "danmaku_speed": 1.0,
  "danmaku_block_top": False,
  "danmaku_block_bottom": False,
  "danmaku_block_scroll": False,
  "danmaku_block_color": False,
  "subtitle_enabled": True,
  "subtitle_preferred_lan": "zh-CN",
  "edge_nav_enabled": False,
}

_FALLBACK_APP_SETTINGS: dict[str, Any] = {
  "preferences": {
    "theme": "dark",
    "bg_opacity": 1.0,
    "transparency_mode": "clear",
    "accent_color": "#60cdff",
    "enable_animations_and_tooltips": True,
    "restore_last_session": True,
    "justified_target_row_height": 247,
    "auto_start": False,
    "silent_start": False,
    "thumbs_cache_max_mb": 1536,
    "font_scale": 1.0,
    "info_visibility": "detailed",  # 界面可见信息模式：detailed（详细）| compact（精简）
    "cats_plugin_order": [],
    "detail_strip_mode": False,  # 大图页条漫滚动阅读（仅图集模式生效）
    "hide_search_dock_model_switcher": False,  # 隐藏主页底部搜索框的模型快切按钮
    "teen_mode": False,  # 青少年模式：开启时仅展示 all_ages 已标注作品（排除 r15）
    "content_filter_ratings": ["all_ages", "r15", "r18", "r18g", "unrated"],  # 5 级内容过滤允许集合
    "ui_layout": "spatial",  # 界面布局：spatial（空间悬浮）| classic（经典边框）
    "mind_map_panel_height": 840,  # 图库导图站点文件夹列表默认高度（原 560px 的 150%）
    "mind_map_scrim_opacity": 0.72,  # 左侧分组蒙版暗度（0.0..0.95，纯暗度无模糊）
    "folder_cluster_zoom": 1.0,  # 图库文件夹聚簇缩放倍率（0.6..1.8）
    "folder_cluster_wide_canvas": False,  # 图库聚簇宽屏铺开画布（False 保持默认居中边距，True 取消宽度上限）
    "spatial_rail": {
      "rows": 3,
      "row_gap": 10,
      "col_gap": 10,
      "padding_top": 16,
      "padding_bottom": 11,
      "padding_left": 97,
      "padding_right": 97,
      "mosaic_edge_padding": 36,
      "layout_mode": "interlocked",  # interlocked（嵌合）| separated（分离）
    },
    "wallpaper": {"enabled": True, "mode": "aurora", "media_path": "", "media_kind": "image", "dim_opacity": 0.45,
      "blur_px": 0, "playback_rate": 1.0, "muted": True, "pause_when_hidden": True, "home_favorites_opacity": 0.88,
      "home_favorites_edges": [], "home_favorites_edge_span": 0.42},
    "long_video": copy.deepcopy(DEFAULT_LONG_VIDEO_CONFIG),
  },
  "plugins_global": {"hidden_plugins": [], "paths": {"library_root": ""},
    "chrome": {"chrome_debug_addr": "127.0.0.1:9222", "chrome_profile": "", "stub_browser_images": True, "block_browser_videos": True},
    "network": {"concurrency_per_host": 6, "connect_timeout": 10.0, "read_timeout": 30.0, "retry_times": 3, "use_system_proxy": True, "proxy": None},
    "llm": {"api_base": "https://api.openai.com/v1", "api_key": "", "model": "gpt-4o-mini", "timeout_sec": 45, "reasoning_effort": "low", "use_system_proxy": True, "proxy": None},
    "nl_search": {"api_base": "", "api_key": "", "model": "", "timeout_sec": None, "reasoning_effort": "", "use_system_proxy": None, "proxy": None, "extra_body": ""}},
  "storage": dict(DEFAULT_STORAGE_REL),
  "ai_tagging": {"ai_venv_path": ".venv", "models_dir": "data/ai_models", "pacing_mode": "balanced",
    "hardware_backend": "auto",
    "tag_language": "zh", "auto_tag_on_ingest": False, "active_wd_model": "wd-eva02-large-v3",
    "tag_thresholds": {"general": 0.45, "character": 0.85},
    "questionable_as_r18": False, "fp16_enabled": False},
  "ui_state": {
    "active_view": "gallery",  # "gallery" | "favorites" | "trash" | "cats_global" | "cat" | "hunter_session" | "artist" | "work_folder" | "settings" | "search"
    "active_plugin_id": "twitter",
    "active_hunter_session_id": None,
    "active_creator_id": None,
    "active_creator_source": "twitter",
    "active_work_id": None,
    "active_work_source": "",
    "work_folder_sort_by": "page_asc",
    "sidebar_collapsed": False,
    "sidebar_width": 256,
    "cats_expanded": True,
    "hunter_expanded": True,
    "artists_expanded": True,
    "expanded_artist_sources": ["twitter"],
    "expanded_artist_groups": [],
    "gallery_source": "",
    "gallery_sort_by": "works_desc",
    "favorites_sort_by": "published_desc",
    "favorites_media_type": "all",
    "artist_sort_by": "published_desc",
    "artist_media_type": "all",
    "search_sort_by": "published_desc",
    "search_media_type": "all",
    "sort_by": "published_desc",  # 兼容旧字段
    "filter_media_type": "all",
    "window": {"x": None, "y": None, "width": 1520, "height": 960, "maximized": False},
  },
}

_LOCK = threading.RLock()

def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
  result = copy.deepcopy(base)
  for k, v in override.items():
    if isinstance(v, dict) and isinstance(result.get(k), dict):
      result[k] = _deep_merge(result[k], v)
    else:
      result[k] = copy.deepcopy(v)
  return result

def get_default_app_settings() -> dict[str, Any]:
  """从 core/default_app_settings.json 读取全局默认配置；文件缺失时回退内置结构。"""
  if os.path.isfile(DEFAULT_SETTINGS_PATH):
    try:
      with open(DEFAULT_SETTINGS_PATH, "r", encoding="utf-8") as f:
        raw = json.load(f)
      if isinstance(raw, dict):
        return _deep_merge(_FALLBACK_APP_SETTINGS, raw)
    except Exception:
      pass
  return copy.deepcopy(_FALLBACK_APP_SETTINGS)

DEFAULT_APP_SETTINGS: dict[str, Any] = get_default_app_settings()

def _is_within_dir(path: str, base_dir: str) -> bool:
  try:
    return os.path.commonpath([os.path.abspath(path), os.path.abspath(base_dir)]) == os.path.abspath(base_dir)
  except ValueError:
    return False

def resolve_storage_path(raw_val: Any, key: str, project_root: str = PROJECT_ROOT) -> str:
  """
    将配置中的 storage 路径解析为当前运行目录下的绝对路径：
    - 相对路径基于当前 project_root 解析
    - 若绝对路径指向旧项目目录的默认尾缀（如重命名 PhanesHub -> PhanesDB 遗留的绝对路径），自动迁移到当前 project_root
    - 指向项目外自定义目录的绝对路径保持原样
    """
  default_rel = DEFAULT_STORAGE_REL.get(key, "")
  root_abs = os.path.abspath(project_root)
  val = str(raw_val or "").strip()
  if not val:
    return os.path.normpath(os.path.join(root_abs, default_rel))
  if not os.path.isabs(val):
    return os.path.normpath(os.path.join(root_abs, val))

  norm_val = os.path.normpath(val)
  if _is_within_dir(norm_val, root_abs):
    return norm_val

  val_slash = norm_val.replace("\\", "/").rstrip("/").lower()
  for suffix in _LEGACY_STORAGE_SUFFIXES.get(key, ()):
    suf = "/" + suffix.strip("/").lower()
    if val_slash.endswith(suf):
      return os.path.normpath(os.path.join(root_abs, default_rel))
  return norm_val

def normalize_storage_for_save(storage: dict[str, Any] | None, project_root: str = PROJECT_ROOT) -> dict[str, Any]:
  """持久化写入前，将项目根目录内的 storage 路径转为跨目录可迁移的相对路径。"""
  root_abs = os.path.abspath(project_root)
  src = storage if isinstance(storage, dict) else {}
  out: dict[str, Any] = {}
  for k, default_rel in DEFAULT_STORAGE_REL.items():
    resolved = resolve_storage_path(src.get(k), k, project_root=root_abs)
    if _is_within_dir(resolved, root_abs):
      out[k] = os.path.relpath(resolved, root_abs).replace("\\", "/")
    else:
      out[k] = resolved
  for k, v in src.items():
    if k not in out:
      out[k] = v
  return out

def _resolve_cfg_storage(cfg: dict[str, Any], project_root: str = PROJECT_ROOT) -> dict[str, Any]:
  st = cfg.get("storage")
  if not isinstance(st, dict):
    st = {}
  resolved = dict(st)
  for k in DEFAULT_STORAGE_REL:
    resolved[k] = resolve_storage_path(st.get(k), k, project_root=project_root)
  cfg["storage"] = resolved
  return cfg

def ensure_data_dirs(settings: dict[str, Any] | None = None) -> dict[str, Any]:
  cfg = _resolve_cfg_storage(copy.deepcopy(settings) if settings else load_app_settings())
  os.makedirs(DATA_DIR, exist_ok=True)
  os.makedirs(os.path.join(DATA_DIR, "config"), exist_ok=True)
  storage = cfg.get("storage", {})
  db_path = storage.get("db_path") or resolve_storage_path("", "db_path")
  os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
  thumbs_db = storage.get("thumbs_db_path") or resolve_storage_path("", "thumbs_db_path")
  os.makedirs(os.path.dirname(os.path.abspath(thumbs_db)), exist_ok=True)

  # 初次部署时自动生成空的标签词典文件，确保空项目零报错开箱即用
  tag_dict_path = os.path.join(DATA_DIR, "tag_translations.json")
  if not os.path.isfile(tag_dict_path):
    tmp = f"{tag_dict_path}.tmp"
    try:
      with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "updated_at": 0, "entries": {}}, f, ensure_ascii=False, indent=2)
        f.write("\n")
      os.replace(tmp, tag_dict_path)
    except OSError:
      pass

  # 若为全新空项目初次部署，自动标记最新迁移基线并跳过历史迁移
  try:
    from tools.migrations.runner import ensure_fresh_install_state

    ensure_fresh_install_state(PROJECT_ROOT)
  except Exception:
    pass
  return cfg

def _normalize_cats_plugin_order(raw: Any) -> list[str]:
  if not isinstance(raw, (list, tuple)):
    return []
  seen: set[str] = set()
  out: list[str] = []
  for item in raw:
    if not isinstance(item, str):
      continue
    pid = item.strip()
    if not pid or pid in seen:
      continue
    seen.add(pid)
    out.append(pid)
  return out

def _normalize_preferences(prefs: Any) -> dict[str, Any]:
  out = dict(prefs) if isinstance(prefs, dict) else {}
  out["cats_plugin_order"] = _normalize_cats_plugin_order(out.get("cats_plugin_order"))
  out.pop("glass_color", None)  # 旧版透明背景色调字段，已由 accent_color 取代
  out.pop("wheel_action_in_detail", None)  # 已废弃的大图滚轮行为字段，读写时自动清洗
  # 严格布尔偏好：仅接受真正的 bool，其余类型回落默认 False
  for _bk in ("detail_strip_mode", "teen_mode", "hide_search_dock_model_switcher", "folder_cluster_wide_canvas"):
    if not isinstance(out.get(_bk), bool):
      out[_bk] = False
  # 内容过滤 5 级允许集合：规范化去重；青少年模式开启时强制收敛为仅 all_ages
  from .db.rating_filter import TEEN_MODE_ALLOWED_RATINGS, normalize_content_filter_ratings

  if out["teen_mode"] is True:
    out["content_filter_ratings"] = list(TEEN_MODE_ALLOWED_RATINGS)
  else:
    out["content_filter_ratings"] = normalize_content_filter_ratings(out.get("content_filter_ratings"))
  # 可见信息模式：仅接受 detailed / compact，其余回落默认 detailed
  if out.get("info_visibility") not in ("detailed", "compact"):
    out["info_visibility"] = "detailed"
  # 界面布局：仅接受 spatial / classic，其余回落默认 spatial
  if out.get("ui_layout") not in ("spatial", "classic"):
    out["ui_layout"] = "spatial"
  out["mind_map_panel_height"] = normalize_mind_map_panel_height(out.get("mind_map_panel_height"))
  out["mind_map_scrim_opacity"] = normalize_mind_map_scrim_opacity(out.get("mind_map_scrim_opacity"))
  out["folder_cluster_zoom"] = normalize_folder_cluster_zoom(out.get("folder_cluster_zoom"))
  out["spatial_rail"] = normalize_spatial_rail_config(out.get("spatial_rail"))
  out["wallpaper"] = normalize_wallpaper_config(out.get("wallpaper"))
  out["long_video"] = normalize_long_video_config(out.get("long_video"))
  return out

WALLPAPER_IMAGE_EXTS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif"})
WALLPAPER_VIDEO_EXTS: frozenset[str] = frozenset({".mp4", ".webm", ".mov", ".m4v"})
WALLPAPER_ALLOWED_EXTS: frozenset[str] = WALLPAPER_IMAGE_EXTS | WALLPAPER_VIDEO_EXTS

def infer_wallpaper_media_kind(path: str) -> str:
  """根据扩展名推断壁纸媒体类型：video / image / 空字符串。"""
  ext = os.path.splitext(str(path or "").strip())[1].lower()
  if ext in WALLPAPER_VIDEO_EXTS:
    return "video"
  if ext in WALLPAPER_IMAGE_EXTS:
    return "image"
  return ""

def normalize_mind_map_panel_height(raw: Any) -> int:
  """规范化图库导图站点文件夹列表高度（px），默认 840（原 560 的 150%），安全钳制 320..1200。"""
  if isinstance(raw, bool):
    return 840
  return _clamp_int(raw, 840, 320, 1200)

def normalize_mind_map_scrim_opacity(raw: Any) -> float:
  """规范化左侧分组蒙版暗度（0.0..0.95），默认 0.72（贴近原通栏蒙版暗度）。"""
  if isinstance(raw, bool):
    return 0.72
  return _clamp_float(raw, 0.72, 0.0, 0.95)

def normalize_folder_cluster_zoom(raw: Any) -> float:
  """规范化图库文件夹聚簇缩放倍率（0.6..1.8），默认 1.0。"""
  if isinstance(raw, bool):
    return 1.0
  return _clamp_float(raw, 1.0, 0.6, 1.8)

def normalize_spatial_rail_config(raw: Any) -> dict[str, Any]:
  """规范化沉浸空间横向图片排列偏好，对行数、间距、边距与模式执行安全回落。"""
  d = raw if isinstance(raw, dict) else {}
  def _ci(k: str, default: int, lo: int, hi: int) -> int:
    v = d.get(k)
    return default if isinstance(v, bool) else _clamp_int(v, default, lo, hi)
  mode_raw = str(d.get("layout_mode") or "").strip().lower()
  mode = mode_raw if mode_raw in ("interlocked", "separated") else "interlocked"
  return {"rows": _ci("rows", 3, 1, 6), "row_gap": _ci("row_gap", 10, 0, 64), "col_gap": _ci("col_gap", 10, 0, 64),
    "padding_top": _ci("padding_top", 16, 0, 160), "padding_bottom": _ci("padding_bottom", 11, 0, 160),
    "padding_left": _ci("padding_left", 97, 0, 240), "padding_right": _ci("padding_right", 97, 0, 240),
    "mosaic_edge_padding": _ci("mosaic_edge_padding", 36, 0, 160), "layout_mode": mode}

_WALLPAPER_EDGE_ORDER = ("top", "bottom", "left", "right")
_WALLPAPER_EDGE_SET = frozenset(_WALLPAPER_EDGE_ORDER)

def _normalize_wallpaper_edges(raw: Any) -> list[str]:
  if not isinstance(raw, (list, tuple)):
    return []
  picked = {
    s for item in raw if isinstance(item, str)
    for s in (item.strip().lower(),) if s in _WALLPAPER_EDGE_SET
  }
  return [edge for edge in _WALLPAPER_EDGE_ORDER if edge in picked]

def normalize_wallpaper_config(raw: Any) -> dict[str, Any]:
  """规范化动态壁纸偏好配置，对枚举与数值执行安全回落和钳制。"""
  d = raw if isinstance(raw, dict) else {}
  mode_raw = str(d.get("mode") or "").strip().lower()
  mode = mode_raw if mode_raw in ("aurora", "media", "none") else "aurora"
  media_path = str(d.get("media_path") or "").strip()
  inferred_kind = infer_wallpaper_media_kind(media_path)
  raw_kind = str(d.get("media_kind") or "").strip().lower()
  media_kind = inferred_kind or (raw_kind if raw_kind in ("image", "video") else "image")
  return {"enabled": _normalize_bool_flag(d.get("enabled"), True), "mode": mode, "media_path": media_path,
    "media_kind": media_kind, "dim_opacity": _clamp_float(d.get("dim_opacity"), 0.45, 0.0, 0.92),
    "blur_px": _clamp_int(d.get("blur_px"), 0, 0, 40),
    "playback_rate": _clamp_float(d.get("playback_rate"), 1.0, 0.25, 2.0),
    "muted": _normalize_bool_flag(d.get("muted"), True),
    "pause_when_hidden": _normalize_bool_flag(d.get("pause_when_hidden"), True),
    "home_favorites_opacity": _clamp_float(d.get("home_favorites_opacity"), 0.88, 0.0, 1.0),
    "home_favorites_edges": _normalize_wallpaper_edges(d.get("home_favorites_edges")),
    "home_favorites_edge_span": _clamp_float(d.get("home_favorites_edge_span"), 0.42, 0.25, 0.65)}

_LONG_VIDEO_PLAYBACK_RATES: tuple[float, ...] = (0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0)
_LONG_VIDEO_DANMAKU_AREAS: tuple[float, ...] = (0.25, 0.5, 0.75, 1.0)
_VALID_SUBTITLE_LAN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")

def _normalize_float_choice(val: Any, default: float, allowed: tuple[float, ...]) -> float:
  if isinstance(val, bool):
    return default
  try:
    num = float(val)
  except (TypeError, ValueError, OverflowError):
    return default
  if not math.isfinite(num):
    return default
  for opt in allowed:
    if abs(num - opt) < 1e-6:
      return opt
  return default

def normalize_long_video_config(raw: Any) -> dict[str, Any]:
  """规范化长视频播放器与弹幕/字幕偏好配置，对枚举、数值区间与语言标识执行安全回落。"""
  d = raw if isinstance(raw, dict) else {}
  raw_font_size = d.get("danmaku_font_size")
  font_size = (
    int(DEFAULT_LONG_VIDEO_CONFIG["danmaku_font_size"])
    if isinstance(raw_font_size, bool)
    else _clamp_int(raw_font_size, int(DEFAULT_LONG_VIDEO_CONFIG["danmaku_font_size"]), 14, 32)
  )
  raw_lan = d.get("subtitle_preferred_lan")
  lan = raw_lan.strip() if isinstance(raw_lan, str) else ""
  if not _VALID_SUBTITLE_LAN_RE.fullmatch(lan):
    lan = str(DEFAULT_LONG_VIDEO_CONFIG["subtitle_preferred_lan"])
  return {
    "volume": _clamp_float(d.get("volume"), float(DEFAULT_LONG_VIDEO_CONFIG["volume"]), 0.0, 1.0),
    "muted": _normalize_bool_flag(d.get("muted"), bool(DEFAULT_LONG_VIDEO_CONFIG["muted"])),
    "playback_rate": _normalize_float_choice(d.get("playback_rate"), float(DEFAULT_LONG_VIDEO_CONFIG["playback_rate"]), _LONG_VIDEO_PLAYBACK_RATES),
    "loop": _normalize_bool_flag(d.get("loop"), bool(DEFAULT_LONG_VIDEO_CONFIG["loop"])),
    "danmaku_enabled": _normalize_bool_flag(d.get("danmaku_enabled"), bool(DEFAULT_LONG_VIDEO_CONFIG["danmaku_enabled"])),
    "danmaku_opacity": _clamp_float(d.get("danmaku_opacity"), float(DEFAULT_LONG_VIDEO_CONFIG["danmaku_opacity"]), 0.2, 1.0),
    "danmaku_font_size": font_size,
    "danmaku_area": _normalize_float_choice(d.get("danmaku_area"), float(DEFAULT_LONG_VIDEO_CONFIG["danmaku_area"]), _LONG_VIDEO_DANMAKU_AREAS),
    "danmaku_speed": _clamp_float(d.get("danmaku_speed"), float(DEFAULT_LONG_VIDEO_CONFIG["danmaku_speed"]), 0.75, 1.5),
    "danmaku_block_top": _normalize_bool_flag(d.get("danmaku_block_top"), bool(DEFAULT_LONG_VIDEO_CONFIG["danmaku_block_top"])),
    "danmaku_block_bottom": _normalize_bool_flag(d.get("danmaku_block_bottom"), bool(DEFAULT_LONG_VIDEO_CONFIG["danmaku_block_bottom"])),
    "danmaku_block_scroll": _normalize_bool_flag(d.get("danmaku_block_scroll"), bool(DEFAULT_LONG_VIDEO_CONFIG["danmaku_block_scroll"])),
    "danmaku_block_color": _normalize_bool_flag(d.get("danmaku_block_color"), bool(DEFAULT_LONG_VIDEO_CONFIG["danmaku_block_color"])),
    "subtitle_enabled": _normalize_bool_flag(d.get("subtitle_enabled"), bool(DEFAULT_LONG_VIDEO_CONFIG["subtitle_enabled"])),
    "subtitle_preferred_lan": lan,
    "edge_nav_enabled": _normalize_bool_flag(d.get("edge_nav_enabled"), bool(DEFAULT_LONG_VIDEO_CONFIG["edge_nav_enabled"])),
  }

def _clamp_float(val: Any, default: float, lo: float, hi: float) -> float:
  if isinstance(val, bool):
    return default
  try:
    num = float(val)
  except (TypeError, ValueError, OverflowError):
    return default
  if not math.isfinite(num):
    return default
  return round(max(lo, min(hi, num)), 2)

def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
  try:
    parsed = float(val)
  except (TypeError, ValueError, OverflowError):
    return default
  if not math.isfinite(parsed):
    return default
  return max(lo, min(hi, int(round(parsed))))

def _normalize_bool_flag(val: Any, default: bool = True) -> bool:
  if isinstance(val, bool):
    return val
  if val is None:
    return default
  if isinstance(val, str):
    low = val.strip().lower()
    if low in ("true", "1", "yes", "on"):
      return True
    if low in ("false", "0", "no", "off"):
      return False
    return default
  if isinstance(val, (int, float)):
    return bool(val)
  return default

def _normalize_plugins_global(raw: Any) -> dict[str, Any]:
  src = raw if isinstance(raw, dict) else {}
  paths_raw = src.get("paths") if isinstance(src.get("paths"), dict) else {}
  chrome_raw = src.get("chrome") if isinstance(src.get("chrome"), dict) else {}
  net_raw = src.get("network") if isinstance(src.get("network"), dict) else {}
  llm_raw = src.get("llm") if isinstance(src.get("llm"), dict) else {}
  nl_raw = src.get("nl_search") if isinstance(src.get("nl_search"), dict) else {}

  addr = str(chrome_raw.get("chrome_debug_addr") or "").strip() or "127.0.0.1:9222"
  profile_dir = sanitize_chrome_profile_dir(chrome_raw.get("chrome_profile"))
  proxy_raw = net_raw.get("proxy")
  proxy_val = str(proxy_raw).strip() if proxy_raw is not None else ""
  llm_base = str(llm_raw.get("api_base") or "").strip() or "https://api.openai.com/v1"
  llm_key = str(llm_raw.get("api_key") or "").strip()
  llm_model = str(llm_raw.get("model") or "").strip() or "gpt-4o-mini"
  llm_effort_raw = str(llm_raw.get("reasoning_effort") or "").strip().lower()
  llm_effort = llm_effort_raw if llm_effort_raw in ("off", "low", "medium", "high", "max") else "low"
  llm_proxy_raw = llm_raw.get("proxy")
  llm_proxy_val = str(llm_proxy_raw).strip() if llm_proxy_raw is not None else ""

  nl_base = str(nl_raw.get("api_base") or "").strip()
  nl_key = str(nl_raw.get("api_key") or "").strip()
  nl_model = str(nl_raw.get("model") or "").strip()
  nl_timeout_raw = nl_raw.get("timeout_sec")
  nl_timeout: int | None = (
    None
    if (nl_timeout_raw is None or (isinstance(nl_timeout_raw, str) and not nl_timeout_raw.strip()))
    else _clamp_int(nl_timeout_raw, 45, 5, 180)
  )
  nl_effort_raw = str(nl_raw.get("reasoning_effort") or "").strip().lower()
  nl_effort = nl_effort_raw if nl_effort_raw in ("off", "low", "medium", "high", "max") else ""
  nl_use_sys_proxy_raw = nl_raw.get("use_system_proxy")
  nl_use_sys_proxy: bool | None = (
    None
    if (nl_use_sys_proxy_raw is None or (isinstance(nl_use_sys_proxy_raw, str) and not nl_use_sys_proxy_raw.strip()))
    else _normalize_bool_flag(nl_use_sys_proxy_raw, True)
  )
  nl_proxy_raw = nl_raw.get("proxy")
  nl_proxy_val = str(nl_proxy_raw).strip() if nl_proxy_raw is not None else ""
  nl_extra_raw = nl_raw.get("extra_body")
  if isinstance(nl_extra_raw, dict):
    nl_extra_val = json.dumps(nl_extra_raw, ensure_ascii=False)
  else:
    nl_extra_val = str(nl_extra_raw or "").strip()

  return {"hidden_plugins": _normalize_cats_plugin_order(src.get("hidden_plugins")),
    "paths": {"library_root": str(paths_raw.get("library_root") or "").strip()},
    "chrome": {"chrome_debug_addr": addr, "chrome_profile": profile_dir, "stub_browser_images": _normalize_bool_flag(chrome_raw.get("stub_browser_images"), True), "block_browser_videos": _normalize_bool_flag(chrome_raw.get("block_browser_videos"), True)},
    "network": {"concurrency_per_host": _clamp_int(net_raw.get("concurrency_per_host"), 6, 1, 32), "connect_timeout": _clamp_float(net_raw.get("connect_timeout"), 10.0, 2.0, 60.0), "read_timeout": _clamp_float(net_raw.get("read_timeout"), 30.0, 5.0, 180.0), "retry_times": _clamp_int(net_raw.get("retry_times"), 3, 0, 10), "use_system_proxy": _normalize_bool_flag(net_raw.get("use_system_proxy"), True), "proxy": proxy_val if proxy_val else None},
    "llm": {"api_base": llm_base, "api_key": llm_key, "model": llm_model, "timeout_sec": _clamp_int(llm_raw.get("timeout_sec"), 45, 10, 180), "reasoning_effort": llm_effort, "use_system_proxy": _normalize_bool_flag(llm_raw.get("use_system_proxy"), True), "proxy": llm_proxy_val if llm_proxy_val else None},
    "nl_search": {"api_base": nl_base, "api_key": nl_key, "model": nl_model, "timeout_sec": nl_timeout, "reasoning_effort": nl_effort, "use_system_proxy": nl_use_sys_proxy, "proxy": nl_proxy_val if nl_proxy_val else None, "extra_body": nl_extra_val}}

def _normalize_ai_tagging(raw: Any) -> dict[str, Any]:
  src = raw if isinstance(raw, dict) else {}
  pacing_raw = str(src.get("pacing_mode") or "").strip().lower()
  pacing_mode = pacing_raw if pacing_raw in ("eco", "balanced", "fast", "max") else "balanced"

  lang_raw = str(src.get("tag_language") or "").strip().lower()
  tag_language = lang_raw if lang_raw in ("zh", "en") else "zh"

  backend_raw = str(src.get("hardware_backend") or "").strip().lower()
  hardware_backend = backend_raw if backend_raw in ("auto", "cpu", "nvidia", "amd") else "auto"

  th_raw = src.get("tag_thresholds") if isinstance(src.get("tag_thresholds"), dict) else {}
  thresholds: dict[str, float] = {"general": _clamp_float(th_raw.get("general"), 0.45, 0.05, 0.99),
    "character": _clamp_float(th_raw.get("character"), 0.85, 0.05, 0.99)}
  for k, v in th_raw.items():
    key = str(k or "").strip().lower()
    if not key or key in thresholds:
      continue
    thresholds[key] = _clamp_float(v, 0.45, 0.05, 0.99)

  raw_venv = str(src.get("ai_venv_path") or "").strip()
  if not raw_venv:
    raw_venv = ".venv"
  elif raw_venv == ".ai_venv" and not os.path.exists(os.path.join(PROJECT_ROOT, ".ai_venv")):
    raw_venv = ".venv"

  return {"ai_venv_path": raw_venv, "models_dir": str(src.get("models_dir") or "").strip() or "data/ai_models",
    "pacing_mode": pacing_mode, "hardware_backend": hardware_backend, "tag_language": tag_language,
    "auto_tag_on_ingest": _normalize_bool_flag(src.get("auto_tag_on_ingest"), False),
    "active_wd_model": str(src.get("active_wd_model") or "").strip() or "wd-eva02-large-v3",
    "tag_thresholds": thresholds,
    "questionable_as_r18": _normalize_bool_flag(src.get("questionable_as_r18"), False),
    "fp16_enabled": _normalize_bool_flag(src.get("fp16_enabled"), False)}

def mask_plugins_global_for_display(plugins_global: Any) -> dict[str, Any]:
  """返回脱敏后的 plugins_global 副本，避免将全局语言模型或搜索模型 API Key 明文下发给前端或 WS。"""
  cloned = copy.deepcopy(plugins_global) if isinstance(plugins_global, dict) else {}
  for section_key in ("llm", "nl_search"):
    section = cloned.get(section_key)
    if isinstance(section, dict):
      raw_key = section.get("api_key")
      if isinstance(raw_key, str) and raw_key.strip():
        section["api_key"] = SECRET_MASK_SENTINEL
  return cloned

def mask_app_settings_for_display(settings: dict[str, Any]) -> dict[str, Any]:
  """返回脱敏后的完整 AppSettings 副本，供 HTTP 响应与 WS 广播安全下发。"""
  cloned = copy.deepcopy(settings)
  if isinstance(cloned.get("plugins_global"), dict):
    cloned["plugins_global"] = mask_plugins_global_for_display(cloned["plugins_global"])
  return cloned

def _restore_masked_plugins_global_secrets(patch: Any, current: dict[str, Any]) -> Any:
  """若前端提交的全局语言模型或搜索模型 api_key 为脱敏占位符，则还原磁盘真实密钥。"""
  if not isinstance(patch, dict):
    return patch
  pg = patch.get("plugins_global")
  if not isinstance(pg, dict):
    return patch
  cleaned: dict[str, Any] | None = None
  for section_key in ("llm", "nl_search"):
    sec = pg.get(section_key)
    if isinstance(sec, dict) and sec.get("api_key") == SECRET_MASK_SENTINEL:
      if cleaned is None:
        cleaned = copy.deepcopy(patch)
      existing = str(((current.get("plugins_global") or {}).get(section_key) or {}).get("api_key") or "").strip()
      cleaned["plugins_global"][section_key]["api_key"] = existing
  return cleaned if cleaned is not None else patch

def _normalize_ui_state(raw: Any) -> dict[str, Any]:
  # 镜像 core.db.helpers.normalize_gallery_sort_by，避免 app_config->db.helpers->tag_dict 环依赖
  ui = dict(raw) if isinstance(raw, dict) else {}
  s = str(ui.get("gallery_sort_by") or "").strip().lower()
  ui["gallery_sort_by"] = "crawled_desc" if s == "updated_desc" else s if s in ("published_desc", "crawled_desc", "works_desc", "name_asc") else "works_desc"
  ui["gallery_source"] = str(ui.get("gallery_source") or "").strip().lower()
  return ui

def _normalize_settings_sections(cfg: dict[str, Any]) -> dict[str, Any]:
  cfg["preferences"] = _normalize_preferences(cfg.get("preferences"))
  cfg["plugins_global"] = _normalize_plugins_global(cfg.get("plugins_global"))
  cfg["ai_tagging"] = _normalize_ai_tagging(cfg.get("ai_tagging"))
  cfg["ui_state"] = _normalize_ui_state(cfg.get("ui_state"))
  return cfg

def load_app_settings(path: str | None = None) -> dict[str, Any]:
  target = path or SETTINGS_PATH
  with _LOCK:
    cfg = get_default_app_settings()
    if os.path.isfile(target):
      try:
        with open(target, "r", encoding="utf-8") as f:
          raw = json.load(f)
        if isinstance(raw, dict):
          cfg = _deep_merge(cfg, raw)
      except Exception:
        pass
    return _resolve_cfg_storage(_normalize_settings_sections(cfg))

def save_app_settings(data: dict[str, Any], path: str | None = None) -> dict[str, Any]:
  target = path or SETTINGS_PATH
  with _LOCK:
    merged = _normalize_settings_sections(_deep_merge(get_default_app_settings(), data))
    merged["storage"] = normalize_storage_for_save(merged.get("storage"))
    os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    tmp = f"{target}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
      json.dump(merged, f, ensure_ascii=False, indent=2)
      f.write("\n")
    os.replace(tmp, target)
    return _resolve_cfg_storage(merged)

def update_app_settings(patch: dict[str, Any], path: str | None = None) -> dict[str, Any]:
  target = path or SETTINGS_PATH
  with _LOCK:
    current = load_app_settings(target)
    clean_patch = _restore_masked_plugins_global_secrets(patch, current)
    merged = _deep_merge(current, clean_patch)
    return save_app_settings(merged, target)

def reset_app_settings(path: str | None = None) -> dict[str, Any]:
  """将 GUI 偏好与界面状态重置为默认值，保留当前合法的 storage 与全局媒体库根目录不破坏现有数据库。"""
  target = path or SETTINGS_PATH
  with _LOCK:
    current = load_app_settings(target)
    fresh = get_default_app_settings()
    if isinstance(current.get("storage"), dict):
      fresh["storage"] = copy.deepcopy(current["storage"])
    cur_pg = current.get("plugins_global")
    if isinstance(cur_pg, dict) and isinstance(cur_pg.get("paths"), dict):
      lib_root = str(cur_pg["paths"].get("library_root") or "").strip()
      if lib_root:
        fresh.setdefault("plugins_global", {}).setdefault("paths", {})["library_root"] = lib_root
    return save_app_settings(fresh, target)
