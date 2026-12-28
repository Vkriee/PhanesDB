"""迁移 034：为存量 app_settings.json 幂等补齐 preferences.teen_mode 与 content_filter_ratings 默认值。"""

from __future__ import annotations

import copy
import json
import os
from typing import Any, Callable

DEFAULT_TEEN_MODE = False
DEFAULT_CONTENT_FILTER_RATINGS: tuple[str, ...] = ("all_ages", "r15", "r18", "r18g", "unrated")
TEEN_MODE_ALLOWED_RATINGS: tuple[str, ...] = ("all_ages",)
_ALL_RATINGS_SET: frozenset[str] = frozenset(DEFAULT_CONTENT_FILTER_RATINGS)


def _normalize_ratings(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return list(DEFAULT_CONTENT_FILTER_RATINGS)
    selected: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            norm = item.strip().lower()
            if norm in _ALL_RATINGS_SET:
                selected.add(norm)
    return [r for r in DEFAULT_CONTENT_FILTER_RATINGS if r in selected]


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
    settings_path = os.path.join(root, "data", "app_settings.json")

    if not os.path.isfile(settings_path):
        return {"migrated": False, "backup_dir": None, "skipped": True, "reason": "no_settings_file"}

    raw_settings = _load_json_dict(settings_path)
    if raw_settings is None:
        return {"migrated": False, "backup_dir": None, "skipped": True, "reason": "invalid_settings_json"}

    raw_prefs = raw_settings.get("preferences")
    prefs_is_dict = isinstance(raw_prefs, dict)
    raw_teen = raw_prefs.get("teen_mode") if prefs_is_dict else None
    has_valid_teen = isinstance(raw_teen, bool)
    teen_val = raw_teen if has_valid_teen else DEFAULT_TEEN_MODE

    raw_ratings = raw_prefs.get("content_filter_ratings") if prefs_is_dict else None
    if teen_val is True:
        target_ratings = list(TEEN_MODE_ALLOWED_RATINGS)
    else:
        target_ratings = _normalize_ratings(raw_ratings)
    has_valid_ratings = isinstance(raw_ratings, list) and raw_ratings == target_ratings

    if prefs_is_dict and has_valid_teen and has_valid_ratings:
        return {"migrated": False, "backup_dir": None, "skipped": True, "reason": "already_migrated"}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(root, "034_teen_mode_default", [settings_path])

    new_settings = copy.deepcopy(raw_settings)
    prefs = copy.deepcopy(raw_prefs) if prefs_is_dict else {}
    prefs["teen_mode"] = teen_val
    prefs["content_filter_ratings"] = target_ratings
    new_settings["preferences"] = prefs
    _write_json_atomic(settings_path, new_settings)

    if progress_cb:
        progress_cb(
            "已完成迁移 034：已为 preferences 幂等补齐/收敛 teen_mode 与 content_filter_ratings。"
        )

    return {
        "migrated": True,
        "backup_dir": backup_dir,
        "skipped": False,
        "teen_mode": teen_val,
        "content_filter_ratings": target_ratings,
    }
