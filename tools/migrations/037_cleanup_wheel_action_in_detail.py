"""迁移 037：清理 data/app_settings.json 中已废弃的 preferences.wheel_action_in_detail 字段。

@role: 幂等清理存量 app_settings.json 中废弃的 wheel_action_in_detail 键

处理范围：
- 若 `data/app_settings.json` 不存在、JSON 非法或 `preferences` 不含 `wheel_action_in_detail`，
  直接跳过并返回 `skipped=True`，不创建空备份、不覆盖磁盘文件。
- 若存在该键，先调用 `create_migration_backup()` 备份至 `data/migration_backups/`，
  再通过 `.tmp` + `os.replace` 原子写回清理后的配置。
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable

MIGRATION_ID = "037_cleanup_wheel_action_in_detail"


def _write_json_atomic(path: str, payload: dict[str, Any]) -> None:
    tmp_path = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_path, path)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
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
        return {"cleaned": False, "backup_dir": None, "skipped": True}

    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {"cleaned": False, "backup_dir": None, "skipped": True}

    prefs = data.get("preferences") if isinstance(data, dict) else None
    if not isinstance(prefs, dict) or "wheel_action_in_detail" not in prefs:
        return {"cleaned": False, "backup_dir": None, "skipped": True}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(
        root,
        MIGRATION_ID,
        [settings_path],
    )

    prefs.pop("wheel_action_in_detail", None)
    _write_json_atomic(settings_path, data)

    if progress_cb:
        progress_cb(
            "已清理 data/app_settings.json 中废弃的 preferences.wheel_action_in_detail 字段。"
        )

    return {"cleaned": True, "backup_dir": backup_dir, "skipped": False}


def main(argv: list[str] | None = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    root = (
        args[0]
        if args
        else os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    )
    result = migrate(root, progress_cb=print)
    print(f"{MIGRATION_ID} done: skipped={result['skipped']}, cleaned={result['cleaned']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
