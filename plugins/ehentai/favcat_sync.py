"""
EHentai 收藏夹目录迁移对账、单图集回查与多图事件记录构建 (plugins/ehentai/favcat_sync.py)。

职责：
1. 收藏夹与图集本地目录命名规范 (`favcat_creator_handle` / `format_favcat_dir` / `format_gallery_dir`)
2. 收藏夹变更自动移动本地文件夹并同步更新 DB 中的 work 归属与相对路径 (`reconcile_favcat_folder_moves`)
3. 从本地 `ehentai.db` 回查单图集完整 URL (`resolve_gallery_url_from_db`)
4. 收藏夹档案与整本多图图集入库载荷构建 (`build_favcat_profile_payload` / `build_gallery_work_record`)
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any, Callable

from core.creeper import logger
from core.db import MediaDatabase
from core.plugin_sdk import load_blacklisted_work_ids, load_trashed_work_ids, sanitize_filename


def favcat_creator_handle(favcat: int) -> str:
    return f"favcat_{int(favcat)}"


def format_favcat_dir(favcat: int, favcat_name: str) -> str:
    safe = sanitize_filename(favcat_name or f"Favorites {favcat}", fallback=f"Favorites_{favcat}", max_len=48)
    return f"{favcat}_{safe}"


def format_gallery_dir(title: str, gid: str) -> str:
    safe_title = sanitize_filename(title or gid, fallback=gid, max_len=85)
    return f"{safe_title}({gid})"


def reconcile_favcat_folder_moves(
    db_path: str,
    library_path: str,
    fav_map: dict[str, tuple[int, str, str]],
    emit_fn: Callable[[str, dict[str, Any]], None] | None = None,
    *,
    base_url: str = "https://e-hentai.org",
) -> int:
    """
    对比 ehentai.db 中已有活跃图集 work 记录与最新收藏夹映射 `gid -> (favcat, favcat_name, url)`：
    - 收藏夹远端改名时复用 core/db/move_ops.rename_creator_folder 原地重命名并重写全部相对路径；
    - 图集跨收藏夹移动时复用 core/db/move_ops.move_work_to_creator 安全合并迁移并原地更新 DB；
    - 强制跳过回收站（trashed_at > 0）与黑名单作品，完成后发射 creator_profile 与 works_relocated 事件。
    返回迁移的图集数量。
    """
    if not db_path or not os.path.isfile(db_path) or not fav_map:
        return 0

    abs_lib = os.path.abspath(library_path)
    excluded_gids = load_blacklisted_work_ids(db_path, "ehentai") | load_trashed_work_ids(db_path, "ehentai")

    moved_count = 0
    renamed_any = False
    moved_work_ids: list[int] = []
    from_creator_ids: set[int] = set()
    to_creator_ids: set[int] = set()
    emitted_favcats: dict[int, str] = {}

    db = MediaDatabase(db_path, library_root=abs_lib)
    try:
        # 1. 先处理同一收藏夹远端改名导致的目录名变化（O(1) 整目录原子重命名）
        seen_cats: dict[int, str] = {}
        for new_cat, new_cat_name, _ in fav_map.values():
            seen_cats[int(new_cat)] = str(new_cat_name or f"Favorites {new_cat}").strip() or f"Favorites {new_cat}"

        for cat, cname in seen_cats.items():
            desired_fav_dir = format_favcat_dir(cat, cname)
            try:
                rres = db.rename_creator_folder(
                    "ehentai",
                    handle=favcat_creator_handle(cat),
                    favcat=cat,
                    new_folder_rel=desired_fav_dir,
                    new_display_name=cname,
                    new_favcat_name=cname,
                    external_id=str(cat),
                    extra_metadata_updates={"favcat": cat, "favcat_name": cname},
                )
            except Exception as exc:
                logger.warning("EHentai", "move", f"收藏夹 {cat} ({cname}) 改名目录迁移失败: {exc}")
                continue
            if rres.get("renamed"):
                renamed_any = True
                emitted_favcats[cat] = cname
                cid = int(rres.get("creator_id") or 0)
                if cid > 0:
                    from_creator_ids.add(cid)
                    to_creator_ids.add(cid)
                upd_ids = [int(x) for x in (rres.get("work_ids") or []) if int(x) > 0]
                moved_work_ids.extend(upd_ids)
                moved_count += len(upd_ids)
                logger.info(
                    "EHentai",
                    "move",
                    f"[MOVE] 收藏夹 {cat} 改名目录迁移: {rres.get('old_folder_rel')} -> {rres.get('new_folder_rel')} ({len(upd_ids)} 本)",
                )

        # 2. 再处理图集跨收藏夹移动（仅处理活跃且未拉黑作品）
        conn = db._get_conn()
        rows = conn.execute(
            """
            SELECT w.id AS wid, w.work_id AS gid, w.creator_id, c.favcat AS old_favcat
            FROM works w
            JOIN creators c ON c.id = w.creator_id
            WHERE w.source = 'ehentai' AND w.trashed_at = 0
            """
        ).fetchall()

        for r in rows:
            gid = str(r["gid"] or "").strip()
            if not gid or gid not in fav_map or gid in excluded_gids:
                continue
            new_cat, new_cat_name, _ = fav_map[gid]
            disp_name = str(new_cat_name or f"Favorites {new_cat}").strip() or f"Favorites {new_cat}"
            desired_fav_dir = format_favcat_dir(new_cat, disp_name)
            target_folder = {
                "folder_id": str(new_cat),
                "external_id": str(new_cat),
                "handle": favcat_creator_handle(new_cat),
                "name": disp_name,
                "folder_rel_path": desired_fav_dir,
                "group_name": "",
                "group_type": "",
                "favcat": int(new_cat),
                "favcat_name": disp_name,
            }
            try:
                mres = db.move_work_to_creator(
                    int(r["wid"]),
                    target_folder,
                    extra_metadata_patch={"favcat": int(new_cat), "favcat_name": disp_name},
                )
            except Exception as exc:
                logger.warning("EHentai", "move", f"图集 {gid} 跨收藏夹迁移失败，已跳过: {exc}")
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
            emitted_favcats[int(new_cat)] = disp_name

            old_cat = int(r["old_favcat"]) if r["old_favcat"] is not None else -1
            logger.info(
                "EHentai",
                "move",
                f"[MOVE] 图集 {gid} 收藏夹变更 ({old_cat} -> {new_cat}:{disp_name})，已迁移至目录: {desired_fav_dir}",
            )
    except sqlite3.Error as exc:
        logger.warning("EHentai", "move", f"数据库迁移对账跳过: {exc}")
        return moved_count
    finally:
        db.close_all()

    if emit_fn is not None:
        for cat, cname in emitted_favcats.items():
            emit_fn(
                "creator_profile",
                build_favcat_profile_payload(
                    favcat=cat,
                    favcat_name=cname,
                    library_path=abs_lib,
                    base_url=base_url,
                ),
            )
        if moved_work_ids or renamed_any:
            emit_fn(
                "works_relocated",
                {
                    "source": "ehentai",
                    "work_ids": sorted(set(moved_work_ids)),
                    "from_creator_ids": sorted(from_creator_ids),
                    "to_creator_ids": sorted(to_creator_ids),
                    "invalidate_all": renamed_any,
                    "moved_count": moved_count,
                },
            )

    return moved_count


def resolve_gallery_url_from_db(db_path: str, target: str) -> str:
    """从 ehentai.db 的 works 表按 gid 反查已记录的图集主页 URL。"""
    if not os.path.isfile(db_path):
        return ""
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT source_url FROM works WHERE source = 'ehentai' AND work_id = ? LIMIT 1",
            (target,),
        ).fetchone()
        if row and row["source_url"]:
            return str(row["source_url"])
    except Exception:
        pass
    finally:
        conn.close()
    return ""


def build_favcat_profile_payload(
    *,
    favcat: int,
    favcat_name: str,
    library_path: str,
    base_url: str = "https://e-hentai.org",
) -> dict[str, Any]:
    """构建 EHentai 收藏夹级 creator_profile 事件载荷（如 Favorites 0）。"""
    disp_name = (favcat_name or f"Favorites {favcat}").strip() or f"Favorites {favcat}"
    fav_url = f"{base_url}/favorites.php?favcat={favcat}"
    return {
        "source": "ehentai",
        "external_id": str(favcat),
        "handle": favcat_creator_handle(favcat),
        "display_name": disp_name,
        "bio": "",
        "external_urls": [{"url": fav_url, "expanded_url": fav_url, "display_url": f"favorites.php?favcat={favcat}"}],
        "library_root": library_path,
        "folder_rel_path": format_favcat_dir(favcat, disp_name),
        "group_name": "",
        "group_type": "",
        "favcat": favcat,
        "favcat_name": disp_name,
        "raw_profile": {
            "favcat": favcat,
            "favcat_name": disp_name,
        },
    }


def build_gallery_work_record(
    *,
    library_path: str,
    gid: str,
    title: str,
    title_jpn: str,
    gal_url: str,
    meta: dict[str, Any],
    tags: list[dict[str, str]],
    group_name: str,
    group_type: str,
    favcat: int,
    favcat_name: str,
    fav_dir: str,
    gal_dir_name: str,
    media_files: list[dict[str, Any]],
    download_completed: bool = False,
) -> dict[str, Any]:
    """构建 EHentai 单本图集的多图 WorkPayload（整本图集为 1 条 work，所有页按序存入 media_files）。"""
    disp_fav = (favcat_name or f"Favorites {favcat}").strip() or f"Favorites {favcat}"
    return {
        "source": "ehentai",
        "work_id": str(gid),
        "source_url": gal_url,
        "creator_handle": favcat_creator_handle(favcat),
        "creator_display_name": disp_fav,
        "creator_group_name": "",
        "creator_group_type": "",
        "creator_favcat": favcat,
        "creator_favcat_name": disp_fav,
        "library_root": library_path,
        "folder_rel_path": fav_dir,
        "author_external_id": str(gid),
        "author_handle": group_name or str(gid),
        "author_name": group_name or title,
        "title": title,
        "content_text": title_jpn if title_jpn and title_jpn != title else "",
        "tags": tags,
        "published_at": int(meta.get("posted_at") or 0),
        "extra_metadata": {
            "gid": str(gid),
            "category": meta.get("category"),
            "uploader": meta.get("uploader"),
            "total_pages": meta.get("total_pages"),
            "favcat": favcat,
            "favcat_name": disp_fav,
            "group_name": group_name,
            "group_type": group_type,
            "gallery_folder": gal_dir_name,
            "download_completed": bool(download_completed),
        },
        "media_files": media_files,
    }
