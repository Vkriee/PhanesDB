"""EHentai 两级收藏夹/图集目录对账扫描 (core/db/scanner_ehentai.py)。"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any, Callable

from ..media_probe import classify_media_ext
from .ingest_helpers import resolve_inherited_favorite


def _natural_page_sort_key(stem: str) -> tuple[int, int | str, str]:
    """自然页码排序：纯数字或带数字前缀的文件名按数值升序排列。"""
    if stem.isdigit():
        return (0, int(stem), stem)
    m = re.match(r"^(\d+)", stem)
    if m:
        return (0, int(m.group(1)), stem)
    return (1, 0, stem.lower())


class _EhentaiScannerMixin:
    def scan_two_level_gallery_folder(
        self,
        source: str,
        library_root: str,
        *,
        probe_dimensions: bool = True,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """
        通用两级收藏夹/图集目录对账扫描：{library_root}/{favcat}_{收藏夹名}/{图集文件夹}/{001.jpg,...}。

        数据模型（多图图集模式）：
        - `creators` 表：收藏夹文件夹（如 `Favorites 0`，handle=`favcat_0`，folder_rel_path=`0_Favorites 0`）
        - `works` 表：单本图集（work_id=`gid`，cover_* 为第 1 页）
        - `media_files` 表：图集全部页面（media_index=0..N-1，按页码升序）
        """
        t0 = time.perf_counter()
        abs_root = os.path.abspath(library_root)
        if not os.path.isdir(abs_root):
            return {
                "ok": False,
                "error": f"媒体库路径不存在: {abs_root}",
                "creators": 0,
                "works": 0,
                "media_files": 0,
                "new_probed": 0,
                "elapsed_sec": 0.0,
            }

        self.set_library_root(abs_root)
        fav_dir_re = re.compile(r"^(\d+)_(.+)$")
        gid_re = re.compile(r"\((\d+)\)$")
        fav_folders: list[dict[str, Any]] = []
        total_galleries = 0
        total_disk_files = 0

        with os.scandir(abs_root) as fav_entries:
            for fav_ent in fav_entries:
                if stop_event is not None and stop_event.is_set():
                    return {
                        "ok": False,
                        "aborted": True,
                        "source": source,
                        "library_root": abs_root,
                        "scanned_folders": total_galleries,
                        "scanned_files": total_disk_files,
                        "new_probed": 0,
                        "new_works": 0,
                        "elapsed_sec": round(time.perf_counter() - t0, 3),
                    }
                if not fav_ent.is_dir(follow_symlinks=False) or fav_ent.name.startswith("."):
                    continue
                fm = fav_dir_re.match(fav_ent.name)
                if fm:
                    favcat = int(fm.group(1))
                    favcat_name = fm.group(2).strip() or f"Favorites {favcat}"
                    creator_handle = f"favcat_{favcat}"
                    external_id = str(favcat)
                else:
                    favcat = -1
                    favcat_name = fav_ent.name
                    creator_handle = fav_ent.name
                    external_id = fav_ent.name

                galleries_in_fav: list[dict[str, Any]] = []
                try:
                    with os.scandir(fav_ent.path) as gal_entries:
                        for gal_ent in gal_entries:
                            if stop_event is not None and stop_event.is_set():
                                return {
                                    "ok": False,
                                    "aborted": True,
                                    "source": source,
                                    "library_root": abs_root,
                                    "scanned_folders": total_galleries,
                                    "scanned_files": total_disk_files,
                                    "new_probed": 0,
                                    "new_works": 0,
                                    "elapsed_sec": round(time.perf_counter() - t0, 3),
                                }
                            if not gal_ent.is_dir(follow_symlinks=False) or gal_ent.name.startswith("."):
                                continue
                            gm = gid_re.search(gal_ent.name)
                            gid = gm.group(1) if gm else gal_ent.name
                            clean_title = gal_ent.name[: gm.start()].strip() if gm else gal_ent.name
                            rel_folder = f"{fav_ent.name}/{gal_ent.name}"
                            files: list[tuple[str, str, int, int]] = []
                            try:
                                with os.scandir(gal_ent.path) as page_entries:
                                    for pent in page_entries:
                                        if not pent.is_file(follow_symlinks=False):
                                            continue
                                        if pent.name.endswith(".part") or pent.name.startswith("."):
                                            continue
                                        mtype = classify_media_ext(pent.name)
                                        if mtype is None:
                                            continue
                                        try:
                                            st = pent.stat(follow_symlinks=False)
                                        except OSError:
                                            continue
                                        if st.st_size <= 0:
                                            continue
                                        stem = os.path.splitext(pent.name)[0]
                                        rel_path = f"{rel_folder}/{pent.name}"
                                        files.append((stem, rel_path, int(st.st_size), int(st.st_mtime)))
                                        total_disk_files += 1
                            except OSError:
                                continue
                            if files:
                                files.sort(key=lambda x: _natural_page_sort_key(x[0]))
                                galleries_in_fav.append(
                                    {
                                        "gid": gid,
                                        "title": clean_title or gid,
                                        "gal_dir_name": gal_ent.name,
                                        "rel_folder": rel_folder,
                                        "files": files,
                                    }
                                )
                                total_galleries += 1
                except OSError:
                    continue

                if galleries_in_fav:
                    fav_folders.append(
                        {
                            "favcat": favcat,
                            "favcat_name": favcat_name,
                            "fav_dir": fav_ent.name,
                            "creator_handle": creator_handle,
                            "external_id": external_id,
                            "galleries": galleries_in_fav,
                        }
                    )

        now_ts = int(time.time())
        new_works_for_fts: list[int] = []
        touched_works_cover: set[int] = set()
        seen_creator_ids: set[int] = set()
        rebuilt_media_work_ids: list[int] = []

        with self._write_lock:
            conn = self._get_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for fav in fav_folders:
                    favcat = fav["favcat"]
                    favcat_name = fav["favcat_name"]
                    fav_dir = fav["fav_dir"]
                    creator_handle = fav["creator_handle"]
                    external_id = fav["external_id"]

                    if favcat >= 0:
                        crow = conn.execute(
                            """
                            SELECT id FROM creators
                            WHERE source = ? AND (handle = ? OR favcat = ? OR folder_rel_path = ?)
                            ORDER BY CASE WHEN handle = ? THEN 0 ELSE 1 END, id ASC
                            LIMIT 1
                            """,
                            (source, creator_handle, favcat, fav_dir, creator_handle),
                        ).fetchone()
                    else:
                        crow = conn.execute(
                            """
                            SELECT id FROM creators
                            WHERE source = ? AND (handle = ? OR folder_rel_path = ?)
                            LIMIT 1
                            """,
                            (source, creator_handle, fav_dir),
                        ).fetchone()

                    if crow is None:
                        cur = conn.execute(
                            """
                            INSERT INTO creators(
                                source, external_id, handle, display_name,
                                folder_rel_path,
                                group_name, group_type, favcat, favcat_name, updated_at
                            ) VALUES (?, ?, ?, ?, ?, '', '', ?, ?, ?)
                            """,
                            (
                                source,
                                external_id,
                                creator_handle,
                                favcat_name,
                                fav_dir,
                                favcat,
                                favcat_name,
                                now_ts,
                            ),
                        )
                        creator_id = int(cur.lastrowid)
                    else:
                        creator_id = int(crow["id"])
                        conn.execute(
                            """
                            UPDATE creators
                            SET external_id = ?,
                                handle = ?,
                                display_name = ?,
                                folder_rel_path = ?,
                                group_name = '',
                                group_type = '',
                                favcat = ?,
                                favcat_name = ?,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                external_id,
                                creator_handle,
                                favcat_name,
                                fav_dir,
                                favcat,
                                favcat_name,
                                now_ts,
                                creator_id,
                            ),
                        )
                    seen_creator_ids.add(creator_id)

                    for g in fav["galleries"]:
                        gid = g["gid"]
                        files = g["files"]
                        first_rel = files[0][1]
                        first_size = files[0][2]
                        first_mtime = files[0][3]
                        first_type = classify_media_ext(first_rel) or "image"
                        has_video = 1 if any((classify_media_ext(rp) or "image") == "video" for _, rp, _, _ in files) else 0

                        wrow = conn.execute(
                            "SELECT id, creator_id, extra_metadata_json FROM works WHERE source = ? AND work_id = ? LIMIT 1",
                            (source, gid),
                        ).fetchone()

                        cur_ex_meta: dict[str, Any] = {}
                        if wrow is None:
                            extra_json = json.dumps(
                                {
                                    "gid": gid,
                                    "favcat": favcat,
                                    "favcat_name": favcat_name,
                                    "gallery_folder": g["gal_dir_name"],
                                    "total_pages": len(files),
                                },
                                ensure_ascii=False,
                            )
                            inh_fav, inh_fav_at = resolve_inherited_favorite(conn, source, gid)
                            wcur = conn.execute(
                                """
                                INSERT INTO works(
                                    source, work_id, creator_id,
                                    author_external_id, author_handle, author_name, title,
                                    is_favorite, favorited_at,
                                    published_at, crawled_at, media_count, has_video,
                                    cover_rel_path, cover_type,
                                    cover_width, cover_height, cover_file_size,
                                    extra_metadata_json
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, 1000, 1000, ?, ?)
                                """,
                                (
                                    source,
                                    gid,
                                    creator_id,
                                    gid,
                                    gid,
                                    g["title"],
                                    g["title"],
                                    inh_fav,
                                    inh_fav_at,
                                    first_mtime,
                                    len(files),
                                    has_video,
                                    first_rel,
                                    first_type,
                                    first_size,
                                    extra_json,
                                ),
                            )
                            wid = int(wcur.lastrowid)
                            new_works_for_fts.append(wid)
                        else:
                            wid = int(wrow["id"])
                            old_cid = int(wrow["creator_id"])
                            try:
                                cur_ex_meta = json.loads(wrow["extra_metadata_json"] or "{}")
                                if not isinstance(cur_ex_meta, dict):
                                    cur_ex_meta = {}
                            except Exception:
                                cur_ex_meta = {}
                            if old_cid != creator_id:
                                seen_creator_ids.add(old_cid)
                                cur_ex_meta.update(
                                    {
                                        "gid": gid,
                                        "favcat": favcat,
                                        "favcat_name": favcat_name,
                                        "gallery_folder": g["gal_dir_name"],
                                    }
                                )
                                conn.execute(
                                    """
                                    UPDATE works
                                    SET creator_id = ?, extra_metadata_json = ?
                                    WHERE id = ?
                                    """,
                                    (creator_id, json.dumps(cur_ex_meta, ensure_ascii=False), wid),
                                )
                                touched_works_cover.add(wid)

                        existing_mfs = conn.execute(
                            """
                            SELECT id, media_index, rel_path, original_url, media_type,
                                   width, height, duration_ms, bitrate, file_size, file_mtime, alt_text
                            FROM media_files
                            WHERE work_id = ?
                            ORDER BY media_index ASC
                            """,
                            (wid,),
                        ).fetchall()

                        unchanged = len(existing_mfs) == len(files) and all(
                            int(existing_mfs[i]["media_index"]) == i
                            and existing_mfs[i]["rel_path"] == files[i][1]
                            and int(existing_mfs[i]["file_size"] or 0) == files[i][2]
                            for i in range(len(files))
                        )
                        if unchanged:
                            continue

                        old_by_rel = {r["rel_path"]: r for r in existing_mfs}
                        old_by_name = {os.path.basename(str(r["rel_path"] or "")): r for r in existing_mfs}

                        conn.execute("DELETE FROM media_files WHERE work_id = ?", (wid,))
                        if existing_mfs:
                            rebuilt_media_work_ids.append(wid)
                        for idx, (_stem, rel_path, fsize, fmtime) in enumerate(files):
                            m_type = classify_media_ext(rel_path) or "image"
                            prev = old_by_rel.get(rel_path) or old_by_name.get(os.path.basename(rel_path))
                            if prev is not None and int(prev["file_size"] or 0) == fsize:
                                w_px = int(prev["width"] or 0)
                                h_px = int(prev["height"] or 0)
                                dur_ms = int(prev["duration_ms"] or 0)
                                br = int(prev["bitrate"] or 0)
                                orig_url = str(prev["original_url"] or "")
                                alt_t = str(prev["alt_text"] or "")
                            else:
                                w_px, h_px, dur_ms, br = 0, 0, 0, 0
                                orig_url = str(prev["original_url"] or "") if prev is not None else ""
                                alt_t = str(prev["alt_text"] or "") if prev is not None else ""

                            conn.execute(
                                """
                                INSERT INTO media_files(
                                    work_id, media_index, rel_path, original_url,
                                    media_type, width, height, duration_ms, bitrate,
                                    file_size, file_mtime, alt_text
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    wid,
                                    idx,
                                    rel_path,
                                    orig_url,
                                    m_type,
                                    w_px,
                                    h_px,
                                    dur_ms,
                                    br,
                                    fsize,
                                    fmtime,
                                    alt_t,
                                ),
                            )
                        if wrow is not None:
                            total_pages = int(cur_ex_meta.get("total_pages") or 0)
                            if bool(cur_ex_meta.get("download_completed")) and total_pages > 0 and len(files) < total_pages:
                                cur_ex_meta["download_completed"] = False
                                conn.execute(
                                    "UPDATE works SET extra_metadata_json = ? WHERE id = ?",
                                    (json.dumps(cur_ex_meta, ensure_ascii=False), wid),
                                )
                        touched_works_cover.add(wid)

                for wid in touched_works_cover:
                    self._refresh_work_cover_and_counts(conn, wid)
                for wid in new_works_for_fts:
                    self._sync_work_fts(conn, wid)
                for cid in seen_creator_ids:
                    self._refresh_creator_stats(conn, cid)
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        if progress_cb:
            progress_cb(
                {
                    "stage": "indexed",
                    "folders": total_galleries,
                    "total_files": total_disk_files,
                    "new_works": len(new_works_for_fts),
                    "index_elapsed_sec": round(time.perf_counter() - t0, 3),
                }
            )

        elapsed = round(time.perf_counter() - t0, 3)
        summary = self.get_summary_counts()
        return {
            "ok": True,
            "source": source,
            "library_root": abs_root,
            "scanned_folders": total_galleries,
            "scanned_files": total_disk_files,
            "new_probed": 0,
            "new_works": len(new_works_for_fts),
            "elapsed_sec": elapsed,
            **summary,
        }
