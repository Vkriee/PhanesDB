"""单文件 WAL SQLite BLOB 缩略图/头像缓存容器 (core/thumbs/blob_cache.py)。"""

from __future__ import annotations

import os
import sqlite3
import threading
import time


_CACHE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cache_entries (
    cache_key        TEXT PRIMARY KEY,
    kind             TEXT NOT NULL,
    data             BLOB NOT NULL,
    size_bytes       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL,
    last_accessed_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_cache_entries_kind ON cache_entries(kind);
CREATE INDEX IF NOT EXISTS idx_cache_kind_accessed ON cache_entries(kind, last_accessed_at ASC);
CREATE INDEX IF NOT EXISTS idx_cache_kind_size ON cache_entries(kind, size_bytes);
"""


class _SqliteBlobCache:
    """线程本地只读连接 + 序列化写锁的 WAL SQLite 单文件缓存容器。"""

    def __init__(self, db_path: str, *, max_thumb_bytes: int = 0):
        self.db_path = os.path.abspath(db_path)
        self.max_thumb_bytes = max(0, int(max_thumb_bytes))
        self._tls = threading.local()
        self._write_lock = threading.RLock()
        self._all_conns: list[sqlite3.Connection] = []
        self._conns_lock = threading.Lock()
        self._initialized = False
        self._writes_since_evict = 0

    def _connect(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA cache_size = -32000")
        try:
            conn.execute("PRAGMA mmap_size = 67108864")
        except sqlite3.OperationalError:
            pass
        if not self._initialized:
            with self._write_lock:
                if not self._initialized:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS cache_entries (
                            cache_key        TEXT PRIMARY KEY,
                            kind             TEXT NOT NULL,
                            data             BLOB NOT NULL,
                            size_bytes       INTEGER NOT NULL,
                            updated_at       INTEGER NOT NULL,
                            last_accessed_at INTEGER NOT NULL DEFAULT 0
                        )
                        """
                    )
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(cache_entries)").fetchall()}
                    if "last_accessed_at" not in cols:
                        conn.execute(
                            "ALTER TABLE cache_entries ADD COLUMN last_accessed_at INTEGER NOT NULL DEFAULT 0"
                        )
                        conn.execute(
                            "UPDATE cache_entries SET last_accessed_at = updated_at WHERE last_accessed_at = 0"
                        )
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_cache_entries_kind ON cache_entries(kind)")
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_cache_kind_accessed ON cache_entries(kind, last_accessed_at ASC)"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_cache_kind_size ON cache_entries(kind, size_bytes)"
                    )
                    conn.commit()
                    self._initialized = True
        with self._conns_lock:
            self._all_conns.append(conn)
        return conn

    def _get_conn(self) -> sqlite3.Connection:
        conn = getattr(self._tls, "conn", None)
        if conn is None:
            conn = self._connect()
            self._tls.conn = conn
        return conn

    def get(self, cache_key: str) -> bytes | None:
        conn = self._get_conn()
        row = conn.execute(
            "SELECT data, last_accessed_at FROM cache_entries WHERE cache_key = ?", (cache_key,)
        ).fetchone()
        if row is None or not row[0]:
            return None
        now_ts = int(time.time())
        last_acc = int(row[1] or 0)
        # 节流刷新 LRU 访问时间（超过 1 小时且写锁空闲时才落盘，避免读放大与阻塞）
        if now_ts - last_acc >= 3600 and self._write_lock.acquire(blocking=False):
            try:
                conn.execute(
                    "UPDATE cache_entries SET last_accessed_at = ? WHERE cache_key = ?",
                    (now_ts, cache_key),
                )
                conn.commit()
            except sqlite3.OperationalError:
                pass
            finally:
                self._write_lock.release()
        return bytes(row[0])

    def put(self, cache_key: str, kind: str, data: bytes) -> None:
        if not data:
            return
        now_ts = int(time.time())
        with self._write_lock:
            conn = self._get_conn()
            conn.execute(
                "INSERT OR REPLACE INTO cache_entries(cache_key, kind, data, size_bytes, updated_at, last_accessed_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (cache_key, kind, sqlite3.Binary(data), len(data), now_ts, now_ts),
            )
            conn.commit()
            if kind == "thumb" and self.max_thumb_bytes > 0:
                self._writes_since_evict += 1
                if self._writes_since_evict >= 100:
                    self._writes_since_evict = 0
                    self.enforce_max_size(self.max_thumb_bytes, kind="thumb")

    def enforce_max_size(self, max_bytes: int, kind: str = "thumb") -> dict[str, int]:
        """当指定类型缓存体积超过上限时，按 LRU（最久未访问）淘汰至 85% 水位并增量回收空间。"""
        limit = max(0, int(max_bytes))
        if limit <= 0:
            return {"evicted": 0, "freed_bytes": 0}
        with self._write_lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) FROM cache_entries WHERE kind = ?",
                (kind,),
            ).fetchone()
            total_bytes = int(row[0] if row else 0)
            if total_bytes <= limit:
                return {"evicted": 0, "freed_bytes": 0}

            target_bytes = int(limit * 0.85)
            need_free = total_bytes - target_bytes
            cur = conn.execute(
                "SELECT cache_key, size_bytes FROM cache_entries "
                "WHERE kind = ? ORDER BY last_accessed_at ASC, updated_at ASC",
                (kind,),
            )
            to_delete: list[tuple[str]] = []
            freed = 0
            while freed < need_free:
                batch = cur.fetchmany(256)
                if not batch:
                    break
                for key, sz in batch:
                    to_delete.append((key,))
                    freed += int(sz or 0)
                    if freed >= need_free:
                        break
            if to_delete:
                conn.executemany("DELETE FROM cache_entries WHERE cache_key = ?", to_delete)
                conn.commit()
                try:
                    conn.execute("PRAGMA incremental_vacuum(200)")
                except sqlite3.OperationalError:
                    pass
            return {"evicted": len(to_delete), "freed_bytes": freed}

    def stats(self) -> dict[str, int]:
        row = self._get_conn().execute(
            "SELECT COUNT(*), COALESCE(SUM(size_bytes), 0) FROM cache_entries"
        ).fetchone()
        cnt = int(row[0] if row else 0)
        total = int(row[1] if row else 0)
        db_file_size = os.path.getsize(self.db_path) if os.path.isfile(self.db_path) else 0
        return {"count": cnt, "payload_bytes": total, "db_file_bytes": db_file_size}

    def clear_kind(self, kind: str = "thumb") -> dict[str, int]:
        with self._write_lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(size_bytes), 0) FROM cache_entries WHERE kind = ?",
                (kind,),
            ).fetchone()
            removed = int(row[0] if row else 0)
            freed = int(row[1] if row else 0)
            conn.execute("DELETE FROM cache_entries WHERE kind = ?", (kind,))
            conn.commit()
            try:
                conn.execute("PRAGMA incremental_vacuum")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass
            return {"removed": removed, "freed_bytes": freed}

    def close(self) -> None:
        with self._conns_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        if hasattr(self._tls, "conn"):
            self._tls.conn = None
