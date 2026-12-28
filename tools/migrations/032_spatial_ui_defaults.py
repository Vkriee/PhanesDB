"""
迁移 032：为存量安装补充空间 UI 默认布局与壁纸配置，并在未自定义主题时升级为 spatial-dark。

处理范围：
- `data/app_settings.json`：仅在缺失时补充 `preferences.ui_layout`（默认为 `"spatial"`）
  与 `preferences.wallpaper`（默认极光壁纸配置），绝不覆盖已有字段。
- `data/config/theme.json`：仅在首次升级到空间 UI 默认值（原设置无 `ui_layout`）且主题文件
  仍为未改动的出厂 `fluent-dark` 配置时，升级为 `spatial-dark`；若用户做过任意自定义则保留原样。
- 严格幂等：无需修改时直接跳过且不创建备份目录；实际修改前调用
  `create_migration_backup()` 备份待改文件，并通过 `.tmp` + `os.replace` 原子落盘。
"""

from __future__ import annotations

import copy
import json
import os
from typing import Any, Callable

DEFAULT_UI_LAYOUT = "spatial"

_FALLBACK_WALLPAPER_CONFIG: dict[str, Any] = {
    "enabled": True,
    "mode": "aurora",
    "media_path": "",
    "media_kind": "image",
    "dim_opacity": 0.45,
    "blur_px": 0,
    "playback_rate": 1.0,
    "muted": True,
    "pause_when_hidden": True,
}

_UNTOUCHED_FLUENT_DARK_SEED: dict[str, str] = {
    "accent": "#60cdff",
    "neutral": "#1c1c1e",
    "mode": "dark",
}

_SPATIAL_DARK_THEME_CONFIG: dict[str, Any] = {
    "version": 1,
    "preset": "spatial-dark",
    "seed": {"accent": "#6b9bff", "neutral": "#0b0e14", "mode": "dark"},
    "overrides": {},
    "appBgOpacity": 0.88,
}


def _load_json_dict(path: str) -> dict[str, Any] | None:
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _write_json_atomic(path: str, payload: dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _default_wallpaper_config() -> dict[str, Any]:
    try:
        from core import app_config

        if hasattr(app_config, "normalize_wallpaper_config"):
            normalized = app_config.normalize_wallpaper_config({})
            if isinstance(normalized, dict):
                return copy.deepcopy(normalized)
        if hasattr(app_config, "get_default_app_settings"):
            defaults = app_config.get_default_app_settings()
            prefs = defaults.get("preferences") if isinstance(defaults, dict) else None
            if isinstance(prefs, dict) and isinstance(prefs.get("wallpaper"), dict):
                return copy.deepcopy(prefs["wallpaper"])
    except Exception:
        pass
    return copy.deepcopy(_FALLBACK_WALLPAPER_CONFIG)


def _spatial_dark_theme_config() -> dict[str, Any]:
    try:
        from core import theme_config

        presets = getattr(theme_config, "BUILTIN_PRESETS", {})
        if isinstance(presets, dict) and "spatial-dark" in presets:
            return theme_config.create_default_theme_config("spatial-dark")
    except Exception:
        pass
    return copy.deepcopy(_SPATIAL_DARK_THEME_CONFIG)


def _is_untouched_fluent_dark(theme_data: dict[str, Any]) -> bool:
    if theme_data.get("preset") != "fluent-dark":
        return False

    overrides = theme_data.get("overrides")
    if overrides is not None and (not isinstance(overrides, dict) or len(overrides) > 0):
        return False

    seed = theme_data.get("seed")
    if not isinstance(seed, dict):
        return False
    for key, expected in _UNTOUCHED_FLUENT_DARK_SEED.items():
        val = seed.get(key)
        if not isinstance(val, str) or val.strip().lower() != expected:
            return False

    raw_opacity = theme_data.get("appBgOpacity")
    if isinstance(raw_opacity, bool):
        return False
    try:
        if float(raw_opacity) != 1.0:
            return False
    except (TypeError, ValueError):
        return False

    return True


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    settings_path = os.path.join(root, "data", "app_settings.json")
    theme_path = os.path.join(root, "data", "config", "theme.json")

    settings_exists = os.path.isfile(settings_path)
    theme_exists = os.path.isfile(theme_path)
    if not settings_exists and not theme_exists:
        return {"migrated": False, "backup_dir": None, "skipped": True, "reason": "fresh_install"}

    raw_settings = _load_json_dict(settings_path) if settings_exists else None
    raw_theme = _load_json_dict(theme_path) if theme_exists else None

    had_ui_layout = False
    had_wallpaper = False
    update_settings = False
    new_settings: dict[str, Any] | None = None

    if raw_settings is not None:
        raw_prefs = raw_settings.get("preferences")
        had_ui_layout = isinstance(raw_prefs, dict) and ("ui_layout" in raw_prefs)
        had_wallpaper = isinstance(raw_prefs, dict) and ("wallpaper" in raw_prefs)
        if not had_ui_layout or not had_wallpaper:
            update_settings = True
            new_settings = copy.deepcopy(raw_settings)
            prefs = copy.deepcopy(raw_prefs) if isinstance(raw_prefs, dict) else {}
            if not had_ui_layout:
                prefs["ui_layout"] = DEFAULT_UI_LAYOUT
            if not had_wallpaper:
                prefs["wallpaper"] = _default_wallpaper_config()
            new_settings["preferences"] = prefs

    update_theme = (not had_ui_layout) and (raw_theme is not None) and _is_untouched_fluent_dark(raw_theme)

    if not update_settings and not update_theme:
        return {"migrated": False, "backup_dir": None, "skipped": True, "reason": "already_migrated"}

    files_to_backup: list[str] = []
    if update_settings:
        files_to_backup.append(settings_path)
    if update_theme:
        files_to_backup.append(theme_path)

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(root, "032_spatial_ui_defaults", files_to_backup)

    if update_settings and new_settings is not None:
        _write_json_atomic(settings_path, new_settings)
    if update_theme:
        _write_json_atomic(theme_path, _spatial_dark_theme_config())

    if progress_cb:
        parts: list[str] = []
        if update_settings:
            parts.append("补充空间 UI 默认设置与壁纸配置")
        if update_theme:
            parts.append("将默认主题升级为 spatial-dark")
        progress_cb(f"已完成迁移 032：{'，'.join(parts)}。")

    return {
        "migrated": True,
        "backup_dir": backup_dir,
        "skipped": False,
        "updated_settings": update_settings,
        "updated_theme": update_theme,
    }
