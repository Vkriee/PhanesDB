"""标准扁平目录库两阶段扫描 (core/db/scanner_standard.py)。"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Callable

from ..media_probe import classify_media_ext
from .helpers import build_short_fts_grams
from .ingest_helpers import resolve_inherited_favorite
from .scanner_probe import _scan_standard_disk_tree


class _StandardScannerMixin:
    def scan_library_folder(
        self,
        source: str,
        library_root: str,
        *,
        probe_dimensions: bool = True,
        probe_workers: int = 4,
        probe_batch_size: int = 3000,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        caps = self.get_capabilities(source)
        if caps.scan_mode == "two_level_gallery":
            return self.scan_two_level_gallery_folder(
                source,
                library_root,
                probe_dimensions=probe_dimensions,
                progress_cb=progress_cb,
                stop_event=stop_event,
            )
        if caps.scan_mode == "nested_gallery":
            return self.scan_nested_gallery_folder(
                source,
                library_root,
                probe_dimensions=probe_dimensions,
                progress_cb=progress_cb,
                stop_event=stop_event,
            )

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

        grouped_creators, scanned_folder_count, total_disk_files, aborted_scan = _scan_standard_disk_tree(
            source,
            abs_root,
            stop_event,
            favorites_subdir_name=caps.favorites_subdir_name,
        )
        if aborted_scan:
            return {
                "ok": False,
                "aborted": True,
                "source": source,
                "library_root": abs_root,
                "scanned_folders": scanned_folder_count,
                "scanned_files": total_disk_files,
                "new_probed": 0,
                "new_works": 0,
                "elapsed_sec": round(time.perf_counter() - t0, 3),
            }

        # 阶段 1b：单事务立即提交目录与作品骨架（新文件 width=0 标记为待探测，作品默认先用 1000x1000 占位）
        now_ts = int(time.time())
        seen_creator_ids: set[int] = set()
        new_works_for_fts: list[int] = []
        touched_works_cover: set[int] = set()
        purged_media_ids: list[int] = []
        purged_work_ids: list[int] = []

        with self._write_lock:
            conn = self._get_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for bucket in grouped_creators.values():
                    folder_name = bucket["folder_name"]
                    handle = bucket["handle"]
                    display_name = bucket["display_name"]
                    files_in_dir = bucket["files"]
                    audios_in_dir: dict[str, tuple[str, int]] = bucket.get("audios") or {}
                    group_name = str(bucket.get("group_name") or "")
                    group_type = str(bucket.get("group_type") or "")
                    favcat_name = str(bucket.get("favcat_name") or "")

                    crow = None
                    if group_type == "favorites":
                        crow = conn.execute(
                            "SELECT id, handle, display_name, folder_rel_path FROM creators WHERE source = ? AND folder_rel_path = ?",
                            (source, folder_name),
                        ).fetchone()
                    if crow is None:
                        crow = conn.execute(
                            "SELECT id, handle, display_name, folder_rel_path FROM creators WHERE source = ? AND handle = ?",
                            (source, handle),
                        ).fetchone()

                    if crow is None:
                        cur = conn.execute(
                            """
                            INSERT INTO creators(
                                source, handle, display_name, folder_rel_path,
                                group_name, group_type, favcat_name, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (source, handle, display_name, folder_name, group_name, group_type, favcat_name, now_ts),
                        )
                        creator_id = int(cur.lastrowid)
                    else:
                        creator_id = int(crow["id"])
                        handle = str(crow["handle"] or handle)
                        old_disp = crow["display_name"] or ""
                        best_disp = (
                            display_name
                            if (not old_disp or old_disp.lower() == handle.lower()) and display_name
                            else old_disp
                        )
                        conn.execute(
                            """
                            UPDATE creators
                            SET display_name = ?,
                                folder_rel_path = ?,
                                group_name = CASE WHEN ? != '' THEN ? ELSE group_name END,
                                group_type = CASE WHEN ? != '' THEN ? ELSE group_type END,
                                favcat_name = CASE WHEN ? != '' THEN ? ELSE favcat_name END
                            WHERE id = ?
                            """,
                            (
                                best_disp,
                                folder_name,
                                group_name,
                                group_name,
                                group_type,
                                group_type,
                                favcat_name,
                                favcat_name,
                                creator_id,
                            ),
                        )
                    seen_creator_ids.add(creator_id)

                    existing_works: dict[str, int] = {
                        r["work_id"]: int(r["id"])
                        for r in conn.execute(
                            "SELECT id, work_id FROM works WHERE source = ? AND creator_id = ?",
                            (source, creator_id),
                        ).fetchall()
                    }
                    existing_medias_by_rel: dict[str, tuple[int, int, int, int, int]] = {
                        r["rel_path"]: (
                            int(r["id"]),
                            int(r["work_id"]),
                            int(r["media_index"]),
                            int(r["file_size"]),
                            int(r["width"]),
                        )
                        for r in conn.execute(
                            """
                            SELECT mf.id, mf.work_id, mf.media_index, mf.rel_path, mf.file_size, mf.width
                            FROM media_files mf
                            JOIN works w ON w.id = mf.work_id
                            WHERE w.creator_id = ?
                            """,
                            (creator_id,),
                        ).fetchall()
                    }

                    seen_media_ids_for_creator: set[int] = set()
                    reparented_old_work_ids: set[int] = set()
                    works_grouped: dict[str, list[tuple[int, str, int, int]]] = {}
                    for work_id, raw_idx, rel_path, fsize, fmtime in files_in_dir:
                        works_grouped.setdefault(work_id, []).append((raw_idx, rel_path, fsize, fmtime))

                    for work_id, mlist in works_grouped.items():
                        mlist.sort(key=lambda x: (x[0], 1 if classify_media_ext(x[1]) == "video" else 0, x[1]))
                        w_row_id = existing_works.get(work_id)
                        if w_row_id is None:
                            for _, chk_rel, _, _ in mlist:
                                em_chk = existing_medias_by_rel.get(chk_rel)
                                if em_chk is not None:
                                    w_row_id = em_chk[1]
                                    existing_works[work_id] = w_row_id
                                    break
                        if w_row_id is None:
                            _, first_rel, first_sz, first_mtime = mlist[0]
                            pub_ts = caps.decode_work_timestamp(work_id)
                            has_aud = work_id in audios_in_dir
                            all_imgs = all((classify_media_ext(x[1]) != "video") for x in mlist)
                            url_kind = "note" if (has_aud or all_imgs or len(mlist) > 1) else "video"
                            src_url = caps.format_work_url(work_id, author_handle=handle, kind=url_kind)
                            c_type = classify_media_ext(first_rel) or "image"
                            has_vid = 1 if any((classify_media_ext(x[1]) == "video") for x in mlist) else 0
                            inh_fav, inh_fav_at = resolve_inherited_favorite(conn, source, work_id)
                            cur = conn.execute(
                                """
                                INSERT INTO works(
                                    source, work_id, source_url, creator_id,
                                    author_handle, author_name,
                                    is_favorite, favorited_at,
                                    published_at, crawled_at,
                                    media_count, has_video,
                                    cover_rel_path, cover_type,
                                    cover_width, cover_height, cover_duration_ms, cover_file_size
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    source, work_id, src_url, creator_id,
                                    handle, display_name,
                                    inh_fav, inh_fav_at,
                                    pub_ts, first_mtime,
                                    len(mlist), has_vid,
                                    first_rel, c_type,
                                    1000, 1000, 0, first_sz,
                                ),
                            )
                            w_row_id = int(cur.lastrowid)
                            existing_works[work_id] = w_row_id
                            new_works_for_fts.append(w_row_id)

                        for seq_idx, (_, rel_path, fsize, fmtime) in enumerate(mlist):
                            em = existing_medias_by_rel.get(rel_path)
                            if em is not None and em[1] == w_row_id and em[2] == seq_idx and em[3] == fsize:
                                seen_media_ids_for_creator.add(em[0])
                                continue

                            m_type = classify_media_ext(rel_path) or "image"
                            if em is None:
                                mcur = conn.execute(
                                    """
                                    INSERT OR REPLACE INTO media_files(
                                        work_id, media_index, rel_path,
                                        media_type, width, height, duration_ms, bitrate,
                                        file_size, file_mtime
                                    ) VALUES (?, ?, ?, ?, 0, 0, 0, 0, ?, ?)
                                    """,
                                    (w_row_id, seq_idx, rel_path, m_type, fsize, fmtime),
                                )
                                seen_media_ids_for_creator.add(int(mcur.lastrowid))
                            else:
                                if em[1] != w_row_id:
                                    reparented_old_work_ids.add(em[1])
                                    old_fav = conn.execute(
                                        "SELECT is_favorite FROM works WHERE id = ?",
                                        (em[1],),
                                    ).fetchone()
                                    if old_fav is not None and int(old_fav["is_favorite"] or 0):
                                        conn.execute(
                                            "UPDATE works SET is_favorite = 1 WHERE id = ?",
                                            (w_row_id,),
                                        )
                                reset_dim = em[3] != fsize
                                conn.execute(
                                    """
                                    UPDATE media_files
                                    SET work_id = ?, media_index = ?, rel_path = ?, media_type = ?,
                                        width = CASE WHEN ? THEN 0 ELSE width END,
                                        height = CASE WHEN ? THEN 0 ELSE height END,
                                        file_size = ?, file_mtime = ?
                                    WHERE id = ?
                                    """,
                                    (w_row_id, seq_idx, rel_path, m_type, reset_dim, reset_dim, fsize, fmtime, em[0]),
                                )
                                seen_media_ids_for_creator.add(em[0])
                            touched_works_cover.add(w_row_id)

                    stale_media_ids = [
                        mid for (mid, _, _, _, _) in existing_medias_by_rel.values()
                        if mid not in seen_media_ids_for_creator
                    ]
                    if stale_media_ids:
                        conn.executemany("DELETE FROM media_files WHERE id = ?", [(mid,) for mid in stale_media_ids])
                        purged_media_ids.extend(int(mid) for mid in stale_media_ids)
                    if stale_media_ids or reparented_old_work_ids:
                        empty_work_rows = conn.execute(
                            """
                            SELECT w.id FROM works w
                            LEFT JOIN media_files mf ON mf.work_id = w.id
                            WHERE w.creator_id = ?
                            GROUP BY w.id
                            HAVING COUNT(mf.id) = 0
                            """,
                            (creator_id,),
                        ).fetchall()
                        for ew in empty_work_rows:
                            ew_id = int(ew["id"])
                            conn.execute("DELETE FROM works_fts WHERE rowid = ?", (ew_id,))
                            conn.execute("DELETE FROM works_fts_short WHERE rowid = ?", (ew_id,))
                            conn.execute("DELETE FROM works WHERE id = ?", (ew_id,))
                            purged_work_ids.append(ew_id)

                    # 伴随音频对账：存在 {work_id}-audio.{mp3|m4a} 则绑定，磁盘已删则清理 extra_metadata.audio
                    if audios_in_dir or caps.supports_sidecar_audio:
                        w_meta_rows = conn.execute(
                            "SELECT id, work_id, extra_metadata_json FROM works WHERE source = ? AND creator_id = ?",
                            (source, creator_id),
                        ).fetchall()
                        for wmr in w_meta_rows:
                            wid_str = str(wmr["work_id"] or "")
                            try:
                                extra = json.loads(wmr["extra_metadata_json"] or "{}")
                                if not isinstance(extra, dict):
                                    extra = {}
                            except Exception:
                                extra = {}
                            audio_entry = audios_in_dir.get(wid_str)
                            cur_audio = extra.get("audio") if isinstance(extra.get("audio"), dict) else None
                            if audio_entry is not None:
                                a_rel, a_sz = audio_entry
                                if (
                                    not isinstance(cur_audio, dict)
                                    or str(cur_audio.get("rel_path") or "") != a_rel
                                    or int(cur_audio.get("file_size") or 0) != a_sz
                                ):
                                    merged_audio = dict(cur_audio) if isinstance(cur_audio, dict) else {}
                                    merged_audio["rel_path"] = a_rel
                                    merged_audio["file_size"] = a_sz
                                    extra["audio"] = merged_audio
                                    conn.execute(
                                        "UPDATE works SET extra_metadata_json = ? WHERE id = ?",
                                        (json.dumps(extra, ensure_ascii=False), int(wmr["id"])),
                                    )
                            elif isinstance(cur_audio, dict) and str(cur_audio.get("rel_path") or "").strip():
                                extra.pop("audio", None)
                                conn.execute(
                                    "UPDATE works SET extra_metadata_json = ? WHERE id = ?",
                                    (json.dumps(extra, ensure_ascii=False), int(wmr["id"])),
                                )

                for wid in touched_works_cover:
                    self._refresh_work_cover_and_counts(conn, wid)

                if new_works_for_fts:
                    conn.executemany(
                        """
                        INSERT INTO works_fts(rowid, work_id_str, title, content_text, tags_text, author_text, creator_text, alt_text)
                        SELECT w.id, w.work_id, w.title, w.content_text, '',
                               '@' || w.author_handle || ' ' || w.author_name,
                               '@' || c.handle || ' ' || c.display_name,
                               ''
                        FROM works w
                        JOIN creators c ON c.id = w.creator_id
                        WHERE w.id = ?
                        """,
                        [(wid,) for wid in new_works_for_fts],
                    )
                    short_rows = conn.execute(
                        "SELECT id, work_id, title, content_text FROM works WHERE id IN (SELECT value FROM json_each(?))",
                        (json.dumps(new_works_for_fts),),
                    ).fetchall()
                    short_batch = []
                    for sr in short_rows:
                        grams = build_short_fts_grams(sr["work_id"], sr["title"], sr["content_text"])
                        if grams:
                            short_batch.append((int(sr["id"]), grams))
                    if short_batch:
                        conn.executemany(
                            "INSERT INTO works_fts_short(rowid, grams) VALUES (?, ?)",
                            short_batch,
                        )

                for cid in seen_creator_ids:
                    self._refresh_creator_stats(conn, cid)

                conn.commit()
                self._clear_media_path_cache_unlocked()
            except Exception:
                conn.rollback()
                raise

        if progress_cb:
            progress_cb(
                {
                    "stage": "indexed",
                    "folders": scanned_folder_count,
                    "total_files": total_disk_files,
                    "new_works": len(new_works_for_fts),
                    "index_elapsed_sec": round(time.perf_counter() - t0, 3),
                }
            )

        probed_total = 0
        aborted = bool(stop_event is not None and stop_event.is_set())
        if probe_dimensions and not aborted:
            probed_total, aborted = self._probe_unprobed_media_batches(
                source,
                abs_root,
                probe_workers=probe_workers,
                probe_batch_size=probe_batch_size,
                progress_cb=progress_cb,
                stop_event=stop_event,
            )

        elapsed = round(time.perf_counter() - t0, 3)
        if aborted:
            return {
                "ok": True,
                "aborted": True,
                "source": source,
                "library_root": abs_root,
                "scanned_folders": scanned_folder_count,
                "scanned_files": total_disk_files,
                "new_probed": probed_total,
                "new_works": len(new_works_for_fts),
                "elapsed_sec": elapsed,
            }
        summary = self.get_summary_counts()
        return {
            "ok": True,
            "source": source,
            "library_root": abs_root,
            "scanned_folders": scanned_folder_count,
            "scanned_files": total_disk_files,
            "new_probed": probed_total,
            "new_works": len(new_works_for_fts),
            "elapsed_sec": elapsed,
            **summary,
        }
