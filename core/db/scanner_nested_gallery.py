"""通用 2/3 级可变深度多话图集目录对账扫描 (core/db/scanner_nested_gallery.py)。"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any, Callable

from ..media_probe import classify_media_ext
from .ingest_helpers import resolve_inherited_favorite

_WORK_ID_SUFFIX_RE = re.compile(r"\(([A-Za-z0-9_-]*\d+[A-Za-z0-9_-]*)\)$")
_CHAPTER_PREFIX_RE = re.compile(r"^(\d+)(?:[_\-\s]+(.*))?$")


def _is_temp_artifact(filename: str) -> bool:
    """判断是否为下载或转码中断残留的临时文件（如 .part / .tmp / .part.mp4）。"""
    low = filename.lower()
    return low.endswith((".part", ".tmp")) or ".part." in low or ".tmp." in low


def _natural_page_sort_key(stem: str) -> tuple[int, int, str]:
    """自然页码排序：纯数字或带前导数字的文件名按数值升序排列。"""
    if stem.isdigit():
        return (0, int(stem), stem)
    m = re.match(r"^(\d+)", stem)
    if m:
        return (0, int(m.group(1)), stem)
    return (1, 0, stem.lower())


def _natural_chapter_sort_key(dir_name: str) -> tuple[int, int, str]:
    """自然章节目录排序：前导数字序号按数值升序（001_第1话 < 002_第2话 < 010_第10话）。"""
    m = _CHAPTER_PREFIX_RE.match(dir_name)
    if m:
        return (0, int(m.group(1)), dir_name.lower())
    return (1, 0, dir_name.lower())


def _parse_work_dir(dir_name: str) -> tuple[str, str]:
    """从二级目录名解析末尾 ({id}) 提取 work_id 与干净标题，无后缀时兜底用目录名。"""
    m = _WORK_ID_SUFFIX_RE.search(dir_name)
    if not m:
        return dir_name, dir_name
    work_id = m.group(1).strip()
    clean_title = dir_name[: m.start()].strip()
    return work_id, clean_title or work_id


def _parse_chapter_title(dir_name: str) -> str:
    """从章节目录名提取展示标题（如 001_第1话 -> 第1话；纯数字或无前缀保留原名）。"""
    m = _CHAPTER_PREFIX_RE.match(dir_name)
    if m:
        rest = (m.group(2) or "").strip()
        if rest:
            return rest
    return dir_name


def _work_inner_rel_path(rel_path: str) -> str:
    """提取作品目录内部的相对路径（保留章节子目录名以避免跨章节同名页冲突）。"""
    parts = str(rel_path or "").replace("\\", "/").strip("/").split("/")
    if len(parts) >= 3:
        return "/".join(parts[2:])
    return os.path.basename(str(rel_path or ""))


def _scan_dir_media_files(
    dir_path: str,
    rel_prefix: str,
) -> tuple[list[tuple[str, str, int, int]], bool]:
    """扫描单个目录下的直接合法媒体文件，同时标记是否发现临时残片文件。"""
    files: list[tuple[str, str, int, int]] = []
    has_temp = False
    try:
        with os.scandir(dir_path) as entries:
            for ent in entries:
                if not ent.is_file(follow_symlinks=False):
                    continue
                if ent.name.startswith("."):
                    continue
                if _is_temp_artifact(ent.name):
                    has_temp = True
                    continue
                if classify_media_ext(ent.name) is None:
                    continue
                try:
                    st = ent.stat(follow_symlinks=False)
                except OSError:
                    continue
                if st.st_size <= 0:
                    continue
                stem = os.path.splitext(ent.name)[0]
                rel_path = f"{rel_prefix}/{ent.name}"
                files.append((stem, rel_path, int(st.st_size), int(st.st_mtime)))
    except OSError:
        return [], False
    files.sort(key=lambda x: _natural_page_sort_key(x[0]))
    return files, has_temp


def _scan_nested_disk_tree(
    abs_root: str,
    stop_event: threading.Event | None,
) -> tuple[list[dict[str, Any]], int, int, bool]:
    """
    扫描 2/3 级可变深度图集目录树：
    - 一级目录：{fav_dir}（收藏夹）
    - 二级目录：{work_dir}（本子）
      - 单话：直接包含媒体文件
      - 多话：包含按前导序号排序的章节子目录，章节目录内包含媒体文件
    """
    fav_folders: list[dict[str, Any]] = []
    total_works = 0
    total_disk_files = 0

    with os.scandir(abs_root) as fav_entries:
        sorted_favs = sorted(
            (e for e in fav_entries if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")),
            key=lambda e: e.name.lower(),
        )

    for fav_ent in sorted_favs:
        if stop_event is not None and stop_event.is_set():
            return [], total_works, total_disk_files, True

        works_in_fav: list[dict[str, Any]] = []
        try:
            with os.scandir(fav_ent.path) as work_entries:
                sorted_works = sorted(
                    (e for e in work_entries if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")),
                    key=lambda e: e.name.lower(),
                )
        except OSError:
            continue

        for work_ent in sorted_works:
            if stop_event is not None and stop_event.is_set():
                return [], total_works, total_disk_files, True

            work_id, clean_title = _parse_work_dir(work_ent.name)
            rel_work_folder = f"{fav_ent.name}/{work_ent.name}"
            direct_files, direct_has_temp = _scan_dir_media_files(work_ent.path, rel_work_folder)

            chapter_entries: list[dict[str, Any]] = []
            has_empty_or_partial_subdir = False
            try:
                with os.scandir(work_ent.path) as sub_entries:
                    sorted_subs = sorted(
                        (e for e in sub_entries if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")),
                        key=lambda e: _natural_chapter_sort_key(e.name),
                    )
            except OSError:
                sorted_subs = []

            for sub_ent in sorted_subs:
                sub_rel = f"{rel_work_folder}/{sub_ent.name}"
                sub_files, sub_has_temp = _scan_dir_media_files(sub_ent.path, sub_rel)
                if sub_files:
                    chapter_entries.append(
                        {
                            "dir_name": sub_ent.name,
                            "title": _parse_chapter_title(sub_ent.name),
                            "files": sub_files,
                            "has_temp": sub_has_temp,
                        }
                    )
                    if sub_has_temp:
                        has_empty_or_partial_subdir = True
                else:
                    # 存在无有效媒体文件的孤立/残缺子目录
                    has_empty_or_partial_subdir = True

            if chapter_entries:
                all_files: list[tuple[str, str, int, int]] = []
                for ch in chapter_entries:
                    all_files.extend(ch["files"])
                has_incomplete_artifact = direct_has_temp or has_empty_or_partial_subdir or bool(direct_files)
                works_in_fav.append(
                    {
                        "work_id": work_id,
                        "title": clean_title,
                        "work_dir_name": work_ent.name,
                        "rel_folder": rel_work_folder,
                        "files": all_files,
                        "chapters": chapter_entries,
                        "has_incomplete_artifact": has_incomplete_artifact,
                    }
                )
                total_works += 1
                total_disk_files += len(all_files)
            elif direct_files:
                has_incomplete_artifact = direct_has_temp or has_empty_or_partial_subdir
                works_in_fav.append(
                    {
                        "work_id": work_id,
                        "title": clean_title,
                        "work_dir_name": work_ent.name,
                        "rel_folder": rel_work_folder,
                        "files": direct_files,
                        "chapters": [],
                        "has_incomplete_artifact": has_incomplete_artifact,
                    }
                )
                total_works += 1
                total_disk_files += len(direct_files)

        if works_in_fav:
            fav_folders.append(
                {
                    "fav_dir": fav_ent.name,
                    "works": works_in_fav,
                }
            )

    return fav_folders, total_works, total_disk_files, False


def _reconcile_extra_metadata(
    cur_ex_meta: dict[str, Any],
    work_info: dict[str, Any],
    *,
    is_new_work: bool,
) -> tuple[dict[str, Any], bool]:
    """
    合并并同步 extra_metadata_json（保留爬虫写入的附加字段，重建/对账 chapters[]，
    在检测到孤立残缺目录、临时文件或磁盘缺页/缺话时将 download_completed 重置为 False）。
    返回 (new_meta, meta_changed)。
    """
    new_meta = dict(cur_ex_meta)
    files = work_info["files"]
    scanned_chapters: list[dict[str, Any]] = work_info["chapters"]
    has_incomplete = bool(work_info["has_incomplete_artifact"])
    disk_missing = has_incomplete

    new_meta["gallery_folder"] = work_info["work_dir_name"]

    prev_total_pages = int(cur_ex_meta.get("total_pages") or 0)
    if is_new_work:
        new_meta["total_pages"] = len(files)
    else:
        if prev_total_pages > 0 and len(files) < prev_total_pages:
            disk_missing = True
        elif len(files) > prev_total_pages:
            new_meta["total_pages"] = len(files)

    prev_chapters_raw = cur_ex_meta.get("chapters")
    prev_chapters: list[dict[str, Any]] = (
        [c for c in prev_chapters_raw if isinstance(c, dict)]
        if isinstance(prev_chapters_raw, list)
        else []
    )

    if scanned_chapters:
        prev_by_dir: dict[str, dict[str, Any]] = {}
        prev_by_idx: dict[int, dict[str, Any]] = {}
        for pc in prev_chapters:
            dname = str(pc.get("dir_name") or "").strip()
            if dname:
                prev_by_dir[dname] = pc
                prev_by_dir[dname.lower()] = pc
            try:
                pidx = int(pc.get("index") or 0)
                if pidx > 0 and pidx not in prev_by_idx:
                    prev_by_idx[pidx] = pc
            except (TypeError, ValueError):
                pass

        rebuilt_chapters: list[dict[str, Any]] = []
        scanned_dir_lowers: set[str] = set()
        for seq_idx, ch in enumerate(scanned_chapters, start=1):
            dname = ch["dir_name"]
            scanned_dir_lowers.add(dname.lower())
            prev_ch = prev_by_dir.get(dname) or prev_by_dir.get(dname.lower()) or prev_by_idx.get(seq_idx)
            page_cnt = len(ch["files"])
            ch_has_temp = bool(ch.get("has_temp"))

            merged_ch = dict(prev_ch) if isinstance(prev_ch, dict) else {}
            prev_ch_pages = int(merged_ch.get("page_count") or 0)
            ch_missing = ch_has_temp or (prev_ch_pages > 0 and page_cnt < prev_ch_pages)
            if ch_missing:
                disk_missing = True

            if prev_ch is not None and "completed" in prev_ch:
                ch_completed = False if ch_missing else bool(prev_ch.get("completed"))
            else:
                ch_completed = not ch_has_temp

            existing_title = str(merged_ch.get("title") or "").strip()
            merged_ch.update(
                {
                    "index": seq_idx,
                    "photo_id": str(merged_ch.get("photo_id") or ""),
                    "title": existing_title or ch["title"],
                    "dir_name": dname,
                    "page_count": page_cnt,
                    "completed": ch_completed,
                }
            )
            rebuilt_chapters.append(merged_ch)

        for pc in prev_chapters:
            pdname = str(pc.get("dir_name") or "").strip().lower()
            if pdname and pdname not in scanned_dir_lowers:
                disk_missing = True
                break

        prev_ep_cnt = int(cur_ex_meta.get("episode_count") or 0)
        if prev_ep_cnt > 0 and len(rebuilt_chapters) < prev_ep_cnt:
            disk_missing = True
        new_meta["episode_count"] = max(prev_ep_cnt, len(rebuilt_chapters)) if not is_new_work else len(rebuilt_chapters)
        new_meta["chapters"] = rebuilt_chapters
    else:
        prev_ep_cnt = int(cur_ex_meta.get("episode_count") or 0)
        if not is_new_work and prev_ep_cnt > 1:
            disk_missing = True
        if is_new_work:
            new_meta["episode_count"] = 1

    if disk_missing:
        if is_new_work or bool(new_meta.get("download_completed")):
            new_meta["download_completed"] = False

    return new_meta, (new_meta != cur_ex_meta)


def scan_nested_gallery_folder(
    db: Any,
    source: str,
    library_root: str,
    *,
    probe_dimensions: bool = True,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    stop_event: threading.Event | None = None,
) -> dict[str, Any]:
    """
    通用 2/3 级可变深度图集目录对账扫描：
    - 单话（2 级）：`{library_root}/{收藏夹名}/{本子名}({id})/001.webp`
    - 多话（3 级）：`{library_root}/{收藏夹名}/{本子名}({id})/{001_第1话}/001.webp`
    """
    del probe_dimensions  # 图集页面数量庞大，保持惰性探测策略避免冷启动阻塞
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

    db.set_library_root(abs_root)
    caps = db.get_capabilities(source)

    fav_folders, total_works, total_disk_files, aborted = _scan_nested_disk_tree(abs_root, stop_event)
    if aborted:
        return {
            "ok": False,
            "aborted": True,
            "source": source,
            "library_root": abs_root,
            "scanned_folders": total_works,
            "scanned_files": total_disk_files,
            "new_probed": 0,
            "new_works": 0,
            "elapsed_sec": round(time.perf_counter() - t0, 3),
        }

    now_ts = int(time.time())
    new_works_for_fts: list[int] = []
    touched_works_cover: set[int] = set()
    seen_creator_ids: set[int] = set()
    claimed_work_row_ids: set[int] = set()
    rebuilt_media_work_ids: list[int] = []
    any_media_changed = False

    with db._write_lock:
        conn = db._get_conn()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            resolved_favs: list[tuple[dict[str, Any], int]] = []
            creator_group_types: dict[int, str] = {}
            disk_active_pairs: set[tuple[int, str]] = set()

            for fav in fav_folders:
                fav_dir = fav["fav_dir"]
                crow = conn.execute(
                    """
                    SELECT id, handle, external_id, display_name, group_type
                    FROM creators
                    WHERE source = ? AND folder_rel_path = ?
                    ORDER BY id ASC
                    LIMIT 1
                    """,
                    (source, fav_dir),
                ).fetchone()
                if crow is None:
                    crow = conn.execute(
                        """
                        SELECT id, handle, external_id, display_name, group_type
                        FROM creators
                        WHERE source = ? AND handle = ?
                        ORDER BY id ASC
                        LIMIT 1
                        """,
                        (source, fav_dir),
                    ).fetchone()

                if crow is None:
                    cur = conn.execute(
                        """
                        INSERT INTO creators(
                            source, external_id, handle, display_name,
                            folder_rel_path,
                            group_name, group_type, favcat, favcat_name, updated_at
                        ) VALUES (?, ?, ?, ?, ?, '', 'favorites', -1, ?, ?)
                        """,
                        (source, fav_dir, fav_dir, fav_dir, fav_dir, fav_dir, now_ts),
                    )
                    creator_id = int(cur.lastrowid)
                    eff_gt = "favorites"
                else:
                    creator_id = int(crow["id"])
                    eff_gt = str(crow["group_type"] or "").strip().lower() or "favorites"
                    # 严格复用既有 handle / external_id（避免覆盖 fav_{fid} 或 local_favorites）
                    conn.execute(
                        """
                        UPDATE creators
                        SET display_name = CASE WHEN display_name != '' THEN display_name ELSE ? END,
                            folder_rel_path = ?,
                            group_type = CASE WHEN group_type != '' THEN group_type ELSE 'favorites' END,
                            favcat_name = CASE WHEN favcat_name != '' THEN favcat_name ELSE ? END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (fav_dir, fav_dir, fav_dir, now_ts, creator_id),
                    )
                seen_creator_ids.add(creator_id)
                creator_group_types[creator_id] = eff_gt
                resolved_favs.append((fav, creator_id))
                for w in fav["works"]:
                    disk_active_pairs.add((creator_id, w["work_id"]))

            for fav, creator_id in resolved_favs:
                cur_gt = creator_group_types.get(creator_id, "favorites")
                for w in fav["works"]:
                    work_id = w["work_id"]
                    files = w["files"]
                    first_rel = files[0][1]
                    first_size = files[0][2]
                    first_mtime = files[0][3]
                    first_type = classify_media_ext(first_rel) or "image"
                    has_video = 1 if any((classify_media_ext(rp) or "image") == "video" for _, rp, _, _ in files) else 0

                    wrow = conn.execute(
                        """
                        SELECT id, creator_id, extra_metadata_json
                        FROM works
                        WHERE source = ? AND creator_id = ? AND work_id = ?
                        LIMIT 1
                        """,
                        (source, creator_id, work_id),
                    ).fetchone()
                    if wrow is None and caps.work_moves_across_creators and cur_gt in ("", "favorites"):
                        cand_rows = conn.execute(
                            """
                            SELECT w.id, w.creator_id, w.extra_metadata_json,
                                   COALESCE(c.group_type, '') AS group_type
                            FROM works w
                            LEFT JOIN creators c ON c.id = w.creator_id
                            WHERE w.source = ? AND w.work_id = ? AND w.trashed_at = 0
                            ORDER BY w.id ASC
                            """,
                            (source, work_id),
                        ).fetchall()
                        for cand_row in cand_rows:
                            cand_wid = int(cand_row["id"])
                            if cand_wid in claimed_work_row_ids:
                                continue
                            cand_gt = str(cand_row["group_type"] or "").strip().lower()
                            if cand_gt not in ("", "favorites"):
                                continue
                            cand_cid = int(cand_row["creator_id"])
                            if (cand_cid, work_id) in disk_active_pairs:
                                continue
                            wrow = cand_row
                            break

                    if wrow is None:
                        new_meta, _ = _reconcile_extra_metadata({}, w, is_new_work=True)
                        extra_json = json.dumps(new_meta, ensure_ascii=False)
                        inh_fav, inh_fav_at = resolve_inherited_favorite(conn, source, work_id)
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
                                work_id,
                                creator_id,
                                work_id,
                                work_id,
                                w["title"],
                                w["title"],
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
                        claimed_work_row_ids.add(wid)
                    else:
                        wid = int(wrow["id"])
                        if wid in claimed_work_row_ids:
                            continue
                        claimed_work_row_ids.add(wid)
                        old_cid = int(wrow["creator_id"])
                        try:
                            cur_ex_meta = json.loads(wrow["extra_metadata_json"] or "{}")
                            if not isinstance(cur_ex_meta, dict):
                                cur_ex_meta = {}
                        except Exception:
                            cur_ex_meta = {}

                        new_meta, meta_changed = _reconcile_extra_metadata(cur_ex_meta, w, is_new_work=False)
                        moved = old_cid != creator_id
                        if moved:
                            seen_creator_ids.add(old_cid)
                            touched_works_cover.add(wid)
                        if moved or meta_changed:
                            conn.execute(
                                """
                                UPDATE works
                                SET creator_id = ?, extra_metadata_json = ?
                                WHERE id = ?
                                """,
                                (creator_id, json.dumps(new_meta, ensure_ascii=False), wid),
                            )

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
                    old_by_inner = {_work_inner_rel_path(str(r["rel_path"] or "")): r for r in existing_mfs}

                    conn.execute("DELETE FROM media_files WHERE work_id = ?", (wid,))
                    if existing_mfs:
                        rebuilt_media_work_ids.append(wid)
                    for idx, (_stem, rel_path, fsize, fmtime) in enumerate(files):
                        m_type = classify_media_ext(rel_path) or "image"
                        prev = old_by_rel.get(rel_path) or old_by_inner.get(_work_inner_rel_path(rel_path))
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
                    touched_works_cover.add(wid)
                    any_media_changed = True

            for wid in touched_works_cover:
                db._refresh_work_cover_and_counts(conn, wid)
            for wid in new_works_for_fts:
                db._sync_work_fts(conn, wid)
            for cid in seen_creator_ids:
                db._refresh_creator_stats(conn, cid)
            conn.commit()
            if any_media_changed or touched_works_cover:
                db._clear_media_path_cache_unlocked()
        except Exception:
            conn.rollback()
            raise

    if progress_cb:
        progress_cb(
            {
                "stage": "indexed",
                "folders": total_works,
                "total_files": total_disk_files,
                "new_works": len(new_works_for_fts),
                "index_elapsed_sec": round(time.perf_counter() - t0, 3),
            }
        )

    elapsed = round(time.perf_counter() - t0, 3)
    summary = db.get_summary_counts()
    return {
        "ok": True,
        "source": source,
        "library_root": abs_root,
        "scanned_folders": total_works,
        "scanned_files": total_disk_files,
        "new_probed": 0,
        "new_works": len(new_works_for_fts),
        "elapsed_sec": elapsed,
        **summary,
    }
