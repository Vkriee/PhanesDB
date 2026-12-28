"""
迁移 018：移除已废弃的长时间扫号 / 长时间巡检模式 (`long_run`) 相关配置。

处理范围：
- 扫描 `plugins/*/config.json`，清理废弃的 `long_run` 配置块；
- 若 `run_mode` 为 `"long_run"`，自动重置为 `"update"`（增量模式）；
- 写入前调用 `create_migration_backup()` 备份受影响的配置文件至 `data/migration_backups/`，再原子替换落盘；
- 严格幂等：无受影响文件时直接跳过，不产生多余备份。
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
    plugins_dir = os.path.join(root, "plugins")
    if not os.path.isdir(plugins_dir):
        return {"cleaned": 0, "backup_dir": None, "skipped": True, "files": []}

    affected: list[tuple[str, dict[str, Any]]] = []
    for entry in sorted(os.listdir(plugins_dir)):
        cfg_path = os.path.join(plugins_dir, entry, "config.json")
        if not os.path.isfile(cfg_path):
            continue
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        has_long_run_block = "long_run" in data
        is_long_run_mode = str(data.get("run_mode") or "").strip().lower() == "long_run"
        if has_long_run_block or is_long_run_mode:
            affected.append((cfg_path, data))

    if not affected:
        return {"cleaned": 0, "backup_dir": None, "skipped": True, "files": []}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(
        root,
        "018_remove_long_run_mode",
        [p for p, _ in affected],
    )

    cleaned_rel: list[str] = []
    for cfg_path, data in affected:
        data.pop("long_run", None)
        if str(data.get("run_mode") or "").strip().lower() == "long_run":
            data["run_mode"] = "update"
        tmp_path = f"{cfg_path}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_path, cfg_path)
        cleaned_rel.append(os.path.relpath(cfg_path, root).replace("\\", "/"))

    if progress_cb:
        progress_cb(f"已清理 {len(cleaned_rel)} 份插件配置中废弃的 long_run 配置并重置运行模式。")

    return {
        "cleaned": len(cleaned_rel),
        "backup_dir": backup_dir,
        "skipped": False,
        "files": cleaned_rel,
    }
