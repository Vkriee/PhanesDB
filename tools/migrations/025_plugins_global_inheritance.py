"""
迁移 025：将各插件历史 config.json 中等于旧默认值的可继承项转为跟随全局（"" / null）。

处理范围：
- `plugins/{twitter,pixiv,ehentai,douyin,hunter}/config.json`：
  - `browser.chrome_debug_addr == "127.0.0.1:9222"` → `""`（跟随全局 Chrome 调试地址）
  - `browser.stub_browser_images is True` → `None`（跟随全局 CDP 省流默认策略）
  - `browser.block_browser_videos is True` → `None`
  - `downloader.concurrency_per_host` 若等于该插件旧版默认值（twitter: 6/16，douyin: 4） → `None`
  - `downloader.connect_timeout == 10.0` / `read_timeout == 30.0` / `retry_times == 3` → `None`
- 若用户此前修改过上述字段为自定义值（如非 9222 端口、关闭省流或自定义并发），原样保留为单插件覆盖值；
- 写入前调用 `create_migration_backup()` 备份受影响文件至 `data/migration_backups/`，再原子替换落盘；
- 严格幂等：无受影响文件时直接跳过，不产生多余备份。
"""

from __future__ import annotations

import copy
import json
import os
from typing import Any, Callable

_PLUGIN_IDS = ("twitter", "pixiv", "ehentai", "douyin", "hunter")
_OLD_CONCURRENCY_DEFAULTS: dict[str, tuple[int, ...]] = {
    "twitter": (6, 16),
    "douyin": (4,),
}


def _transform_plugin_config(plugin_id: str, data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    out = copy.deepcopy(data)
    changed = False

    browser = out.get("browser")
    if isinstance(browser, dict):
        if str(browser.get("chrome_debug_addr") or "").strip() == "127.0.0.1:9222":
            browser["chrome_debug_addr"] = ""
            changed = True
        if browser.get("stub_browser_images") is True:
            browser["stub_browser_images"] = None
            changed = True
        if browser.get("block_browser_videos") is True:
            browser["block_browser_videos"] = None
            changed = True

    dl = out.get("downloader")
    if isinstance(dl, dict):
        old_conc = _OLD_CONCURRENCY_DEFAULTS.get(plugin_id, ())
        if dl.get("concurrency_per_host") in old_conc:
            dl["concurrency_per_host"] = None
            changed = True
        if dl.get("connect_timeout") == 10.0:
            dl["connect_timeout"] = None
            changed = True
        if dl.get("read_timeout") == 30.0:
            dl["read_timeout"] = None
            changed = True
        if dl.get("retry_times") == 3:
            dl["retry_times"] = None
            changed = True

    return out, changed


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    plugins_dir = os.path.join(root, "plugins")
    if not os.path.isdir(plugins_dir):
        return {"migrated": 0, "backup_dir": None, "skipped": True, "files": []}

    pending: list[tuple[str, dict[str, Any]]] = []
    for pid in _PLUGIN_IDS:
        cfg_path = os.path.join(plugins_dir, pid, "config.json")
        if not os.path.isfile(cfg_path):
            continue
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        updated, changed = _transform_plugin_config(pid, raw)
        if changed:
            pending.append((cfg_path, updated))

    if not pending:
        return {"migrated": 0, "backup_dir": None, "skipped": True, "files": []}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(
        root,
        "025_plugins_global_inheritance",
        [p for p, _ in pending],
    )

    migrated_rel: list[str] = []
    for cfg_path, updated in pending:
        tmp = f"{cfg_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(updated, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, cfg_path)
        rel = os.path.relpath(cfg_path, root).replace("\\", "/")
        migrated_rel.append(rel)
        if progress_cb:
            progress_cb(f"已迁移插件继承配置: {rel}")

    return {
        "migrated": len(migrated_rel),
        "backup_dir": backup_dir,
        "skipped": False,
        "files": migrated_rel,
    }
