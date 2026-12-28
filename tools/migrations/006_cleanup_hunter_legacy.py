"""
迁移 006：清理 Hunter 捕猎模式已下线的旧版配置键与旧版 CLIP ONNX 模型文件。

清理范围：
- plugins/hunter/config.json 中已下线的 7 个配置项：
  - quality: min_vlm_score, collage_batch_size, collage_tile_size
  - budget: max_candidates_per_run, max_vlm_batches_per_run, daily_budget_cny
  - taste: favorite_sources
- 旧版 CLIP 视觉模型残留文件：
  - plugins/hunter/models/clip_vision.onnx
  - plugins/hunter/models/clip_vision.onnx.part

安全原则：
- 修改用户 plugins/hunter/config.json 前通过 create_migration_backup() 备份至 data/migration_backups/。
- 原子写回 config.json（.tmp + os.replace），严格幂等，重复执行安全无副作用。
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable

_DEPRECATED_KEYS: dict[str, tuple[str, ...]] = {
    "quality": ("min_vlm_score", "collage_batch_size", "collage_tile_size"),
    "budget": ("max_candidates_per_run", "max_vlm_batches_per_run", "daily_budget_cny"),
    "taste": ("favorite_sources",),
}


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    hunter_dir = os.path.join(root, "plugins", "hunter")
    cfg_path = os.path.join(hunter_dir, "config.json")
    legacy_model_paths = [
        os.path.join(hunter_dir, "models", "clip_vision.onnx"),
        os.path.join(hunter_dir, "models", "clip_vision.onnx.part"),
    ]

    removed_keys: list[str] = []
    cfg_data: dict[str, Any] | None = None
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                cfg_data = loaded
                for section, keys in _DEPRECATED_KEYS.items():
                    sec_obj = cfg_data.get(section)
                    if not isinstance(sec_obj, dict):
                        continue
                    for key in keys:
                        if key in sec_obj:
                            removed_keys.append(f"{section}.{key}")
        except Exception:
            cfg_data = None

    existing_legacy_models = [p for p in legacy_model_paths if os.path.isfile(p)]

    if not removed_keys and not existing_legacy_models:
        return {
            "removed_keys": [],
            "removed_files": [],
            "backup_dir": None,
            "skipped": True,
        }

    backup_dir: str | None = None
    if removed_keys and cfg_data is not None:
        from tools.migrations.runner import create_migration_backup

        backup_dir = create_migration_backup(
            root,
            "006_cleanup_hunter_legacy",
            [cfg_path],
        )
        for section, keys in _DEPRECATED_KEYS.items():
            sec_obj = cfg_data.get(section)
            if not isinstance(sec_obj, dict):
                continue
            for key in keys:
                sec_obj.pop(key, None)
        tmp_path = cfg_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(cfg_data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_path, cfg_path)

    removed_files: list[str] = []
    for path in existing_legacy_models:
        try:
            os.remove(path)
            removed_files.append(os.path.relpath(path, root).replace("\\", "/"))
        except OSError:
            pass

    if progress_cb and (removed_keys or removed_files):
        progress_cb(
            f"已清理 Hunter 废弃配置键 {len(removed_keys)} 项、旧版 CLIP 模型文件 {len(removed_files)} 个。"
        )

    return {
        "removed_keys": removed_keys,
        "removed_files": removed_files,
        "backup_dir": backup_dir,
        "skipped": False,
    }
