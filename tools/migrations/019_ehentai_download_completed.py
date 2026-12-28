"""
迁移 019：为 EHentai 独立库 (plugins/ehentai/data/ehentai.db) 存量图集回填 `download_completed` 完成态标记。

处理范围：
- 扫描 `works` 表中 `source = 'ehentai'` 且 `extra_metadata_json` 尚未包含布尔键 `download_completed` 的记录；
- 结合 `media_files` 实际页数与 `extra_metadata_json.total_pages`：
  - 当 `total_pages > 0` 且实际页数 `>= total_pages` 时回填 `download_completed = true`；
  - 其余回填 `download_completed = false`；
- 写入前严格调用 `create_migration_backup()` 备份 `ehentai.db` 至 `data/migration_backups/`；
- 严格幂等：无待更新记录时直接跳过，不产生多余备份。
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any, Callable


def _collect_pending_updates(db_path: str) -> list[tuple[int, str, bool]]:
    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "works" not in tables or "media_files" not in tables:
            return []

        rows = conn.execute(
            """
            SELECT w.id, w.extra_metadata_json, COUNT(mf.id) AS actual_pages
            FROM works w
            LEFT JOIN media_files mf ON mf.work_id = w.id
            WHERE w.source = 'ehentai'
            GROUP BY w.id
            """
        ).fetchall()

        pending: list[tuple[int, str, bool]] = []
        for r in rows:
            try:
                ex_meta = json.loads(r["extra_metadata_json"] or "{}")
                if not isinstance(ex_meta, dict):
                    ex_meta = {}
            except Exception:
                ex_meta = {}

            if isinstance(ex_meta.get("download_completed"), bool):
                continue

            total_pages = int(ex_meta.get("total_pages") or 0)
            actual_pages = int(r["actual_pages"] or 0)
            is_completed = total_pages > 0 and actual_pages >= total_pages
            ex_meta["download_completed"] = is_completed
            pending.append((int(r["id"]), json.dumps(ex_meta, ensure_ascii=False), is_completed))
        return pending
    finally:
        conn.close()


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    db_path = os.path.join(root, "plugins", "ehentai", "data", "ehentai.db")
    if not os.path.isfile(db_path):
        return {
            "updated": 0,
            "completed": 0,
            "incomplete": 0,
            "backup_dir": None,
            "skipped": True,
        }

    pending = _collect_pending_updates(db_path)
    if not pending:
        return {
            "updated": 0,
            "completed": 0,
            "incomplete": 0,
            "backup_dir": None,
            "skipped": True,
        }

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(
        root,
        "019_ehentai_download_completed",
        [db_path],
    )

    completed_cnt = 0
    incomplete_cnt = 0
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            for wid, meta_json, is_completed in pending:
                conn.execute(
                    "UPDATE works SET extra_metadata_json = ? WHERE id = ?",
                    (meta_json, wid),
                )
                if is_completed:
                    completed_cnt += 1
                else:
                    incomplete_cnt += 1
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()

    if progress_cb:
        progress_cb(
            f"已为 {len(pending)} 本 EHentai 图集回填完成态（已完成 {completed_cnt} / 未完成 {incomplete_cnt}）。"
        )

    return {
        "updated": len(pending),
        "completed": completed_cnt,
        "incomplete": incomplete_cnt,
        "backup_dir": backup_dir,
        "skipped": False,
    }
