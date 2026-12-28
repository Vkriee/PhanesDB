"""
迁移 031：移除 SigLIP 2 语义向量、人脸向量索引与自定义标签残留，升级各插件媒体库至 Schema v12。

职责：
1. 修改数据库前严格调用 create_migration_backup() 备份待迁移数据库（满 7 天健康运行后自动清理）；
2. 物理删除 media_ai_state.{embed_done, embed_model, domain_type} 与 work_ai_summary.domain_type，
   重建 idx_media_ai_state_models(wd_model, face_model)，清理 ai_work_tags(tag_source='custom') 并更新 user_version=12；
3. 自动清理各插件目录下的废弃向量索引目录 plugins/<id>/data/ai_index/（含 visual/ 与 faces/），
   清理 data/ai_tagger/{custom_tags.json, tag_lexicon_*} 与 app_settings.json 废弃键；
4. 严格幂等：重复执行零副作用。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from typing import Any, Callable

TARGET_SCHEMA_VERSION = 12
_DROP_MEDIA_AI_COLS = ("embed_done", "embed_model", "domain_type")
_DROP_SUMMARY_COLS = ("domain_type",)
_DEPRECATED_AI_CONFIG_KEYS = (
    "write_embed_model",
    "search_embed_model",
    "min_search_sim_override",
    "enable_async_llm_refine",
)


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
                full_path = os.path.join(data_dir, fn)
                if (
                    os.path.isfile(full_path)
                    and fn.lower().endswith(".db")
                    and fn.lower() != "hunter_sessions.db"
                ):
                    dbs.append(full_path)
    return dbs


def _discover_ai_index_dirs(project_root: str) -> list[str]:
    root = os.path.abspath(project_root)
    dirs: list[str] = []
    plugins_dir = os.path.join(root, "plugins")
    if os.path.isdir(plugins_dir):
        for name in sorted(os.listdir(plugins_dir)):
            idx_dir = os.path.join(plugins_dir, name, "data", "ai_index")
            if os.path.isdir(idx_dir):
                dirs.append(idx_dir)
    return dirs


def _discover_obsolete_tagger_files(project_root: str) -> list[str]:
    tagger_dir = os.path.join(os.path.abspath(project_root), "data", "ai_tagger")
    if not os.path.isdir(tagger_dir):
        return []
    targets: list[str] = []
    for fn in sorted(os.listdir(tagger_dir)):
        low = fn.lower()
        if low == "custom_tags.json" or low.startswith("tag_lexicon_"):
            full_path = os.path.join(tagger_dir, fn)
            if os.path.isfile(full_path):
                targets.append(full_path)
    return targets


def _db_needs_migration(db_path: str) -> bool:
    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
        }
        if "works" not in tables:
            return False
        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        if cur_ver < TARGET_SCHEMA_VERSION:
            return True
        if "media_ai_state" in tables:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
            if any(c in cols for c in _DROP_MEDIA_AI_COLS):
                return True
        if "work_ai_summary" in tables:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(work_ai_summary)").fetchall()}
            if any(c in cols for c in _DROP_SUMMARY_COLS):
                return True
        if "ai_work_tags" in tables:
            row = conn.execute("SELECT 1 FROM ai_work_tags WHERE tag_source = 'custom' LIMIT 1").fetchone()
            if row is not None:
                return True
        return False
    finally:
        conn.close()


def _migrate_single_db(
    db_path: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    label = os.path.basename(db_path)
    conn = sqlite3.connect(db_path, timeout=30.0)
    custom_work_ids: list[int] = []
    dropped_cols: list[str] = []
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA foreign_keys = ON;")

        if progress_cb:
            progress_cb(f"[{label}] 正在清理 SigLIP 2 字段并升级至 Schema v12...")

        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }

        if "media_ai_state" in tables:
            conn.execute("DROP INDEX IF EXISTS idx_media_ai_state_models")
            m_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(media_ai_state)").fetchall()}
            for col in _DROP_MEDIA_AI_COLS:
                if col in m_cols:
                    conn.execute(f"ALTER TABLE media_ai_state DROP COLUMN {col}")
                    dropped_cols.append(f"media_ai_state.{col}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_ai_state_models ON media_ai_state(wd_model, face_model)"
            )

        if "work_ai_summary" in tables:
            s_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(work_ai_summary)").fetchall()}
            for col in _DROP_SUMMARY_COLS:
                if col in s_cols:
                    conn.execute(f"ALTER TABLE work_ai_summary DROP COLUMN {col}")
                    dropped_cols.append(f"work_ai_summary.{col}")

        removed_custom_tags = 0
        if "ai_work_tags" in tables:
            custom_work_ids = [
                int(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT work_id FROM ai_work_tags WHERE tag_source = 'custom'"
                ).fetchall()
            ]
            if custom_work_ids:
                cur = conn.execute("DELETE FROM ai_work_tags WHERE tag_source = 'custom'")
                removed_custom_tags = int(cur.rowcount or 0)

        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        if cur_ver < TARGET_SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {TARGET_SCHEMA_VERSION}")
        conn.execute("PRAGMA optimize;")
        conn.commit()
    finally:
        conn.close()

    if custom_work_ids:
        try:
            from core.db.ai_tag_ops import sync_works_fts_batch
            from core.db.database import MediaDatabase

            db_inst = MediaDatabase(db_path)
            try:
                sync_works_fts_batch(db_inst, custom_work_ids)
            finally:
                db_inst.close_all()
        except Exception:
            pass

    return {
        "db": label,
        "skipped": False,
        "dropped_columns": dropped_cols,
        "removed_custom_tags": removed_custom_tags,
    }


def _cleanup_settings_file(project_root: str) -> bool:
    settings_path = os.path.join(os.path.abspath(project_root), "data", "app_settings.json")
    if not os.path.isfile(settings_path):
        return False
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return False
    if not isinstance(data, dict) or not isinstance(data.get("ai_tagging"), dict):
        return False
    ai_cfg = data["ai_tagging"]
    changed = False
    for k in _DEPRECATED_AI_CONFIG_KEYS:
        if k in ai_cfg:
            ai_cfg.pop(k, None)
            changed = True
    if not changed:
        return False
    tmp_path = f"{settings_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, settings_path)
    return True


def _settings_needs_cleanup(project_root: str) -> bool:
    settings_path = os.path.join(os.path.abspath(project_root), "data", "app_settings.json")
    if not os.path.isfile(settings_path):
        return False
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return False
    ai_cfg = data.get("ai_tagging") if isinstance(data, dict) else None
    return isinstance(ai_cfg, dict) and any(k in ai_cfg for k in _DEPRECATED_AI_CONFIG_KEYS)


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    dbs = _discover_media_dbs(root)
    pending_dbs = [p for p in dbs if _db_needs_migration(p)]
    index_dirs = _discover_ai_index_dirs(root)
    obsolete_files = _discover_obsolete_tagger_files(root)
    settings_dirty = _settings_needs_cleanup(root)

    if not pending_dbs and not index_dirs and not obsolete_files and not settings_dirty:
        if progress_cb:
            progress_cb("各插件数据库与本地目录已符合 Schema v12，跳过迁移。")
        return {
            "databases": [],
            "removed_index_dirs": [],
            "removed_files": [],
            "settings_cleaned": False,
            "skipped": True,
        }

    if pending_dbs:
        from tools.migrations.runner import create_migration_backup

        create_migration_backup(root, "031_remove_siglip_and_vector_indexes", list(pending_dbs))

    results: list[dict[str, Any]] = []
    for db_path in pending_dbs:
        results.append(_migrate_single_db(db_path, progress_cb=progress_cb))

    removed_dirs: list[str] = []
    failed_dirs: list[str] = []
    for idx_dir in index_dirs:
        if progress_cb:
            progress_cb(f"正在清理废弃向量索引目录: {os.path.relpath(idx_dir, root)}")
        try:
            shutil.rmtree(idx_dir)
            removed_dirs.append(os.path.relpath(idx_dir, root))
        except OSError:
            failed_dirs.append(os.path.relpath(idx_dir, root))

    removed_files: list[str] = []
    for fpath in obsolete_files:
        try:
            os.remove(fpath)
            removed_files.append(os.path.relpath(fpath, root))
        except OSError:
            pass

    tagger_dir = os.path.join(root, "data", "ai_tagger")
    if os.path.isdir(tagger_dir):
        try:
            if not os.listdir(tagger_dir):
                os.rmdir(tagger_dir)
        except OSError:
            pass

    settings_cleaned = _cleanup_settings_file(root) if settings_dirty else False

    return {
        "databases": results,
        "removed_index_dirs": removed_dirs,
        "failed_index_dirs": failed_dirs,
        "removed_files": removed_files,
        "settings_cleaned": settings_cleaned,
        "skipped": False,
    }
