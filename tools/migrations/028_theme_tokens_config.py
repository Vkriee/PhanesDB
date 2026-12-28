"""
迁移 028：从 data/app_settings.json 的旧版主题字段生成 data/config/theme.json。

处理范围：
- 读取 `data/app_settings.json` 中 `preferences.{theme, accent_color, bg_opacity}`，
  映射为新版四层 Token 主题配置并原子写入 `data/config/theme.json`。
- 迁移前调用 `create_migration_backup()` 备份 `data/app_settings.json` 至
  `data/migration_backups/`（遵循 7 天留存策略）。
- 严格幂等：若 `data/config/theme.json` 已存在或旧配置缺失则直接跳过，不覆写用户现有主题配置。
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    theme_path = os.path.join(root, "data", "config", "theme.json")
    if os.path.isfile(theme_path):
        return {"migrated": False, "backup_dir": None, "skipped": True, "reason": "already_exists"}

    settings_path = os.path.join(root, "data", "app_settings.json")
    if not os.path.isfile(settings_path):
        return {"migrated": False, "backup_dir": None, "skipped": True, "reason": "no_legacy_settings"}

    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            raw_settings = json.load(f)
    except Exception:
        raw_settings = {}

    prefs = raw_settings.get("preferences") if isinstance(raw_settings, dict) else {}

    from core.theme_config import save_theme_config, theme_from_legacy_preferences
    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(
        root,
        "028_theme_tokens_config",
        [settings_path],
    )

    migrated_cfg = theme_from_legacy_preferences(prefs if isinstance(prefs, dict) else {})
    saved = save_theme_config(migrated_cfg, path=theme_path)

    if progress_cb:
        progress_cb(f"已从旧版设置迁移主题配置到 data/config/theme.json（预设：{saved['preset']}）。")

    return {
        "migrated": True,
        "backup_dir": backup_dir,
        "skipped": False,
        "preset": saved["preset"],
    }
