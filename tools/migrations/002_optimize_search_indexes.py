"""
迁移 002：为各插件独立媒体数据库补建检索性能索引（idx_media_alt_nonempty 与 1~2 字短词索引表 works_fts_short），
将 Schema 版本升级至 4 并执行 PRAGMA optimize，彻底消除冷启动检索时的全表 LIKE 扫描。
"""

from __future__ import annotations

import os
import re
import sqlite3
from typing import Any, Callable

TARGET_SCHEMA_VERSION = 4
_SHORT_RUN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _build_short_fts_grams(*texts: str) -> str:
    grams: set[str] = set()
    for raw in texts:
        if not raw:
            continue
        low = str(raw).lower()
        for seg in _SHORT_RUN_RE.findall(low):
            n = len(seg)
            if n == 0:
                continue
            for ch in seg:
                grams.add(ch)
            if n >= 2:
                for i in range(n - 1):
                    grams.add(seg[i : i + 2])
    return " ".join(grams)


def _discover_media_dbs(project_root: str) -> list[str]:
    root = os.path.abspath(project_root)
    dbs: list[str] = []
    plugins_dir = os.path.join(root, "plugins")
    if os.path.isdir(plugins_dir):
        for name in sorted(os.listdir(plugins_dir)):
            data_dir = os.path.join(plugins_dir, name, "data")
            if not os.path.isdir(data_dir):
                continue
            for fn in sorted(os.listdir(data_dir)):
                if fn.lower().endswith(".db"):
                    dbs.append(os.path.join(data_dir, fn))
    legacy_db = os.path.join(root, "data", "mediahub.db")
    if os.path.isfile(legacy_db):
        dbs.append(legacy_db)
    return dbs


def _migrate_single_db(
    db_path: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    label = os.path.basename(db_path)
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA cache_size = -64000;")
        conn.execute("PRAGMA mmap_size = 268435456;")

        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
        }
        if "works" not in tables or "works_fts" not in tables:
            return {"db": label, "skipped": True, "indexed": 0}

        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_alt_nonempty ON media_files(work_id, alt_text) WHERE alt_text != ''"
        )
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS works_fts_short USING fts5(
                grams,
                tokenize='unicode61',
                detail=none
            )
            """
        )

        fts_total = int(conn.execute("SELECT COUNT(*) FROM works_fts").fetchone()[0] or 0)
        short_total = int(conn.execute("SELECT COUNT(*) FROM works_fts_short").fetchone()[0] or 0)
        need_rebuild = cur_ver < TARGET_SCHEMA_VERSION or (fts_total > 0 and short_total == 0)

        indexed = 0
        if need_rebuild:
            if progress_cb:
                progress_cb(f"[{label}] 正在为 {fts_total} 条作品建立 1~2 字短词索引 (works_fts_short) ...")
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute("DELETE FROM works_fts_short")
                cur = conn.execute(
                    "SELECT rowid, work_id_str, title, content_text, tags_text, alt_text FROM works_fts"
                )
                batch: list[tuple[int, str]] = []
                processed = 0
                while True:
                    rows = cur.fetchmany(1000)
                    if not rows:
                        break
                    for r in rows:
                        processed += 1
                        grams = _build_short_fts_grams(r[1], r[2], r[3], r[4], r[5])
                        if grams:
                            batch.append((int(r[0]), grams))
                    if batch:
                        conn.executemany(
                            "INSERT INTO works_fts_short(rowid, grams) VALUES (?, ?)",
                            batch,
                        )
                        indexed += len(batch)
                        batch.clear()
                    if progress_cb and fts_total > 0 and (processed % 5000 == 0 or processed == fts_total):
                        pct = int(round(processed * 100 / fts_total))
                        progress_cb(f"[{label}] 短词索引构建进度: {processed}/{fts_total} ({pct}%)")
                conn.execute(f"PRAGMA user_version = {TARGET_SCHEMA_VERSION}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        else:
            conn.commit()

        conn.execute("INSERT INTO works_fts(works_fts) VALUES('optimize');")
        conn.execute("INSERT INTO works_fts_short(works_fts_short) VALUES('optimize');")
        conn.execute("PRAGMA optimize;")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        return {"db": label, "skipped": not need_rebuild, "indexed": indexed}
    finally:
        conn.close()


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    dbs = _discover_media_dbs(project_root)
    if not dbs:
        if progress_cb:
            progress_cb("未检测到插件媒体数据库，跳过检索索引升级。")
        return {"databases": [], "total_indexed": 0}

    results: list[dict[str, Any]] = []
    total_indexed = 0
    for db_path in dbs:
        res = _migrate_single_db(db_path, progress_cb=progress_cb)
        results.append(res)
        total_indexed += int(res.get("indexed") or 0)
    return {"databases": results, "total_indexed": total_indexed}
