"""迁移 036：移除存量配置中的 reasoning_effort='default'，确保显式指定思考强度或留空继承全局。

规则：
1. data/app_settings.json（若存在）：
   - plugins_global.llm.reasoning_effort == "default" -> "low"
   - plugins_global.nl_search.reasoning_effort == "default" -> ""（跟随全局）
2. plugins/jmcomic/config.json（若存在）：
   - llm.reasoning_effort == "default" -> ""（跟随全局）

安全性与幂等性：
- 修改任何文件前先调用 tools/migrations/runner.py:create_migration_backup() 备份；
- 原子写盘（.tmp + os.replace）；
- 无 "default" 时不备份不写入，二次执行严格幂等；
- 文件缺失或 JSON 损坏时安全跳过不崩溃。
"""

from __future__ import annotations

import copy
import json
import os
from typing import Any, Callable

MIGRATION_ID = "036_remove_default_reasoning_effort"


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
    except BaseException:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _is_default_effort(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() == "default"


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    settings_path = os.path.join(root, "data", "app_settings.json")
    jmcomic_cfg_path = os.path.join(root, "plugins", "jmcomic", "config.json")

    pending_writes: list[tuple[str, dict[str, Any], str, list[str]]] = []

    raw_settings = _load_json_dict(settings_path)
    if raw_settings is not None:
        pg = raw_settings.get("plugins_global")
        if isinstance(pg, dict):
            updated_settings: dict[str, Any] | None = None
            changed_keys: list[str] = []

            llm_sec = pg.get("llm")
            if isinstance(llm_sec, dict) and _is_default_effort(llm_sec.get("reasoning_effort")):
                updated_settings = copy.deepcopy(raw_settings)
                updated_settings["plugins_global"]["llm"]["reasoning_effort"] = "low"
                changed_keys.append("plugins_global.llm.reasoning_effort")

            nl_sec = pg.get("nl_search")
            if isinstance(nl_sec, dict) and _is_default_effort(nl_sec.get("reasoning_effort")):
                if updated_settings is None:
                    updated_settings = copy.deepcopy(raw_settings)
                updated_settings["plugins_global"]["nl_search"]["reasoning_effort"] = ""
                changed_keys.append("plugins_global.nl_search.reasoning_effort")

            if updated_settings is not None:
                pending_writes.append((settings_path, updated_settings, "data/app_settings.json", changed_keys))

    raw_jm = _load_json_dict(jmcomic_cfg_path)
    if raw_jm is not None:
        jm_llm = raw_jm.get("llm")
        if isinstance(jm_llm, dict) and _is_default_effort(jm_llm.get("reasoning_effort")):
            updated_jm = copy.deepcopy(raw_jm)
            updated_jm["llm"]["reasoning_effort"] = ""
            pending_writes.append(
                (jmcomic_cfg_path, updated_jm, "plugins/jmcomic/config.json", ["llm.reasoning_effort"])
            )

    if not pending_writes:
        if progress_cb:
            progress_cb("未发现 reasoning_effort='default' 配置项，跳过迁移 036。")
        return {
            "migrated": False,
            "backup_dir": None,
            "skipped": True,
            "updated_files": [],
            "changes": {},
        }

    from tools.migrations.runner import create_migration_backup

    backup_targets = [path for path, _, _, _ in pending_writes]
    backup_dir = create_migration_backup(root, MIGRATION_ID, backup_targets)

    updated_files: list[str] = []
    changes: dict[str, list[str]] = {}
    for path, payload, rel_label, keys in pending_writes:
        _write_json_atomic(path, payload)
        updated_files.append(rel_label)
        changes[rel_label] = keys

    if progress_cb:
        progress_cb(
            f"已完成迁移 036：已清洗 {len(updated_files)} 个配置文件中的 reasoning_effort='default'。"
        )

    return {
        "migrated": True,
        "backup_dir": backup_dir,
        "skipped": False,
        "updated_files": updated_files,
        "changes": changes,
    }


def main(argv: list[str] | None = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    root = args[0] if args else os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    result = migrate(root, progress_cb=print)
    print(f"{MIGRATION_ID} done: skipped={result['skipped']}, updated={len(result['updated_files'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
