"""插件文件夹同盘隔离移入回收站、还原与清除操作。"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import time
from typing import TYPE_CHECKING, Any

from .rating_filter import is_rating_allowed
from .trash_folder_fs import (
    TRASH_DIR_NAME,
    _INVALID_DIR_CHARS_RE,
    _cleanup_empty_parents,
    _cleanup_empty_trash_root,
    _is_link_or_junction,
    _safe_dir_name,
    _safe_remove_trashed_dir,
    _validate_rel_inside_root,
)
from .trash_folder_queries import (
    attach_folder_previews,
    get_trash_folder_works as _get_trash_folder_works,
    remap_rel_path_to_trash_folder,
)

if TYPE_CHECKING:
    from .database import MediaDatabase

logger = logging.getLogger(__name__)

DEFAULT_FOLDER_TRASH_RETENTION_DAYS = 30


class FolderTrashConflictError(RuntimeError):
    """文件夹正在被占用、目标路径冲突或状态冲突时抛出的 409 业务异常。"""


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    try:
        parsed = json.loads(raw or "")
        if isinstance(parsed, type(default)):
            return parsed
    except Exception:
        pass
    return default


def _serialize_folder_row(row: sqlite3.Row, *, now_ts: int | None = None) -> dict[str, Any]:
    ts_now = int(now_ts if now_ts is not None else time.time())
    expires_at = int(row["expires_at"] or 0)
    remaining_sec = max(0, expires_at - ts_now)
    remaining_days = max(0, int(math.ceil(remaining_sec / 86400.0))) if remaining_sec > 0 else 0
    cfg_restore = _safe_json_loads(row["config_restore_json"], {})
    return {
        "id": int(row["id"]),
        "item_kind": "folder",
        "source": str(row["source"] or "").strip().lower(),
        "creator_id": int(row["creator_id"]),
        "handle": str(row["handle"] or ""),
        "display_name": str(row["display_name"] or ""),
        "folder_rel_path": str(row["folder_rel_path"] or ""),
        "trashed_rel_path": str(row["trashed_rel_path"] or ""),
        "group_type": str(row["group_type"] or ""),
        "favcat": int(row["favcat"] if row["favcat"] is not None else -1),
        "is_likes_folder": bool(row["is_likes_folder"]),
        "online_unfavorite": bool(row["online_unfavorite"]),
        "config_restore": cfg_restore,
        "has_config_restore": bool(cfg_restore),
        "work_count": int(row["work_count"] or 0),
        "media_count": int(row["media_count"] or 0),
        "photo_count": int(row["photo_count"] or 0),
        "video_count": int(row["video_count"] or 0),
        "total_bytes": int(row["total_bytes"] or 0),
        "cover_work_row_id": int(row["cover_work_row_id"] or 0),
        "cover_rel_path": str(row["cover_rel_path"] or ""),
        "trashed_at": int(row["trashed_at"] or 0),
        "expires_at": expires_at,
        "remaining_days": remaining_days,
    }


def _collect_creator_active_stats(conn: sqlite3.Connection, creator_id: int) -> dict[str, Any]:
    st = conn.execute(
        """
        SELECT
            COUNT(DISTINCT w.id) AS work_count,
            COUNT(mf.id) AS media_count,
            COALESCE(SUM(CASE WHEN mf.id IS NOT NULL AND mf.media_type != 'video' THEN 1 ELSE 0 END), 0) AS photo_count,
            COALESCE(SUM(CASE WHEN mf.media_type = 'video' THEN 1 ELSE 0 END), 0) AS video_count,
            COALESCE(SUM(mf.file_size), 0) AS total_bytes
        FROM works w
        LEFT JOIN media_files mf ON mf.work_id = w.id
        WHERE w.creator_id = ? AND w.trashed_at = 0
        """,
        (creator_id,),
    ).fetchone()
    fav_row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM works WHERE creator_id = ? AND trashed_at = 0 AND is_favorite = 1",
        (creator_id,),
    ).fetchone()
    cover_row = conn.execute(
        """
        SELECT id, cover_rel_path
        FROM works
        WHERE creator_id = ? AND trashed_at = 0 AND cover_rel_path != ''
        ORDER BY published_at DESC, id DESC
        LIMIT 1
        """,
        (creator_id,),
    ).fetchone()
    if cover_row is None:
        cover_row = conn.execute(
            """
            SELECT id, cover_rel_path
            FROM works
            WHERE creator_id = ? AND cover_rel_path != ''
            ORDER BY published_at DESC, id DESC
            LIMIT 1
            """,
            (creator_id,),
        ).fetchone()
    return {
        "work_count": int(st["work_count"] or 0) if st else 0,
        "media_count": int(st["media_count"] or 0) if st else 0,
        "photo_count": int(st["photo_count"] or 0) if st else 0,
        "video_count": int(st["video_count"] or 0) if st else 0,
        "total_bytes": int(st["total_bytes"] or 0) if st else 0,
        "local_favorite_count": int(fav_row["cnt"] or 0) if fav_row else 0,
        "cover_work_row_id": int(cover_row["id"]) if cover_row else 0,
        "cover_rel_path": str(cover_row["cover_rel_path"] or "") if cover_row else "",
    }


def get_folder_trash_preview(db: "MediaDatabase", creator_id: int) -> dict[str, Any] | None:
    """获取创作者文件夹移入回收站前的统计与元数据（包含未删与已删校验）。"""
    conn = db._get_conn()
    row = conn.execute("SELECT * FROM creators WHERE id = ?", (int(creator_id),)).fetchone()
    if row is None or int(row["trashed_at"] or 0) > 0:
        return None
    stats = _collect_creator_active_stats(conn, int(creator_id))
    d = dict(row)
    d.update(stats)
    d["library_root"] = db.get_library_root()
    return d


def count_trash_folders(db: "MediaDatabase", *, source: str | None = None) -> int:
    conn = db._get_conn()
    if source:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM trash_folders WHERE source = ?",
            (str(source).strip().lower(),),
        ).fetchone()
    else:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM trash_folders").fetchone()
    return int(row["cnt"] or 0)


def list_trash_folders(
    db: "MediaDatabase",
    *,
    source: str | None = None,
    now_ts: int | None = None,
) -> list[dict[str, Any]]:
    conn = db._get_conn()
    if source:
        rows = conn.execute(
            "SELECT * FROM trash_folders WHERE source = ? ORDER BY trashed_at DESC, id DESC",
            (str(source).strip().lower(),),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM trash_folders ORDER BY trashed_at DESC, id DESC"
        ).fetchall()
    ts_now = int(now_ts if now_ts is not None else time.time())
    items = [_serialize_folder_row(r, now_ts=ts_now) for r in rows]
    return attach_folder_previews(conn, db, items)


def get_trash_folder_works(
    db: "MediaDatabase",
    folder_id: int,
    *,
    offset: int = 0,
    limit: int = 60,
    now_ts: int | None = None,
) -> dict[str, Any] | None:
    """分页查询单个回收站文件夹内的作品列表，附带文件夹摘要与预览图。"""
    return _get_trash_folder_works(
        db,
        folder_id,
        serialize_folder_fn=_serialize_folder_row,
        offset=offset,
        limit=limit,
        now_ts=now_ts,
    )


def move_folder_to_trash(
    db: "MediaDatabase",
    creator_id: int,
    *,
    is_likes_folder: bool = False,
    online_unfavorite: bool = False,
    config_restore: dict[str, Any] | None = None,
    retention_days: int = DEFAULT_FOLDER_TRASH_RETENTION_DAYS,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """将创作者文件夹同盘原子隔离至 .phanes_trash/ 并软删除对应数据库记录。"""
    cid = int(creator_id)
    conn = db._get_conn()
    crow = conn.execute("SELECT * FROM creators WHERE id = ?", (cid,)).fetchone()
    if crow is None:
        raise KeyError(f"文件夹不存在: creator_id={cid}")
    source = str(crow["source"] or "").strip().lower()
    if source == "local":
        raise ValueError("本地图库不支持删除文件夹到回收站")
    if int(crow["trashed_at"] or 0) > 0:
        raise FolderTrashConflictError("该文件夹已在回收站中")

    library_root = db.get_library_root()
    raw_folder_rel = str(crow["folder_rel_path"] or "").strip()
    norm_rel, abs_dir = _validate_rel_inside_root(library_root, raw_folder_rel, reject_trash_dir=True)

    ts = int(now_ts if now_ts is not None else time.time())
    days = max(1, int(retention_days or DEFAULT_FOLDER_TRASH_RETENTION_DAYS))
    expires_at = ts + days * 86400

    moved_physical = False
    trashed_rel_path = ""
    trashed_abs_dir = ""
    if os.path.exists(abs_dir):
        if not os.path.isdir(abs_dir):
            raise FolderTrashConflictError("目标路径不是目录，无法移入回收站")
        trash_root = os.path.join(os.path.abspath(library_root), TRASH_DIR_NAME)
        os.makedirs(trash_root, exist_ok=True)
        safe_name = _safe_dir_name(os.path.basename(abs_dir) or str(crow["handle"] or "folder"))
        base_name = f"{ts}_{cid}_{safe_name}"
        cand_name = base_name
        suffix = 1
        while os.path.exists(os.path.join(trash_root, cand_name)):
            cand_name = f"{base_name}_{suffix}"
            suffix += 1
        trashed_rel_path = f"{TRASH_DIR_NAME}/{cand_name}"
        trashed_abs_dir = os.path.join(trash_root, cand_name)
        try:
            os.replace(abs_dir, trashed_abs_dir)
            moved_physical = True
        except (PermissionError, OSError) as exc:
            raise FolderTrashConflictError(f"文件夹正被占用或无法移入回收站: {exc}") from exc
        _cleanup_empty_parents(os.path.dirname(abs_dir), library_root)

    cfg_restore_json = json.dumps(config_restore, ensure_ascii=False) if isinstance(config_restore, dict) and config_restore else ""

    try:
        with db._write_lock:
            wconn = db._get_conn()
            try:
                cur_crow = wconn.execute("SELECT trashed_at FROM creators WHERE id = ?", (cid,)).fetchone()
                if cur_crow is None:
                    raise KeyError(f"文件夹不存在: creator_id={cid}")
                if int(cur_crow["trashed_at"] or 0) > 0:
                    raise FolderTrashConflictError("该文件夹已在回收站中")

                stats = _collect_creator_active_stats(wconn, cid)
                w_rows = wconn.execute(
                    "SELECT id FROM works WHERE creator_id = ? AND trashed_at = 0",
                    (cid,),
                ).fetchall()
                work_ids = [int(r["id"]) for r in w_rows]

                cur = wconn.execute(
                    """
                    INSERT INTO trash_folders(
                        source, creator_id, handle, display_name,
                        folder_rel_path, trashed_rel_path, group_type, favcat,
                        is_likes_folder, online_unfavorite, config_restore_json,
                        work_count, media_count, photo_count, video_count, total_bytes,
                        cover_work_row_id, cover_rel_path, trashed_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        source,
                        cid,
                        str(crow["handle"] or ""),
                        str(crow["display_name"] or ""),
                        norm_rel,
                        trashed_rel_path,
                        str(crow["group_type"] or ""),
                        int(crow["favcat"] if crow["favcat"] is not None else -1),
                        1 if is_likes_folder else 0,
                        1 if online_unfavorite else 0,
                        cfg_restore_json,
                        stats["work_count"],
                        stats["media_count"],
                        stats["photo_count"],
                        stats["video_count"],
                        stats["total_bytes"],
                        stats["cover_work_row_id"],
                        stats["cover_rel_path"],
                        ts,
                        expires_at,
                    ),
                )
                folder_trash_id = int(cur.lastrowid)
                wconn.execute("UPDATE creators SET trashed_at = ? WHERE id = ?", (ts, cid))
                wconn.execute(
                    "UPDATE works SET trashed_at = ? WHERE creator_id = ? AND trashed_at = 0",
                    (ts, cid),
                )
                chunk_size = 500
                for i in range(0, len(work_ids), chunk_size):
                    chunk = work_ids[i : i + chunk_size]
                    ph = ",".join("?" for _ in chunk)
                    wconn.execute(f"DELETE FROM works_fts WHERE rowid IN ({ph})", chunk)
                    wconn.execute(f"DELETE FROM works_fts_short WHERE rowid IN ({ph})", chunk)

                frow = wconn.execute("SELECT * FROM trash_folders WHERE id = ?", (folder_trash_id,)).fetchone()
                wconn.commit()
            except Exception:
                wconn.rollback()
                raise
        db._invalidate_media_path_cache()
        return _serialize_folder_row(frow, now_ts=ts)
    except Exception:
        if moved_physical and trashed_abs_dir and os.path.exists(trashed_abs_dir):
            try:
                os.makedirs(os.path.dirname(abs_dir), exist_ok=True)
                os.replace(trashed_abs_dir, abs_dir)
                _cleanup_empty_trash_root(library_root)
            except OSError as rb_exc:
                logger.error("回滚隔离目录失败 (%s -> %s): %s", trashed_abs_dir, abs_dir, rb_exc)
        raise


def restore_trash_folder(db: "MediaDatabase", folder_trash_id: int) -> dict[str, Any]:
    """还原单个回收站文件夹（物理移回原位，仅还原随文件夹一起删除的非单删作品）。"""
    fid = int(folder_trash_id)
    conn = db._get_conn()
    frow = conn.execute("SELECT * FROM trash_folders WHERE id = ?", (fid,)).fetchone()
    if frow is None:
        raise KeyError(f"回收站文件夹不存在: id={fid}")

    library_root = db.get_library_root()
    folder_rel = str(frow["folder_rel_path"] or "").strip()
    trashed_rel = str(frow["trashed_rel_path"] or "").strip()
    cid = int(frow["creator_id"])
    folder_trashed_at = int(frow["trashed_at"] or 0)

    moved_back = False
    trashed_abs = ""
    target_abs = ""
    if trashed_rel and library_root:
        _, trashed_abs = _validate_rel_inside_root(library_root, trashed_rel, reject_trash_dir=False)
        _, target_abs = _validate_rel_inside_root(library_root, folder_rel, reject_trash_dir=True)
        if os.path.exists(trashed_abs):
            if os.path.exists(target_abs):
                raise FolderTrashConflictError(
                    f"原路径已存在同名目录「{folder_rel}」，无法自动覆盖还原"
                )
            try:
                os.makedirs(os.path.dirname(target_abs), exist_ok=True)
                os.replace(trashed_abs, target_abs)
                moved_back = True
            except (PermissionError, OSError) as exc:
                raise FolderTrashConflictError(f"无法将文件夹移回原路径: {exc}") from exc

    cfg_restore = _safe_json_loads(frow["config_restore_json"], {})
    try:
        with db._write_lock:
            wconn = db._get_conn()
            try:
                wconn.execute("DELETE FROM trash_folders WHERE id = ?", (fid,))
                wconn.execute("UPDATE creators SET trashed_at = 0 WHERE id = ?", (cid,))
                w_rows = wconn.execute(
                    """
                    SELECT id FROM works
                    WHERE creator_id = ? AND trashed_at = ?
                      AND id NOT IN (SELECT work_row_id FROM trash_items)
                    """,
                    (cid, folder_trashed_at),
                ).fetchall()
                restore_wids = [int(r["id"]) for r in w_rows]
                chunk_size = 500
                for i in range(0, len(restore_wids), chunk_size):
                    chunk = restore_wids[i : i + chunk_size]
                    ph = ",".join("?" for _ in chunk)
                    wconn.execute(f"UPDATE works SET trashed_at = 0 WHERE id IN ({ph})", chunk)
                for wid in restore_wids:
                    db._sync_work_fts(wconn, wid)
                db._refresh_creator_stats(wconn, cid)
                wconn.commit()
            except Exception:
                wconn.rollback()
                raise
        db._invalidate_media_path_cache()
        if library_root:
            _cleanup_empty_trash_root(library_root)
        return {
            "id": fid,
            "source": str(frow["source"] or "").strip().lower(),
            "creator_id": cid,
            "handle": str(frow["handle"] or ""),
            "display_name": str(frow["display_name"] or ""),
            "folder_rel_path": folder_rel,
            "restored_work_count": len(restore_wids),
            "config_restore": cfg_restore,
        }
    except Exception:
        if moved_back and target_abs and trashed_abs and os.path.exists(target_abs):
            try:
                os.makedirs(os.path.dirname(trashed_abs), exist_ok=True)
                os.replace(target_abs, trashed_abs)
            except OSError as rb_exc:
                logger.error("回滚还原目录失败 (%s -> %s): %s", target_abs, trashed_abs, rb_exc)
        raise


def collect_folder_purge_candidates(
    db: "MediaDatabase",
    folder_ids: list[int] | None = None,
    *,
    only_expired: bool = False,
    now_ts: int | None = None,
) -> list[dict[str, Any]]:
    """收集待彻底清除的回收站文件夹，并筛选无他夹副本的待取消在线收藏作品。"""
    conn = db._get_conn()
    ts = int(now_ts if now_ts is not None else time.time())
    if folder_ids is not None:
        clean_ids = [int(x) for x in folder_ids if int(x) > 0]
        if not clean_ids:
            return []
        ph = ",".join("?" for _ in clean_ids)
        rows = conn.execute(
            f"SELECT * FROM trash_folders WHERE id IN ({ph}) ORDER BY trashed_at ASC, id ASC",
            clean_ids,
        ).fetchall()
    elif only_expired:
        rows = conn.execute(
            "SELECT * FROM trash_folders WHERE expires_at <= ? ORDER BY trashed_at ASC, id ASC",
            (ts,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM trash_folders ORDER BY trashed_at ASC, id ASC"
        ).fetchall()

    out: list[dict[str, Any]] = []
    for r in rows:
        item = _serialize_folder_row(r, now_ts=ts)
        cid = int(item["creator_id"])
        unfav_works: list[dict[str, Any]] = []
        if item["online_unfavorite"]:
            w_rows = conn.execute(
                """
                SELECT w.id, w.source, w.work_id, w.source_url, w.creator_id,
                       w.author_handle, w.author_name, w.extra_metadata_json
                FROM works w
                WHERE w.creator_id = ?
                  AND NOT EXISTS (
                      SELECT 1
                      FROM works w2
                      JOIN creators c2 ON c2.id = w2.creator_id
                      WHERE w2.source = w.source
                        AND w2.work_id = w.work_id
                        AND w2.creator_id != w.creator_id
                        AND c2.trashed_at = 0
                        AND w2.trashed_at = 0
                  )
                ORDER BY w.id ASC
                """,
                (cid,),
            ).fetchall()
            for wr in w_rows:
                unfav_works.append(
                    {
                        "id": int(wr["id"]),
                        "source": str(wr["source"] or "").strip().lower(),
                        "work_id": str(wr["work_id"] or "").strip(),
                        "source_url": str(wr["source_url"] or ""),
                        "creator_id": int(wr["creator_id"]),
                        "author_handle": str(wr["author_handle"] or ""),
                        "author_name": str(wr["author_name"] or ""),
                        "extra_metadata": _safe_json_loads(wr["extra_metadata_json"], {}),
                    }
                )
        item["unfav_works"] = unfav_works
        out.append(item)
    return out


def defer_trash_folder_expiry(
    db: "MediaDatabase",
    folder_id: int,
    *,
    defer_seconds: int = 86400,
    now_ts: int | None = None,
) -> bool:
    """远端取消收藏失败时顺延回收站文件夹到期时间，避免静默丢失。"""
    ts = int(now_ts if now_ts is not None else time.time())
    next_exp = ts + max(300, int(defer_seconds))
    with db._write_lock:
        conn = db._get_conn()
        cur = conn.execute(
            "UPDATE trash_folders SET expires_at = ? WHERE id = ?",
            (next_exp, int(folder_id)),
        )
        conn.commit()
        return cur.rowcount > 0


def purge_trash_folder(
    db: "MediaDatabase",
    folder_id: int,
    *,
    delete_disk: bool = True,
) -> dict[str, Any]:
    """彻底清除回收站文件夹（DB 外键级联删除 + 安全移除隔离目录）。"""
    fid = int(folder_id)
    library_root = db.get_library_root()
    with db._write_lock:
        conn = db._get_conn()
        try:
            frow = conn.execute("SELECT * FROM trash_folders WHERE id = ?", (fid,)).fetchone()
            if frow is None:
                raise KeyError(f"回收站文件夹不存在: id={fid}")
            cid = int(frow["creator_id"])
            source = str(frow["source"] or "").strip().lower()
            trashed_rel = str(frow["trashed_rel_path"] or "").strip()

            w_rows = conn.execute("SELECT id FROM works WHERE creator_id = ?", (cid,)).fetchall()
            work_ids = [int(r["id"]) for r in w_rows]
            chunk_size = 500
            for i in range(0, len(work_ids), chunk_size):
                chunk = work_ids[i : i + chunk_size]
                ph = ",".join("?" for _ in chunk)
                conn.execute(f"DELETE FROM works_fts WHERE rowid IN ({ph})", chunk)
                conn.execute(f"DELETE FROM works_fts_short WHERE rowid IN ({ph})", chunk)
            conn.execute("DELETE FROM creators WHERE id = ?", (cid,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    db._invalidate_media_path_cache()
    removed_files = _safe_remove_trashed_dir(library_root, trashed_rel) if (delete_disk and trashed_rel) else 0
    return {
        "id": fid,
        "source": source,
        "creator_id": cid,
        "removed_disk_files": removed_files,
        "purged_work_count": len(work_ids),
    }


def resolve_trashed_folder_media_path(
    db: "MediaDatabase",
    work_row_id: int,
    media_index: int = 0,
) -> dict[str, Any] | None:
    """若作品所属文件夹在回收站隔离目录内，将媒体路径前缀替换后返回真实磁盘路径（含分级过滤校验）。"""
    allowed_snap = getattr(db, "_allowed_ratings", None)
    if allowed_snap is not None and not allowed_snap:
        return None
    rf_join = "LEFT JOIN work_ai_summary was ON was.work_id = mf.work_id" if allowed_snap is not None else ""
    rf_col = ", was.rating_level AS _rf_rating_level" if allowed_snap is not None else ""
    conn = db._get_conn()
    row = conn.execute(
        f"""
        SELECT mf.id, mf.work_id, mf.rel_path, mf.media_type,
               mf.width, mf.height, mf.duration_ms, mf.file_size, mf.file_mtime,
               tf.folder_rel_path, tf.trashed_rel_path{rf_col}
        FROM media_files mf
        JOIN works w ON w.id = mf.work_id
        JOIN creators c ON c.id = w.creator_id
        JOIN trash_folders tf ON tf.creator_id = c.id
        {rf_join}
        WHERE mf.work_id = ? AND c.trashed_at > 0 AND tf.trashed_rel_path != ''
        ORDER BY CASE WHEN mf.media_index = ? THEN 0 ELSE 1 END, mf.media_index ASC
        LIMIT 1
        """,
        (int(work_row_id), int(media_index)),
    ).fetchone()
    if row is None:
        return None
    if allowed_snap is not None and not is_rating_allowed(row["_rf_rating_level"], allowed_snap):
        return None
    orig_prefix = str(row["folder_rel_path"] or "").replace("\\", "/").strip("/")
    trashed_prefix = str(row["trashed_rel_path"] or "").replace("\\", "/").strip("/")
    mapped_rel = remap_rel_path_to_trash_folder(str(row["rel_path"] or ""), orig_prefix, trashed_prefix)
    if not mapped_rel:
        return None
    library_root = db.get_library_root()
    if not library_root:
        return None
    try:
        _, full_path = _validate_rel_inside_root(library_root, mapped_rel, reject_trash_dir=False)
    except ValueError:
        return None
    return {
        "id": int(row["id"]),
        "full_path": full_path,
        "media_type": str(row["media_type"] or "image"),
        "width": int(row["width"] or 0),
        "height": int(row["height"] or 0),
        "duration_ms": int(row["duration_ms"] or 0),
        "file_size": int(row["file_size"] or 0),
        "file_mtime": int(row["file_mtime"] or 0),
        "folder_rel_path": orig_prefix,
        "trashed_rel_path": trashed_prefix,
        "library_root": library_root,
    }
