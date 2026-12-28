"""抖音远程收藏夹状态自动同步与本地文件位置迁移对账 (plugins/douyin/fav_sync.py)。

职责：
1. 只读加载本地活跃收藏夹作品分布 (`load_douyin_local_favorite_state`)，强制过滤 `trashed_at = 0`；
2. 收藏夹远端改名整目录原地原子迁移 (`reconcile_douyin_collection_renames`)；
3. 「默认收藏 → 自定义收藏夹」即时迁移 (`reconcile_douyin_uncategorized_moves`)，零重下、零残留副本；
4. 「自定义收藏夹 A → B」完整快照对账迁移 (`reconcile_douyin_custom_collection_moves`)：
   - 仅以「完整翻页结束（未中断、未早停、未截断）」的收藏夹 A 作为移出判定源，绝不误删多收藏夹共存作品；
   - 强制跳过黑名单、回收站（`trashed_at > 0`）以及未清空的待办取消收藏/待办移动队列作品；
   - 复用 `core/db/move_ops.py` 原子迁移媒体与伴随音频、原地更新 DB、刷新 `Library` 内存索引并发射 `works_relocated`。
"""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
from typing import Any, Callable

from core.creeper import logger
from core.db import MediaDatabase
from core.plugin_sdk import load_blacklisted_work_ids, load_trashed_work_ids

try:
    from .library_index import Library, build_collection_rel_path
    from .media_pipeline import build_creator_profile_payload
    from .models import DouyinCollection
except ImportError:
    from library_index import Library, build_collection_rel_path  # type: ignore[no-redef]
    from media_pipeline import build_creator_profile_payload  # type: ignore[no-redef]
    from models import DouyinCollection  # type: ignore[no-redef]


def _build_collection_target_folder(col: DouyinCollection) -> dict[str, Any]:
    handle = f"favorites_{col.collects_id}"
    folder_rel = build_collection_rel_path(col.name, fallback=col.collects_id)
    return {
        "folder_id": col.collects_id,
        "external_id": col.collects_id,
        "handle": handle,
        "name": col.name,
        "folder_rel_path": folder_rel,
        "group_name": "收藏夹",
        "group_type": "favorites",
        "favcat_name": col.name,
    }


def load_douyin_local_favorite_state(db_path: str) -> dict[str, Any]:
    """只读加载本地活跃（trashed_at = 0）抖音收藏夹作品归属分布。"""
    empty: dict[str, Any] = {
        "by_handle": {},
        "by_aweme": {},
        "handle_meta": {},
    }
    if not db_path or not os.path.isfile(db_path):
        return empty

    conn: sqlite3.Connection | None = None
    try:
        uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        crows = conn.execute(
            """
            SELECT id, handle, display_name, folder_rel_path
            FROM creators
            WHERE source = 'douyin'
              AND (group_type = 'favorites' OR handle = 'favorites' OR handle LIKE 'favorites_%')
            """
        ).fetchall()
        handle_meta: dict[str, dict[str, Any]] = {}
        for cr in crows:
            h = str(cr["handle"] or "").strip()
            if h:
                handle_meta[h] = {
                    "creator_id": int(cr["id"]),
                    "display_name": str(cr["display_name"] or h),
                    "folder_rel_path": str(cr["folder_rel_path"] or "").replace("\\", "/").strip("/"),
                }

        wrows = conn.execute(
            """
            SELECT w.id AS wid, w.work_id AS aweme_id, c.handle AS creator_handle
            FROM works w
            JOIN creators c ON c.id = w.creator_id
            WHERE w.source = 'douyin'
              AND w.trashed_at = 0
              AND (c.group_type = 'favorites' OR c.handle = 'favorites' OR c.handle LIKE 'favorites_%')
            """
        ).fetchall()

        by_handle: dict[str, dict[str, int]] = {}
        by_aweme: dict[str, list[tuple[str, int]]] = {}
        for wr in wrows:
            aid = str(wr["aweme_id"] or "").strip()
            h = str(wr["creator_handle"] or "").strip()
            wid = int(wr["wid"] or 0)
            if not aid or not h or wid <= 0:
                continue
            by_handle.setdefault(h, {})[aid] = wid
            by_aweme.setdefault(aid, []).append((h, wid))

        return {
            "by_handle": by_handle,
            "by_aweme": by_aweme,
            "handle_meta": handle_meta,
        }
    except (sqlite3.Error, OSError):
        return empty
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def reconcile_douyin_collection_renames(
    db_path: str,
    library_path: str,
    collections: list[DouyinCollection],
    emit_fn: Callable[[str, dict[str, Any]], None] | None = None,
) -> int:
    """检测抖音自定义收藏夹改名并原地原子重命名本地目录及全部相对路径。"""
    if not db_path or not os.path.isfile(db_path) or not collections:
        return 0

    abs_lib = os.path.abspath(library_path)
    renamed_count = 0
    moved_work_ids: list[int] = []
    creator_ids: set[int] = set()
    renamed_cols: list[DouyinCollection] = []

    db = MediaDatabase(db_path, library_root=abs_lib)
    try:
        for col in collections:
            handle = f"favorites_{col.collects_id}"
            desired_rel = build_collection_rel_path(col.name, fallback=col.collects_id)
            try:
                rres = db.rename_creator_folder(
                    "douyin",
                    handle=handle,
                    new_folder_rel=desired_rel,
                    new_display_name=col.name,
                    new_favcat_name=col.name,
                    external_id=col.collects_id,
                )
            except Exception as exc:
                logger.warning("DouyinMove", "move", f"收藏夹 [{col.name}] 改名目录迁移失败: {exc}")
                continue
            if not rres.get("renamed"):
                continue

            renamed_count += 1
            renamed_cols.append(col)
            cid = int(rres.get("creator_id") or 0)
            if cid > 0:
                creator_ids.add(cid)
            upd_ids = [int(x) for x in (rres.get("work_ids") or []) if int(x) > 0]
            moved_work_ids.extend(upd_ids)
            logger.info(
                "DouyinMove",
                "move",
                f"[MOVE] 收藏夹改名目录迁移: {rres.get('old_folder_rel')} -> {rres.get('new_folder_rel')} ({len(upd_ids)} 条作品)",
            )
    except sqlite3.Error as exc:
        logger.warning("DouyinMove", "move", f"收藏夹改名对账跳过: {exc}")
        return renamed_count
    finally:
        db.close_all()

    if renamed_count > 0:
        Library.load(abs_lib, force=True)
        if emit_fn is not None:
            for col in renamed_cols:
                handle = f"favorites_{col.collects_id}"
                folder_rel = build_collection_rel_path(col.name, fallback=col.collects_id)
                emit_fn(
                    "creator_profile",
                    build_creator_profile_payload(
                        handle=handle,
                        display_name=col.name,
                        external_id=col.collects_id,
                        avatar_url=col.cover_url,
                        folder_rel_path=folder_rel,
                        library_root=abs_lib,
                        group_name="收藏夹",
                        group_type="favorites",
                        favcat_name=col.name,
                    ),
                )
            emit_fn(
                "works_relocated",
                {
                    "source": "douyin",
                    "work_ids": sorted(set(moved_work_ids)),
                    "from_creator_ids": sorted(creator_ids),
                    "to_creator_ids": sorted(creator_ids),
                    "invalidate_all": True,
                    "moved_count": max(renamed_count, len(moved_work_ids)),
                },
            )

    return renamed_count


def reconcile_douyin_uncategorized_moves(
    db_path: str,
    library_path: str,
    *,
    target_col: DouyinCollection,
    remote_aweme_ids: set[str],
    skip_aweme_ids: set[str] | None = None,
    emit_fn: Callable[[str, dict[str, Any]], None] | None = None,
) -> int:
    """
    若某作品已出现在自定义收藏夹 `target_col` 的远端列表中，而本地仍归属「默认收藏」(handle='favorites')，
    立即将本地媒体与伴随音频原子迁移至 `target_col`，实现零重下、零旧夹残留。
    """
    if not db_path or not os.path.isfile(db_path) or not remote_aweme_ids:
        return 0

    abs_lib = os.path.abspath(library_path)
    excluded = (
        load_blacklisted_work_ids(db_path, "douyin")
        | load_trashed_work_ids(db_path, "douyin")
        | set(skip_aweme_ids or set())
    )
    candidates = [aid for aid in remote_aweme_ids if aid and aid not in excluded]
    if not candidates:
        return 0

    target_folder = _build_collection_target_folder(target_col)
    moved_count = 0
    moved_work_ids: list[int] = []
    from_creator_ids: set[int] = set()
    to_creator_ids: set[int] = set()

    db = MediaDatabase(db_path, library_root=abs_lib)
    try:
        conn = db._get_conn()
        placeholders = ",".join("?" for _ in candidates)
        rows = conn.execute(
            f"""
            SELECT w.id AS wid, w.work_id AS aweme_id, w.creator_id
            FROM works w
            JOIN creators c ON c.id = w.creator_id
            WHERE w.source = 'douyin'
              AND w.trashed_at = 0
              AND c.handle = 'favorites'
              AND w.work_id IN ({placeholders})
            """,
            candidates,
        ).fetchall()

        for r in rows:
            wid = int(r["wid"])
            aid = str(r["aweme_id"] or "").strip()
            try:
                mres = db.move_work_to_creator(wid, target_folder)
            except Exception as exc:
                logger.warning("DouyinMove", "move", f"作品 {aid} 从默认收藏迁移至 [{target_col.name}] 失败: {exc}")
                continue
            if not mres.get("moved"):
                continue

            moved_count += 1
            moved_work_ids.append(int(mres.get("merged_into_work_id") or wid))
            fcid = int(mres.get("from_creator_id") or r["creator_id"] or 0)
            tcid = int(mres.get("to_creator_id") or 0)
            if fcid > 0:
                from_creator_ids.add(fcid)
            if tcid > 0:
                to_creator_ids.add(tcid)
            logger.info(
                "DouyinMove",
                "move",
                f"[MOVE] 作品 {aid} 已从「默认收藏」同步迁移至 [{target_col.name}]",
            )
    except sqlite3.Error as exc:
        logger.warning("DouyinMove", "move", f"默认收藏迁移对账跳过: {exc}")
        return moved_count
    finally:
        db.close_all()

    if moved_count > 0:
        Library.load(abs_lib, force=True)
        if emit_fn is not None:
            emit_fn(
                "works_relocated",
                {
                    "source": "douyin",
                    "work_ids": sorted(set(moved_work_ids)),
                    "from_creator_ids": sorted(from_creator_ids),
                    "to_creator_ids": sorted(to_creator_ids),
                    "invalidate_all": False,
                    "moved_count": moved_count,
                },
            )

    return moved_count


def reconcile_douyin_custom_collection_moves(
    db_path: str,
    library_path: str,
    *,
    collections_by_handle: dict[str, DouyinCollection],
    remote_ids_by_handle: dict[str, set[str]],
    complete_handles: set[str],
    skip_aweme_ids: set[str] | None = None,
    emit_fn: Callable[[str, dict[str, Any]], None] | None = None,
) -> int:
    """
    抖音自定义收藏夹间跨夹移动对账（A → B）：
    仅针对已完整扫描确认成员集合的收藏夹 `old_handle in complete_handles`：
    - 若本地活跃作品 `aweme_id` 仍存在于 `remote_ids_by_handle[old_handle]`，说明仍在 A 中（含多收藏夹共存），严禁移动/删除；
    - 若 `aweme_id` 已不在 A 的完整远端列表，且出现在另一个自定义收藏夹 B 的远端列表中，
      则原子迁移/合并本地文件与 DB 记录至 B（若 B 已有副本则清理 A 处旧文件与旧记录并保留 B）。
    """
    if not db_path or not os.path.isfile(db_path) or not complete_handles:
        return 0

    abs_lib = os.path.abspath(library_path)
    excluded = (
        load_blacklisted_work_ids(db_path, "douyin")
        | load_trashed_work_ids(db_path, "douyin")
        | set(skip_aweme_ids or set())
    )

    # 预构建 aweme_id -> [包含该作品的远端自定义收藏夹 handle 列表]
    remote_owners: dict[str, list[str]] = {}
    for handle, ids in remote_ids_by_handle.items():
        if handle not in collections_by_handle:
            continue
        for aid in ids:
            if aid:
                remote_owners.setdefault(aid, []).append(handle)

    moved_count = 0
    moved_work_ids: list[int] = []
    from_creator_ids: set[int] = set()
    to_creator_ids: set[int] = set()
    touched_target_handles: set[str] = set()

    db = MediaDatabase(db_path, library_root=abs_lib)
    try:
        conn = db._get_conn()
        handles_list = sorted(h for h in complete_handles if h.startswith("favorites_"))
        if not handles_list:
            return 0
        placeholders = ",".join("?" for _ in handles_list)
        rows = conn.execute(
            f"""
            SELECT w.id AS wid, w.work_id AS aweme_id, w.creator_id,
                   c.handle AS old_handle, c.display_name AS old_name
            FROM works w
            JOIN creators c ON c.id = w.creator_id
            WHERE w.source = 'douyin'
              AND w.trashed_at = 0
              AND c.handle IN ({placeholders})
            """,
            handles_list,
        ).fetchall()

        for r in rows:
            wid = int(r["wid"])
            aid = str(r["aweme_id"] or "").strip()
            old_handle = str(r["old_handle"] or "").strip()
            if not aid or not old_handle or aid in excluded:
                continue
            if aid in remote_ids_by_handle.get(old_handle, set()):
                # 仍在原收藏夹（可能是单夹未变，也可能是多收藏夹共存），绝不移走
                continue
            other_targets = [h for h in remote_owners.get(aid, []) if h != old_handle and h in collections_by_handle]
            if not other_targets:
                continue

            target_handle = other_targets[0]
            target_col = collections_by_handle[target_handle]
            target_folder = _build_collection_target_folder(target_col)
            try:
                mres = db.move_work_to_creator(wid, target_folder)
            except Exception as exc:
                logger.warning(
                    "DouyinMove",
                    "move",
                    f"作品 {aid} 跨收藏夹迁移 ({r['old_name']} -> {target_col.name}) 失败: {exc}",
                )
                continue
            if not mres.get("moved"):
                continue

            moved_count += 1
            moved_work_ids.append(int(mres.get("merged_into_work_id") or wid))
            fcid = int(mres.get("from_creator_id") or r["creator_id"] or 0)
            tcid = int(mres.get("to_creator_id") or 0)
            if fcid > 0:
                from_creator_ids.add(fcid)
            if tcid > 0:
                to_creator_ids.add(tcid)
            touched_target_handles.add(target_handle)
            logger.info(
                "DouyinMove",
                "move",
                f"[MOVE] 作品 {aid} 收藏夹变更 ({r['old_name']} -> {target_col.name})，已同步迁移本地位置",
            )
    except sqlite3.Error as exc:
        logger.warning("DouyinMove", "move", f"自定义收藏夹迁移对账跳过: {exc}")
        return moved_count
    finally:
        db.close_all()

    if moved_count > 0:
        Library.load(abs_lib, force=True)
        if emit_fn is not None:
            for th in touched_target_handles:
                col = collections_by_handle.get(th)
                if col is None:
                    continue
                folder_rel = build_collection_rel_path(col.name, fallback=col.collects_id)
                emit_fn(
                    "creator_profile",
                    build_creator_profile_payload(
                        handle=th,
                        display_name=col.name,
                        external_id=col.collects_id,
                        avatar_url=col.cover_url,
                        folder_rel_path=folder_rel,
                        library_root=abs_lib,
                        group_name="收藏夹",
                        group_type="favorites",
                        favcat_name=col.name,
                    ),
                )
            emit_fn(
                "works_relocated",
                {
                    "source": "douyin",
                    "work_ids": sorted(set(moved_work_ids)),
                    "from_creator_ids": sorted(from_creator_ids),
                    "to_creator_ids": sorted(to_creator_ids),
                    "invalidate_all": False,
                    "moved_count": moved_count,
                },
            )

    return moved_count
