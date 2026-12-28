"""
迁移 017：清理 data/app_settings.json 中已废弃的 ui_state.hajimi_expanded 字段。

处理范围：
- 导航栏扁平化（取消原二级“哈基米”分组按钮，展开与新建对话移至一级“哈基米”行）后，
  `ui_state.hajimi_expanded` 已不再使用，统一收口为 `ui_state.hunter_expanded`。
- 若存在 `data/app_settings.json` 且含 `ui_state.hajimi_expanded`，先调用
  `create_migration_backup()` 备份至 `data/migration_backups/`，再原子写回清理后的配置。
- 严格幂等：未包含废弃字段或文件不存在时直接跳过，不产生多余备份。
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
        return {"cleaned": False, "backup_dir": None, "skipped": True}

    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {"cleaned": False, "backup_dir": None, "skipped": True}

    ui_state = data.get("ui_state") if isinstance(data, dict) else None
    if not isinstance(ui_state, dict) or "hajimi_expanded" not in ui_state:
        return {"cleaned": False, "backup_dir": None, "skipped": True}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(
        root,
        "017_cleanup_hajimi_expanded",
        [settings_path],
    )

    ui_state.pop("hajimi_expanded", None)
    tmp_path = f"{settings_path}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, settings_path)

    if progress_cb:
        progress_cb("已清理 data/app_settings.json 中废弃的 ui_state.hajimi_expanded 字段。")

    return {"cleaned": True, "backup_dir": backup_dir, "skipped": False}
