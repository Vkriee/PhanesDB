"""
迁移 015：清除捕猎模式旧版四方言标签映射缓存，重建全新空 v2（Danbooru / Pixiv）映射表。

处理范围：
1. 备份现有 `plugins/hunter/data/tag_lexicon_cache.json` 与 `plugins/hunter/data/hunter_sessions.db`
   至 `data/migration_backups/<时间戳>_015_reset_hunter_tag_lexicon/`（7 天自动清理机制）。
2. 清空并重建 `plugins/hunter/data/tag_lexicon_cache.json` 为全新空 v2 映射表：
   `{"version": 2, "updated_at": <ts>, "entries": {}}`（原子写盘）。
3. 清除 `plugins/hunter/data/hunter_sessions.db` 中存量会话 `policy_json` 里的旧版 `tag_lexicon`
   （完整保留用户的 `positive_tags` / `negative_tags` / `pinned_tags` / `run_constraints`、候选记录与对话历史）。

安全原则：
- 修改不可再生数据前必须调用 `create_migration_backup()`。
- 严格幂等：重复执行不会破坏已重建的 v2 映射表，也不会产生多余备份。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any, Callable

_LEGACY_KEYS = frozenset({"booru", "jp", "en"})
_V2_SITE_KEYS = frozenset({"danbooru", "pixiv", "zh"})


def _has_legacy_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return True
    if any(k in entry for k in _LEGACY_KEYS):
        return True
    fb = entry.get("fallback")
    if fb is not None:
        if not isinstance(fb, dict):
            return True
        if any(k in fb for k in _LEGACY_KEYS):
            return True
    if not any(k in entry for k in _V2_SITE_KEYS):
        return True
    return False


def _inspect_lexicon_cache(cache_path: str) -> tuple[bool, bool]:
    """返回 (exists, needs_reset)。"""
    if not os.path.isfile(cache_path):
        return False, False
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return True, True
    if not isinstance(data, dict) or data.get("version") != 2:
        return True, True
    entries = data.get("entries")
    if not isinstance(entries, dict):
        return True, True
    for raw_v in entries.values():
        if _has_legacy_entry(raw_v):
            return True, True
    return True, False


def _session_lexicon_needs_clean(raw_lex: Any, *, force_clean_non_empty: bool) -> bool:
    if raw_lex is None:
        return False
    if not isinstance(raw_lex, dict):
        return True
    if not raw_lex:
        return False
    if force_clean_non_empty:
        return True
    return any(_has_legacy_entry(v) for v in raw_lex.values())


def _inspect_sessions_db(db_path: str, *, force_clean_non_empty: bool) -> list[str]:
    """返回需要清理旧版 tag_lexicon 的会话 ID 列表。"""
    if not os.path.isfile(db_path):
        return []
    conn: sqlite3.Connection | None = None
    dirty_sids: list[str] = []
    try:
        conn = sqlite3.connect(db_path, timeout=10.0)
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hunt_sessions' LIMIT 1"
        ).fetchone()
        if row is None:
            return []
        for sid, p_raw in conn.execute("SELECT id, policy_json FROM hunt_sessions").fetchall():
            try:
                pol = json.loads(p_raw or "{}")
            except Exception:
                continue
            if not isinstance(pol, dict):
                continue
            if _session_lexicon_needs_clean(pol.get("tag_lexicon"), force_clean_non_empty=force_clean_non_empty):
                dirty_sids.append(str(sid))
        return dirty_sids
    except Exception:
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _write_empty_v2_cache(cache_path: str) -> None:
    parent = os.path.dirname(cache_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload = {
        "version": 2,
        "updated_at": int(time.time()),
        "entries": {},
    }
    tmp = f"{cache_path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, cache_path)


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    data_dir = os.path.join(root, "plugins", "hunter", "data")
    cache_path = os.path.join(data_dir, "tag_lexicon_cache.json")
    db_path = os.path.join(data_dir, "hunter_sessions.db")

    cache_exists, cache_needs_reset = _inspect_lexicon_cache(cache_path)
    dirty_sids = _inspect_sessions_db(db_path, force_clean_non_empty=cache_needs_reset)
    cache_needs_init = (not cache_exists) and (os.path.isfile(db_path) or os.path.isdir(data_dir))

    if not cache_needs_reset and not cache_needs_init and not dirty_sids:
        return {
            "reset_cache": False,
            "cleaned_sessions": 0,
            "backup_dir": None,
            "skipped": True,
        }

    backup_targets: list[str] = []
    if cache_needs_reset and os.path.isfile(cache_path):
        backup_targets.append(cache_path)
    if dirty_sids and os.path.isfile(db_path):
        backup_targets.append(db_path)

    backup_dir: str | None = None
    if backup_targets:
        from tools.migrations.runner import create_migration_backup

        backup_dir = create_migration_backup(
            root,
            "015_reset_hunter_tag_lexicon",
            backup_targets,
        )

    reset_cache = False
    if cache_needs_reset or cache_needs_init:
        _write_empty_v2_cache(cache_path)
        reset_cache = True

    cleaned_sessions = 0
    if dirty_sids and os.path.isfile(db_path):
        dirty_set = set(dirty_sids)
        conn = sqlite3.connect(db_path, timeout=15.0)
        try:
            rows = conn.execute("SELECT id, policy_json FROM hunt_sessions").fetchall()
            for sid, p_raw in rows:
                if str(sid) not in dirty_set:
                    continue
                try:
                    pol = json.loads(p_raw or "{}")
                except Exception:
                    continue
                if not isinstance(pol, dict):
                    continue
                pol["tag_lexicon"] = {}
                conn.execute(
                    "UPDATE hunt_sessions SET policy_json = ? WHERE id = ?",
                    (json.dumps(pol, ensure_ascii=False), sid),
                )
                cleaned_sessions += 1
            conn.commit()
        finally:
            conn.close()

    if progress_cb:
        progress_cb(
            f"已重建捕猎模式 v2 标签映射表（reset_cache={reset_cache}），"
            f"清理旧版会话映射 {cleaned_sessions} 条。"
        )

    return {
        "reset_cache": reset_cache,
        "cleaned_sessions": cleaned_sessions,
        "backup_dir": backup_dir,
        "skipped": False,
    }
