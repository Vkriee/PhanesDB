"""
迁移 021：数据库彻底改为纯相对路径存储（移除 library_root / cover_library_root 三列），
并创建根目录 `PhanesDBDB/`，将旧版哈基米默认图库 `plugins/hunter/data/library` 安全迁入 `PhanesDBDB/hunter`。

处理范围：
1. 扫描所有插件业务 SQLite 库（含 `creators` / `works` / `media_files` 表）：
   - 备份受影响分库至 `data/migration_backups/`（7 天健康运行后自动清理）；
   - 通过 `ALTER TABLE ... DROP COLUMN` 移除 `creators.library_root`、`works.cover_library_root`、
     `media_files.library_root` 三列，并将 `PRAGMA user_version` 升级至 `7`；
2. 若检测到旧默认目录 `plugins/hunter/data/library` 非空，且 `plugins/hunter/config.json` 未配置自定义
   `paths.library_path`，则将其中的子目录与文件安全迁移至 `PhanesDBDB/hunter/`（不覆盖同名目标文件）；
3. 严格幂等：无待迁移库与旧目录时直接跳过，不产生多余备份。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from typing import Any, Callable

TARGET_SCHEMA_VERSION = 7


def _inspect_db_pending(db_path: str) -> tuple[bool, list[tuple[str, str]], int]:
    """检查分库是否含待删的 library_root 列或版本低于 7。"""
    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if not {"creators", "works", "media_files"}.issubset(tables):
            return False, [], 0

        to_drop: list[tuple[str, str]] = []
        for table, col in (
            ("creators", "library_root"),
            ("works", "cover_library_root"),
            ("media_files", "library_root"),
        ):
            cols = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if col in cols:
                to_drop.append((table, col))

        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        needs = bool(to_drop) or cur_ver < TARGET_SCHEMA_VERSION
        return needs, to_drop, cur_ver
    finally:
        conn.close()


def _hunter_uses_default_library(root: str) -> bool:
    cfg_path = os.path.join(root, "plugins", "hunter", "config.json")
    if not os.path.isfile(cfg_path):
        return True
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return True
        raw = str((data.get("paths") or {}).get("library_path") or "").strip()
        return not raw
    except Exception:
        return True


def _merge_move_dir_contents(src_dir: str, dst_dir: str) -> int:
    """将 src_dir 内文件/子目录逐项安全合并移入 dst_dir，避免覆盖已有同名文件。"""
    os.makedirs(dst_dir, exist_ok=True)
    moved = 0
    for cur_root, dirs, files in os.walk(src_dir):
        rel_root = os.path.relpath(cur_root, src_dir)
        target_root = dst_dir if rel_root == "." else os.path.join(dst_dir, rel_root)
        os.makedirs(target_root, exist_ok=True)
        for fname in files:
            src_f = os.path.join(cur_root, fname)
            dst_f = os.path.join(target_root, fname)
            if os.path.exists(dst_f):
                continue
            shutil.move(src_f, dst_f)
            moved += 1
    # 自底向上清理已搬空的旧目录
    for cur_root, _, _ in os.walk(src_dir, topdown=False):
        try:
            if not os.listdir(cur_root):
                os.rmdir(cur_root)
        except OSError:
            pass
    return moved


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    plugins_dir = os.path.join(root, "plugins")

    pending_dbs: list[tuple[str, list[tuple[str, str]], int]] = []
    if os.path.isdir(plugins_dir):
        for entry in sorted(os.listdir(plugins_dir)):
            data_dir = os.path.join(plugins_dir, entry, "data")
            if not os.path.isdir(data_dir):
                continue
            for fname in sorted(os.listdir(data_dir)):
                if not fname.lower().endswith(".db"):
                    continue
                db_path = os.path.join(data_dir, fname)
                if not os.path.isfile(db_path):
                    continue
                try:
                    needs, to_drop, cur_ver = _inspect_db_pending(db_path)
                except sqlite3.Error:
                    continue
                if needs:
                    pending_dbs.append((db_path, to_drop, cur_ver))

    legacy_hunter_dir = os.path.join(root, "plugins", "hunter", "data", "library")
    new_hunter_dir = os.path.join(root, "PhanesDBDB", "hunter")
    should_move_hunter = (
        os.path.isdir(legacy_hunter_dir)
        and bool(os.listdir(legacy_hunter_dir))
        and _hunter_uses_default_library(root)
    )

    if not pending_dbs and not should_move_hunter:
        return {
            "migrated_dbs": [],
            "moved_hunter_items": 0,
            "backup_dir": None,
            "skipped": True,
        }

    backup_dir: str | None = None
    if pending_dbs:
        from tools.migrations.runner import create_migration_backup

        backup_dir = create_migration_backup(
            root,
            "021_relative_media_paths_and_default_dir",
            [p for p, _, _ in pending_dbs],
        )

    migrated_rel: list[str] = []
    for db_path, to_drop, cur_ver in pending_dbs:
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for table, col in to_drop:
                    conn.execute(f"ALTER TABLE {table} DROP COLUMN {col}")
                if cur_ver < TARGET_SCHEMA_VERSION:
                    conn.execute(f"PRAGMA user_version = {TARGET_SCHEMA_VERSION}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()
        migrated_rel.append(os.path.relpath(db_path, root).replace("\\", "/"))

    os.makedirs(os.path.join(root, "PhanesDBDB"), exist_ok=True)
    moved_hunter = 0
    if should_move_hunter:
        moved_hunter = _merge_move_dir_contents(legacy_hunter_dir, new_hunter_dir)

    if progress_cb:
        parts: list[str] = []
        if migrated_rel:
            parts.append(f"已升级 {len(migrated_rel)} 份分库为纯相对路径存储 (v{TARGET_SCHEMA_VERSION})")
        if moved_hunter > 0:
            parts.append(f"已将 {moved_hunter} 个哈基米默认库文件迁至 PhanesDBDB/hunter")
        if parts:
            progress_cb("；".join(parts) + "。")

    return {
        "migrated_dbs": migrated_rel,
        "moved_hunter_items": moved_hunter,
        "backup_dir": backup_dir,
        "skipped": False,
    }
