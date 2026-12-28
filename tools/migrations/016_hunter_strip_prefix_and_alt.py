"""
迁移 016：清理哈基米主库 (plugins/hunter/data/hunter.db) 中的历史「捕猎图集 · 」前缀，
以及重复/冗余的 works.content_text 与 media_files.alt_text 字段。

处理范围：
1. 剥离 `creators.display_name` 与 `works.author_name`（`source = 'hunter'`）中的
   `捕猎图集 · ` / `捕猎图集·` 前缀（剥离后为空时按 `handle` 提取站点名大写兜底）；
2. 清空 `hunter.db` 中 `works.content_text` 与 `media_files.alt_text`（仅限 `source = 'hunter'`，
   不影响其他插件分库及通用表结构）；
3. 对所有受影响作品调用 `MediaDatabase._sync_work_fts()` 同步刷新 `works_fts` 与 `works_fts_short`；
4. 若存在冷启动快照 `data/bootstrap_snapshot.json`，顺带移除以便下次启动重建最新创作者名称。

安全原则：
- 修改 `hunter.db` 前通过 `create_migration_backup()` 自动备份（纳入 7 天健康运行清理机制）；
- 严格幂等：若库中无历史残留则零写盘、不生成冗余备份。
"""

from __future__ import annotations

import os
import re
import sqlite3
from typing import Any, Callable

_PREFIX_RE = re.compile(r"^捕猎图集\s*[·・•\-—]?\s*")


def _strip_hunter_prefix(raw_name: str, fallback_handle: str = "") -> str | None:
    """若 raw_name 含「捕猎图集」前缀则返回清洗后名称，否则返回 None。"""
    text = str(raw_name or "")
    if not _PREFIX_RE.match(text):
        return None
    cleaned = _PREFIX_RE.sub("", text).strip()
    if cleaned:
        return cleaned
    handle = str(fallback_handle or "").strip()
    if handle.lower().startswith("hunter_"):
        site = handle[len("hunter_") :].strip()
        if site:
            return site.upper()
    return handle


def _inspect_hunter_db(
    db_path: str,
) -> tuple[list[tuple[int, str]], list[tuple[int, str]], list[int], list[int], int]:
    """
    只读扫描 hunter.db，返回：
    (creator_updates, work_author_updates, content_work_ids, alt_work_ids, alt_media_count)
    """
    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(r["name"])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        if not {"creators", "works", "media_files"}.issubset(tables):
            return [], [], [], [], 0

        creator_updates: list[tuple[int, str]] = []
        for row in conn.execute(
            "SELECT id, handle, display_name FROM creators WHERE source = 'hunter'"
        ).fetchall():
            new_disp = _strip_hunter_prefix(row["display_name"], row["handle"])
            if new_disp is not None and new_disp != str(row["display_name"] or ""):
                creator_updates.append((int(row["id"]), new_disp))

        work_author_updates: list[tuple[int, str]] = []
        for row in conn.execute(
            "SELECT id, author_handle, author_name FROM works WHERE source = 'hunter' AND author_name LIKE '捕猎图集%'"
        ).fetchall():
            new_author = _strip_hunter_prefix(row["author_name"], row["author_handle"])
            if new_author is not None and new_author != str(row["author_name"] or ""):
                work_author_updates.append((int(row["id"]), new_author))

        content_work_ids = [
            int(r["id"])
            for r in conn.execute(
                "SELECT id FROM works WHERE source = 'hunter' AND content_text != ''"
            ).fetchall()
        ]

        alt_rows = conn.execute(
            """
            SELECT mf.work_id
            FROM media_files mf
            JOIN works w ON w.id = mf.work_id
            WHERE w.source = 'hunter' AND mf.alt_text != ''
            """
        ).fetchall()
        alt_media_count = len(alt_rows)
        alt_work_ids = sorted({int(r["work_id"]) for r in alt_rows})

        return creator_updates, work_author_updates, content_work_ids, alt_work_ids, alt_media_count
    finally:
        conn.close()


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    db_path = os.path.join(root, "plugins", "hunter", "data", "hunter.db")
    if not os.path.isfile(db_path):
        return {
            "updated_creators": 0,
            "updated_work_authors": 0,
            "cleared_content_works": 0,
            "cleared_alt_medias": 0,
            "resynced_fts_works": 0,
            "removed_snapshot": False,
            "backup_dir": None,
            "skipped": True,
        }

    (
        creator_updates,
        work_author_updates,
        content_work_ids,
        alt_work_ids,
        alt_media_count,
    ) = _inspect_hunter_db(db_path)

    if not creator_updates and not work_author_updates and not content_work_ids and alt_media_count == 0:
        return {
            "updated_creators": 0,
            "updated_work_authors": 0,
            "cleared_content_works": 0,
            "cleared_alt_medias": 0,
            "resynced_fts_works": 0,
            "removed_snapshot": False,
            "backup_dir": None,
            "skipped": True,
        }

    from tools.migrations.runner import create_migration_backup

    backup_targets = [db_path]
    for sidecar in (f"{db_path}-wal", f"{db_path}-shm"):
        if os.path.isfile(sidecar):
            backup_targets.append(sidecar)
    backup_dir = create_migration_backup(root, "016_hunter_strip_prefix_and_alt", backup_targets)
    if progress_cb:
        progress_cb(
            f"已备份 hunter.db 至 {backup_dir}，开始清理前缀（{len(creator_updates)} 创作者）、"
            f"正文（{len(content_work_ids)} 作品）与 Alt 描述（{alt_media_count} 媒体）..."
        )

    from core.db import MediaDatabase

    db = MediaDatabase(db_path)
    touched_work_ids: set[int] = set(content_work_ids) | set(alt_work_ids)
    try:
        with db._write_lock:
            wconn = db._get_conn()
            wconn.execute("BEGIN IMMEDIATE;")
            try:
                for cid, new_disp in creator_updates:
                    wconn.execute(
                        "UPDATE creators SET display_name = ? WHERE id = ?",
                        (new_disp, cid),
                    )
                    for wrow in wconn.execute(
                        "SELECT id FROM works WHERE source = 'hunter' AND creator_id = ?",
                        (cid,),
                    ).fetchall():
                        touched_work_ids.add(int(wrow["id"]))

                for wid, new_author in work_author_updates:
                    wconn.execute(
                        "UPDATE works SET author_name = ? WHERE id = ?",
                        (new_author, wid),
                    )
                    touched_work_ids.add(wid)

                if content_work_ids:
                    wconn.execute(
                        "UPDATE works SET content_text = '' WHERE source = 'hunter' AND content_text != ''"
                    )

                if alt_media_count > 0:
                    wconn.execute(
                        """
                        UPDATE media_files
                        SET alt_text = ''
                        WHERE alt_text != ''
                          AND work_id IN (SELECT id FROM works WHERE source = 'hunter')
                        """
                    )

                for wid in sorted(touched_work_ids):
                    db._sync_work_fts(wconn, wid)

                wconn.commit()
            except Exception:
                wconn.rollback()
                raise
    finally:
        db.close_all()

    removed_snapshot = False
    snapshot_path = os.path.join(root, "data", "bootstrap_snapshot.json")
    if os.path.isfile(snapshot_path):
        try:
            os.remove(snapshot_path)
            removed_snapshot = True
        except OSError:
            pass

    if progress_cb:
        progress_cb(
            f"hunter.db 清理完成：更新创作者名 {len(creator_updates)} 条，清空正文 {len(content_work_ids)} 条，"
            f"清空 Alt 描述 {alt_media_count} 条，同步 FTS {len(touched_work_ids)} 条。"
        )

    return {
        "updated_creators": len(creator_updates),
        "updated_work_authors": len(work_author_updates),
        "cleared_content_works": len(content_work_ids),
        "cleared_alt_medias": alt_media_count,
        "resynced_fts_works": len(touched_work_ids),
        "removed_snapshot": removed_snapshot,
        "backup_dir": backup_dir,
        "skipped": False,
    }
