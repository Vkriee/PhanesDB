"""
哈基米会话 Schema、默认策略/约束规范化与行反序列化辅助 (plugins/hunter/policy_schema.py)。
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any

from .tag_resolver import normalize_tag_lexicon

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
_ANIME_NAMES_PATH = os.path.join(_PLUGIN_DIR, "anime_names.json")
_ANIME_NAMES_CACHE: list[str] | None = None

FIXED_PENDING_POOL_LIMIT = 30

SESSION_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS hunt_sessions (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL,
    policy_json TEXT NOT NULL DEFAULT '{}',
    stats_json  TEXT NOT NULL DEFAULT '{}',
    is_pinned   INTEGER NOT NULL DEFAULT 0,
    is_archived INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS hunt_messages (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id            TEXT NOT NULL,
    role                  TEXT NOT NULL,
    content               TEXT NOT NULL,
    attached_work_ids_json TEXT NOT NULL DEFAULT '[]',
    policy_diff_json      TEXT NOT NULL DEFAULT '{}',
    created_at            INTEGER NOT NULL,
    FOREIGN KEY(session_id) REFERENCES hunt_sessions(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_hunt_messages_session ON hunt_messages(session_id, id ASC);

CREATE TABLE IF NOT EXISTS hunt_candidates (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id          TEXT NOT NULL,
    work_row_id         INTEGER,
    source_site         TEXT NOT NULL,
    source_work_id      TEXT NOT NULL,
    source_url          TEXT NOT NULL DEFAULT '',
    title               TEXT NOT NULL DEFAULT '',
    staging_path        TEXT NOT NULL DEFAULT '',
    preview_url         TEXT NOT NULL DEFAULT '',
    original_url        TEXT NOT NULL DEFAULT '',
    phash               TEXT NOT NULL DEFAULT '',
    width               INTEGER NOT NULL DEFAULT 0,
    height              INTEGER NOT NULL DEFAULT 0,
    taste_score         REAL NOT NULL DEFAULT 0.0,
    vlm_score           REAL NOT NULL DEFAULT 0.0,
    vlm_reason          TEXT NOT NULL DEFAULT '',
    suggested_tags_json TEXT NOT NULL DEFAULT '[]',
    decision            TEXT NOT NULL DEFAULT 'pending',
    created_at          INTEGER NOT NULL,
    FOREIGN KEY(session_id) REFERENCES hunt_sessions(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_hunt_candidates_session ON hunt_candidates(session_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_hunt_candidates_dedup ON hunt_candidates(source_site, source_work_id);
"""


def _load_anime_names() -> list[str]:
    global _ANIME_NAMES_CACHE
    if _ANIME_NAMES_CACHE is not None:
        return _ANIME_NAMES_CACHE
    names: list[str] = []
    try:
        if os.path.isfile(_ANIME_NAMES_PATH):
            with open(_ANIME_NAMES_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, list):
                seen: set[str] = set()
                for item in raw:
                    s = str(item or "").strip()
                    if s and s not in seen:
                        seen.add(s)
                        names.append(s)
    except Exception:
        names = []
    if not names:
        names = ["两仪式", "芙莉莲", "后藤一里", "博丽灵梦", "阿尔托莉雅", "晓美焰"]
    _ANIME_NAMES_CACHE = names
    return names


def default_session_policy() -> dict[str, Any]:
    return {
        "positive_tags": [],
        "negative_tags": [],
        "pinned_tags": [],
        "tag_lexicon": {},
        "run_constraints": {
            "target_keep_count": FIXED_PENDING_POOL_LIMIT,
            "min_score": None,
        },
    }


def default_session_stats() -> dict[str, Any]:
    return {
        "kept_count": 0,
        "starred_count": 0,
        "rejected_count": 0,
        "runs_count": 0,
        "mascot_state": "waiting",
    }


def clamp_run_constraints(
    constraints: dict[str, Any] | None,
) -> dict[str, Any]:
    """规范化会话级运行约束，待审核池上限固定为 30（禁止外部或对话修改）。"""
    base = default_session_policy()["run_constraints"]
    src = constraints or {}
    merged: dict[str, Any] = {
        "target_keep_count": FIXED_PENDING_POOL_LIMIT,
        "min_score": src.get("min_score", base["min_score"]),
    }

    ms = merged.get("min_score")
    if ms is not None and str(ms).strip() != "":
        try:
            merged["min_score"] = max(0, int(ms))
        except (TypeError, ValueError):
            merged["min_score"] = None
    else:
        merged["min_score"] = None

    return merged


def normalize_policy(
    raw_policy: dict[str, Any] | None,
) -> dict[str, Any]:
    src = raw_policy if isinstance(raw_policy, dict) else {}

    def _clean_tags(items: Any) -> list[str]:
        if not isinstance(items, list):
            return []
        out: list[str] = []
        seen: set[str] = set()
        for it in items:
            s = str(it or "").strip().lstrip("#").strip()
            if s and s.lower() not in seen:
                seen.add(s.lower())
                out.append(s)
        return out

    pos = _clean_tags(src.get("positive_tags"))
    neg = _clean_tags(src.get("negative_tags"))
    pinned = _clean_tags(src.get("pinned_tags"))
    # 仅保留存在于正/负标签池中的锁定标签
    valid_pool = {t.lower() for t in pos + neg}
    pinned = [t for t in pinned if t.lower() in valid_pool]

    return {
        "positive_tags": pos,
        "negative_tags": neg,
        "pinned_tags": pinned,
        "tag_lexicon": normalize_tag_lexicon(src.get("tag_lexicon")),
        "run_constraints": clamp_run_constraints(src.get("run_constraints")),
    }


def row_to_session(row: sqlite3.Row) -> dict[str, Any]:
    try:
        policy = json.loads(row["policy_json"] or "{}")
    except Exception:
        policy = default_session_policy()
    try:
        stats = {**default_session_stats(), **(json.loads(row["stats_json"] or "{}") or {})}
    except Exception:
        stats = default_session_stats()
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
        "policy": normalize_policy(policy),
        "stats": stats,
        "is_pinned": bool(row["is_pinned"]),
        "is_archived": bool(row["is_archived"]),
    }


def row_to_candidate(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(r["id"]),
        "session_id": str(r["session_id"]),
        "work_row_id": r["work_row_id"],
        "source_site": str(r["source_site"]),
        "source_work_id": str(r["source_work_id"]),
        "source_url": str(r["source_url"]),
        "title": str(r["title"]),
        "staging_path": str(r["staging_path"]),
        "preview_url": str(r["preview_url"]),
        "original_url": str(r["original_url"]) if "original_url" in r.keys() else "",
        "phash": str(r["phash"]),
        "width": int(r["width"]),
        "height": int(r["height"]),
        "taste_score": float(r["taste_score"]),
        "vlm_score": float(r["vlm_score"]),
        "vlm_reason": str(r["vlm_reason"]),
        "suggested_tags": json.loads(r["suggested_tags_json"] or "[]"),
        "decision": str(r["decision"]),
        "created_at": int(r["created_at"]),
    }
