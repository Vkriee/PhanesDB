"""
迁移 026：升级 Twitter 插件历史 config.json 中过激的旧默认节奏参数。

处理范围：
- `plugins/twitter/config.json`：
  - `crawler.tab_switch_delay == 6.0` → `15.0`（将旧默认 6s 跨画师跳转间隔升级为 15s）
  - `browser.chrome_max_tabs == 2` → `1`（Twitter/X 限流按账号计费，单标签页串行避免并发打穿配额并确保跨画师节拍严格生效）
- 若用户此前主动自定义为其他数值，原样保留不覆盖；
- 修改前调用 `create_migration_backup()` 备份至 `data/migration_backups/`，再原子替换落盘；
- 严格幂等：无须变更时直接跳过，不产生多余备份。
"""

from __future__ import annotations

import copy
import json
import os
from typing import Any, Callable


def _transform_twitter_config(data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    out = copy.deepcopy(data)
    changed = False

    crawler = out.get("crawler")
    if isinstance(crawler, dict):
        raw_delay = crawler.get("tab_switch_delay")
        if isinstance(raw_delay, (int, float)) and float(raw_delay) == 6.0:
            crawler["tab_switch_delay"] = 15.0
            changed = True

    browser = out.get("browser")
    if isinstance(browser, dict):
        raw_tabs = browser.get("chrome_max_tabs")
        if isinstance(raw_tabs, int) and not isinstance(raw_tabs, bool) and raw_tabs == 2:
            browser["chrome_max_tabs"] = 1
            changed = True

    return out, changed


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    cfg_path = os.path.join(root, "plugins", "twitter", "config.json")
    if not os.path.isfile(cfg_path):
        return {"migrated": 0, "backup_dir": None, "skipped": True, "files": []}

    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {"migrated": 0, "backup_dir": None, "skipped": True, "files": []}

    if not isinstance(raw, dict):
        return {"migrated": 0, "backup_dir": None, "skipped": True, "files": []}

    updated, changed = _transform_twitter_config(raw)
    if not changed:
        return {"migrated": 0, "backup_dir": None, "skipped": True, "files": []}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(
        root,
        "026_twitter_pacing_defaults",
        [cfg_path],
    )

    tmp = f"{cfg_path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(updated, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, cfg_path)

    rel = os.path.relpath(cfg_path, root).replace("\\", "/")
    if progress_cb:
        progress_cb(f"已升级 Twitter 默认控速参数: {rel}")

    return {
        "migrated": 1,
        "backup_dir": backup_dir,
        "skipped": False,
        "files": [rel],
    }
