"""
迁移 013：将 EHentai 独立库 (plugins/ehentai/data/ehentai.db) 从旧版
「每本图集 = 1 条 creator、每页 = 1 条 work」无损合并为新版
「每个收藏夹 (Favorites N) = 1 条 creator、每本图集 = 1 条多图 work、所有页 = media_files」。

特性：
1. 修改前严格调用 create_migration_backup() 备份 ehentai.db（由后端健康运行满 7 天自动清理）；
2. 完整保留收藏状态 (is_favorite / favorited_at)、标签与多语译名、已探测宽高/体积/mtime 与外链；
3. 严格幂等：对已完成迁移或无旧版记录的库自动跳过。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from typing import Any, Callable

_FAV_DIR_RE = re.compile(r"^(\d+)_(.+)$")
_LEGACY_PAGE_WORK_RE = re.compile(r"^.+_\d+$")


def _needs_migration(conn: sqlite3.Connection) -> bool:
    tables = {
        str(r[0])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    if "creators" not in tables or "works" not in tables:
        return False

    c_rows = conn.execute(
        "SELECT handle, folder_rel_path, favcat FROM creators WHERE source = 'ehentai'"
    ).fetchall()
    for r in c_rows:
        handle = str(r["handle"] or "")
        folder_rel = str(r["folder_rel_path"] or "").replace("\\", "/").strip("/")
        favcat = int(r["favcat"]) if r["favcat"] is not None else -1
        if "/" in folder_rel:
            return True
        if favcat >= 0 and not handle.startswith("favcat_"):
            return True

    w_rows = conn.execute(
        "SELECT work_id FROM works WHERE source = 'ehentai' LIMIT 50"
    ).fetchall()
    for r in w_rows:
        if _LEGACY_PAGE_WORK_RE.match(str(r["work_id"] or "")):
            return True

    return False


def _natural_work_sort_key(work_id: str, row_id: int) -> tuple[int, int, str, int]:
    m = re.search(r"_(\d+)$", work_id)
    if m:
        return (0, int(m.group(1)), work_id, row_id)
    return (1, 0, work_id, row_id)


def _derive_favcat_info(creator_row: sqlite3.Row) -> tuple[int, str, str, str]:
    """返回 (favcat, favcat_name, fav_dir, gal_dir)。"""
    folder_rel = str(creator_row["folder_rel_path"] or "").replace("\\", "/").strip("/")
    raw_favcat = int(creator_row["favcat"]) if creator_row["favcat"] is not None else -1
    raw_favname = str(creator_row["favcat_name"] or "").strip()

    if "/" in folder_rel:
        fav_dir, gal_dir = folder_rel.split("/", 1)
    else:
        fav_dir = ""
        gal_dir = folder_rel

    fm = _FAV_DIR_RE.match(fav_dir) if fav_dir else None
    if fm:
        favcat = int(fm.group(1))
        favcat_name = raw_favname or fm.group(2).strip() or f"Favorites {favcat}"
    elif raw_favcat >= 0:
        favcat = raw_favcat
        favcat_name = raw_favname or f"Favorites {favcat}"
        if not fav_dir:
            safe_name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "nya", favcat_name).strip(" .") or f"Favorites_{favcat}"
            fav_dir = f"{favcat}_{safe_name}"
    else:
        favcat = 0
        favcat_name = raw_favname or "Favorites 0"
        if not fav_dir:
            fav_dir = "0_Favorites 0"

    return favcat, favcat_name, fav_dir, gal_dir


def _extract_gallery_url(creator_row: sqlite3.Row, work_rows: list[sqlite3.Row]) -> str:
    try:
        urls = json.loads(creator_row["external_urls_json"] or "[]")
        if isinstance(urls, list) and urls and isinstance(urls[0], dict):
            u = str(urls[0].get("expanded_url") or urls[0].get("url") or "").strip()
            if u:
                return u
    except Exception:
        pass
    for wr in work_rows:
        u = str(wr["source_url"] or "").strip()
        if "/g/" in u:
            return u
    return str(work_rows[0]["source_url"] or "").strip() if work_rows else ""


def _migrate_ehentai_db(db_path: str) -> dict[str, int]:
    from core.db import MediaDatabase

    db = MediaDatabase(db_path)
    migrated_galleries = 0
    merged_pages = 0
    favcat_creator_ids: set[int] = set()
    now_ts = int(time.time())

    try:
        with db._write_lock:
            conn = db._get_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                all_creators = conn.execute(
                    "SELECT * FROM creators WHERE source = 'ehentai' ORDER BY id ASC"
                ).fetchall()

                legacy_creators: list[sqlite3.Row] = []
                existing_fav_creators: dict[str, int] = {}

                for c in all_creators:
                    handle = str(c["handle"] or "")
                    folder_rel = str(c["folder_rel_path"] or "").replace("\\", "/").strip("/")
                    is_already_fav = handle.startswith("favcat_") and "/" not in folder_rel
                    if is_already_fav:
                        existing_fav_creators[handle] = int(c["id"])
                    else:
                        legacy_creators.append(c)

                def _ensure_fav_creator(
                    favcat: int,
                    favcat_name: str,
                    fav_dir: str,
                    updated_at: int,
                ) -> int:
                    handle = f"favcat_{favcat}" if favcat >= 0 else fav_dir
                    if handle in existing_fav_creators:
                        cid = existing_fav_creators[handle]
                        conn.execute(
                            """
                            UPDATE creators
                            SET display_name = CASE WHEN ? != '' THEN ? ELSE display_name END,
                                folder_rel_path = CASE WHEN ? != '' THEN ? ELSE folder_rel_path END,
                                group_name = '', group_type = '',
                                favcat = ?, favcat_name = CASE WHEN ? != '' THEN ? ELSE favcat_name END,
                                updated_at = MAX(updated_at, ?)
                            WHERE id = ?
                            """,
                            (
                                favcat_name, favcat_name,
                                fav_dir, fav_dir,
                                favcat, favcat_name, favcat_name,
                                updated_at, cid,
                            ),
                        )
                        favcat_creator_ids.add(cid)
                        return cid

                    fav_url = f"https://e-hentai.org/favorites.php?favcat={favcat}" if favcat >= 0 else ""
                    ext_urls_json = (
                        json.dumps(
                            [
                                {
                                    "url": fav_url,
                                    "expanded_url": fav_url,
                                    "display_url": f"favorites.php?favcat={favcat}",
                                }
                            ],
                            ensure_ascii=False,
                        )
                        if fav_url
                        else "[]"
                    )
                    cur = conn.execute(
                        """
                        INSERT INTO creators(
                            source, external_id, handle, display_name, external_urls_json,
                            folder_rel_path,
                            group_name, group_type, favcat, favcat_name, updated_at
                        ) VALUES ('ehentai', ?, ?, ?, ?, ?, '', '', ?, ?, ?)
                        """,
                        (
                            str(favcat) if favcat >= 0 else fav_dir,
                            handle,
                            favcat_name,
                            ext_urls_json,
                            fav_dir,
                            favcat,
                            favcat_name,
                            updated_at or now_ts,
                        ),
                    )
                    cid = int(cur.lastrowid)
                    existing_fav_creators[handle] = cid
                    favcat_creator_ids.add(cid)
                    return cid

                # 收集并合并每个旧图集 creator
                new_work_ids: list[int] = []
                for c in legacy_creators:
                    old_cid = int(c["id"])
                    gid = str(c["external_id"] or c["handle"] or "").strip()
                    favcat, favcat_name, fav_dir, gal_dir = _derive_favcat_info(c)

                    w_rows = conn.execute(
                        "SELECT * FROM works WHERE source = 'ehentai' AND creator_id = ?",
                        (old_cid,),
                    ).fetchall()
                    w_rows.sort(key=lambda r: _natural_work_sort_key(str(r["work_id"] or ""), int(r["id"])))

                    if not w_rows:
                        conn.execute("DELETE FROM creators WHERE id = ?", (old_cid,))
                        continue

                    target_cid = _ensure_fav_creator(
                        favcat, favcat_name, fav_dir, int(c["updated_at"] or now_ts)
                    )

                    old_wids = [int(r["id"]) for r in w_rows]
                    is_fav = max(int(r["is_favorite"] or 0) for r in w_rows)
                    fav_at = max(int(r["favorited_at"] or 0) for r in w_rows)
                    pub_at = max(int(r["published_at"] or 0) for r in w_rows)
                    crawled_at = max(int(r["crawled_at"] or 0) for r in w_rows) or int(c["updated_at"] or now_ts)
                    gal_url = _extract_gallery_url(c, w_rows)

                    title = str(c["display_name"] or "").strip() or gid
                    content_text = str(c["bio"] or "").strip()
                    if not content_text:
                        for wr in w_rows:
                            ct = str(wr["content_text"] or "").strip()
                            if ct:
                                content_text = ct
                                break

                    group_name = str(c["group_name"] or "").strip()
                    group_type = str(c["group_type"] or "").strip()
                    author_handle = group_name or str(w_rows[0]["author_handle"] or gid)
                    author_name = group_name or str(w_rows[0]["author_name"] or title)

                    # 合并标签（tags_json + work_tags 表）
                    merged_tags: list[dict[str, str]] = []
                    seen_tag_keys: set[tuple[str, str]] = set()
                    tag_ids_to_link: set[int] = set()

                    for wr in w_rows:
                        try:
                            tlist = json.loads(wr["tags_json"] or "[]")
                            if isinstance(tlist, list):
                                for t in tlist:
                                    if isinstance(t, dict) and t.get("name"):
                                        ns = str(t.get("namespace") or "").strip().lower()
                                        nm = str(t.get("name") or "").strip()
                                        k = (ns, nm.lower())
                                        if k not in seen_tag_keys:
                                            seen_tag_keys.add(k)
                                            merged_tags.append(
                                                {
                                                    "name": nm,
                                                    "translated_name": str(t.get("translated_name") or ""),
                                                    "namespace": ns,
                                                }
                                            )
                        except Exception:
                            pass

                    placeholders = ",".join("?" for _ in old_wids)
                    for tr in conn.execute(
                        f"SELECT DISTINCT tag_id FROM work_tags WHERE work_id IN ({placeholders})",
                        old_wids,
                    ).fetchall():
                        tag_ids_to_link.add(int(tr["tag_id"]))

                    # 按页序收集所有 media_files 并去重
                    collected_medias: list[dict[str, Any]] = []
                    seen_rel_paths: set[str] = set()
                    for wr in w_rows:
                        mfs = conn.execute(
                            "SELECT * FROM media_files WHERE work_id = ? ORDER BY media_index ASC, id ASC",
                            (int(wr["id"]),),
                        ).fetchall()
                        for mf in mfs:
                            rp = str(mf["rel_path"] or "").replace("\\", "/")
                            if not rp or rp in seen_rel_paths:
                                continue
                            seen_rel_paths.add(rp)
                            collected_medias.append(dict(mf))

                    # 合并 extra_metadata
                    extra_meta: dict[str, Any] = {}
                    try:
                        rp = json.loads(c["raw_profile_json"] or "{}")
                        if isinstance(rp, dict):
                            extra_meta.update(rp)
                    except Exception:
                        pass
                    try:
                        wm = json.loads(w_rows[0]["extra_metadata_json"] or "{}")
                        if isinstance(wm, dict):
                            wm.pop("page", None)
                            extra_meta.update(wm)
                    except Exception:
                        pass
                    extra_meta.update(
                        {
                            "gid": gid,
                            "favcat": favcat,
                            "favcat_name": favcat_name,
                            "group_name": group_name,
                            "group_type": group_type,
                            "gallery_folder": gal_dir,
                            "total_pages": len(collected_medias) or len(w_rows),
                        }
                    )

                    # 删除旧页 works 与旧图集 creator
                    conn.execute(f"DELETE FROM works_fts WHERE rowid IN ({placeholders})", old_wids)
                    conn.execute(f"DELETE FROM works_fts_short WHERE rowid IN ({placeholders})", old_wids)
                    conn.execute(f"DELETE FROM work_tags WHERE work_id IN ({placeholders})", old_wids)
                    conn.execute(f"DELETE FROM media_files WHERE work_id IN ({placeholders})", old_wids)
                    conn.execute(f"DELETE FROM works WHERE id IN ({placeholders})", old_wids)
                    conn.execute("DELETE FROM creators WHERE id = ?", (old_cid,))

                    # 若目标收藏夹下已有同 work_id（极端重复残留），合并跳过重复插入
                    dup_w = conn.execute(
                        "SELECT id FROM works WHERE source = 'ehentai' AND creator_id = ? AND work_id = ? LIMIT 1",
                        (target_cid, gid),
                    ).fetchone()
                    if dup_w is not None:
                        new_wid = int(dup_w["id"])
                    else:
                        first_mf = collected_medias[0] if collected_medias else None
                        cover_rel = str(first_mf["rel_path"] if first_mf else (w_rows[0]["cover_rel_path"] or ""))
                        cover_type = str(first_mf["media_type"] if first_mf else (w_rows[0]["cover_type"] or "image"))
                        cover_w = int(first_mf["width"] if first_mf else (w_rows[0]["cover_width"] or 1000)) or 1000
                        cover_h = int(first_mf["height"] if first_mf else (w_rows[0]["cover_height"] or 1000)) or 1000
                        cover_sz = int(first_mf["file_size"] if first_mf else (w_rows[0]["cover_file_size"] or 0))
                        has_video = 1 if any(str(m.get("media_type")) == "video" for m in collected_medias) else 0

                        wcur = conn.execute(
                            """
                            INSERT INTO works(
                                source, work_id, source_url, creator_id,
                                author_external_id, author_handle, author_name,
                                title, content_text,
                                is_favorite, favorited_at,
                                published_at, crawled_at,
                                media_count, has_video,
                                cover_rel_path, cover_type,
                                cover_width, cover_height, cover_file_size,
                                tags_json, extra_metadata_json
                            ) VALUES (
                                'ehentai', ?, ?, ?,
                                ?, ?, ?,
                                ?, ?,
                                ?, ?,
                                ?, ?,
                                ?, ?,
                                ?, ?,
                                ?, ?, ?,
                                ?, ?
                            )
                            """,
                            (
                                gid,
                                gal_url,
                                target_cid,
                                gid,
                                author_handle,
                                author_name,
                                title,
                                content_text,
                                is_fav,
                                fav_at,
                                pub_at,
                                crawled_at,
                                len(collected_medias),
                                has_video,
                                cover_rel,
                                cover_type,
                                cover_w,
                                cover_h,
                                cover_sz,
                                json.dumps(merged_tags, ensure_ascii=False),
                                json.dumps(extra_meta, ensure_ascii=False),
                            ),
                        )
                        new_wid = int(wcur.lastrowid)

                    for m_idx, mf in enumerate(collected_medias):
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO media_files(
                                work_id, media_index, rel_path, original_url,
                                media_type, width, height, duration_ms, bitrate,
                                file_size, file_mtime, alt_text
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                new_wid,
                                m_idx,
                                str(mf["rel_path"]).replace("\\", "/"),
                                str(mf.get("original_url") or ""),
                                str(mf.get("media_type") or "image"),
                                int(mf.get("width") or 0),
                                int(mf.get("height") or 0),
                                int(mf.get("duration_ms") or 0),
                                int(mf.get("bitrate") or 0),
                                int(mf.get("file_size") or 0),
                                int(mf.get("file_mtime") or 0),
                                str(mf.get("alt_text") or ""),
                            ),
                        )
                    for tid in tag_ids_to_link:
                        conn.execute(
                            "INSERT OR IGNORE INTO work_tags(work_id, tag_id) VALUES (?, ?)",
                            (new_wid, tid),
                        )

                    new_work_ids.append(new_wid)
                    migrated_galleries += 1
                    merged_pages += len(collected_medias)

                for wid in new_work_ids:
                    db._refresh_work_cover_and_counts(conn, wid)
                    db._sync_work_fts(conn, wid)
                for cid in favcat_creator_ids:
                    db._refresh_creator_stats(conn, cid)

                conn.commit()
            except Exception:
                conn.rollback()
                raise

            try:
                conn.execute("INSERT INTO works_fts(works_fts) VALUES('optimize');")
                conn.execute("INSERT INTO works_fts_short(works_fts_short) VALUES('optimize');")
                conn.commit()
            except sqlite3.OperationalError:
                pass
    finally:
        db.close_all()

    return {
        "migrated_galleries": migrated_galleries,
        "favcat_creators": len(favcat_creator_ids),
        "merged_pages": merged_pages,
    }


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    db_path = os.path.join(root, "plugins", "ehentai", "data", "ehentai.db")
    if not os.path.isfile(db_path):
        return {
            "migrated_galleries": 0,
            "favcat_creators": 0,
            "merged_pages": 0,
            "skipped": True,
        }

    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        needed = _needs_migration(conn)
    finally:
        conn.close()

    if not needed:
        return {
            "migrated_galleries": 0,
            "favcat_creators": 0,
            "merged_pages": 0,
            "skipped": True,
        }

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(
        root,
        "013_ehentai_favcat_multi_image",
        [db_path],
    )
    if progress_cb:
        progress_cb(f"已备份 ehentai.db 至 {backup_dir}，开始合并图集为多图模式...")

    res = _migrate_ehentai_db(db_path)
    if progress_cb:
        progress_cb(
            f"EHentai 迁移完成：{res['migrated_galleries']} 本图集（{res['merged_pages']} 页）已归入 {res['favcat_creators']} 个收藏夹。"
        )
    return {
        **res,
        "backup_dir": backup_dir,
        "skipped": False,
    }
