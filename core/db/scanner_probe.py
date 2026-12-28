"""目录扫描阶段 2：按物理顺序分批探测媒体头并持久化检查点 (core/db/scanner_probe.py)。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import threading
from typing import Any, Callable

from ..media_probe import MediaProbeResult, probe_media_file
from .helpers import parse_audio_filename, parse_creator_folder_name, parse_media_filename


def _scan_leaf_folder_entries(
    dir_path: str,
    folder_rel: str,
    source: str,
    files_out: list[tuple[str, int, str, int, int]],
    audios_out: dict[str, tuple[str, int]],
) -> int:
    """扫描单个叶子目录中的视觉媒体与伴随音频文件，返回有效文件数。"""
    count = 0
    try:
        with os.scandir(dir_path) as sub_entries:
            for fentry in sub_entries:
                if not fentry.is_file(follow_symlinks=False):
                    continue
                parsed = parse_media_filename(fentry.name)
                if parsed is not None:
                    try:
                        st = fentry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_size <= 0:
                        continue
                    work_id, media_idx = parsed
                    if source == "hunter" and folder_rel.lower().startswith("hunter_"):
                        site_prefix = folder_rel[len("hunter_") :].strip().lower()
                        if site_prefix and not work_id.lower().startswith(f"{site_prefix}_"):
                            work_id = f"{site_prefix}_{work_id}"
                    rel_path = f"{folder_rel}/{fentry.name}"
                    files_out.append((work_id, media_idx, rel_path, int(st.st_size), int(st.st_mtime)))
                    count += 1
                    continue

                parsed_audio = parse_audio_filename(fentry.name)
                if parsed_audio is not None:
                    try:
                        st = fentry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_size <= 0:
                        continue
                    a_wid, _ext = parsed_audio
                    audios_out.setdefault(a_wid, (f"{folder_rel}/{fentry.name}", int(st.st_size)))
                    count += 1
    except OSError:
        return 0
    return count


def _scan_standard_disk_tree(
    source: str,
    abs_root: str,
    stop_event: threading.Event | None,
    *,
    favorites_subdir_name: str = "",
) -> tuple[dict[str, dict[str, Any]], int, int, bool]:
    """阶段 1a：os.scandir 纯目录元数据扫描（零文件内容寻道），按 handle.lower() 聚合。"""
    grouped_creators: dict[str, dict[str, Any]] = {}
    scanned_folder_count = 0
    total_disk_files = 0
    fav_root_dir = str(favorites_subdir_name or "").strip()

    with os.scandir(abs_root) as top_entries:
        for dentry in top_entries:
            if stop_event is not None and stop_event.is_set():
                return grouped_creators, scanned_folder_count, total_disk_files, True
            if not dentry.is_dir(follow_symlinks=False) or dentry.name.startswith("."):
                continue

            # 声明了 favorites_subdir_name 的站点二级收藏夹目录：{favorites_subdir_name}/{收藏夹名称}/
            if fav_root_dir and dentry.name == fav_root_dir:
                try:
                    with os.scandir(dentry.path) as fav_entries:
                        for fdir in fav_entries:
                            if stop_event is not None and stop_event.is_set():
                                return grouped_creators, scanned_folder_count, total_disk_files, True
                            if not fdir.is_dir(follow_symlinks=False) or fdir.name.startswith("."):
                                continue
                            scanned_folder_count += 1
                            folder_rel = f"{fav_root_dir}/{fdir.name}"
                            fav_handle = "favorites" if fdir.name == "默认收藏" else f"favorites_{fdir.name}"
                            bkey = f"fav:{folder_rel.lower()}"
                            bucket = grouped_creators.get(bkey)
                            if bucket is None:
                                bucket = {
                                    "handle": fav_handle,
                                    "display_name": fdir.name,
                                    "folder_name": folder_rel,
                                    "group_name": fav_root_dir,
                                    "group_type": "favorites",
                                    "favcat_name": fdir.name,
                                    "files": [],
                                    "audios": {},
                                }
                                grouped_creators[bkey] = bucket
                            total_disk_files += _scan_leaf_folder_entries(
                                fdir.path,
                                folder_rel,
                                source,
                                bucket["files"],
                                bucket["audios"],
                            )
                except OSError:
                    pass
                continue

            scanned_folder_count += 1
            folder_name = dentry.name
            handle, display_name = parse_creator_folder_name(folder_name)
            if source == "hunter" and folder_name.lower().startswith("hunter_"):
                site_name = folder_name[len("hunter_") :].strip()
                if site_name:
                    display_name = site_name.upper()
            hkey = handle.lower()
            bucket = grouped_creators.get(hkey)
            if bucket is None:
                bucket = {
                    "handle": handle,
                    "display_name": display_name,
                    "folder_name": folder_name,
                    "files": [],
                    "audios": {},
                }
                grouped_creators[hkey] = bucket
            else:
                if display_name.lower() != hkey and bucket["display_name"].lower() == hkey:
                    bucket["display_name"] = display_name
                    bucket["folder_name"] = folder_name

            total_disk_files += _scan_leaf_folder_entries(
                dentry.path,
                folder_name,
                source,
                bucket["files"],
                bucket["audios"],
            )

    aborted = bool(stop_event is not None and stop_event.is_set())
    return grouped_creators, scanned_folder_count, total_disk_files, aborted


class _ScannerProbeMixin:
    def _clear_media_path_cache_unlocked(self) -> None:
        cache = getattr(self, "_media_path_cache", None)
        lock = getattr(self, "_media_cache_lock", None)
        if cache is not None and lock is not None:
            with lock:
                cache.clear()

    def _probe_unprobed_media_batches(
        self,
        source: str,
        abs_root: str,
        *,
        probe_workers: int = 4,
        probe_batch_size: int = 3000,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> tuple[int, bool]:
        """阶段 2：按目录物理顺序分批探测所有未探测宽高或视频时长缺失的媒体头（每批次立即持久化检查点）。"""
        probed_total = 0
        aborted = bool(stop_event is not None and stop_event.is_set())
        if aborted:
            return 0, True

        conn = self._get_conn()
        unprobed_rows = conn.execute(
            """
            SELECT mf.id, mf.work_id, mf.media_index, mf.rel_path, mf.file_size
            FROM media_files mf
            JOIN works w ON w.id = mf.work_id
            WHERE w.source = ?
              AND (mf.width <= 0 OR mf.height <= 0 OR (mf.media_type = 'video' AND mf.duration_ms <= 0))
            ORDER BY mf.rel_path ASC
            """,
            (source,),
        ).fetchall()

        need_cnt = len(unprobed_rows)
        if need_cnt <= 0:
            return 0, False

        def _probe_row(row_tuple: tuple[int, int, int, str, int]) -> tuple[int, int, int, MediaProbeResult] | None:
            if stop_event is not None and stop_event.is_set():
                return None
            mid, wid, midx, full_p, fsz = row_tuple
            return mid, wid, midx, probe_media_file(full_p, file_size=fsz)

        tasks = [
            (
                int(r["id"]),
                int(r["work_id"]),
                int(r["media_index"]),
                self._join_library_path(r["rel_path"]),
                int(r["file_size"]),
            )
            for r in unprobed_rows
        ]

        bsize = max(200, int(probe_batch_size))
        workers = max(1, int(probe_workers))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for start_i in range(0, need_cnt, bsize):
                if stop_event is not None and stop_event.is_set():
                    aborted = True
                    break
                chunk = tasks[start_i : start_i + bsize]
                raw_results = list(pool.map(_probe_row, chunk, chunksize=32))
                results = [r for r in raw_results if r is not None]
                if not results:
                    if stop_event is not None and stop_event.is_set():
                        aborted = True
                    break

                media_updates: list[tuple[str, int, int, int, int, int]] = []
                cover_updates: list[tuple[str, int, int, int, int]] = []
                video_dur_updates: list[tuple[int, int]] = []
                for mid, wid, midx, pr in results:
                    media_updates.append((pr.media_type, pr.width, pr.height, pr.duration_ms, pr.bitrate, mid))
                    if midx == 0:
                        cover_updates.append((pr.media_type, pr.width, pr.height, pr.duration_ms, wid))
                    elif pr.duration_ms > 0:
                        video_dur_updates.append((pr.duration_ms, wid))

                with self._write_lock:
                    wconn = self._get_conn()
                    wconn.execute("BEGIN IMMEDIATE;")
                    try:
                        wconn.executemany(
                            """
                            UPDATE media_files
                            SET media_type = ?, width = ?, height = ?, duration_ms = ?, bitrate = ?
                            WHERE id = ?
                            """,
                            media_updates,
                        )
                        if cover_updates:
                            wconn.executemany(
                                """
                                UPDATE works
                                SET cover_type = ?,
                                    cover_width = ?,
                                    cover_height = ?,
                                    cover_duration_ms = CASE WHEN ? > cover_duration_ms THEN ? ELSE cover_duration_ms END
                                WHERE id = ?
                                """,
                                [(ct, cw, ch, cdur, cdur, wid) for (ct, cw, ch, cdur, wid) in cover_updates],
                            )
                        if video_dur_updates:
                            wconn.executemany(
                                """
                                UPDATE works
                                SET cover_duration_ms = CASE WHEN ? > cover_duration_ms THEN ? ELSE cover_duration_ms END
                                WHERE id = ?
                                """,
                                [(vdur, vdur, wid) for (vdur, wid) in video_dur_updates],
                            )
                        wconn.commit()
                    except Exception:
                        wconn.rollback()
                        raise

                probed_total += len(results)
                if stop_event is not None and stop_event.is_set():
                    aborted = True
                    break
                if progress_cb:
                    progress_cb(
                        {
                            "stage": "probing",
                            "probed": probed_total,
                            "need_probe": need_cnt,
                        }
                    )

        return probed_total, aborted
