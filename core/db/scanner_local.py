"""本地文件夹图库发现与独立目录扫描器。"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
import time
from typing import Any

from ..media_probe import _GIF_EXTS, _IMAGE_EXTS, _VIDEO_EXTS, classify_media_ext
from ..plugin_sdk import DEFAULT_LIBRARY_ROOT_NAME
from .fts_batch import sync_works_fts_in_conn

LOCAL_SOURCE_ID = "local"
LOCAL_GROUP_NAME = "本地文件夹"
SUPPORTED_IMAGE_EXTS: frozenset[str] = frozenset(_IMAGE_EXTS)
SUPPORTED_VIDEO_EXTS: frozenset[str] = frozenset(_VIDEO_EXTS)
SUPPORTED_GIF_EXTS: frozenset[str] = frozenset(_GIF_EXTS)

_TEMP_SUFFIXES = (".part", ".tmp", ".downloading")
_TEMP_MARKERS = (".part.", ".tmp.", ".downloading.")
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


def _norm_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _dedupe_paths(raw_list: Any) -> list[str]:
    if not isinstance(raw_list, (list, tuple)):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in raw_list:
        if not isinstance(item, str) or not (cleaned := item.strip()):
            continue
        norm_p = os.path.normpath(cleaned)
        key = _norm_key(norm_p)
        if key not in seen:
            seen.add(key)
            out.append(norm_p)
    return out


def normalize_local_library_config(raw: Any) -> dict[str, list[str]]:
    """规范化 local_library 配置：去空白、统一分隔符并按大小写无关去重。"""
    src = raw if isinstance(raw, dict) else {}
    return {
        "folders": _dedupe_paths(src.get("folders")),
        "excluded_auto_folders": _dedupe_paths(src.get("excluded_auto_folders")),
    }


def resolve_effective_media_library_root(settings: dict[str, Any], project_root: str) -> str:
    """解析生效媒体库根目录；未配置时回落至项目根目录默认库名。"""
    raw_root = str((((settings or {}).get("plugins_global") or {}).get("paths") or {}).get("library_root") or "").strip()
    base = os.path.abspath(project_root)
    if not raw_root:
        return os.path.normpath(os.path.join(base, DEFAULT_LIBRARY_ROOT_NAME))
    return os.path.normpath(os.path.join(base, raw_root) if not os.path.isabs(raw_root) else os.path.abspath(raw_root))


def _is_same_or_nested(path_a: str, path_b: str) -> bool:
    """判断两路径是否相同或相互嵌套（跨盘符 ValueError 返回 False）。"""
    a, b = _norm_key(path_a), _norm_key(path_b)
    try:
        common = os.path.commonpath([a, b])
    except ValueError:
        return False
    return common == a or common == b


def get_plugin_occupied_dirs(plugin_manager: Any) -> list[str]:
    """收集所有已加载插件占用的媒体库目录绝对路径。"""
    plugins = getattr(plugin_manager, "plugins", None) if plugin_manager is not None else None
    if not isinstance(plugins, dict):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for plugin in plugins.values():
        getter = getattr(plugin, "get_library_path", None)
        if not callable(getter):
            continue
        try:
            raw_p = str(getter() or "").strip()
        except Exception:
            continue
        if not raw_p:
            continue
        norm_p = os.path.normpath(os.path.abspath(raw_p))
        key = _norm_key(norm_p)
        if key not in seen:
            seen.add(key)
            out.append(norm_p)
    return out


def is_plugin_occupied_dir(path: str, plugin_dirs: list[str]) -> bool:
    """若目标目录与任意插件媒体库重合、被包含或包含插件目录则返回 True。"""
    clean = str(path or "").strip()
    return bool(clean and plugin_dirs and any(_is_same_or_nested(clean, pd) for pd in plugin_dirs if str(pd or "").strip()))


def _is_reparse_or_symlink(entry: os.DirEntry[str]) -> bool:
    """检测符号链接或 Windows NTFS 目录联接 (junction / reparse point)。"""
    try:
        if entry.is_symlink():
            return True
    except OSError:
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if callable(is_junction):
        try:
            if is_junction(entry.path):
                return True
        except OSError:
            return True
    try:
        return bool(getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) & _REPARSE_ATTR)
    except OSError:
        return True


def discover_local_folders(settings: dict[str, Any], plugin_manager: Any, project_root: str) -> dict[str, Any]:
    """合并手动挂载目录与媒体库根目录下自动发现的非插件子目录。"""
    media_root = resolve_effective_media_library_root(settings, project_root)
    loc_cfg = normalize_local_library_config((settings or {}).get("local_library"))
    plugin_dirs = get_plugin_occupied_dirs(plugin_manager)
    excluded_keys = {_norm_key(p) for p in loc_cfg["excluded_auto_folders"]}
    folders: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for raw_path in loc_cfg["folders"]:
        abs_p = os.path.normpath(os.path.abspath(raw_path))
        key = _norm_key(abs_p)
        if key in seen_keys or is_plugin_occupied_dir(abs_p, plugin_dirs):
            continue
        seen_keys.add(key)
        folders.append({"path": abs_p, "name": os.path.basename(abs_p) or abs_p, "origin": "manual", "exists": os.path.isdir(abs_p)})

    if os.path.isdir(media_root):
        try:
            with os.scandir(media_root) as entries:
                for entry in sorted(entries, key=lambda e: e.name.lower()):
                    if entry.name.startswith(".") or _is_reparse_or_symlink(entry):
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    abs_p = os.path.normpath(os.path.abspath(entry.path))
                    key = _norm_key(abs_p)
                    if key in seen_keys or key in excluded_keys or is_plugin_occupied_dir(abs_p, plugin_dirs):
                        continue
                    seen_keys.add(key)
                    folders.append({"path": abs_p, "name": entry.name, "origin": "auto", "exists": True})
        except OSError:
            pass

    return {"media_library_root": media_root, "folders": folders, "excluded_auto_folders": loc_cfg["excluded_auto_folders"]}


def build_local_folder_handle(abs_path: str) -> str:
    """根据规范化绝对路径生成跨盘符防冲突的稳定创作者 handle。"""
    digest = hashlib.blake2b(_norm_key(abs_path).encode("utf-8"), digest_size=8).hexdigest()
    return f"local_{digest}"


def _build_local_work_id(rel_sub: str) -> str:
    return f"lf_{hashlib.blake2b(rel_sub.lower().encode('utf-8'), digest_size=10).hexdigest()}"


def _is_temp_artifact(filename: str) -> bool:
    low = filename.lower()
    return low.endswith(_TEMP_SUFFIXES) or any(mark in low for mark in _TEMP_MARKERS)


def _walk_folder_media_files(root_abs: str, *, stop_event: threading.Event | None = None) -> tuple[list[tuple[str, str, int, int]], bool]:
    """迭代递归扫描本地文件夹，跳过隐藏项、联接/符号链接、临时与 0 字节文件。"""
    results: list[tuple[str, str, int, int]] = []
    stack: list[str] = [root_abs]
    while stack:
        if stop_event is not None and stop_event.is_set():
            return results, True
        cur_dir = stack.pop()
        try:
            with os.scandir(cur_dir) as entries:
                for entry in entries:
                    if stop_event is not None and stop_event.is_set():
                        return results, True
                    name = entry.name
                    if not name or name.startswith(".") or _is_reparse_or_symlink(entry):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    if _is_temp_artifact(name) or classify_media_ext(name) is None:
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_size <= 0:
                        continue
                    full_abs = os.path.normpath(os.path.abspath(entry.path))
                    rel_sub = os.path.relpath(full_abs, root_abs).replace("\\", "/")
                    results.append((rel_sub, full_abs.replace("\\", "/"), int(st.st_size), int(st.st_mtime)))
        except OSError:
            continue
    results.sort(key=lambda item: item[0].lower())
    return results, False


def _delete_creator_db_only(conn: Any, creator_id: int) -> tuple[int, int]:
    """仅删除数据库记录与 FTS 索引，绝不触碰任何磁盘文件。"""
    wids = [int(r["id"]) for r in conn.execute("SELECT id FROM works WHERE creator_id = ?", (creator_id,)).fetchall()]
    media_cnt = 0
    if wids:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM media_files WHERE work_id IN (SELECT value FROM json_each(?))",
            (json.dumps(wids),),
        ).fetchone()
        media_cnt = int(row["cnt"] or 0) if row is not None else 0
        conn.executemany("DELETE FROM works_fts WHERE rowid = ?", [(wid,) for wid in wids])
        conn.executemany("DELETE FROM works_fts_short WHERE rowid = ?", [(wid,) for wid in wids])
    conn.execute("DELETE FROM creators WHERE id = ?", (creator_id,))
    return len(wids), media_cnt


def remove_local_folder_from_db(local_db: Any, abs_path: str) -> dict[str, int]:
    """仅从 local 数据库删除指定文件夹记录（严禁删除磁盘文件）。"""
    handle = build_local_folder_handle(abs_path)
    with local_db._write_lock:
        conn = local_db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            crow = conn.execute("SELECT id FROM creators WHERE source = ? AND handle = ?", (LOCAL_SOURCE_ID, handle)).fetchone()
            if crow is None:
                conn.rollback()
                return {"removed_creators": 0, "removed_works": 0, "removed_media_files": 0}
            removed_works, removed_media = _delete_creator_db_only(conn, int(crow["id"]))
            conn.commit()
            local_db._clear_media_path_cache_unlocked()
            return {"removed_creators": 1, "removed_works": removed_works, "removed_media_files": removed_media}
        except Exception:
            conn.rollback()
            raise


def _refresh_local_creator_stats(conn: Any, creator_id: int) -> None:
    st = conn.execute(
        """
        SELECT COUNT(DISTINCT w.id) AS wc, COUNT(mf.id) AS mc,
               COALESCE(SUM(CASE WHEN mf.id IS NOT NULL AND mf.media_type != 'video' THEN 1 ELSE 0 END), 0) AS pc,
               COALESCE(SUM(CASE WHEN mf.media_type = 'video' THEN 1 ELSE 0 END), 0) AS vc,
               COALESCE(SUM(mf.file_size), 0) AS tb
        FROM works w LEFT JOIN media_files mf ON mf.work_id = w.id
        WHERE w.creator_id = ? AND w.trashed_at = 0
        """,
        (creator_id,),
    ).fetchone()
    conn.execute(
        "UPDATE creators SET work_count=?, media_count=?, photo_count=?, video_count=?, total_bytes=? WHERE id=?",
        (int(st["wc"] or 0), int(st["mc"] or 0), int(st["pc"] or 0), int(st["vc"] or 0), int(st["tb"] or 0), creator_id),
    )


def _upsert_local_creator(conn: Any, handle: str, abs_p: str, origin: str, now_ts: int) -> int:
    display_name = os.path.basename(abs_p) or abs_p
    folder_slash = abs_p.replace("\\", "/")
    raw_profile = json.dumps({"origin": origin, "abs_path": abs_p}, ensure_ascii=False)
    crow = conn.execute("SELECT id FROM creators WHERE source = ? AND handle = ?", (LOCAL_SOURCE_ID, handle)).fetchone()
    if crow is None:
        cur = conn.execute(
            "INSERT INTO creators(source, handle, display_name, folder_rel_path, group_name, group_type, raw_profile_json, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'local_folder', ?, ?)",
            (LOCAL_SOURCE_ID, handle, display_name, folder_slash, LOCAL_GROUP_NAME, raw_profile, now_ts),
        )
        return int(cur.lastrowid)
    cid = int(crow["id"])
    conn.execute(
        "UPDATE creators SET display_name=?, folder_rel_path=?, group_name=?, group_type='local_folder', raw_profile_json=?, updated_at=? WHERE id=?",
        (display_name, folder_slash, LOCAL_GROUP_NAME, raw_profile, now_ts, cid),
    )
    return cid


def scan_local_folders_into_db(
    local_db: Any,
    folders: list[dict[str, Any]],
    *,
    stop_event: threading.Event | None = None,
) -> dict[str, Any]:
    """将本地文件夹增量扫描入库；单文件即单作品，绝不删除磁盘文件。"""
    t0 = time.perf_counter()
    active_entries: list[tuple[str, str, str]] = []
    active_handles: set[str] = set()
    walked_by_handle: dict[str, list[tuple[str, str, int, int]]] = {}
    scanned_folders = scanned_files = new_works = removed_works = removed_folders = 0

    def _aborted_payload() -> dict[str, Any]:
        return {
            "ok": False, "aborted": True, "source": LOCAL_SOURCE_ID,
            "scanned_folders": scanned_folders, "scanned_files": scanned_files,
            "new_works": 0, "removed_works": 0, "removed_folders": 0,
            "elapsed_sec": round(time.perf_counter() - t0, 3),
        }

    for raw in folders or ():
        if stop_event is not None and stop_event.is_set():
            return _aborted_payload()
        raw_path = str(raw.get("path") or "").strip() if isinstance(raw, dict) else ""
        if not raw_path:
            continue
        abs_p = os.path.normpath(os.path.abspath(raw_path))
        handle = build_local_folder_handle(abs_p)
        if handle in active_handles:
            continue
        active_handles.add(handle)
        origin = "manual" if str(raw.get("origin") or "").strip().lower() == "manual" else "auto"
        if not os.path.isdir(abs_p):
            continue
        files, aborted = _walk_folder_media_files(abs_p, stop_event=stop_event)
        if aborted:
            return _aborted_payload()
        active_entries.append((handle, abs_p, origin))
        walked_by_handle[handle] = files
        scanned_folders += 1
        scanned_files += len(files)

    now_ts = int(time.time())
    with local_db._write_lock:
        conn = local_db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            for crow in conn.execute("SELECT id, handle FROM creators WHERE source = ?", (LOCAL_SOURCE_ID,)).fetchall():
                if str(crow["handle"] or "") not in active_handles:
                    wc, _ = _delete_creator_db_only(conn, int(crow["id"]))
                    removed_works += wc
                    removed_folders += 1

            fts_work_ids: list[int] = []
            for handle, abs_p, origin in active_entries:
                display_name = os.path.basename(abs_p) or abs_p
                creator_id = _upsert_local_creator(conn, handle, abs_p, origin, now_ts)
                existing_works = {
                    str(r["work_id"]): int(r["id"])
                    for r in conn.execute("SELECT id, work_id FROM works WHERE source = ? AND creator_id = ?", (LOCAL_SOURCE_ID, creator_id)).fetchall()
                }
                existing_media = {
                    int(r["work_id"]): (int(r["id"]), str(r["rel_path"]), int(r["file_size"]), int(r["file_mtime"]))
                    for r in conn.execute(
                        "SELECT mf.id, mf.work_id, mf.rel_path, mf.file_size, mf.file_mtime "
                        "FROM media_files mf JOIN works w ON w.id = mf.work_id WHERE w.creator_id = ? AND mf.media_index = 0",
                        (creator_id,),
                    ).fetchall()
                }
                seen_wids: set[int] = set()
                for rel_sub, full_slash, fsize, fmtime in walked_by_handle[handle]:
                    work_id = _build_local_work_id(rel_sub)
                    m_type = classify_media_ext(full_slash) or "image"
                    has_vid = 1 if m_type == "video" else 0
                    title = os.path.splitext(os.path.basename(rel_sub))[0]
                    w_row_id = existing_works.get(work_id)
                    if w_row_id is None:
                        wcur = conn.execute(
                            "INSERT INTO works(source, work_id, creator_id, author_handle, author_name, title, published_at, crawled_at, "
                            "media_count, has_video, cover_rel_path, cover_type, cover_width, cover_height, cover_duration_ms, cover_file_size) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 1000, 1000, 0, ?)",
                            (LOCAL_SOURCE_ID, work_id, creator_id, handle, display_name, title, fmtime, fmtime, has_vid, full_slash, m_type, fsize),
                        )
                        w_row_id = int(wcur.lastrowid)
                        conn.execute(
                            "INSERT INTO media_files(work_id, media_index, rel_path, media_type, width, height, duration_ms, bitrate, file_size, file_mtime) "
                            "VALUES (?, 0, ?, ?, 0, 0, 0, 0, ?, ?)",
                            (w_row_id, full_slash, m_type, fsize, fmtime),
                        )
                        existing_works[work_id] = w_row_id
                        fts_work_ids.append(w_row_id)
                        new_works += 1
                    else:
                        em = existing_media.get(w_row_id)
                        if em is None:
                            conn.execute(
                                "INSERT INTO media_files(work_id, media_index, rel_path, media_type, width, height, duration_ms, bitrate, file_size, file_mtime) "
                                "VALUES (?, 0, ?, ?, 0, 0, 0, 0, ?, ?)",
                                (w_row_id, full_slash, m_type, fsize, fmtime),
                            )
                            fts_work_ids.append(w_row_id)
                        elif em[1] != full_slash or em[2] != fsize or em[3] != fmtime:
                            chg = em[2] != fsize or em[3] != fmtime
                            conn.execute(
                                "UPDATE media_files SET rel_path=?, media_type=?, width=CASE WHEN ? THEN 0 ELSE width END, "
                                "height=CASE WHEN ? THEN 0 ELSE height END, duration_ms=CASE WHEN ? THEN 0 ELSE duration_ms END, "
                                "bitrate=CASE WHEN ? THEN 0 ELSE bitrate END, file_size=?, file_mtime=? WHERE id=?",
                                (full_slash, m_type, chg, chg, chg, chg, fsize, fmtime, em[0]),
                            )
                            conn.execute(
                                "UPDATE works SET title=?, published_at=?, crawled_at=?, media_count=1, has_video=?, cover_rel_path=?, cover_type=?, "
                                "cover_width=CASE WHEN ? THEN 1000 ELSE cover_width END, cover_height=CASE WHEN ? THEN 1000 ELSE cover_height END, "
                                "cover_duration_ms=CASE WHEN ? THEN 0 ELSE cover_duration_ms END, cover_file_size=? WHERE id=?",
                                (title, fmtime, fmtime, has_vid, full_slash, m_type, chg, chg, chg, fsize, w_row_id),
                            )
                            fts_work_ids.append(w_row_id)
                    seen_wids.add(w_row_id)

                stale_wids = [wid for wid in existing_works.values() if wid not in seen_wids]
                if stale_wids:
                    conn.executemany("DELETE FROM works_fts WHERE rowid = ?", [(wid,) for wid in stale_wids])
                    conn.executemany("DELETE FROM works_fts_short WHERE rowid = ?", [(wid,) for wid in stale_wids])
                    conn.executemany("DELETE FROM works WHERE id = ?", [(wid,) for wid in stale_wids])
                    removed_works += len(stale_wids)
                _refresh_local_creator_stats(conn, creator_id)

            if fts_work_ids:
                sync_works_fts_in_conn(conn, fts_work_ids, skip_ai_tags=True)
            conn.commit()
            local_db._clear_media_path_cache_unlocked()
        except Exception:
            conn.rollback()
            raise

    return {
        "ok": True, "source": LOCAL_SOURCE_ID,
        "scanned_folders": scanned_folders, "scanned_files": scanned_files,
        "new_works": new_works, "removed_works": removed_works, "removed_folders": removed_folders,
        "elapsed_sec": round(time.perf_counter() - t0, 3),
    }
