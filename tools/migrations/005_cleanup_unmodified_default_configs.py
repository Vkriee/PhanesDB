"""
迁移 005：清理旧版本自动生成、且与默认配置文件完全一致的冗余用户配置文件
（data/app_settings.json 与 plugins/*/config.json）。

安全原则：
- 仅当用户配置文件解析后的 JSON 内容与对应默认配置完全一致（用户从未修改过任何项）时才清理；
  凡包含任意自定义项（路径、Cookies、目标名单、界面状态等）的文件一律原样保留。
- 删除前通过 create_migration_backup() 备份至 data/migration_backups/，受 7 天健康运行自动清理机制保护。
- 严格幂等，重复执行安全无副作用。
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable


def _read_json_dict(path: str) -> dict[str, Any] | None:
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    candidates: list[tuple[str, str]] = [
        (
            os.path.join(root, "data", "app_settings.json"),
            os.path.join(root, "core", "default_app_settings.json"),
        ),
    ]

    plugins_dir = os.path.join(root, "plugins")
    if os.path.isdir(plugins_dir):
        for name in sorted(os.listdir(plugins_dir)):
            pdir = os.path.join(plugins_dir, name)
            if not os.path.isdir(pdir):
                continue
            candidates.append(
                (
                    os.path.join(pdir, "config.json"),
                    os.path.join(pdir, "default_config.json"),
                )
            )

    to_remove: list[str] = []
    for user_path, default_path in candidates:
        user_cfg = _read_json_dict(user_path)
        if user_cfg is None:
            continue
        default_cfg = _read_json_dict(default_path)
        if default_cfg is None:
            continue
        if user_cfg == default_cfg:
            to_remove.append(user_path)

    if not to_remove:
        return {"removed": [], "backup_dir": None, "skipped": True}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(
        root,
        "005_cleanup_unmodified_default_configs",
        to_remove,
    )

    removed_rel: list[str] = []
    for path in to_remove:
        try:
            os.remove(path)
            removed_rel.append(os.path.relpath(path, root).replace("\\", "/"))
        except OSError:
            pass

    if progress_cb and removed_rel:
        progress_cb(f"已清理 {len(removed_rel)} 个未修改的冗余默认配置文件（已备份至 migration_backups）。")

    return {
        "removed": removed_rel,
        "backup_dir": backup_dir,
        "skipped": not bool(removed_rel),
    }
