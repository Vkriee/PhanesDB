"""
迁移 020：清理已下线的插件配置键。

处理范围：
- `plugins/twitter/config.json`：移除 `crawler.media_filter_mode`（默认全量抓取图片与视频）；
- `plugins/pixiv/config.json`：移除 `paths.extra_dedup_dirs` 与 `crawler.backfill_existing_metadata`；
- `plugins/hunter/config.json`：移除 `paths.mascot_riv_path`、`sources.pixiv_enabled`、`sources.pixiv_mode`、`runtime.max_concurrent_sessions`；
- 写入前调用 `create_migration_backup()` 备份受影响文件至 `data/migration_backups/`，再原子替换落盘；
- 严格幂等：无受影响文件时直接跳过，不产生多余备份。
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable

_OBSOLETE_KEYS: dict[str, list[tuple[str, str]]] = {
    "twitter": [
        ("crawler", "media_filter_mode"),
    ],
    "pixiv": [
        ("paths", "extra_dedup_dirs"),
        ("crawler", "backfill_existing_metadata"),
    ],
    "hunter": [
        ("paths", "mascot_riv_path"),
        ("sources", "pixiv_enabled"),
        ("sources", "pixiv_mode"),
        ("runtime", "max_concurrent_sessions"),
    ],
}


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    plugins_dir = os.path.join(root, "plugins")
    if not os.path.isdir(plugins_dir):
        return {"cleaned": 0, "backup_dir": None, "skipped": True, "files": []}

    affected: list[tuple[str, str, dict[str, Any]]] = []
    for plugin_id, key_pairs in _OBSOLETE_KEYS.items():
        cfg_path = os.path.join(plugins_dir, plugin_id, "config.json")
        if not os.path.isfile(cfg_path):
            continue
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        dirty = False
        for section_key, field_key in key_pairs:
            sub = data.get(section_key)
            if isinstance(sub, dict) and field_key in sub:
                dirty = True
                break
        if dirty:
            affected.append((plugin_id, cfg_path, data))

    if not affected:
        return {"cleaned": 0, "backup_dir": None, "skipped": True, "files": []}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(
        root,
        "020_cleanup_obsolete_plugin_configs",
        [p for _, p, _ in affected],
    )

    cleaned_rel: list[str] = []
    for plugin_id, cfg_path, data in affected:
        for section_key, field_key in _OBSOLETE_KEYS[plugin_id]:
            sub = data.get(section_key)
            if isinstance(sub, dict):
                sub.pop(field_key, None)
        tmp_path = f"{cfg_path}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_path, cfg_path)
        cleaned_rel.append(os.path.relpath(cfg_path, root).replace("\\", "/"))

    if progress_cb:
        progress_cb(f"已清理 {len(cleaned_rel)} 份插件配置中的已下线配置项。")

    return {
        "cleaned": len(cleaned_rel),
        "backup_dir": backup_dir,
        "skipped": False,
        "files": cleaned_rel,
    }
