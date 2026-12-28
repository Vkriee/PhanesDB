"""
迁移 009：清理捕猎模式已下线的 ONNX 视觉审美过滤、VLM 图像过滤与待审池上限配置。

清理范围：
1. plugins/hunter/config.json：
   - 移除整段 `taste` 配置（ONNX 审美预筛参数）
   - 移除 `budget.max_keep_per_run`（待审池上限现已固定为 30）
2. 本地缓存与模型目录：
   - plugins/hunter/models/（ONNX 模型权重与下载残留）
   - plugins/hunter/data/scored/（历史 ONNX 评分归档图）
   - plugins/hunter/data/taste_index* / taste_vectors* 等本地向量索引缓存
3. plugins/hunter/data/hunter_sessions.db：
   - 删除已废弃的 `taste_negative_samples` 表
   - 将存量会话 policy_json 中的 `run_constraints.target_keep_count` 统一收口为 30

安全原则：
- 修改不可再生核心数据（config.json / hunter_sessions.db）前通过 create_migration_backup() 备份。
- 严格幂等，重复执行安全无副作用。
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import sqlite3
from typing import Any, Callable


def _inspect_config(cfg_path: str) -> tuple[dict[str, Any] | None, list[str]]:
    if not os.path.isfile(cfg_path):
        return None, []
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None, []
    if not isinstance(data, dict):
        return None, []

    removed: list[str] = []
    if "taste" in data:
        removed.append("taste")
    budget = data.get("budget")
    if isinstance(budget, dict) and "max_keep_per_run" in budget:
        removed.append("budget.max_keep_per_run")
    return data, removed


def _inspect_sessions_db(db_path: str) -> tuple[bool, int]:
    """返回 (has_negative_table, outdated_sessions_count)。"""
    if not os.path.isfile(db_path):
        return False, 0
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(db_path, timeout=10.0)
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='taste_negative_samples' LIMIT 1"
        ).fetchone()
        has_neg_table = row is not None

        outdated = 0
        t_row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hunt_sessions' LIMIT 1"
        ).fetchone()
        if t_row is not None:
            for (p_raw,) in conn.execute("SELECT policy_json FROM hunt_sessions").fetchall():
                try:
                    pol = json.loads(p_raw or "{}")
                    rc = pol.get("run_constraints") if isinstance(pol, dict) else None
                    if isinstance(rc, dict) and rc.get("target_keep_count") != 30:
                        outdated += 1
                except Exception:
                    continue
        return has_neg_table, outdated
    except Exception:
        return False, 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    hunter_dir = os.path.join(root, "plugins", "hunter")
    cfg_path = os.path.join(hunter_dir, "config.json")
    db_path = os.path.join(hunter_dir, "data", "hunter_sessions.db")

    cfg_data, removed_keys = _inspect_config(cfg_path)
    has_neg_table, outdated_sessions = _inspect_sessions_db(db_path)

    legacy_dirs = [
        p
        for p in (
            os.path.join(hunter_dir, "models"),
            os.path.join(hunter_dir, "data", "scored"),
        )
        if os.path.isdir(p)
    ]
    legacy_files: list[str] = []
    for pattern in (
        os.path.join(hunter_dir, "data", "taste_index*"),
        os.path.join(hunter_dir, "data", "taste_vectors*"),
        os.path.join(hunter_dir, "data", "onnx_*"),
    ):
        for matched in glob.glob(pattern):
            if os.path.isfile(matched):
                legacy_files.append(matched)

    need_db_update = has_neg_table or outdated_sessions > 0
    if not removed_keys and not need_db_update and not legacy_dirs and not legacy_files:
        return {
            "removed_keys": [],
            "removed_paths": [],
            "dropped_negative_table": False,
            "updated_sessions": 0,
            "backup_dir": None,
            "skipped": True,
        }

    backup_targets: list[str] = []
    if removed_keys and os.path.isfile(cfg_path):
        backup_targets.append(cfg_path)
    if need_db_update and os.path.isfile(db_path):
        backup_targets.append(db_path)

    backup_dir: str | None = None
    if backup_targets:
        from tools.migrations.runner import create_migration_backup

        backup_dir = create_migration_backup(
            root,
            "009_remove_hunter_onnx_vlm",
            backup_targets,
        )

    if removed_keys and cfg_data is not None:
        cfg_data.pop("taste", None)
        budget = cfg_data.get("budget")
        if isinstance(budget, dict):
            budget.pop("max_keep_per_run", None)
            if not budget:
                cfg_data.pop("budget", None)
        tmp_path = cfg_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(cfg_data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_path, cfg_path)

    dropped_neg = False
    updated_sessions = 0
    if need_db_update and os.path.isfile(db_path):
        conn = sqlite3.connect(db_path, timeout=15.0)
        try:
            if has_neg_table:
                conn.execute("DROP TABLE IF EXISTS taste_negative_samples")
                dropped_neg = True
            if outdated_sessions > 0:
                rows = conn.execute("SELECT id, policy_json FROM hunt_sessions").fetchall()
                for sid, p_raw in rows:
                    try:
                        pol = json.loads(p_raw or "{}")
                        if not isinstance(pol, dict):
                            continue
                        rc = pol.get("run_constraints")
                        if not isinstance(rc, dict):
                            rc = {}
                            pol["run_constraints"] = rc
                        if rc.get("target_keep_count") != 30:
                            rc["target_keep_count"] = 30
                            conn.execute(
                                "UPDATE hunt_sessions SET policy_json = ? WHERE id = ?",
                                (json.dumps(pol, ensure_ascii=False), sid),
                            )
                            updated_sessions += 1
                    except Exception:
                        continue
            conn.commit()
        finally:
            conn.close()

    removed_paths: list[str] = []
    for d in legacy_dirs:
        try:
            shutil.rmtree(d, ignore_errors=True)
            if not os.path.exists(d):
                removed_paths.append(os.path.relpath(d, root).replace("\\", "/"))
        except OSError:
            pass
    for fp in legacy_files:
        try:
            os.remove(fp)
            removed_paths.append(os.path.relpath(fp, root).replace("\\", "/"))
        except OSError:
            pass

    if progress_cb:
        progress_cb(
            f"已清理捕猎模式 ONNX/VLM 废弃配置 {len(removed_keys)} 项、"
            f"本地残留目录/文件 {len(removed_paths)} 个，修正会话待审池上限 {updated_sessions} 条。"
        )

    return {
        "removed_keys": removed_keys,
        "removed_paths": removed_paths,
        "dropped_negative_table": dropped_neg,
        "updated_sessions": updated_sessions,
        "backup_dir": backup_dir,
        "skipped": False,
    }
