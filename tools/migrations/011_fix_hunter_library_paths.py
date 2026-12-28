"""
迁移 011：将捕猎图集 (plugins/hunter/data/hunter.db) 中指向软件默认捕猎图库目录的旧绝对路径
归一化为相对路径 ``plugins/hunter/data/library``，避免移动或重命名 PhanesDB 软件目录后
历史作品因指向旧盘符/旧目录而全部 404 加载失败。

修复内容：
1. 扫描 creators.library_root、works.cover_library_root、media_files.library_root；
2. 仅将末尾匹配 ``plugins/hunter/data/library``（不区分正反斜杠与大小写）且尚未归一化的路径
   更新为标准相对路径 ``plugins/hunter/data/library``（不触碰用户自定义外部目录）；
3. 修改前通过 create_migration_backup() 自动备份 hunter.db，严格幂等。
"""

from __future__ import annotations

import os
import re
import sqlite3
from typing import Any, Callable

CANONICAL_HUNTER_LIBRARY_ROOT = "plugins/hunter/data/library"
_HUNTER_LIB_TAIL_RE = re.compile(
    r"(?:^|[\\/])plugins[\\/]hunter[\\/]data[\\/]library[\\/]*$",
    re.IGNORECASE,
)


def _needs_normalize(val: str | None) -> bool:
    s = str(val or "").strip()
    if not s or s == CANONICAL_HUNTER_LIBRARY_ROOT:
        return False
    return bool(_HUNTER_LIB_TAIL_RE.search(s))


def _count_stale_rows(conn: sqlite3.Connection) -> dict[str, int]:
    creators = sum(
        1
        for (v,) in conn.execute("SELECT library_root FROM creators").fetchall()
        if _needs_normalize(v)
    )
    works = sum(
        1
        for (v,) in conn.execute("SELECT cover_library_root FROM works").fetchall()
        if _needs_normalize(v)
    )
    media = sum(
        1
        for (v,) in conn.execute("SELECT library_root FROM media_files").fetchall()
        if _needs_normalize(v)
    )
    return {"creators": creators, "works": works, "media_files": media}


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    db_path = os.path.join(root, "plugins", "hunter", "data", "hunter.db")
    if not os.path.isfile(db_path):
        return {
            "updated_creators": 0,
            "updated_works": 0,
            "updated_media_files": 0,
            "skipped": True,
        }

    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        stale = _count_stale_rows(conn)
    finally:
        conn.close()

    total_stale = stale["creators"] + stale["works"] + stale["media_files"]
    if total_stale == 0:
        return {
            "updated_creators": 0,
            "updated_works": 0,
            "updated_media_files": 0,
            "skipped": True,
        }

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(root, "011_fix_hunter_library_paths", [db_path])
    if progress_cb:
        progress_cb(
            f"已备份 hunter.db 至 {backup_dir}，开始归一化 {total_stale} 条捕猎图库路径..."
        )

    wconn = sqlite3.connect(db_path, timeout=15.0)
    upd_creators = 0
    upd_works = 0
    upd_media = 0
    try:
        wconn.execute("BEGIN IMMEDIATE;")
        try:
            for row_id, val in wconn.execute("SELECT id, library_root FROM creators").fetchall():
                if _needs_normalize(val):
                    wconn.execute(
                        "UPDATE creators SET library_root = ? WHERE id = ?",
                        (CANONICAL_HUNTER_LIBRARY_ROOT, int(row_id)),
                    )
                    upd_creators += 1

            for row_id, val in wconn.execute("SELECT id, cover_library_root FROM works").fetchall():
                if _needs_normalize(val):
                    wconn.execute(
                        "UPDATE works SET cover_library_root = ? WHERE id = ?",
                        (CANONICAL_HUNTER_LIBRARY_ROOT, int(row_id)),
                    )
                    upd_works += 1

            for row_id, val in wconn.execute("SELECT id, library_root FROM media_files").fetchall():
                if _needs_normalize(val):
                    wconn.execute(
                        "UPDATE media_files SET library_root = ? WHERE id = ?",
                        (CANONICAL_HUNTER_LIBRARY_ROOT, int(row_id)),
                    )
                    upd_media += 1

            wconn.commit()
        except Exception:
            wconn.rollback()
            raise
    finally:
        wconn.close()

    return {
        "updated_creators": upd_creators,
        "updated_works": upd_works,
        "updated_media_files": upd_media,
        "backup_dir": backup_dir,
        "skipped": False,
    }
