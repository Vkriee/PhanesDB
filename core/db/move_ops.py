"""跨收藏夹本地文件/图集目录原子迁移与数据库原地对账协作模块 (core/db/move_ops.py)。

设计约束：
- 独立协作模块（不向 MediaDatabase 叠加 Mixin），供手动「移动收藏夹」与远程收藏夹自动同步复用；
- 严格遵守 Core 零站点名硬编码原则，按 `SourceCapabilities.work_as_folder` 自动分派：
  1. 目录型图集（`work_as_folder=True`，2/3 级单话或多话目录）：整本图集目录原子移动/安全合并，
     同步更新 `cover_rel_path`、`media_files.rel_path` 与 `extra_metadata.chapters[].folder_rel_path`；
  2. 散落单文件型（`work_as_folder=False`，含伴随音频）：逐文件原子移动并检测同库其他作品是否共享
     同一物理路径（共享时改用硬链接或 `.tmp` + `os.replace` 原子复制，绝不破坏其他收藏夹文件）；
- 支持收藏夹改名整目录 $O(1)$ 原地原子重命名/安全合并（`rename_creator_folder`），同步重写含回收站在内的全部路径；
- 先磁盘后数据库：磁盘迁移失败（如 Windows 文件被占用抛 PermissionError）时自动回滚已移文件，
  数据库事务不提交，绝不产生悬空路径。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from typing import TYPE_CHECKING, Any

from . import move_fs as _move_fs
from .queries_audio import is_path_within_root

if TYPE_CHECKING:
    from .database import MediaDatabase

# 保留内部原语别名供单元测试与同包模块兼容引用
_norm_rel = _move_fs.norm_rel
_is_temp_artifact = _move_fs.is_temp_artifact
_atomic_copy_file = _move_fs.atomic_copy_file
_move_or_copy_single_file = _move_fs.move_or_copy_single_file
_safe_merge_dirs = _move_fs.safe_merge_dirs
_move_work_dir_safely = _move_fs.move_work_dir_safely
_resolve_work_folder_rel = _move_fs.resolve_work_folder_rel
_rewrite_rel_prefix = _move_fs.rewrite_rel_prefix


def list_creators_for_source(db: MediaDatabase, source: str) -> list[dict[str, Any]]:
    """查询指定来源分库下的全部创作者/收藏夹节点元数据（供插件 Hook 组装可选收藏夹列表）。"""
    conn = db._get_conn()
    rows = conn.execute(
        """
        SELECT id, source, external_id, handle, display_name,
               folder_rel_path, group_name, group_type, favcat, favcat_name,
               work_count, media_count, updated_at
        FROM creators
        WHERE source = ?
        ORDER BY CASE WHEN favcat >= 0 THEN favcat ELSE 999999 END ASC,
                 id ASC
        """,
        (str(source or "").strip().lower(),),
    ).fetchall()
    return [dict(r) for r in rows]


def _ensure_target_creator(
    conn: sqlite3.Connection,
    source: str,
    target_folder: dict[str, Any],
    now_ts: int,
) -> tuple[int, str, str, str]:
    """确保目标收藏夹在 creators 表存在，返回 `(creator_id, handle, display_name, folder_rel_path)`。"""
    handle = str(target_folder.get("handle") or "").strip()
    display_name = str(target_folder.get("name") or handle).strip() or handle
    external_id = str(target_folder.get("external_id") or target_folder.get("folder_id") or "").strip()
    folder_rel = _norm_rel(str(target_folder.get("folder_rel_path") or ""))
    group_name = (
        str(target_folder["group_name"]).strip()
        if "group_name" in target_folder and target_folder["group_name"] is not None
        else display_name
    )
    group_type = (
        str(target_folder["group_type"]).strip()
        if "group_type" in target_folder and target_folder["group_type"] is not None
        else "favorites"
    )
    raw_favcat = target_folder.get("favcat")
    favcat = int(raw_favcat) if raw_favcat is not None and str(raw_favcat).strip() != "" else -1
    favcat_name = str(target_folder.get("favcat_name") or (display_name if favcat >= 0 else "")).strip()
    req_creator_id = target_folder.get("creator_id")

    row = None
    if req_creator_id is not None:
        try:
            cid_int = int(req_creator_id)
            if cid_int > 0:
                row = conn.execute(
                    "SELECT id, handle, display_name, folder_rel_path FROM creators WHERE id = ? AND source = ?",
                    (cid_int, source),
                ).fetchone()
        except (TypeError, ValueError):
            row = None

    if row is None and handle:
        row = conn.execute(
            "SELECT id, handle, display_name, folder_rel_path FROM creators WHERE source = ? AND handle = ?",
            (source, handle),
        ).fetchone()

    if row is None and favcat >= 0:
        row = conn.execute(
            "SELECT id, handle, display_name, folder_rel_path FROM creators WHERE source = ? AND favcat = ?",
            (source, favcat),
        ).fetchone()

    if row is None and folder_rel:
        row = conn.execute(
            "SELECT id, handle, display_name, folder_rel_path FROM creators WHERE source = ? AND folder_rel_path = ?",
            (source, folder_rel),
        ).fetchone()

    if row is not None:
        cid = int(row["id"])
        eff_handle = str(row["handle"] or handle)
        eff_name = str(row["display_name"] or display_name)
        existing_folder = _norm_rel(str(row["folder_rel_path"] or ""))
        eff_folder = folder_rel or existing_folder
        if eff_folder and eff_folder != existing_folder:
            conn.execute(
                "UPDATE creators SET folder_rel_path = ?, updated_at = ? WHERE id = ?",
                (eff_folder, now_ts, cid),
            )
        return cid, eff_handle, eff_name, eff_folder

    if not handle or not folder_rel:
        raise ValueError("目标收藏夹缺少有效的 handle 或 folder_rel_path")

    cur = conn.execute(
        """
        INSERT INTO creators (
            source, external_id, handle, display_name,
            folder_rel_path, group_name, group_type, favcat, favcat_name, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source,
            external_id,
            handle,
            display_name,
            folder_rel,
            group_name,
            group_type,
            favcat,
            favcat_name,
            now_ts,
        ),
    )
    return int(cur.lastrowid), handle, display_name, folder_rel


def _paths_already_under_folder(
    target_folder_rel: str,
    cover_rel: str,
    media_list: list[dict[str, Any]],
) -> bool:
    if not target_folder_rel:
        return True
    prefix = f"{target_folder_rel.lower()}/"
    sample_paths = [_norm_rel(str(m.get("rel_path") or "")) for m in media_list if m.get("rel_path")]
    if not sample_paths and cover_rel:
        sample_paths = [cover_rel]
    if not sample_paths:
        return True
    return all(p.lower().startswith(prefix) for p in sample_paths)


def rename_creator_folder(
    db: MediaDatabase,
    source: str,
    *,
    handle: str = "",
    favcat: int | None = None,
    new_folder_rel: str,
    new_display_name: str = "",
    new_favcat_name: str = "",
    external_id: str = "",
    extra_metadata_updates: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    当远端收藏夹被重命名导致本地收藏夹目录变更时，将整个收藏夹目录原地原子重命名/安全合并，
    并在单事务内同步重写该收藏夹下全部作品（含回收站作品以保持缩略图与还原有效）的相对路径。
    """
    eff_source = str(source or "").strip().lower()
    eff_handle = str(handle or "").strip()
    target_rel = _norm_rel(new_folder_rel)
    if not eff_source or not target_rel:
        return {"renamed": False, "creator_id": 0, "updated_works": 0, "work_ids": []}

    conn = db._get_conn()
    crow = None
    if eff_handle:
        crow = conn.execute(
            "SELECT * FROM creators WHERE source = ? AND handle = ? LIMIT 1",
            (eff_source, eff_handle),
        ).fetchone()
    if crow is None and favcat is not None and int(favcat) >= 0:
        crow = conn.execute(
            "SELECT * FROM creators WHERE source = ? AND favcat = ? ORDER BY id ASC LIMIT 1",
            (eff_source, int(favcat)),
        ).fetchone()
    if crow is None:
        return {"renamed": False, "creator_id": 0, "updated_works": 0, "work_ids": []}

    cid = int(crow["id"])
    old_rel = _norm_rel(str(crow["folder_rel_path"] or ""))
    old_disp = str(crow["display_name"] or "")
    old_fav_name = str(crow["favcat_name"] or "")
    eff_disp = str(new_display_name or old_disp or eff_handle).strip()
    eff_fav_name = str(new_favcat_name or (eff_disp if int(crow["favcat"] or -1) >= 0 else old_fav_name)).strip()
    eff_ext_id = str(external_id or crow["external_id"] or "").strip()

    folder_changed = bool(old_rel and old_rel.lower() != target_rel.lower())
    meta_changed = (
        eff_disp != old_disp
        or eff_fav_name != old_fav_name
        or (eff_ext_id and eff_ext_id != str(crow["external_id"] or ""))
        or (old_rel != target_rel)
    )
    if not folder_changed and not meta_changed:
        return {
            "renamed": False,
            "creator_id": cid,
            "old_folder_rel": old_rel,
            "new_folder_rel": target_rel,
            "updated_works": 0,
            "work_ids": [],
        }

    library_root = db.get_library_root()
    if folder_changed:
        if not library_root:
            raise RuntimeError("媒体库根目录未配置，无法重命名收藏夹目录")
        old_abs = db._join_library_path(old_rel)
        new_abs = db._join_library_path(target_rel)
        if not is_path_within_root(old_abs, library_root) or not is_path_within_root(new_abs, library_root):
            raise ValueError(f"收藏夹路径越界: {old_rel} -> {target_rel}")
        if os.path.isdir(old_abs):
            _move_work_dir_safely(
                old_abs,
                new_abs,
                library_root=library_root,
                old_fav_root_abs=os.path.dirname(old_abs) if os.path.dirname(old_abs) != os.path.abspath(library_root) else "",
            )

    now_ts = int(time.time())
    updated_wids: list[int] = []
    with db._write_lock:
        conn = db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            conn.execute(
                """
                UPDATE creators
                SET external_id = ?, display_name = ?, folder_rel_path = ?,
                    favcat_name = ?, updated_at = ?
                WHERE id = ?
                """,
                (eff_ext_id, eff_disp, target_rel, eff_fav_name, now_ts, cid),
            )

            if folder_changed or extra_metadata_updates:
                wrows = conn.execute(
                    "SELECT id, cover_rel_path, extra_metadata_json FROM works WHERE creator_id = ?",
                    (cid,),
                ).fetchall()
                for wr in wrows:
                    wid = int(wr["id"])
                    old_cover = _norm_rel(str(wr["cover_rel_path"] or ""))
                    new_cover = _rewrite_rel_prefix(old_cover, old_rel, target_rel) if folder_changed else old_cover
                    try:
                        parsed_meta = json.loads(wr["extra_metadata_json"] or "{}")
                        ex_meta = parsed_meta if isinstance(parsed_meta, dict) else {}
                    except Exception:
                        ex_meta = {}
                    patched_meta, meta_path_changed = (
                        _move_fs.rewrite_extra_metadata_paths(ex_meta, old_rel, target_rel)
                        if folder_changed
                        else (dict(ex_meta), False)
                    )
                    if isinstance(extra_metadata_updates, dict) and extra_metadata_updates:
                        for k, v in extra_metadata_updates.items():
                            if patched_meta.get(k) != v:
                                patched_meta[k] = v
                                meta_path_changed = True

                    media_changed = False
                    if folder_changed:
                        mrows = conn.execute(
                            "SELECT id, rel_path FROM media_files WHERE work_id = ?",
                            (wid,),
                        ).fetchall()
                        for mr in mrows:
                            old_m = _norm_rel(str(mr["rel_path"] or ""))
                            new_m = _rewrite_rel_prefix(old_m, old_rel, target_rel)
                            if new_m != old_m:
                                conn.execute(
                                    "UPDATE media_files SET rel_path = ? WHERE id = ?",
                                    (new_m, int(mr["id"])),
                                )
                                media_changed = True

                    if new_cover != old_cover or meta_path_changed:
                        conn.execute(
                            "UPDATE works SET cover_rel_path = ?, extra_metadata_json = ? WHERE id = ?",
                            (new_cover, json.dumps(patched_meta, ensure_ascii=False), wid),
                        )
                    if new_cover != old_cover or meta_path_changed or media_changed:
                        updated_wids.append(wid)

            db._refresh_creator_stats(conn, cid)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    db._invalidate_media_path_cache(None)
    return {
        "renamed": bool(folder_changed),
        "creator_id": cid,
        "old_folder_rel": old_rel,
        "new_folder_rel": target_rel,
        "updated_works": len(updated_wids),
        "work_ids": updated_wids,
    }


def move_work_to_creator(
    db: MediaDatabase,
    work_row_id: int,
    target_folder: dict[str, Any],
    *,
    extra_metadata_patch: dict[str, Any] | None = None,
    prune_series: bool = True,
) -> dict[str, Any]:
    """
    将指定作品（含图集目录或单文件+伴随音频）原子迁移至目标收藏夹并原地更新数据库。
    """
    wid = int(work_row_id)
    conn = db._get_conn()
    work_row = conn.execute(
        """
        SELECT w.*, c.handle AS creator_handle, c.display_name AS creator_display_name,
               c.folder_rel_path AS creator_folder_rel_path, c.favcat AS creator_favcat
        FROM works w
        JOIN creators c ON c.id = w.creator_id
        WHERE w.id = ?
        """,
        (wid,),
    ).fetchone()
    if work_row is None:
        raise LookupError(f"作品不存在: {wid}")
    if int(work_row["trashed_at"] or 0) > 0:
        raise ValueError("回收站中的作品无法移动收藏夹，请先还原")

    source = str(work_row["source"] or "").strip().lower()
    work_id_str = str(work_row["work_id"] or "").strip()
    old_creator_id = int(work_row["creator_id"])
    old_creator_folder_rel = _norm_rel(str(work_row["creator_folder_rel_path"] or ""))
    old_cover_rel = _norm_rel(str(work_row["cover_rel_path"] or ""))
    try:
        extra_meta = json.loads(work_row["extra_metadata_json"] or "{}")
        if not isinstance(extra_meta, dict):
            extra_meta = {}
    except Exception:
        extra_meta = {}

    media_rows = conn.execute(
        "SELECT id, media_index, rel_path, file_size FROM media_files WHERE work_id = ? ORDER BY media_index ASC",
        (wid,),
    ).fetchall()
    media_list = [dict(r) for r in media_rows]

    target_folder_rel = _norm_rel(str(target_folder.get("folder_rel_path") or ""))
    target_handle = str(target_folder.get("handle") or "").strip()
    target_creator_id_hint = target_folder.get("creator_id")

    same_creator_identity = (
        (target_creator_id_hint is not None and int(target_creator_id_hint) == old_creator_id)
        or (bool(target_handle) and target_handle == str(work_row["creator_handle"] or "").strip())
        or (bool(target_folder_rel) and bool(old_creator_folder_rel) and target_folder_rel.lower() == old_creator_folder_rel.lower())
    )
    folder_path_matches = (
        (not target_folder_rel or not old_creator_folder_rel or target_folder_rel.lower() == old_creator_folder_rel.lower())
        and _paths_already_under_folder(target_folder_rel, old_cover_rel, media_list)
    )
    if same_creator_identity and folder_path_matches:
        return {
            "moved": False,
            "already_in_target": True,
            "work_row_id": wid,
            "merged_into_work_id": None,
            "source": source,
            "work_id": work_id_str,
            "from_creator_id": old_creator_id,
            "to_creator_id": old_creator_id,
            "to_creator_handle": str(work_row["creator_handle"] or ""),
            "to_creator_name": str(work_row["creator_display_name"] or ""),
            "moved_files": 0,
        }

    library_root = db.get_library_root()
    if not library_root:
        raise RuntimeError("媒体库根目录未配置，无法移动本地文件")

    abs_target_fav = db._join_library_path(target_folder_rel)
    if not target_folder_rel or not is_path_within_root(abs_target_fav, library_root):
        raise ValueError(f"非法目标收藏夹路径: {target_folder_rel}")

    caps = db.get_capabilities(source)
    is_folder_work = bool(caps.work_as_folder)

    new_media_rels: dict[int, str] = {}
    new_cover_rel = old_cover_rel
    new_extra_meta = dict(extra_meta)
    moved_files_count = 0

    if is_folder_work:
        old_work_dir_rel = _resolve_work_folder_rel(
            [str(m["rel_path"] or "") for m in media_list],
            old_cover_rel,
            old_creator_folder_rel,
        )
        if not old_work_dir_rel:
            raise RuntimeError("无法定位作品本地目录")
        work_dir_name = old_work_dir_rel.rsplit("/", 1)[-1]
        new_work_dir_rel = f"{target_folder_rel}/{work_dir_name}"
        old_abs_dir = db._join_library_path(old_work_dir_rel)
        new_abs_dir = db._join_library_path(new_work_dir_rel)
        old_fav_abs = db._join_library_path(old_creator_folder_rel) if old_creator_folder_rel else ""
        if not is_path_within_root(old_abs_dir, library_root) or not is_path_within_root(new_abs_dir, library_root):
            raise ValueError("作品目录越界，拒绝移动")

        if os.path.isdir(old_abs_dir):
            if _move_work_dir_safely(
                old_abs_dir,
                new_abs_dir,
                library_root=library_root,
                old_fav_root_abs=old_fav_abs,
            ):
                moved_files_count = max(1, len(media_list))

        new_cover_rel = _rewrite_rel_prefix(old_cover_rel, old_work_dir_rel, new_work_dir_rel)
        for m in media_list:
            new_media_rels[int(m["id"])] = _rewrite_rel_prefix(
                str(m["rel_path"] or ""), old_work_dir_rel, new_work_dir_rel
            )
        new_extra_meta, _ = _move_fs.rewrite_extra_metadata_paths(
            new_extra_meta, old_work_dir_rel, new_work_dir_rel
        )
    else:
        all_rels_to_check = [_norm_rel(str(m["rel_path"] or "")) for m in media_list if m.get("rel_path")]
        shared_rels: set[str] = set()
        if all_rels_to_check:
            placeholders = ",".join("?" for _ in all_rels_to_check)
            s_rows = conn.execute(
                f"SELECT DISTINCT rel_path FROM media_files WHERE work_id != ? AND rel_path IN ({placeholders})",
                [wid, *all_rels_to_check],
            ).fetchall()
            shared_rels = {_norm_rel(str(sr["rel_path"] or "")).lower() for sr in s_rows}

        audio_info = new_extra_meta.get("audio") if isinstance(new_extra_meta.get("audio"), dict) else None
        old_audio_rel = _norm_rel(str(audio_info.get("rel_path") or "")) if audio_info else ""
        audio_shared = False
        if old_audio_rel:
            other_audio_rows = conn.execute(
                "SELECT extra_metadata_json FROM works WHERE source = ? AND work_id = ? AND id != ? AND trashed_at = 0",
                (source, work_id_str, wid),
            ).fetchall()
            for oar in other_audio_rows:
                try:
                    om = json.loads(oar["extra_metadata_json"] or "{}")
                    oa = om.get("audio") if isinstance(om, dict) else None
                    if isinstance(oa, dict) and _norm_rel(str(oa.get("rel_path") or "")).lower() == old_audio_rel.lower():
                        audio_shared = True
                        break
                except Exception:
                    continue

        rollback_ops: list[tuple[str, str, bool]] = []
        try:
            for m in media_list:
                old_rel = _norm_rel(str(m["rel_path"] or ""))
                if not old_rel:
                    continue
                fname = os.path.basename(old_rel)
                new_rel = f"{target_folder_rel}/{fname}"
                old_abs = db._join_library_path(old_rel)
                new_abs = db._join_library_path(new_rel)
                if not is_path_within_root(old_abs, library_root) or not is_path_within_root(new_abs, library_root):
                    raise ValueError(f"媒体路径越界: {old_rel}")
                keep_src = old_rel.lower() in shared_rels
                if os.path.isfile(old_abs):
                    changed, copied_only = _move_or_copy_single_file(
                        old_abs, new_abs, keep_source=keep_src
                    )
                    if changed:
                        rollback_ops.append((old_abs, new_abs, copied_only))
                        moved_files_count += 1
                new_media_rels[int(m["id"])] = new_rel

            if old_cover_rel:
                new_cover_rel = f"{target_folder_rel}/{os.path.basename(old_cover_rel)}"

            if old_audio_rel:
                new_audio_rel = f"{target_folder_rel}/{os.path.basename(old_audio_rel)}"
                old_audio_abs = db._join_library_path(old_audio_rel)
                new_audio_abs = db._join_library_path(new_audio_rel)
                if is_path_within_root(old_audio_abs, library_root) and is_path_within_root(
                    new_audio_abs, library_root
                ):
                    if os.path.isfile(old_audio_abs):
                        changed, copied_only = _move_or_copy_single_file(
                            old_audio_abs, new_audio_abs, keep_source=audio_shared
                        )
                        if changed:
                            rollback_ops.append((old_audio_abs, new_audio_abs, copied_only))
                            moved_files_count += 1
                    new_audio_dict = dict(audio_info or {})
                    new_audio_dict["rel_path"] = new_audio_rel
                    new_extra_meta["audio"] = new_audio_dict
        except Exception:
            for orig_abs, moved_abs, copied_only in reversed(rollback_ops):
                try:
                    if copied_only:
                        if os.path.isfile(moved_abs):
                            os.remove(moved_abs)
                    elif os.path.isfile(moved_abs) and not os.path.exists(orig_abs):
                        os.makedirs(os.path.dirname(orig_abs), exist_ok=True)
                        shutil.move(moved_abs, orig_abs)
                except OSError:
                    pass
            raise

    if isinstance(extra_metadata_patch, dict) and extra_metadata_patch:
        new_extra_meta.update(extra_metadata_patch)

    now_ts = int(time.time())
    merged_into_work_id: int | None = None

    with db._write_lock:
        conn = db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            target_creator_id, eff_handle, eff_name, eff_folder_rel = _ensure_target_creator(
                conn, source, target_folder, now_ts
            )

            existing_target = conn.execute(
                "SELECT id, trashed_at, is_favorite, favorited_at FROM works WHERE source = ? AND creator_id = ? AND work_id = ?",
                (source, target_creator_id, work_id_str),
            ).fetchone()

            purged_work_ids: list[int] = []
            if existing_target is not None and int(existing_target["id"]) != wid:
                ex_id = int(existing_target["id"])
                if int(existing_target["trashed_at"] or 0) > 0:
                    conn.execute("DELETE FROM trash_items WHERE work_row_id = ?", (ex_id,))
                    conn.execute("DELETE FROM media_files WHERE work_id = ?", (ex_id,))
                    conn.execute("DELETE FROM work_tags WHERE work_id = ?", (ex_id,))
                    conn.execute("DELETE FROM works_fts WHERE rowid = ?", (ex_id,))
                    conn.execute("DELETE FROM works_fts_short WHERE rowid = ?", (ex_id,))
                    conn.execute("DELETE FROM works WHERE id = ?", (ex_id,))
                    purged_work_ids.append(ex_id)
                else:
                    merged_into_work_id = ex_id
                    if prune_series:
                        from .series_ops import prune_works_from_series
                        prune_works_from_series(conn, [wid], now_ts=now_ts)
                    if int(work_row["is_favorite"] or 0) and not int(existing_target["is_favorite"] or 0):
                        conn.execute(
                            "UPDATE works SET is_favorite = 1, favorited_at = ? WHERE id = ?",
                            (int(work_row["favorited_at"] or now_ts), ex_id),
                        )
                    conn.execute("DELETE FROM media_files WHERE work_id = ?", (wid,))
                    conn.execute("DELETE FROM work_tags WHERE work_id = ?", (wid,))
                    conn.execute("DELETE FROM works_fts WHERE rowid = ?", (wid,))
                    conn.execute("DELETE FROM works_fts_short WHERE rowid = ?", (wid,))
                    conn.execute("DELETE FROM works WHERE id = ?", (wid,))
                    purged_work_ids.append(wid)

            if merged_into_work_id is None:
                if prune_series and target_creator_id != old_creator_id:
                    from .series_ops import prune_works_from_series
                    prune_works_from_series(conn, [wid], now_ts=now_ts)
                conn.execute(
                    """
                    UPDATE works
                    SET creator_id = ?, cover_rel_path = ?, extra_metadata_json = ?
                    WHERE id = ?
                    """,
                    (
                        target_creator_id,
                        new_cover_rel,
                        json.dumps(new_extra_meta, ensure_ascii=False),
                        wid,
                    ),
                )
                for mf_id, new_rel in new_media_rels.items():
                    conn.execute(
                        "UPDATE media_files SET rel_path = ? WHERE id = ?",
                        (new_rel, mf_id),
                    )

            db._refresh_creator_stats(conn, old_creator_id)
            if target_creator_id != old_creator_id:
                db._refresh_creator_stats(conn, target_creator_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    db._invalidate_media_path_cache(wid)
    if merged_into_work_id is not None:
        db._invalidate_media_path_cache(merged_into_work_id)

    return {
        "moved": True,
        "already_in_target": False,
        "work_row_id": wid,
        "merged_into_work_id": merged_into_work_id,
        "source": source,
        "work_id": work_id_str,
        "from_creator_id": old_creator_id,
        "to_creator_id": target_creator_id,
        "to_creator_handle": eff_handle,
        "to_creator_name": eff_name,
        "to_folder_rel_path": eff_folder_rel,
        "moved_files": moved_files_count,
    }


def move_series_to_creator(
    db: MediaDatabase,
    series_id: int,
    target_folder: dict[str, Any],
    *,
    extra_metadata_patch: dict[str, Any] | None = None,
    extra_metadata_patches: dict[int, dict[str, Any]] | None = None,
    only_work_ids: set[int] | None = None,
) -> dict[str, Any]:
    """
    将整个多话系列的全部成员图集迁移至目标收藏夹，并在同一事务内保留系列结构与负样本。
    若中途部分图集因磁盘占用等原因失败，则仅对实际迁移成功的成员保留/拆分系列，
    原夹剩余不足 2 本时自动解散，绝不产生跨夹幽灵系列。
    """
    sid = int(series_id)
    conn = db._get_conn()
    s_row = conn.execute(
        "SELECT id, source, creator_id, title, origin, is_locked FROM work_series WHERE id = ?",
        (sid,),
    ).fetchone()
    if s_row is None:
        raise KeyError(f"系列不存在: id={sid}")

    old_creator_id = int(s_row["creator_id"])
    source = str(s_row["source"])
    title = str(s_row["title"] or "")
    origin = str(s_row["origin"] or "llm")
    is_locked = int(s_row["is_locked"] or 0)

    item_rows = conn.execute(
        """
        SELECT wsi.work_id, wsi.chapter_label
        FROM work_series_items wsi
        JOIN works w ON w.id = wsi.work_id
        WHERE wsi.series_id = ? AND w.trashed_at = 0
        ORDER BY wsi.sort_order ASC, wsi.work_id ASC
        """,
        (sid,),
    ).fetchall()
    members = [(int(r["work_id"]), str(r["chapter_label"] or "")) for r in item_rows]
    if not members:
        raise ValueError(f"系列无有效成员: id={sid}")

    moved_entries: list[tuple[int, int, str]] = []  # (effective_wid, orig_wid, chapter_label)
    failed_works: list[dict[str, Any]] = []
    stayed_entries: list[tuple[int, str]] = []
    target_creator_id: int | None = None
    all_already_in_target = True

    for wid, label in members:
        if only_work_ids is not None and wid not in only_work_ids:
            all_already_in_target = False
            stayed_entries.append((wid, label))
            continue
        per_patch = (
            extra_metadata_patches.get(wid)
            if isinstance(extra_metadata_patches, dict) and wid in extra_metadata_patches
            else extra_metadata_patch
        )
        try:
            res = move_work_to_creator(
                db,
                wid,
                target_folder,
                extra_metadata_patch=per_patch,
                prune_series=False,
            )
            if res.get("already_in_target"):
                stayed_entries.append((wid, label))
                continue
            all_already_in_target = False
            eff_wid = int(res["merged_into_work_id"]) if res.get("merged_into_work_id") else wid
            target_creator_id = int(res["to_creator_id"])
            moved_entries.append((eff_wid, wid, label))
        except Exception as exc:
            all_already_in_target = False
            failed_works.append({"work_row_id": wid, "error": str(exc)})
            stayed_entries.append((wid, label))

    if all_already_in_target or not moved_entries or target_creator_id is None or target_creator_id == old_creator_id:
        return {
            "moved": False,
            "already_in_target": all_already_in_target,
            "series_id": sid,
            "target_series_id": sid if all_already_in_target else None,
            "source": source,
            "from_creator_id": old_creator_id,
            "to_creator_id": target_creator_id or old_creator_id,
            "moved_work_ids": [],
            "failed_works": failed_works,
            "preserved_series": all_already_in_target,
        }

    now_ts = int(time.time())
    moved_orig_set = {orig for _, orig, _ in moved_entries}
    # 保持顺序并去重 effective_wid
    dedup_moved: list[tuple[int, str]] = []
    seen_eff: set[int] = set()
    for eff_wid, _, label in moved_entries:
        if eff_wid not in seen_eff:
            seen_eff.add(eff_wid)
            dedup_moved.append((eff_wid, label))

    target_series_id: int | None = None
    preserved_series = False

    with db._write_lock:
        wconn = db._get_conn()
        wconn.execute("BEGIN IMMEDIATE;")
        try:
            # 清理可能因 merged_into_work_id 已被目标夹其他系列占用的 effective_wid
            eff_ids = [w for w, _ in dedup_moved]
            ph_eff = ",".join("?" for _ in eff_ids)
            other_used = {
                int(r[0])
                for r in wconn.execute(
                    f"SELECT work_id FROM work_series_items WHERE work_id IN ({ph_eff}) AND series_id != ?",
                    (*eff_ids, sid),
                ).fetchall()
            }
            valid_moved = [(w, lbl) for w, lbl in dedup_moved if w not in other_used]

            if not failed_works and not stayed_entries:
                # 情况 A：全部成员迁往目标夹，原地更新原系列 creator_id
                wconn.execute("DELETE FROM work_series_items WHERE series_id = ?", (sid,))
                if len(valid_moved) >= 2:
                    wconn.execute(
                        "UPDATE work_series SET creator_id = ?, updated_at = ? WHERE id = ?",
                        (target_creator_id, now_ts, sid),
                    )
                    wconn.executemany(
                        """
                        INSERT INTO work_series_items (series_id, work_id, sort_order, chapter_label, added_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        [(sid, w, idx, lbl, now_ts) for idx, (w, lbl) in enumerate(valid_moved)],
                    )
                    target_series_id = sid
                    preserved_series = True
                else:
                    wconn.execute("DELETE FROM work_series WHERE id = ?", (sid,))
            else:
                # 情况 B：部分成功、部分失败，拆分处理避免跨夹幽灵系列
                wconn.execute("DELETE FROM work_series_items WHERE series_id = ?", (sid,))
                if len(stayed_entries) >= 2:
                    wconn.executemany(
                        """
                        INSERT INTO work_series_items (series_id, work_id, sort_order, chapter_label, added_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        [(sid, w, idx, lbl, now_ts) for idx, (w, lbl) in enumerate(stayed_entries)],
                    )
                    wconn.execute("UPDATE work_series SET updated_at = ? WHERE id = ?", (now_ts, sid))
                else:
                    wconn.execute("DELETE FROM work_series WHERE id = ?", (sid,))

                if len(valid_moved) >= 2:
                    cur = wconn.execute(
                        """
                        INSERT INTO work_series (source, creator_id, title, origin, is_locked, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (source, target_creator_id, title, origin, is_locked, now_ts, now_ts),
                    )
                    target_series_id = int(cur.lastrowid)
                    wconn.executemany(
                        """
                        INSERT INTO work_series_items (series_id, work_id, sort_order, chapter_label, added_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        [(target_series_id, w, idx, lbl, now_ts) for idx, (w, lbl) in enumerate(valid_moved)],
                    )
                    preserved_series = True

            # 迁移双方都在已迁移集合内的负样本对到 target_creator_id
            if len(moved_orig_set) >= 2:
                ph_m = ",".join("?" for _ in moved_orig_set)
                ex_rows = wconn.execute(
                    f"""
                    SELECT work_id_a, work_id_b, reason, created_at
                    FROM work_series_exclusions
                    WHERE creator_id = ? AND work_id_a IN ({ph_m}) AND work_id_b IN ({ph_m})
                    """,
                    (old_creator_id, *moved_orig_set, *moved_orig_set),
                ).fetchall()
                if ex_rows:
                    wconn.executemany(
                        """
                        INSERT OR IGNORE INTO work_series_exclusions
                            (creator_id, work_id_a, work_id_b, reason, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        [
                            (target_creator_id, int(r["work_id_a"]), int(r["work_id_b"]), str(r["reason"]), int(r["created_at"]))
                            for r in ex_rows
                        ],
                    )
                    wconn.execute(
                        f"""
                        DELETE FROM work_series_exclusions
                        WHERE creator_id = ? AND work_id_a IN ({ph_m}) AND work_id_b IN ({ph_m})
                        """,
                        (old_creator_id, *moved_orig_set, *moved_orig_set),
                    )

            wconn.commit()
        except Exception:
            wconn.rollback()
            raise

    return {
        "moved": True,
        "already_in_target": False,
        "series_id": sid,
        "target_series_id": target_series_id,
        "source": source,
        "from_creator_id": old_creator_id,
        "to_creator_id": target_creator_id,
        "moved_work_ids": [w for w, _ in dedup_moved],
        "failed_works": failed_works,
        "preserved_series": preserved_series,
    }
