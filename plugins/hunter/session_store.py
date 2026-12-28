"""
哈基米独立会话与暂存候选存储 (plugins/hunter/data/hunter_sessions.db)。

与 PhanesDB 主图库 MediaDatabase (PRAGMA user_version = 5) 物理分离，
绝不改动 core/db/schema.py，确保暂存/丢弃的候选作品零污染主图库。
"""

from __future__ import annotations

import copy
import json
import os
import random
import secrets
import sqlite3
import threading
import time
from typing import Any

from .policy_schema import (
    FIXED_PENDING_POOL_LIMIT,
    SESSION_SCHEMA_SQL as _SESSION_SCHEMA_SQL,
    _load_anime_names,
    clamp_run_constraints,
    default_session_policy,
    default_session_stats,
    normalize_policy,
    row_to_candidate,
    row_to_session,
)

__all__ = [
    "FIXED_PENDING_POOL_LIMIT",
    "HunterSessionStore",
    "clamp_run_constraints",
    "default_session_policy",
    "default_session_stats",
    "normalize_policy",
]


class HunterSessionStore:
    def __init__(self, db_path: str):
        self.db_path = os.path.abspath(db_path)
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._lock = threading.RLock()
        self._local = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self._init_schema()

    def _get_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA foreign_keys = ON;")
            self._local.conn = conn
            with self._lock:
                self._conns.append(conn)
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._get_conn()
            conn.executescript(_SESSION_SCHEMA_SQL)
            # 平滑升级旧库：补齐 hunt_candidates.original_url 列（延迟按需下载原图）
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(hunt_candidates)").fetchall()}
            if "original_url" not in cols:
                conn.execute("ALTER TABLE hunt_candidates ADD COLUMN original_url TEXT NOT NULL DEFAULT ''")
            conn.commit()

    def close_all(self) -> None:
        with self._lock:
            for c in self._conns:
                try:
                    c.close()
                except Exception:
                    pass
            self._conns.clear()
        self._local = threading.local()

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> dict[str, Any]:
        return row_to_session(row)

    @staticmethod
    def _row_to_candidate(r: sqlite3.Row) -> dict[str, Any]:
        return row_to_candidate(r)

    def list_sessions(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        conn = self._get_conn()
        sql = "SELECT * FROM hunt_sessions"
        if not include_archived:
            sql += " WHERE is_archived = 0"
        sql += " ORDER BY is_pinned DESC, updated_at DESC"
        rows = conn.execute(sql).fetchall()
        return [row_to_session(r) for r in rows]

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        conn = self._get_conn()
        row = conn.execute("SELECT * FROM hunt_sessions WHERE id = ?", (session_id,)).fetchone()
        return row_to_session(row) if row is not None else None

    def _pick_unused_anime_title(self, conn: sqlite3.Connection) -> str:
        used_rows = conn.execute("SELECT title FROM hunt_sessions").fetchall()
        used = {str(r["title"]).strip() for r in used_rows if r["title"]}
        pool = _load_anime_names()
        unused = [n for n in pool if n not in used]
        if unused:
            return random.choice(unused)
        base = random.choice(pool)
        idx = 2
        while f"{base} · {idx}" in used:
            idx += 1
        return f"{base} · {idx}"

    def create_session(
        self,
        *,
        title: str | None = None,
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sid = f"hs_{secrets.token_hex(6)}"
        now = int(time.time())
        norm_policy = normalize_policy(policy)
        stats = default_session_stats()

        with self._lock:
            conn = self._get_conn()
            clean_title = (title or "").strip() or self._pick_unused_anime_title(conn)
            conn.execute(
                """
                INSERT INTO hunt_sessions (id, title, created_at, updated_at, policy_json, stats_json, is_pinned, is_archived)
                VALUES (?, ?, ?, ?, ?, ?, 0, 0)
                """,
                (
                    sid,
                    clean_title,
                    now,
                    now,
                    json.dumps(norm_policy, ensure_ascii=False),
                    json.dumps(stats, ensure_ascii=False),
                ),
            )
            conn.commit()
        return self.get_session(sid)  # type: ignore[return-value]

    def update_session(
        self,
        session_id: str,
        patch: dict[str, Any],
    ) -> dict[str, Any] | None:
        cur = self.get_session(session_id)
        if cur is None:
            return None

        title = str(patch["title"]).strip() if "title" in patch and str(patch["title"]).strip() else cur["title"]
        is_pinned = int(bool(patch["is_pinned"])) if "is_pinned" in patch else int(cur["is_pinned"])
        is_archived = int(bool(patch["is_archived"])) if "is_archived" in patch else int(cur["is_archived"])

        policy = copy.deepcopy(cur["policy"])
        if isinstance(patch.get("policy"), dict):
            p_in = patch["policy"]
            for k in ("positive_tags", "negative_tags", "pinned_tags", "tag_lexicon"):
                if k in p_in:
                    policy[k] = p_in[k]
            if isinstance(p_in.get("run_constraints"), dict):
                policy["run_constraints"] = {
                    **policy.get("run_constraints", {}),
                    **p_in["run_constraints"],
                }
        policy = normalize_policy(policy)

        stats = copy.deepcopy(cur["stats"])
        if isinstance(patch.get("stats"), dict):
            stats.update(patch["stats"])

        now = int(time.time())
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                """
                UPDATE hunt_sessions
                SET title = ?, updated_at = ?, policy_json = ?, stats_json = ?, is_pinned = ?, is_archived = ?
                WHERE id = ?
                """,
                (
                    title,
                    now,
                    json.dumps(policy, ensure_ascii=False),
                    json.dumps(stats, ensure_ascii=False),
                    is_pinned,
                    is_archived,
                    session_id,
                ),
            )
            conn.commit()
        return self.get_session(session_id)

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            conn = self._get_conn()
            cur = conn.execute("DELETE FROM hunt_sessions WHERE id = ?", (session_id,))
            conn.commit()
            return cur.rowcount > 0

    def list_messages(self, session_id: str, *, limit: int = 100, before_id: int = 0) -> list[dict[str, Any]]:
        conn = self._get_conn()
        lim = max(1, min(int(limit or 100), 300))
        if before_id > 0:
            rows = conn.execute(
                """
                SELECT * FROM hunt_messages
                WHERE session_id = ? AND id < ?
                ORDER BY id DESC LIMIT ?
                """,
                (session_id, before_id, lim),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM hunt_messages
                WHERE session_id = ?
                ORDER BY id DESC LIMIT ?
                """,
                (session_id, lim),
            ).fetchall()
        out = []
        for r in reversed(rows):
            out.append(
                {
                    "id": int(r["id"]),
                    "session_id": str(r["session_id"]),
                    "role": str(r["role"]),
                    "content": str(r["content"]),
                    "attached_work_ids": json.loads(r["attached_work_ids_json"] or "[]"),
                    "policy_diff": json.loads(r["policy_diff_json"] or "{}"),
                    "created_at": int(r["created_at"]),
                }
            )
        return out

    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        attached_work_ids: list[Any] | None = None,
        policy_diff: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = int(time.time())
        with self._lock:
            conn = self._get_conn()
            cur = conn.execute(
                """
                INSERT INTO hunt_messages (session_id, role, content, attached_work_ids_json, policy_diff_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    role,
                    content,
                    json.dumps(attached_work_ids or [], ensure_ascii=False),
                    json.dumps(policy_diff or {}, ensure_ascii=False),
                    now,
                ),
            )
            conn.execute("UPDATE hunt_sessions SET updated_at = ? WHERE id = ?", (now, session_id))
            conn.commit()
            mid = int(cur.lastrowid)
        return {
            "id": mid,
            "session_id": session_id,
            "role": role,
            "content": content,
            "attached_work_ids": list(attached_work_ids or []),
            "policy_diff": dict(policy_diff or {}),
            "created_at": now,
        }

    def list_candidates(
        self,
        session_id: str,
        *,
        decision: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        conn = self._get_conn()
        lim = max(1, min(int(limit or 200), 500))
        if decision:
            rows = conn.execute(
                "SELECT * FROM hunt_candidates WHERE session_id = ? AND decision = ? ORDER BY id DESC LIMIT ?",
                (session_id, decision, lim),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM hunt_candidates WHERE session_id = ? AND decision != 'rejected' ORDER BY id DESC LIMIT ?",
                (session_id, lim),
            ).fetchall()
        return [row_to_candidate(r) for r in reversed(rows)]

    def get_candidate(self, candidate_id: int) -> dict[str, Any] | None:
        conn = self._get_conn()
        row = conn.execute("SELECT * FROM hunt_candidates WHERE id = ?", (int(candidate_id),)).fetchone()
        return row_to_candidate(row) if row is not None else None

    def get_session_decision_counts(self, session_id: str) -> dict[str, int]:
        """按决策状态统计当前会话的候选数量（pending / accepted / rejected）。"""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT decision, COUNT(*) AS cnt FROM hunt_candidates WHERE session_id = ? GROUP BY decision",
            (str(session_id),),
        ).fetchall()
        counts: dict[str, int] = {"pending": 0, "accepted": 0, "rejected": 0}
        for r in rows:
            dec = str(r["decision"] or "")
            counts[dec] = int(r["cnt"] or 0)
        return counts

    def has_seen_source_work(self, source_site: str, source_work_id: str) -> bool:
        conn = self._get_conn()
        row = conn.execute(
            "SELECT 1 FROM hunt_candidates WHERE source_site = ? AND source_work_id = ? LIMIT 1",
            (str(source_site), str(source_work_id)),
        ).fetchone()
        return row is not None

    def add_candidate(self, session_id: str, item: dict[str, Any]) -> dict[str, Any]:
        now = int(time.time())
        with self._lock:
            conn = self._get_conn()
            cur = conn.execute(
                """
                INSERT INTO hunt_candidates (
                    session_id, work_row_id, source_site, source_work_id, source_url,
                    title, staging_path, preview_url, original_url, phash, width, height,
                    taste_score, vlm_score, vlm_reason, suggested_tags_json, decision, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    item.get("work_row_id"),
                    str(item.get("source_site") or ""),
                    str(item.get("source_work_id") or ""),
                    str(item.get("source_url") or ""),
                    str(item.get("title") or ""),
                    str(item.get("staging_path") or ""),
                    str(item.get("preview_url") or ""),
                    str(item.get("original_url") or ""),
                    str(item.get("phash") or ""),
                    int(item.get("width") or 0),
                    int(item.get("height") or 0),
                    float(item.get("taste_score") or 0.0),
                    float(item.get("vlm_score") or 0.0),
                    str(item.get("vlm_reason") or ""),
                    json.dumps(item.get("suggested_tags") or [], ensure_ascii=False),
                    str(item.get("decision") or "pending"),
                    now,
                ),
            )
            conn.execute("UPDATE hunt_sessions SET updated_at = ? WHERE id = ?", (now, session_id))
            conn.commit()
            cid = int(cur.lastrowid)
        return self.get_candidate(cid)  # type: ignore[return-value]

    def update_candidate_decision(
        self,
        candidate_id: int,
        decision: str,
        *,
        work_row_id: int | None = None,
        staging_path: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            conn = self._get_conn()
            if staging_path is not None:
                conn.execute(
                    "UPDATE hunt_candidates SET decision = ?, work_row_id = COALESCE(?, work_row_id), staging_path = ? WHERE id = ?",
                    (decision, work_row_id, staging_path, int(candidate_id)),
                )
            else:
                conn.execute(
                    "UPDATE hunt_candidates SET decision = ?, work_row_id = COALESCE(?, work_row_id) WHERE id = ?",
                    (decision, work_row_id, int(candidate_id)),
                )
            conn.commit()
        return self.get_candidate(candidate_id)
