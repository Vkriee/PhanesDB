from __future__ import annotations
from collections import OrderedDict
import json, os, sqlite3, threading, time
from typing import Any
from ..tag_dict import default_tag_dict
from .capabilities import DEFAULT_SOURCE_CAPABILITIES, SourceCapabilities, load_manifest_capabilities
from .helpers import CURRENT_SCHEMA_VERSION, build_short_fts_grams
from .rating_filter import resolve_effective_allowed_ratings
from .schema_sql import SCHEMA_SQL


class _WriteTrackingRLock:
    """包装 threading.RLock，在最外层退出写锁时触发轻量统计缓存失效。"""

    __slots__ = ("_lock", "_depth", "_on_release")

    def __init__(self, on_release: Any) -> None:
        self._lock = threading.RLock()
        self._depth = threading.local()
        self._on_release = on_release

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        ok = self._lock.acquire(blocking, timeout) if timeout != -1 else self._lock.acquire(blocking)
        if ok:
            self._depth.n = getattr(self._depth, "n", 0) + 1
        return ok

    def release(self) -> None:
        depth = getattr(self._depth, "n", 0) - 1
        if depth <= 0:
            self._depth.n = 0
            try:
                self._on_release()
            finally:
                self._lock.release()
        else:
            self._depth.n = depth
            self._lock.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.release()


class _MediaDatabaseBase:
    """线程安全的 SQLite 3 (WAL) + FTS5 无损媒体元数据库。"""

    def __init__(
        self,
        db_path: str,
        *,
        library_root: str = "",
        capabilities: SourceCapabilities | None = None,
    ):
        self.db_path = os.path.abspath(db_path)
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._summary_cache_lock = threading.Lock()
        self._summary_cache: dict[str | None, dict[str, Any]] = {}
        self._summary_cache_epoch: int = 0
        self._conns_lock = threading.Lock()
        self._write_lock = _WriteTrackingRLock(self._invalidate_summary_cache)
        self._media_cache_lock = threading.Lock()
        self._media_path_cache: OrderedDict[tuple[int, int], dict[str, Any]] = OrderedDict()
        self._library_root: str = os.path.abspath(library_root) if str(library_root or "").strip() else ""
        self._capabilities: SourceCapabilities | None = capabilities
        self._ai_tag_thresholds: dict[str, float] | None = None
        self._allowed_ratings: frozenset[str] | None = None
        self._local = threading.local()
        self._all_conns: set[sqlite3.Connection] = set()
        self._init_schema()

    def _invalidate_summary_cache(self) -> None:
        with self._summary_cache_lock:
            self._summary_cache_epoch += 1
            self._summary_cache.clear()

    def set_capabilities(self, capabilities: SourceCapabilities | None) -> None:
        self._capabilities = capabilities

    def get_capabilities(self, source: str | None = None) -> SourceCapabilities:
        if self._capabilities is not None:
            return self._capabilities
        if source:
            return load_manifest_capabilities(source)
        return DEFAULT_SOURCE_CAPABILITIES

    def get_library_root(self) -> str:
        return self._library_root

    def get_allowed_ratings(self) -> frozenset[str] | None:
        return self._allowed_ratings

    def set_allowed_ratings(self, allowed: frozenset[str] | None) -> bool:
        target = None if allowed is None else resolve_effective_allowed_ratings(False, allowed)
        if target == self._allowed_ratings:
            return False
        self._allowed_ratings = target
        self._invalidate_summary_cache()
        with self._media_cache_lock:
            self._media_path_cache.clear()
        return True

    def set_library_root(self, library_root: str | None) -> bool:
        new_root = os.path.abspath(library_root) if str(library_root or "").strip() else ""
        old_root = self._library_root
        if os.path.normcase(old_root) == os.path.normcase(new_root):
            self._library_root = new_root
            return False
        self._library_root = new_root
        with self._media_cache_lock:
            self._media_path_cache.clear()
        return True

    def _join_library_path(self, rel_path: str) -> str:
        clean_rel = str(rel_path or "").replace("\\", "/").lstrip("/")
        if not clean_rel:
            return ""
        if os.path.isabs(clean_rel):
            return clean_rel
        root = self._library_root
        return os.path.join(root, clean_rel.replace("/", os.sep)) if root else clean_rel

    def _get_conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None or getattr(self._local, "db_path", None) != self.db_path:
            conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA temp_store = MEMORY;")
            conn.execute("PRAGMA cache_size = -64000;")
            conn.execute("PRAGMA mmap_size = 268435456;")
            self._local.conn = conn
            self._local.db_path = self.db_path
            self._local.summary_conn_sig = None
            with self._conns_lock:
                self._all_conns.add(conn)
        return conn

    def close_thread_conn(self) -> None:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            with self._conns_lock:
                self._all_conns.discard(conn)
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None
            self._local.summary_conn_sig = None

    def close_all(self) -> None:
        with self._conns_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        self._local.conn = None
        self._local.summary_conn_sig = None
        self._invalidate_summary_cache()
        for c in conns:
            try:
                c.interrupt()
            except Exception:
                pass
        for c in conns:
            try:
                c.close()
            except Exception:
                pass

    def _init_schema(self) -> None:
        with self._write_lock:
            conn = self._get_conn()
            cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
            if cur_ver >= CURRENT_SCHEMA_VERSION:
                has_works = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='works'"
                ).fetchone()
                if has_works is not None:
                    return

            has_mas = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_ai_state'"
            ).fetchone()
            if has_mas is not None:
                pre_mas_cols = {r["name"] for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
                if "wd_precision" not in pre_mas_cols:
                    conn.execute("ALTER TABLE media_ai_state ADD COLUMN wd_precision TEXT NOT NULL DEFAULT ''")
                    conn.execute(
                        "UPDATE media_ai_state SET wd_precision = 'fp32' "
                        "WHERE wd_done = 1 AND (wd_precision IS NULL OR wd_precision = '')"
                    )
            conn.executescript(SCHEMA_SQL)
            # 幂等兼容旧库字段迁移
            c_cols = {r["name"] for r in conn.execute("PRAGMA table_info(creators)").fetchall()}
            for col_name, col_ddl in (
                ("group_name", "TEXT NOT NULL DEFAULT ''"),
                ("group_type", "TEXT NOT NULL DEFAULT ''"),
                ("favcat", "INTEGER NOT NULL DEFAULT -1"),
                ("favcat_name", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in c_cols:
                    conn.execute(f"ALTER TABLE creators ADD COLUMN {col_name} {col_ddl}")
            w_cols = {r["name"] for r in conn.execute("PRAGMA table_info(works)").fetchall()}
            if "trashed_at" not in w_cols:
                conn.execute("ALTER TABLE works ADD COLUMN trashed_at INTEGER NOT NULL DEFAULT 0")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_creators_source_group ON creators(source, group_name COLLATE NOCASE)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_works_creator_crawled ON works(creator_id, crawled_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_works_creator_workid ON works(creator_id, work_id ASC, id ASC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_works_creator_likes ON works(creator_id, like_count DESC, published_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_works_trashed ON works(trashed_at DESC, id DESC) WHERE trashed_at > 0")
            conn.execute("DROP INDEX IF EXISTS idx_works_searchable")
            conn.execute("DROP INDEX IF EXISTS idx_works_enriched")
            conn.execute("DROP INDEX IF EXISTS idx_works_source_enriched")
            if cur_ver < 9:
                conn.execute("DROP INDEX IF EXISTS idx_works_source_fav")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_works_source_fav ON works(source, work_id) WHERE is_favorite = 1 AND trashed_at = 0"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_alt_nonempty ON media_files(work_id, alt_text) WHERE alt_text != ''"
            )
            if cur_ver < 2:
                ns_rows = conn.execute(
                    """
                    SELECT DISTINCT wt.work_id
                    FROM work_tags wt
                    JOIN tags tg ON tg.id = wt.tag_id
                    WHERE LOWER(tg.namespace) IN ('artist', 'cosplayer', 'group')
                    """
                ).fetchall()
                for nr in ns_rows:
                    self._sync_work_fts(conn, int(nr[0]))
            if cur_ver < 4:
                self._rebuild_short_fts(conn)
            if "searchable" in w_cols:
                unindexed_rows = conn.execute(
                    "SELECT id FROM works WHERE searchable = 0"
                ).fetchall()
                for ur in unindexed_rows:
                    self._sync_work_fts(conn, int(ur[0]))
                conn.execute("ALTER TABLE works DROP COLUMN searchable")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS work_blacklist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    work_id TEXT NOT NULL,
                    creator_handle TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    UNIQUE(source, work_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_work_blacklist_source_workid ON work_blacklist(source, work_id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS trash_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    work_row_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                    work_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    group_key TEXT NOT NULL DEFAULT '',
                    action_payload_json TEXT NOT NULL DEFAULT '{}',
                    trashed_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    UNIQUE(work_row_id)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trash_items_expires ON trash_items(expires_at ASC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trash_items_trashed ON trash_items(trashed_at DESC, id DESC)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_trash_items_group ON trash_items(group_key) WHERE group_key != ''"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS work_series (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    creator_id INTEGER NOT NULL REFERENCES creators(id) ON DELETE CASCADE,
                    title TEXT NOT NULL DEFAULT '',
                    origin TEXT NOT NULL DEFAULT 'llm',
                    is_locked INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_work_series_creator ON work_series(creator_id, updated_at DESC)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS work_series_items (
                    series_id INTEGER NOT NULL REFERENCES work_series(id) ON DELETE CASCADE,
                    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    chapter_label TEXT NOT NULL DEFAULT '',
                    added_at INTEGER NOT NULL,
                    PRIMARY KEY (series_id, work_id),
                    UNIQUE (work_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_work_series_items_series_order ON work_series_items(series_id, sort_order ASC, work_id ASC)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS work_series_exclusions (
                    creator_id INTEGER NOT NULL REFERENCES creators(id) ON DELETE CASCADE,
                    work_id_a INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                    work_id_b INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                    reason TEXT NOT NULL DEFAULT 'manual_split',
                    created_at INTEGER NOT NULL,
                    PRIMARY KEY (creator_id, work_id_a, work_id_b),
                    CHECK (work_id_a < work_id_b)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_work_series_exclusions_creator ON work_series_exclusions(creator_id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media_ai_state (
                    media_id INTEGER PRIMARY KEY REFERENCES media_files(id) ON DELETE CASCADE,
                    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                    wd_done INTEGER NOT NULL DEFAULT 0,
                    wd_model TEXT NOT NULL DEFAULT '',
                    wd_precision TEXT NOT NULL DEFAULT '',
                    wd14_rating_json TEXT NOT NULL DEFAULT '{}',
                    face_done INTEGER NOT NULL DEFAULT 0,
                    face_model TEXT NOT NULL DEFAULT '',
                    rating_level TEXT NOT NULL DEFAULT '',
                    rating_scores_json TEXT NOT NULL DEFAULT '{}',
                    updated_at INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_media_ai_state_work ON media_ai_state(work_id)")
            mas_cols = {r["name"] for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
            if any(c in mas_cols for c in ("embed_done", "embed_model", "domain_type")):
                conn.execute("DROP INDEX IF EXISTS idx_media_ai_state_models")
                for legacy_col in ("embed_done", "embed_model", "domain_type"):
                    if legacy_col in mas_cols:
                        conn.execute(f"ALTER TABLE media_ai_state DROP COLUMN {legacy_col}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_media_ai_state_models ON media_ai_state(wd_model, face_model)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_ai_state_wd_model_precision "
                "ON media_ai_state(wd_model, wd_precision)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ai_work_tags (
                    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                    tag_name TEXT NOT NULL COLLATE NOCASE,
                    translated_name TEXT NOT NULL DEFAULT '',
                    namespace TEXT NOT NULL DEFAULT 'general',
                    tag_source TEXT NOT NULL DEFAULT 'wd14',
                    score REAL NOT NULL DEFAULT 0.0,
                    hit_pages INTEGER NOT NULL DEFAULT 1,
                    updated_at INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (work_id, tag_name, tag_source)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ai_work_tags_tag_score ON ai_work_tags(tag_name COLLATE NOCASE, score DESC, work_id)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_work_tags_work ON ai_work_tags(work_id, score DESC)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ai_media_tags (
                    media_id INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
                    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                    tag_name TEXT NOT NULL COLLATE NOCASE,
                    score REAL NOT NULL DEFAULT 0.0,
                    PRIMARY KEY (media_id, tag_name)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ai_media_tags_work_tag ON ai_media_tags(work_id, tag_name COLLATE NOCASE, score DESC)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS work_ai_summary (
                    work_id INTEGER PRIMARY KEY REFERENCES works(id) ON DELETE CASCADE,
                    rating_level TEXT NOT NULL DEFAULT '',
                    rating_locked INTEGER NOT NULL DEFAULT 0,
                    face_count INTEGER NOT NULL DEFAULT 0,
                    tagged_media_count INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            was_cols = {r["name"] for r in conn.execute("PRAGMA table_info(work_ai_summary)").fetchall()}
            if "domain_type" in was_cols:
                conn.execute("ALTER TABLE work_ai_summary DROP COLUMN domain_type")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_work_ai_summary_rating ON work_ai_summary(rating_level, work_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_work_ai_summary_rating_work ON work_ai_summary(rating_level, work_id)")
            if cur_ver < 12:
                conn.execute("DELETE FROM ai_work_tags WHERE tag_source = 'custom'")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media_faces (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_id INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
                    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
                    face_index INTEGER NOT NULL DEFAULT 0,
                    bbox_json TEXT NOT NULL DEFAULT '[]',
                    score REAL NOT NULL DEFAULT 0.0,
                    model_name TEXT NOT NULL DEFAULT '',
                    person_id INTEGER DEFAULT NULL,
                    created_at INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_media_faces_work ON media_faces(work_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_media_faces_media ON media_faces(media_id)")
            if "library_root" in c_cols:
                conn.execute("ALTER TABLE creators DROP COLUMN library_root")
            if "cover_library_root" in w_cols:
                conn.execute("ALTER TABLE works DROP COLUMN cover_library_root")
            mf_cols = {r["name"] for r in conn.execute("PRAGMA table_info(media_files)").fetchall()}
            if "library_root" in mf_cols:
                conn.execute("ALTER TABLE media_files DROP COLUMN library_root")
            conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION}")
            conn.commit()

    def ensure_ai_vocab_covering_index(self) -> bool:
        """幂等后台维护：仅当 ai_work_tags 表存在且覆盖索引缺失时持写锁补建并返回 True。"""
        conn = self._get_conn()
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_work_tags'"
        ).fetchone()
        if has_table is None:
            return False
        has_idx = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_ai_work_tags_vocab_cover'"
        ).fetchone()
        if has_idx is not None:
            return False
        with self._write_lock:
            conn = self._get_conn()
            has_idx = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_ai_work_tags_vocab_cover'"
            ).fetchone()
            if has_idx is not None:
                return False
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ai_work_tags_vocab_cover "
                "ON ai_work_tags(tag_name COLLATE NOCASE, score DESC, work_id, namespace)"
            )
            conn.commit()
            return True

    def _rebuild_short_fts(self, conn: sqlite3.Connection) -> int:
        """从现有 works_fts 批量重建 works_fts_short（用于旧库升级或维护修复）。"""
        conn.execute("DELETE FROM works_fts_short")
        cur = conn.execute(
            "SELECT rowid, work_id_str, title, content_text, tags_text, author_text, creator_text, alt_text FROM works_fts"
        )
        batch: list[tuple[int, str]] = []
        total = 0
        while True:
            rows = cur.fetchmany(1000)
            if not rows:
                break
            for r in rows:
                grams = build_short_fts_grams(r[1], r[2], r[3], r[4], r[5], r[6], r[7])
                if grams:
                    batch.append((int(r[0]), grams))
            if batch:
                conn.executemany(
                    "INSERT INTO works_fts_short(rowid, grams) VALUES (?, ?)",
                    batch,
                )
                total += len(batch)
                batch.clear()
        return total

    def _sync_work_fts(
        self,
        conn: sqlite3.Connection,
        work_row_id: int,
        *,
        ai_thresholds: dict[str, float] | None = None,
    ) -> None:
        row = conn.execute(
            """
            SELECT w.id, w.work_id, w.title, w.content_text, w.tags_json,
                   w.author_handle, w.author_name,
                   c.handle AS creator_handle, c.display_name AS creator_name
            FROM works w
            JOIN creators c ON c.id = w.creator_id
            WHERE w.id = ?
            """,
            (work_row_id,),
        ).fetchone()
        conn.execute("DELETE FROM works_fts WHERE rowid = ?", (work_row_id,))
        conn.execute("DELETE FROM works_fts_short WHERE rowid = ?", (work_row_id,))
        if row is None:
            return

        tags_parts: list[str] = []
        seen_fts_terms: set[str] = set()
        tdict = default_tag_dict()

        def _push_fts_tag(name: str, tr: str) -> None:
            n = str(name or "").strip()
            if n:
                for cand in (f"#{n}", n):
                    if cand.lower() not in seen_fts_terms:
                        tags_parts.append(cand)
                        seen_fts_terms.add(cand.lower())
                for term in tdict.get_all_terms(n):
                    if term.lower() not in seen_fts_terms:
                        tags_parts.append(term)
                        seen_fts_terms.add(term.lower())
            for seg in str(tr or "").split("/"):
                s = seg.strip()
                if s and s.lower() not in seen_fts_terms:
                    tags_parts.append(s)
                    seen_fts_terms.add(s.lower())

        wt_rows = conn.execute(
            """
            SELECT tg.name, tg.translated_name, tg.namespace
            FROM work_tags wt
            JOIN tags tg ON tg.id = wt.tag_id
            WHERE wt.work_id = ?
            """,
            (work_row_id,),
        ).fetchall()
        for wtr in wt_rows:
            _push_fts_tag(wtr["name"], wtr["translated_name"])

        try:
            tlist = json.loads(row["tags_json"] or "[]")
            for t in tlist:
                if isinstance(t, dict):
                    _push_fts_tag(t.get("name", ""), t.get("translated_name", ""))
        except Exception:
            pass

        from .ai_tag_ops import build_ai_threshold_sql, resolve_ai_tag_thresholds

        eff_th = resolve_ai_tag_thresholds(self, ai_thresholds)
        th_sql, th_params = build_ai_threshold_sql(eff_th)
        ai_rows = conn.execute(
            f"""
            SELECT tag_name, translated_name, namespace
            FROM ai_work_tags
            WHERE work_id = ? AND ({th_sql})
            """,
            [work_row_id, *th_params],
        ).fetchall()
        for ar in ai_rows:
            _push_fts_tag(ar["tag_name"], ar["translated_name"])

        alt_rows = conn.execute(
            "SELECT alt_text FROM media_files WHERE work_id = ? AND alt_text != '' ORDER BY media_index",
            (work_row_id,),
        ).fetchall()
        alt_text = " ".join(r["alt_text"] for r in alt_rows)

        author_text = f"@{row['author_handle']} {row['author_name']}".strip()
        creator_text = f"@{row['creator_handle']} {row['creator_name']}".strip()

        tags_text = " ".join(tags_parts)
        conn.execute(
            """
            INSERT INTO works_fts(rowid, work_id_str, title, content_text, tags_text, author_text, creator_text, alt_text)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                work_row_id,
                row["work_id"],
                row["title"],
                row["content_text"],
                tags_text,
                author_text,
                creator_text,
                alt_text,
            ),
        )
        short_grams = build_short_fts_grams(
            row["work_id"], row["title"], row["content_text"], tags_text, author_text, creator_text, alt_text,
        )
        if short_grams:
            conn.execute(
                "INSERT INTO works_fts_short(rowid, grams) VALUES (?, ?)",
                (work_row_id, short_grams),
            )

    def _refresh_work_cover_and_counts(self, conn: sqlite3.Connection, work_row_id: int) -> None:
        medias = conn.execute(
            """
            SELECT rel_path, media_type, width, height, duration_ms, file_size
            FROM media_files
            WHERE work_id = ?
            ORDER BY media_index ASC
            """,
            (work_row_id,),
        ).fetchall()
        if not medias:
            return
        first = medias[0]
        has_video = 1 if any(m["media_type"] == "video" for m in medias) else 0
        best_video_dur = 0
        for m in medias:
            if int(m["duration_ms"] or 0) > best_video_dur:
                best_video_dur = int(m["duration_ms"] or 0)
        conn.execute(
            """
            UPDATE works
            SET media_count = ?,
                has_video = ?,
                cover_rel_path = ?,
                cover_type = ?,
                cover_width = ?,
                cover_height = ?,
                cover_duration_ms = ?,
                cover_file_size = ?
            WHERE id = ?
            """,
            (
                len(medias),
                has_video,
                first["rel_path"],
                first["media_type"],
                first["width"] if first["width"] > 0 else 1000,
                first["height"] if first["height"] > 0 else 1000,
                best_video_dur,
                first["file_size"],
                work_row_id,
            ),
        )

    def _refresh_creator_stats(self, conn: sqlite3.Connection, creator_id: int) -> None:
        stats = conn.execute(
            """
            SELECT
                COUNT(DISTINCT w.id) AS work_cnt,
                COUNT(mf.id) AS media_cnt,
                SUM(CASE WHEN mf.media_type != 'video' THEN 1 ELSE 0 END) AS photo_cnt,
                SUM(CASE WHEN mf.media_type = 'video' THEN 1 ELSE 0 END) AS video_cnt,
                COALESCE(SUM(mf.file_size), 0) AS total_bytes
            FROM works w
            LEFT JOIN media_files mf ON mf.work_id = w.id
            WHERE w.creator_id = ? AND w.trashed_at = 0
            """,
            (creator_id,),
        ).fetchone()
        conn.execute(
            """
            UPDATE creators
            SET work_count = ?,
                media_count = ?,
                photo_count = ?,
                video_count = ?,
                total_bytes = ?
            WHERE id = ?
            """,
            (
                int(stats["work_cnt"] or 0),
                int(stats["media_cnt"] or 0),
                int(stats["photo_cnt"] or 0),
                int(stats["video_cnt"] or 0),
                int(stats["total_bytes"] or 0),
                creator_id,
            ),
        )

    # =========================================================================
    # 存量本地库两阶段极速扫描导入：
    # 阶段 1 (~1.2s): os.scandir 读取 NTFS 目录表立即入库全部画师、作品、Snowflake 发布时间与 FTS5 索引（界面秒开可浏览）
    # 阶段 2 (分批检查点): 低磁头争用 (默认 4 线程) 单次 16KB 读头探测新文件宽高与 MP4 时长，每 3000 文件提交一次事务检查点
    # =========================================================================
