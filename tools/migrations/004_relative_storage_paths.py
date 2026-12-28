"""
迁移 003：将 data/app_settings.json 中写死的旧项目目录绝对路径归一化为相对路径，
确保重命名或移动整个软件文件夹后不会在旧目录重新创建 data/thumbs_cache.db。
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
    settings_path = os.path.join(root, "data", "app_settings.json")
    if not os.path.isfile(settings_path):
        return {"updated": False, "skipped": True}

    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {"updated": False, "skipped": True}

    if not isinstance(raw, dict):
        return {"updated": False, "skipped": True}

    from core.app_config import normalize_storage_for_save

    old_storage = raw.get("storage")
    new_storage = normalize_storage_for_save(old_storage if isinstance(old_storage, dict) else {}, project_root=root)
    if old_storage == new_storage:
        return {"updated": False, "skipped": True}

    raw["storage"] = new_storage
    tmp = f"{settings_path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, settings_path)

    if progress_cb:
        progress_cb("已将 app_settings.json 中的存储路径归一化为相对路径，支持任意移动或重命名软件目录。")
    return {"updated": True, "skipped": False, "storage": new_storage}
