"""JMComic 收藏夹目录命名、跨分组原子迁移与入库载荷构建 (plugins/jmcomic/fav_sync.py)。

职责：
1. 收藏夹 / 本子 / 章节目录规范命名（严格对齐 core/db/scanner_nested_gallery.py）
2. 磁盘本子目录索引扫描 `album_id -> (fav_dir, album_dir)`
3. 支持账号收藏夹改分类与「本地收藏 → 账号收藏夹」的原子目录迁移、冲突安全合并与 DB 事务更新
4. 构建 `creator_profile` 与 `works_batch` 事件载荷（含 artist/parody/character 多命名空间标签与 chapters[]）
"""

from __future__ import annotations

from datetime import datetime
import os
import re
import sqlite3
from typing import Any, Callable

from core.creeper import logger
from core.db import MediaDatabase
from core.db.move_fs import move_work_dir_safely as _move_dir_safely
from core.plugin_sdk import load_blacklisted_work_ids, load_trashed_work_ids, sanitize_filename

from .config import (
    DEFAULT_FAV_DIR_NAME,
    DEFAULT_FAV_FID,
    LOCAL_FAV_DIR_NAME,
    LOCAL_FAV_HANDLE,
)

_ALBUM_DIR_ID_RE = re.compile(r"\((\d{1,12})\)$")
_COUNT_TOKEN_RE = re.compile(r"([\d.,]+)\s*([kKmMwW万千])?")


def fav_creator_handle(fid: str, *, is_local: bool = False) -> str:
    if is_local:
        return LOCAL_FAV_HANDLE
    clean = str(fid or DEFAULT_FAV_FID).strip() or DEFAULT_FAV_FID
    return f"fav_{clean}"


def format_fav_dir(folder_name: str, fid: str = DEFAULT_FAV_FID, *, is_local: bool = False) -> str:
    if is_local:
        return LOCAL_FAV_DIR_NAME
    clean_fid = str(fid or DEFAULT_FAV_FID).strip() or DEFAULT_FAV_FID
    default_name = DEFAULT_FAV_DIR_NAME if clean_fid == DEFAULT_FAV_FID else f"收藏夹_{clean_fid}"
    raw = str(folder_name or "").strip() or default_name
    safe = sanitize_filename(raw, fallback=default_name, max_len=48)
    if safe == LOCAL_FAV_DIR_NAME:
        safe = f"{safe}_{clean_fid}"
    return safe


def format_author_dir(author_name: str) -> str:
    """将作者名安全规范化为一级目录名，避免与系统保留收藏夹目录冲突。"""
    raw = str(author_name or "").strip() or "未知作者"
    safe = sanitize_filename(raw, fallback="未知作者", max_len=64)
    if safe in (LOCAL_FAV_DIR_NAME, DEFAULT_FAV_DIR_NAME):
        safe = f"{safe}_作者"
    return safe


def format_album_dir(title: str, album_id: str) -> str:
    aid = str(album_id).strip()
    safe_title = sanitize_filename(title or aid, fallback=aid, max_len=85)
    return f"{safe_title}({aid})"


def format_chapter_dir(seq_index: int, chapter_title: str) -> str:
    seq = max(1, int(seq_index))
    fallback_title = f"第{seq}话"
    raw_title = str(chapter_title or "").strip() or fallback_title
    safe_title = sanitize_filename(raw_title, fallback=fallback_title, max_len=64)
    return f"{seq:03d}_{safe_title}"


def _scan_all_disk_album_locations(library_path: str) -> list[tuple[str, str, str]]:
    """枚举 `{library_path}/{fav_dir}/{title}({album_id})` 全部物理本子目录 `(aid, fav_dir, album_dir)`。"""
    locations: list[tuple[str, str, str]] = []
    abs_lib = os.path.abspath(library_path)
    if not os.path.isdir(abs_lib):
        return locations

    try:
        with os.scandir(abs_lib) as fav_entries:
            for fav_ent in fav_entries:
                if not fav_ent.is_dir(follow_symlinks=False) or fav_ent.name.startswith("."):
                    continue
                try:
                    with os.scandir(fav_ent.path) as work_entries:
                        for work_ent in work_entries:
                            if not work_ent.is_dir(follow_symlinks=False) or work_ent.name.startswith("."):
                                continue
                            m = _ALBUM_DIR_ID_RE.search(work_ent.name)
                            if not m:
                                continue
                            aid = m.group(1).lstrip("0") or "0"
                            if aid == "0":
                                continue
                            locations.append((aid, fav_ent.name, work_ent.name))
                except OSError:
                    continue
    except OSError:
        return locations

    return locations


def scan_disk_album_locations(library_path: str) -> dict[str, list[tuple[str, str]]]:
    """扫描 `{library_path}/{fav_dir}/{title}({album_id})` 构建 `album_id -> [(fav_dir, album_dir), ...]` 多副本索引。"""
    locations: dict[str, list[tuple[str, str]]] = {}
    for aid, fav_name, work_name in _scan_all_disk_album_locations(library_path):
        entries = locations.setdefault(aid, [])
        pair = (fav_name, work_name)
        if pair not in entries:
            entries.append(pair)
    return locations


def scan_disk_album_index(library_path: str) -> dict[str, tuple[str, str]]:
    """扫描 `{library_path}/{fav_dir}/{title}({album_id})` 构建 `album_id -> (fav_dir, album_dir)` 索引。"""
    index: dict[str, tuple[str, str]] = {}
    for aid, fav_name, work_name in _scan_all_disk_album_locations(library_path):
        # 若同一本子同时存在于账号收藏夹与本地收藏，优先保留账号收藏夹路径
        if aid in index and index[aid][0] != LOCAL_FAV_DIR_NAME and fav_name == LOCAL_FAV_DIR_NAME:
            continue
        index[aid] = (fav_name, work_name)
    return index


def reconcile_album_folder_moves(
    db_path: str,
    library_path: str,
    fav_target_map: dict[str, tuple[str, str, str]],
    emit_fn: Callable[[str, dict[str, Any]], None] | None = None,
    *,
    known_fav_dirs: set[str] | None = None,
    author_dirs: set[str] | None = None,
) -> int:
    """
    对比本地磁盘与 `jmcomic.db` 中的已有活跃本子归属与最新账号收藏夹映射 `album_id -> (fid, fav_name, fav_dir)`：
    - 收藏夹远端改名时复用 core/db/move_ops.rename_creator_folder 原地重命名并重写全部相对路径（含多话 chapters）；
    - 账号收藏夹改分类（`fav_A -> fav_B`）与「本地收藏 → 账号收藏夹」复用 core/db/move_ops.move_work_to_creator；
    - 严禁迁移作者目录（按 `group_type='author'` 与 `author_dirs` 双重保护）；
    - 强制跳过收藏夹侧回收站（trashed_at > 0）与黑名单作品（含磁盘兜底扫描），完成后发射 creator_profile 与 works_relocated。
    """
    if not fav_target_map:
        return 0

    abs_lib = os.path.abspath(library_path)
    norm_author_dirs = {
        os.path.normcase(str(d).replace("\\", "/").strip("/").split("/")[0])
        for d in (author_dirs or set())
        if str(d).strip()
    }
    norm_known_fav_dirs = {
        os.path.normcase(str(d).replace("\\", "/").strip("/").split("/")[0])
        for d in (known_fav_dirs or set())
        if str(d).strip()
    }
    for _fid, _fname, desired_fdir in fav_target_map.values():
        clean_d = str(desired_fdir or "").replace("\\", "/").strip("/").split("/")[0]
        if clean_d:
            norm_known_fav_dirs.add(os.path.normcase(clean_d))

    excluded_aids: set[str] = set()
    db_author_dirs: set[str] = set()
    db_fav_dirs: set[str] = set()
    if db_path and os.path.isfile(db_path):
        excluded_aids = load_blacklisted_work_ids(db_path, "jmcomic")

    moved_count = 0
    renamed_any = False
    moved_work_ids: list[int] = []
    from_creator_ids: set[int] = set()
    to_creator_ids: set[int] = set()
    emitted_profiles: dict[str, tuple[str, str, str]] = {}

    if db_path and os.path.isfile(db_path):
        db = MediaDatabase(db_path, library_root=abs_lib)
        try:
            conn = db._get_conn()
            # 收藏夹侧回收站排除（仅 blacklist 或收藏夹侧回收站阻断迁移，作者侧普通删除不影响收藏夹迁移）
            trash_rows = conn.execute(
                """
                SELECT DISTINCT w.work_id
                FROM works w
                LEFT JOIN trash_items t ON t.work_row_id = w.id
                LEFT JOIN creators c ON c.id = w.creator_id
                WHERE w.source = 'jmcomic' AND w.trashed_at > 0
                  AND (
                      LOWER(COALESCE(t.action_type, 'delete')) = 'blacklist'
                      OR LOWER(COALESCE(c.group_type, '')) IN ('', 'favorites')
                  )
                """
            ).fetchall()
            for tr in trash_rows:
                taid = str(tr["work_id"] or "").strip()
                if taid:
                    excluded_aids.add(taid)

            for crow in conn.execute(
                "SELECT folder_rel_path, COALESCE(group_type, '') AS group_type FROM creators WHERE source = 'jmcomic'"
            ).fetchall():
                raw_dir = str(crow["folder_rel_path"] or "").replace("\\", "/").strip("/")
                if not raw_dir:
                    continue
                top_dir = os.path.normcase(raw_dir.split("/")[0])
                gt = str(crow["group_type"] or "").strip().lower()
                if gt == "author":
                    db_author_dirs.add(top_dir)
                elif gt == "favorites":
                    db_fav_dirs.add(top_dir)

            # 1. 先处理同一账号收藏夹远端改名导致的目录变化（O(1) 整目录原子重命名 + 全量 chapters 路径重写）
            seen_folders: dict[str, tuple[str, str, str]] = {}
            for new_fid, new_fav_name, desired_fav_dir in fav_target_map.values():
                h = fav_creator_handle(new_fid, is_local=False)
                seen_folders[h] = (new_fid, new_fav_name, desired_fav_dir)

            for handle, (fid, fname, fdir) in seen_folders.items():
                try:
                    rres = db.rename_creator_folder(
                        "jmcomic",
                        handle=handle,
                        new_folder_rel=fdir,
                        new_display_name=fname,
                        external_id=fid,
                        extra_metadata_updates={"fav_fid": fid, "fav_name": fname},
                    )
                except Exception as exc:
                    logger.warning("JMComic", "move", f"收藏夹 {fname}({fid}) 改名目录迁移失败: {exc}")
                    continue
                if rres.get("renamed"):
                    renamed_any = True
                    emitted_profiles[handle] = (fid, fname, fdir)
                    cid = int(rres.get("creator_id") or 0)
                    if cid > 0:
                        from_creator_ids.add(cid)
                        to_creator_ids.add(cid)
                    upd_ids = [int(x) for x in (rres.get("work_ids") or []) if int(x) > 0]
                    moved_work_ids.extend(upd_ids)
                    moved_count += len(upd_ids)
                    logger.info(
                        "JMComic",
                        "move",
                        f"[MOVE] 收藏夹 {fname} 改名目录迁移: {rres.get('old_folder_rel')} -> {rres.get('new_folder_rel')} ({len(upd_ids)} 本)",
                    )

            # 2. 再处理本子跨收藏夹迁移（仅活跃、非黑名单且非作者目录的作品）
            rows = conn.execute(
                """
                SELECT w.id AS wid, w.work_id AS aid, w.creator_id,
                       c.handle AS old_handle, c.display_name AS old_fav_name,
                       c.folder_rel_path AS old_folder_rel,
                       COALESCE(c.group_type, '') AS old_group_type
                FROM works w
                JOIN creators c ON c.id = w.creator_id
                WHERE w.source = 'jmcomic' AND w.trashed_at = 0
                  AND LOWER(COALESCE(c.group_type, '')) != 'author'
                """
            ).fetchall()

            for r in rows:
                aid = str(r["aid"] or "").strip()
                if not aid or aid not in fav_target_map or aid in excluded_aids:
                    continue
                old_rel_top = str(r["old_folder_rel"] or "").replace("\\", "/").strip("/").split("/")[0]
                if old_rel_top and os.path.normcase(old_rel_top) in norm_author_dirs:
                    continue
                new_fid, new_fav_name, desired_fav_dir = fav_target_map[aid]
                new_handle = fav_creator_handle(new_fid, is_local=False)
                target_folder = {
                    "folder_id": new_fid,
                    "external_id": new_fid,
                    "handle": new_handle,
                    "name": new_fav_name,
                    "folder_rel_path": desired_fav_dir,
                    "group_name": new_fav_name,
                    "group_type": "favorites",
                }
                try:
                    mres = db.move_work_to_creator(
                        int(r["wid"]),
                        target_folder,
                        extra_metadata_patch={"fav_fid": new_fid, "fav_name": new_fav_name},
                    )
                except Exception as exc:
                    logger.warning("JMComic", "move", f"本子 {aid} 跨收藏夹迁移失败，已跳过: {exc}")
                    continue
                if not mres.get("moved"):
                    continue

                moved_count += 1
                moved_work_ids.append(int(mres.get("merged_into_work_id") or r["wid"]))
                from_cid = int(mres.get("from_creator_id") or r["creator_id"] or 0)
                to_cid = int(mres.get("to_creator_id") or 0)
                if from_cid > 0:
                    from_creator_ids.add(from_cid)
                if to_cid > 0:
                    to_creator_ids.add(to_cid)
                emitted_profiles[new_handle] = (new_fid, new_fav_name, desired_fav_dir)

                old_label = str(r["old_fav_name"] or r["old_handle"] or "旧目录")
                logger.info(
                    "JMComic",
                    "move",
                    f"[MOVE] 本子 {aid} 分组变更 ({old_label} -> {new_fav_name})，已迁移至目录: {desired_fav_dir}",
                )
        except sqlite3.Error as exc:
            logger.warning("JMComic", "move", f"数据库迁移对账跳过: {exc}")
        finally:
            db.close_all()

    # 3. 兜底扫描磁盘中尚未入库或双份冲突残留、需要迁移/合并的本子目录（收藏夹白名单迁出，显式优先保护作者目录）
    protected_author_dirs = norm_author_dirs | db_author_dirs
    allowed_fav_dirs = (
        {os.path.normcase(LOCAL_FAV_DIR_NAME), os.path.normcase(DEFAULT_FAV_DIR_NAME)}
        | db_fav_dirs
        | norm_known_fav_dirs
    ) - protected_author_dirs

    for aid, old_fav_dir, album_dir_name in _scan_all_disk_album_locations(abs_lib):
        if aid not in fav_target_map or aid in excluded_aids:
            continue
        norm_old_dir = os.path.normcase(old_fav_dir)
        if norm_old_dir in protected_author_dirs or norm_old_dir not in allowed_fav_dirs:
            continue
        new_fid, new_fav_name, desired_fav_dir = fav_target_map[aid]
        if old_fav_dir == desired_fav_dir:
            continue
        old_rel = f"{old_fav_dir}/{album_dir_name}"
        new_rel = f"{desired_fav_dir}/{album_dir_name}"
        old_abs = os.path.join(abs_lib, old_fav_dir, album_dir_name)
        new_abs = os.path.join(abs_lib, desired_fav_dir, album_dir_name)
        try:
            moved_dir = _move_dir_safely(
                old_abs,
                new_abs,
                library_root=abs_lib,
                old_fav_root_abs="",
            )
        except Exception as exc:
            logger.warning("JMComic", "move", f"本子 {aid} 磁盘目录迁移失败: {exc}")
            continue
        if moved_dir:
            new_handle = fav_creator_handle(new_fid, is_local=False)
            emitted_profiles[new_handle] = (new_fid, new_fav_name, desired_fav_dir)
            logger.info(
                "JMComic",
                "move",
                f"[MOVE] 本子 {aid} 磁盘目录迁移: {old_rel} -> {new_rel}",
            )
            moved_count += 1

    if emit_fn is not None:
        for fid, fname, fdir in emitted_profiles.values():
            emit_fn(
                "creator_profile",
                build_fav_profile_payload(
                    fid=fid,
                    fav_name=fname,
                    fav_dir=fdir,
                    library_path=abs_lib,
                    is_local=False,
                ),
            )
        if moved_work_ids or renamed_any:
            emit_fn(
                "works_relocated",
                {
                    "source": "jmcomic",
                    "work_ids": sorted(set(moved_work_ids)),
                    "from_creator_ids": sorted(from_creator_ids),
                    "to_creator_ids": sorted(to_creator_ids),
                    "invalidate_all": renamed_any,
                    "moved_count": moved_count,
                },
            )

    return moved_count


def parse_jm_count(raw: Any) -> int:
    """将 JMComic 的计数文本（如 '1.2K' / '40K' / '12,345' / 500）解析为整数。"""
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    text = str(raw).strip()
    if not text:
        return 0
    m = _COUNT_TOKEN_RE.search(text)
    if not m:
        return 0
    num_str = m.group(1).replace(",", "")
    unit = (m.group(2) or "").lower()
    try:
        val = float(num_str)
    except ValueError:
        return 0
    if unit in ("k", "千"):
        val *= 1_000
    elif unit == "m":
        val *= 1_000_000
    elif unit in ("w", "万"):
        val *= 10_000
    return max(0, int(val))


def parse_jm_date_ts(raw: Any) -> int:
    """将 JMComic 日期字符串（YYYY-MM-DD / YYYY-MM-DD HH:MM:SS / 时间戳）转为 Unix 秒。"""
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, (int, float)):
        iv = int(raw)
        return iv if iv > 0 else 0
    text = str(raw).strip()
    if not text:
        return 0
    if text.isdigit():
        iv = int(text)
        return iv if iv > 0 else 0
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
        try:
            return int(datetime.strptime(text, fmt).timestamp())
        except ValueError:
            continue
    return 0


def build_jm_tags_list(
    *,
    authors: list[str] | None = None,
    works: list[str] | None = None,
    actors: list[str] | None = None,
    tags: list[str] | None = None,
) -> list[dict[str, str]]:
    """映射 JMComic 元数据至多命名空间标签结构（artist / parody / character / 普通标签）。"""
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(items: list[str] | None, namespace: str) -> None:
        if not items:
            return
        for raw in items:
            name = str(raw or "").strip()
            if not name:
                continue
            key = (namespace, name.lower())
            if key in seen:
                continue
            seen.add(key)
            out.append({"name": name, "namespace": namespace})

    _add(authors, "artist")
    _add(works, "parody")
    _add(actors, "character")
    _add(tags, "")
    return out


def build_fav_profile_payload(
    *,
    fid: str,
    fav_name: str,
    fav_dir: str,
    library_path: str,
    is_local: bool = False,
) -> dict[str, Any]:
    """构建 JMComic 收藏夹或本地收藏对应的 `creator_profile` 事件载荷。"""
    handle = fav_creator_handle(fid, is_local=is_local)
    display_name = LOCAL_FAV_DIR_NAME if is_local else (str(fav_name or "").strip() or DEFAULT_FAV_DIR_NAME)
    ext_id = "" if is_local else str(fid or DEFAULT_FAV_FID).strip()
    return {
        "source": "jmcomic",
        "handle": handle,
        "display_name": display_name,
        "external_id": ext_id,
        "library_root": os.path.abspath(library_path),
        "folder_rel_path": fav_dir,
        "group_name": display_name,
        "group_type": "favorites",
    }


def build_author_profile_payload(
    *,
    author_name: str,
    author_dir: str,
    library_path: str,
) -> dict[str, Any]:
    """构建 JMComic 目标作者检索对应的 `creator_profile` 事件载荷。"""
    clean_author = str(author_name or "").strip() or author_dir
    return {
        "source": "jmcomic",
        "handle": clean_author,
        "display_name": clean_author,
        "external_id": "",
        "library_root": os.path.abspath(library_path),
        "folder_rel_path": author_dir,
        "group_name": clean_author,
        "group_type": "author",
    }


def build_album_work_payload(
    *,
    album_id: str,
    title: str,
    description: str,
    authors: list[str],
    works: list[str],
    actors: list[str],
    tags: list[str],
    likes: Any,
    views: Any,
    comment_count: Any,
    pub_date: str,
    update_date: str,
    fid: str,
    fav_name: str,
    fav_dir: str,
    album_dir_name: str,
    library_path: str,
    media_files: list[dict[str, Any]],
    chapters: list[dict[str, Any]],
    episode_count: int,
    total_pages: int,
    download_completed: bool,
    is_local: bool = False,
    creator_handle: str | None = None,
    creator_display_name: str | None = None,
    creator_group_type: str | None = None,
) -> dict[str, Any]:
    """构建整部 JMComic 本子（单话或多话）的 `works_batch` 标准入库载荷。"""
    aid = str(album_id).strip()
    custom_handle = str(creator_handle or "").strip()
    handle = custom_handle or fav_creator_handle(fid, is_local=is_local)
    if creator_display_name and str(creator_display_name).strip():
        creator_display = str(creator_display_name).strip()
    elif custom_handle and not custom_handle.startswith("fav_") and custom_handle != LOCAL_FAV_HANDLE:
        creator_display = str(fav_name or custom_handle).strip() or custom_handle
    else:
        creator_display = LOCAL_FAV_DIR_NAME if is_local else (str(fav_name or "").strip() or DEFAULT_FAV_DIR_NAME)

    explicit_gt = str(creator_group_type or "").strip().lower()
    if explicit_gt:
        eff_group_type = explicit_gt
    elif handle.startswith("fav_") or handle == LOCAL_FAV_HANDLE:
        eff_group_type = "favorites"
    elif custom_handle:
        eff_group_type = "author"
    else:
        eff_group_type = "favorites"

    clean_authors = [str(a).strip() for a in (authors or []) if str(a).strip()]
    author_str = ", ".join(clean_authors)

    pub_ts = parse_jm_date_ts(pub_date) or parse_jm_date_ts(update_date)
    is_online_fav = (eff_group_type != "author") and (not is_local) and handle.startswith("fav_")
    extra_meta: dict[str, Any] = {
        "album_id": aid,
        "fav_fid": str(fid or DEFAULT_FAV_FID) if is_online_fav else "",
        "fav_name": "" if eff_group_type == "author" else creator_display,
        "episode_count": max(1, int(episode_count or 1)),
        "total_pages": max(len(media_files), int(total_pages or 0)),
        "pub_date": str(pub_date or "").strip(),
        "update_date": str(update_date or "").strip(),
        "download_completed": bool(download_completed),
        "chapters": chapters,
    }

    return {
        "source": "jmcomic",
        "work_id": aid,
        "creator_handle": handle,
        "creator_display_name": creator_display,
        "creator_group_type": eff_group_type,
        "library_root": os.path.abspath(library_path),
        "folder_rel_path": f"{fav_dir}/{album_dir_name}",
        "source_url": f"https://18comic.vip/album/{aid}/",
        "title": str(title or "").strip() or f"JM{aid}",
        "content_text": str(description or "").strip(),
        "author_name": author_str,
        "tags": build_jm_tags_list(authors=clean_authors, works=works, actors=actors, tags=tags),
        "like_count": parse_jm_count(likes),
        "view_count": parse_jm_count(views),
        "reply_count": parse_jm_count(comment_count),
        "published_at": pub_ts,
        "extra_metadata": extra_meta,
        "media_files": media_files,
    }
