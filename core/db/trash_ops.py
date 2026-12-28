"""回收站（垃圾桶）分库持久化操作模块 (core/db/trash_ops.py)。

采用独立协作函数设计（不向 MediaDatabase 叠加 Mixin）：
- 作品执行「删除 / 加入黑名单 / 取消收藏」时软删除进入 trash_items（默认 30 天到期）；
- 支持通过声明式能力或操作类型自动联动同 work_id 跨多收藏夹副本（共享 group_key）；
- 还原时毫秒级 0 磁盘拷贝无损恢复并撤销黑名单、重建 FTS 与创作者统计；
- 彻底清除时按 group_key/(source, work_id) 合并远端取消收藏并一并清理磁盘文件与数据库行。
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import time
from typing import TYPE_CHECKING, Any, Callable

from .queries_audio import has_companion_audio
from .rating_filter import rating_filter_exists_clause

if TYPE_CHECKING:
    from .database import MediaDatabase

logger = logging.getLogger(__name__)

DEFAULT_TRASH_RETENTION_DAYS = 30
VALID_TRASH_ACTIONS = frozenset({"delete", "blacklist", "unfavorite"})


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


def _is_favorites_creator(
    creator_row: dict[str, Any],
    *,
    favorites_subdir_name: str = "",
    folder_role_checker: Callable[[dict[str, Any]], bool] | None = None,
) -> bool:
    if folder_role_checker is not None:
        try:
            if folder_role_checker(creator_row):
                return True
        except Exception:
            pass
    group_type = str(creator_row.get("group_type") or "").strip().lower()
    if group_type == "favorites":
        return True
    handle = str(creator_row.get("handle") or "").strip().lower()
    if handle in ("favorites", "likes", "bookmarks") or handle.startswith(("favorites_", "fav_", "favcat_")):
        return True
    folder_rel = str(creator_row.get("folder_rel_path") or "").replace("\\", "/").strip("/")
    sub = str(favorites_subdir_name or "").replace("\\", "/").strip("/")
    if sub and (folder_rel == sub or folder_rel.startswith(f"{sub}/")):
        return True
    return False


def get_trash_info_for_work(conn: sqlite3.Connection, work_row_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT id, source, work_row_id, work_id, action_type, group_key,
               action_payload_json, trashed_at, expires_at
        FROM trash_items
        WHERE work_row_id = ?
        """,
        (int(work_row_id),),
    ).fetchone()
    if row is None:
        return None
    now_ts = int(time.time())
    expires_at = int(row["expires_at"] or 0)
    remaining_sec = max(0, expires_at - now_ts)
    return {
        "trash_id": int(row["id"]),
        "action_type": str(row["action_type"] or "delete"),
        "group_key": str(row["group_key"] or ""),
        "action_payload": _safe_json_loads(row["action_payload_json"], {}),
        "trashed_at": int(row["trashed_at"] or 0),
        "expires_at": expires_at,
        "remaining_days": max(0, int(math.ceil(remaining_sec / 86400.0))) if remaining_sec > 0 else 0,
    }


def move_works_to_trash(
    db: "MediaDatabase",
    work_row_ids: list[int],
    *,
    action_type: str,
    action_payload: dict[str, Any] | None = None,
    retention_days: int = DEFAULT_TRASH_RETENTION_DAYS,
    cascade_favorite_folders: bool = False,
    cascade_all_siblings: bool = False,
    folder_role_checker: Callable[[dict[str, Any]], bool] | None = None,
    series_ids: list[int] | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """将单条或批量作品（含可选系列整组展开）软删除移入回收站（支持多收藏夹同作品联动入桶）。"""
    eff_action = str(action_type or "").strip().lower()
    if eff_action not in VALID_TRASH_ACTIONS:
        raise ValueError(f"不支持的回收站操作类型: {action_type}")

    expanded_ids: list[int] = list(work_row_ids or [])
    if series_ids:
        from .series_ops import get_series_work_ids
        for raw_sid in series_ids:
            try:
                sid = int(raw_sid)
            except (TypeError, ValueError):
                continue
            if sid > 0:
                expanded_ids.extend(get_series_work_ids(db, sid))

    unique_ids: list[int] = []
    seen_ids: set[int] = set()
    for raw_id in expanded_ids:
        try:
            wid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if wid > 0 and wid not in seen_ids:
            seen_ids.add(wid)
            unique_ids.append(wid)

    if not unique_ids:
        return {
            "action_type": eff_action,
            "trashed_work_ids": [],
            "blacklisted_work_ids": [],
            "not_found_ids": [],
            "trashed_at": 0,
            "expires_at": 0,
        }

    ts = int(now_ts if now_ts is not None else time.time())
    days = max(1, int(retention_days or DEFAULT_TRASH_RETENTION_DAYS))
    expires_at = ts + days * 86400
    payload_dict = dict(action_payload) if isinstance(action_payload, dict) else {}
    payload_json = json.dumps(payload_dict, ensure_ascii=False)
    reason = str(payload_dict.get("reason") or "").strip()

    trashed_ids: list[int] = []
    trashed_set: set[int] = set()
    not_found_ids: list[int] = []
    blacklisted_work_ids: list[str] = []
    touched_creators: set[int] = set()

    with db._write_lock:
        conn = db._get_conn()
        try:
            for wid in unique_ids:
                row = conn.execute(
                    """
                    SELECT w.id, w.source, w.work_id, w.creator_id, w.trashed_at,
                           c.handle AS creator_handle,
                           c.display_name AS creator_display_name,
                           c.group_name, c.group_type, c.favcat, c.favcat_name,
                           c.folder_rel_path
                    FROM works w
                    JOIN creators c ON c.id = w.creator_id
                    WHERE w.id = ?
                    """,
                    (wid,),
                ).fetchone()
                if row is None:
                    not_found_ids.append(wid)
                    continue

                source = str(row["source"] or "").strip().lower()
                work_id_str = str(row["work_id"] or "").strip()
                caps = db.get_capabilities(source)
                creator_info = {
                    "id": int(row["creator_id"]),
                    "source": source,
                    "handle": row["creator_handle"],
                    "display_name": row["creator_display_name"],
                    "group_name": row["group_name"],
                    "group_type": row["group_type"],
                    "favcat": row["favcat"],
                    "favcat_name": row["favcat_name"],
                    "folder_rel_path": row["folder_rel_path"],
                }

                # 收集本次需要联动入桶的所有 works 行
                group_rows: list[sqlite3.Row] = [row]
                should_cascade_favs = (
                    (cascade_favorite_folders or caps.unfavorite_cascades_favorite_folders)
                    and eff_action == "unfavorite"
                    and _is_favorites_creator(
                        creator_info,
                        favorites_subdir_name=caps.favorites_subdir_name,
                        folder_role_checker=folder_role_checker,
                    )
                )
                should_cascade_all = cascade_all_siblings or eff_action == "blacklist"

                if (should_cascade_favs or should_cascade_all) and work_id_str:
                    sib_rows = conn.execute(
                        """
                        SELECT w.id, w.source, w.work_id, w.creator_id, w.trashed_at,
                               c.handle AS creator_handle,
                               c.display_name AS creator_display_name,
                               c.group_name, c.group_type, c.favcat, c.favcat_name,
                               c.folder_rel_path
                        FROM works w
                        JOIN creators c ON c.id = w.creator_id
                        WHERE w.source = ? AND w.work_id = ? AND w.id != ? AND w.trashed_at = 0
                        """,
                        (source, work_id_str, wid),
                    ).fetchall()
                    for srow in sib_rows:
                        if should_cascade_all:
                            group_rows.append(srow)
                        elif should_cascade_favs:
                            s_creator = {
                                "id": int(srow["creator_id"]),
                                "source": source,
                                "handle": srow["creator_handle"],
                                "display_name": srow["creator_display_name"],
                                "group_name": srow["group_name"],
                                "group_type": srow["group_type"],
                                "favcat": srow["favcat"],
                                "favcat_name": srow["favcat_name"],
                                "folder_rel_path": srow["folder_rel_path"],
                            }
                            if _is_favorites_creator(
                                s_creator,
                                favorites_subdir_name=caps.favorites_subdir_name,
                                folder_role_checker=folder_role_checker,
                            ):
                                group_rows.append(srow)

                active_group_rows = [r for r in group_rows if int(r["trashed_at"] or 0) == 0 and int(r["id"]) not in trashed_set]
                if not active_group_rows:
                    continue

                group_key = (
                    f"{eff_action}:{source}:{work_id_str}:{ts}"
                    if len(active_group_rows) > 1
                    else ""
                )

                for grow in active_group_rows:
                    gwid = int(grow["id"])
                    gcid = int(grow["creator_id"])
                    conn.execute(
                        "UPDATE works SET trashed_at = ? WHERE id = ?",
                        (ts, gwid),
                    )
                    conn.execute("DELETE FROM works_fts WHERE rowid = ?", (gwid,))
                    conn.execute("DELETE FROM works_fts_short WHERE rowid = ?", (gwid,))
                    conn.execute(
                        """
                        INSERT INTO trash_items(
                            source, work_row_id, work_id, action_type, group_key,
                            action_payload_json, trashed_at, expires_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(work_row_id) DO UPDATE SET
                            action_type = excluded.action_type,
                            group_key = excluded.group_key,
                            action_payload_json = excluded.action_payload_json,
                            trashed_at = excluded.trashed_at,
                            expires_at = excluded.expires_at
                        """,
                        (source, gwid, work_id_str, eff_action, group_key, payload_json, ts, expires_at),
                    )
                    trashed_ids.append(gwid)
                    trashed_set.add(gwid)
                    touched_creators.add(gcid)

                if eff_action == "blacklist" and work_id_str:
                    conn.execute(
                        """
                        INSERT INTO work_blacklist(source, work_id, creator_handle, reason, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(source, work_id) DO UPDATE SET
                            reason = CASE WHEN excluded.reason != '' THEN excluded.reason ELSE work_blacklist.reason END
                        """,
                        (source, work_id_str, str(row["creator_handle"] or ""), reason, ts),
                    )
                    if work_id_str not in blacklisted_work_ids:
                        blacklisted_work_ids.append(work_id_str)

            series_changes = {"affected_series_ids": [], "dissolved_series_ids": [], "updated_series_ids": []}
            if trashed_ids:
                from .series_ops import prune_works_from_series
                series_changes = prune_works_from_series(conn, trashed_ids, now_ts=ts)

            for cid in touched_creators:
                db._refresh_creator_stats(conn, cid)

            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {
        "action_type": eff_action,
        "trashed_work_ids": trashed_ids,
        "blacklisted_work_ids": blacklisted_work_ids,
        "not_found_ids": not_found_ids,
        "trashed_at": ts,
        "expires_at": expires_at,
        "series_changes": series_changes,
    }


def count_trash_items(
    db: "MediaDatabase",
    *,
    source: str | None = None,
    action_type: str | None = None,
) -> int:
    conn = db._get_conn()
    where: list[str] = ["w.trashed_at > 0"]
    if rf_sql := rating_filter_exists_clause(getattr(db, "_allowed_ratings", None), "w.id"):
        where.append(rf_sql)
    params: list[Any] = []
    if source:
        where.append("t.source = ?")
        params.append(str(source).strip().lower())
    if action_type and action_type in VALID_TRASH_ACTIONS:
        where.append("t.action_type = ?")
        params.append(action_type)
    where_sql = " AND ".join(where)
    row = conn.execute(
        f"""
        SELECT COUNT(DISTINCT CASE WHEN t.group_key != '' THEN t.group_key ELSE CAST(t.work_row_id AS TEXT) END) AS cnt
        FROM trash_items t
        JOIN works w ON w.id = t.work_row_id
        WHERE {where_sql}
        """,
        params,
    ).fetchone()
    return int(row["cnt"] or 0)


def _load_media_stats_by_work_id(
    conn: sqlite3.Connection,
    work_row_ids: list[int],
) -> dict[int, tuple[int, int, int]]:
    """按 work_id 分批走 UNIQUE(work_id, media_index) 索引聚合照片数、视频数与总字节数。"""
    if not work_row_ids:
        return {}
    stats: dict[int, tuple[int, int, int]] = {}
    chunk_size = 500
    for i in range(0, len(work_row_ids), chunk_size):
        chunk = work_row_ids[i : i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        stat_rows = conn.execute(
            f"""
            SELECT work_id,
                   SUM(CASE WHEN media_type != 'video' THEN 1 ELSE 0 END) AS photo_cnt,
                   SUM(CASE WHEN media_type = 'video' THEN 1 ELSE 0 END) AS video_cnt,
                   COALESCE(SUM(file_size), 0) AS total_bytes
            FROM media_files
            WHERE work_id IN ({placeholders})
            GROUP BY work_id
            """,
            chunk,
        ).fetchall()
        for sr in stat_rows:
            stats[int(sr["work_id"])] = (
                int(sr["photo_cnt"] or 0),
                int(sr["video_cnt"] or 0),
                int(sr["total_bytes"] or 0),
            )
    return stats


def list_trash_items(
    db: "MediaDatabase",
    *,
    source: str | None = None,
    action_type: str | None = None,
    offset: int = 0,
    limit: int = 200,
) -> dict[str, Any]:
    """查询单库回收站条目（按 group_key 合并联动副本，按 trashed_at DESC 排序）。"""
    conn = db._get_conn()
    where: list[str] = ["w.trashed_at > 0"]
    if rf_sql := rating_filter_exists_clause(getattr(db, "_allowed_ratings", None), "w.id"):
        where.append(rf_sql)
    params: list[Any] = []
    if source:
        where.append("t.source = ?")
        params.append(str(source).strip().lower())
    if action_type and action_type in VALID_TRASH_ACTIONS:
        where.append("t.action_type = ?")
        params.append(action_type)
    where_sql = " AND ".join(where)

    rows = conn.execute(
        f"""
        SELECT t.id AS trash_id, t.action_type, t.group_key, t.action_payload_json,
               t.trashed_at, t.expires_at,
               w.id, w.source, w.work_id, w.source_url, w.creator_id,
               w.author_handle, w.author_name,
               w.title, w.content_text,
               w.like_count, w.bookmark_count, w.view_count,
               w.is_favorite, w.favorited_at, w.published_at, w.crawled_at,
               w.media_count, w.has_video,
               w.cover_rel_path, w.cover_type, w.cover_width, w.cover_height,
               w.cover_duration_ms, w.cover_file_size,
               w.extra_metadata_json,
               c.handle AS creator_handle,
               c.display_name AS creator_display_name,
               c.folder_rel_path AS creator_folder_rel_path
        FROM trash_items t
        JOIN works w ON w.id = t.work_row_id
        JOIN creators c ON c.id = w.creator_id
        WHERE {where_sql}
        ORDER BY t.trashed_at DESC, t.id DESC
        """,
        params,
    ).fetchall()

    now_ts = int(time.time())
    grouped: list[dict[str, Any]] = []
    by_group: dict[str, dict[str, Any]] = {}

    for r in rows:
        gkey = str(r["group_key"] or "")
        wid = int(r["id"])
        folder_label = str(r["creator_display_name"] or r["creator_handle"] or "")
        if gkey and gkey in by_group:
            entry = by_group[gkey]
            entry["linked_work_row_ids"].append(wid)
            entry["linked_count"] = len(entry["linked_work_row_ids"])
            if folder_label and folder_label not in entry["linked_folders"]:
                entry["linked_folders"].append(folder_label)
            continue

        extra = _safe_json_loads(r["extra_metadata_json"], {})
        payload = _safe_json_loads(r["action_payload_json"], {})
        expires_at = int(r["expires_at"] or 0)
        remaining_sec = max(0, expires_at - now_ts)
        remaining_days = max(0, int(math.ceil(remaining_sec / 86400.0))) if remaining_sec > 0 else 0

        item = {
            "id": wid,
            "trash_id": int(r["trash_id"]),
            "source": r["source"],
            "work_id": r["work_id"],
            "source_url": r["source_url"],
            "creator_id": int(r["creator_id"]),
            "creator_handle": r["creator_handle"],
            "creator_display_name": r["creator_display_name"],
            "author_handle": r["author_handle"],
            "author_name": r["author_name"],
            "title": r["title"],
            "content_text": r["content_text"],
            "like_count": int(r["like_count"] or 0),
            "bookmark_count": int(r["bookmark_count"] or 0),
            "view_count": int(r["view_count"] or 0),
            "is_favorite": bool(r["is_favorite"]),
            "favorited_at": int(r["favorited_at"] or 0),
            "published_at": int(r["published_at"] or 0),
            "crawled_at": int(r["crawled_at"] or 0),
            "media_count": int(r["media_count"] or 1),
            "has_video": bool(r["has_video"]),
            "has_audio": has_companion_audio(extra),
            "cover_type": r["cover_type"],
            "cover_width": int(r["cover_width"] or 1000),
            "cover_height": int(r["cover_height"] or 1000),
            "cover_duration_ms": int(r["cover_duration_ms"] or 0),
            "cover_file_size": int(r["cover_file_size"] or 0),
            "action_type": str(r["action_type"] or "delete"),
            "group_key": gkey,
            "action_payload": payload,
            "last_error": str(payload.get("last_error") or ""),
            "trashed_at": int(r["trashed_at"] or 0),
            "expires_at": expires_at,
            "remaining_days": remaining_days,
            "linked_work_row_ids": [wid],
            "linked_count": 1,
            "linked_folders": [folder_label] if folder_label else [],
        }
        grouped.append(item)
        if gkey:
            by_group[gkey] = item

    total = len(grouped)
    sliced = grouped[offset : offset + limit] if limit > 0 else grouped[offset:]
    if sliced:
        stats_map = _load_media_stats_by_work_id(
            conn, [int(it["id"]) for it in sliced]
        )
        for it in sliced:
            photo_cnt, video_cnt, total_bytes = stats_map.get(int(it["id"]), (0, 0, 0))
            it["photo_count"] = photo_cnt
            it["video_count"] = video_cnt
            it["total_bytes"] = total_bytes
    return {"total": total, "offset": offset, "limit": limit, "items": sliced}


def _expand_group_work_ids(conn: sqlite3.Connection, work_row_ids: list[int]) -> list[int]:
    """将给定的 work_row_ids 展开为包含所有同 group_key 联动副本的完整列表。"""
    expanded: list[int] = []
    seen: set[int] = set()
    for raw_id in work_row_ids:
        try:
            wid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if wid <= 0:
            continue
        row = conn.execute(
            "SELECT work_row_id, group_key FROM trash_items WHERE work_row_id = ?",
            (wid,),
        ).fetchone()
        if row is None:
            continue
        gkey = str(row["group_key"] or "")
        if gkey:
            grows = conn.execute(
                "SELECT work_row_id FROM trash_items WHERE group_key = ?",
                (gkey,),
            ).fetchall()
            for gr in grows:
                gwid = int(gr["work_row_id"])
                if gwid not in seen:
                    seen.add(gwid)
                    expanded.append(gwid)
        elif wid not in seen:
            seen.add(wid)
            expanded.append(wid)
    return expanded


def restore_trash_items(
    db: "MediaDatabase",
    work_row_ids: list[int],
) -> dict[str, Any]:
    """从回收站还原作品（自动联动还原同 group_key 副本、撤销黑名单、重建 FTS 与创作者统计）。"""
    restored_ids: list[int] = []
    unblacklisted_work_ids: list[str] = []
    touched_creators: set[int] = set()

    with db._write_lock:
        conn = db._get_conn()
        try:
            expanded = _expand_group_work_ids(conn, work_row_ids)
            if not expanded:
                return {"restored_work_ids": [], "unblacklisted_work_ids": []}

            for wid in expanded:
                trow = conn.execute(
                    """
                    SELECT t.source, t.work_id, t.action_type, w.creator_id
                    FROM trash_items t
                    JOIN works w ON w.id = t.work_row_id
                    WHERE t.work_row_id = ?
                    """,
                    (wid,),
                ).fetchone()
                if trow is None:
                    continue
                source = str(trow["source"] or "").strip().lower()
                work_id_str = str(trow["work_id"] or "").strip()
                action_type = str(trow["action_type"] or "")
                cid = int(trow["creator_id"])

                conn.execute("UPDATE works SET trashed_at = 0 WHERE id = ?", (wid,))
                conn.execute("DELETE FROM trash_items WHERE work_row_id = ?", (wid,))
                db._sync_work_fts(conn, wid)
                restored_ids.append(wid)
                touched_creators.add(cid)

                if action_type == "blacklist" and work_id_str:
                    # 仅当无其它黑名单入桶记录时撤出黑名单
                    other = conn.execute(
                        """
                        SELECT 1 FROM trash_items
                        WHERE source = ? AND work_id = ? AND action_type = 'blacklist'
                        LIMIT 1
                        """,
                        (source, work_id_str),
                    ).fetchone()
                    if other is None:
                        conn.execute(
                            "DELETE FROM work_blacklist WHERE source = ? AND work_id = ?",
                            (source, work_id_str),
                        )
                        if work_id_str not in unblacklisted_work_ids:
                            unblacklisted_work_ids.append(work_id_str)

            for cid in touched_creators:
                db._refresh_creator_stats(conn, cid)

            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {
        "restored_work_ids": restored_ids,
        "unblacklisted_work_ids": unblacklisted_work_ids,
    }


def collect_purge_groups(
    db: "MediaDatabase",
    work_row_ids: list[int] | None = None,
    *,
    only_expired: bool = False,
    now_ts: int | None = None,
) -> list[dict[str, Any]]:
    """收集待彻底清除的分组条目（同 group_key 合并为一组，保证远端取消收藏仅执行一次）。"""
    conn = db._get_conn()
    ts = int(now_ts if now_ts is not None else time.time())

    if work_row_ids is not None:
        expanded = _expand_group_work_ids(conn, work_row_ids)
        if not expanded:
            return []
        ph = ",".join("?" * len(expanded))
        rows = conn.execute(
            f"""
            SELECT t.id AS trash_id, t.source, t.work_row_id, t.work_id,
                   t.action_type, t.group_key, t.action_payload_json,
                   t.trashed_at, t.expires_at
            FROM trash_items t
            JOIN works w ON w.id = t.work_row_id
            WHERE t.work_row_id IN ({ph})
            ORDER BY t.trashed_at ASC, t.id ASC
            """,
            expanded,
        ).fetchall()
    else:
        where_extra = "AND t.expires_at <= ?" if only_expired else ""
        params = [ts] if only_expired else []
        rows = conn.execute(
            f"""
            SELECT t.id AS trash_id, t.source, t.work_row_id, t.work_id,
                   t.action_type, t.group_key, t.action_payload_json,
                   t.trashed_at, t.expires_at
            FROM trash_items t
            JOIN works w ON w.id = t.work_row_id
            WHERE w.trashed_at > 0 {where_extra}
            ORDER BY t.trashed_at ASC, t.id ASC
            """,
            params,
        ).fetchall()

    groups: list[dict[str, Any]] = []
    by_key: dict[str, dict[str, Any]] = {}
    for r in rows:
        gkey = str(r["group_key"] or "")
        merge_key = gkey if gkey else f"row:{int(r['work_row_id'])}"
        wid = int(r["work_row_id"])
        if merge_key in by_key:
            by_key[merge_key]["work_row_ids"].append(wid)
            continue
        entry = {
            "source": str(r["source"] or "").strip().lower(),
            "work_id": str(r["work_id"] or "").strip(),
            "primary_work_row_id": wid,
            "work_row_ids": [wid],
            "action_type": str(r["action_type"] or "delete"),
            "group_key": gkey,
            "action_payload": _safe_json_loads(r["action_payload_json"], {}),
            "trashed_at": int(r["trashed_at"] or 0),
            "expires_at": int(r["expires_at"] or 0),
        }
        groups.append(entry)
        by_key[merge_key] = entry
    return groups


def defer_trash_expiry(
    db: "MediaDatabase",
    work_row_ids: list[int],
    *,
    defer_seconds: int = 86400,
    last_error: str = "",
    now_ts: int | None = None,
) -> int:
    """当自动过期清理的远端取消收藏失败时，顺延到期时间并记录原因（不静默丢弃）。"""
    if not work_row_ids:
        return 0
    ts = int(now_ts if now_ts is not None else time.time())
    next_exp = ts + max(300, int(defer_seconds))
    updated = 0
    with db._write_lock:
        conn = db._get_conn()
        for raw_id in work_row_ids:
            wid = int(raw_id)
            row = conn.execute(
                "SELECT action_payload_json FROM trash_items WHERE work_row_id = ?",
                (wid,),
            ).fetchone()
            if row is None:
                continue
            payload = _safe_json_loads(row["action_payload_json"], {})
            if last_error:
                payload["last_error"] = str(last_error)[:300]
                payload["last_error_at"] = ts
            conn.execute(
                """
                UPDATE trash_items
                SET expires_at = ?, action_payload_json = ?
                WHERE work_row_id = ?
                """,
                (next_exp, json.dumps(payload, ensure_ascii=False), wid),
            )
            updated += 1
        conn.commit()
    return updated
