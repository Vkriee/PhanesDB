"""
迁移 033：将主题预设收敛为 dark / light / system 三态。

处理范围：
- `data/config/theme.json`：若 `preset` 为已废弃的旧预设 ID（如 `fluent-dark`、`spatial-dark`、
  `contrast`、`glass`、`glass-light` 或缺失），直接干净切换到新版 `dark` 体系
  （中性深炭黑 `#15161a` + 柔和玫粉 `#f07197`，清空旧色板与旧覆盖层）。
- 严格幂等：已是合法三态预设（`dark` / `light` / `system`）时直接跳过且不创建备份目录；
  实际修改前调用 `create_migration_backup()` 备份待改文件，并通过 `.tmp` + `os.replace` 原子落盘。
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable

VALID_PRESETS = frozenset({"dark", "light", "system"})

_DEFAULT_DARK_THEME: dict[str, Any] = {
    "version": 1,
    "preset": "dark",
    "seed": {"accent": "#f07197", "neutral": "#15161a", "mode": "dark"},
    "overrides": {},
    "appBgOpacity": 1.0,
}


def _default_dark_config() -> dict[str, Any]:
    try:
        from core import theme_config

        return theme_config.create_default_theme_config("dark")
    except Exception:
        return json.loads(json.dumps(_DEFAULT_DARK_THEME))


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


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    theme_path = os.path.join(root, "data", "config", "theme.json")

    if not os.path.isfile(theme_path):
        return {"migrated": False, "backup_dir": None, "skipped": True, "reason": "no_theme_file"}

    raw_theme = _load_json_dict(theme_path)
    preset = raw_theme.get("preset") if isinstance(raw_theme, dict) else None
    if isinstance(preset, str) and preset in VALID_PRESETS:
        return {"migrated": False, "backup_dir": None, "skipped": True, "reason": "already_migrated"}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(root, "033_theme_presets_three_state", [theme_path])
    new_cfg = _default_dark_config()
    _write_json_atomic(theme_path, new_cfg)

    if progress_cb:
        progress_cb(f"已完成迁移 033：已将废弃主题预设 ({preset!r}) 干净切换至新版深色主题 (dark)。")

    return {
        "migrated": True,
        "backup_dir": backup_dir,
        "skipped": False,
        "previous_preset": preset,
        "new_preset": new_cfg["preset"],
    }
