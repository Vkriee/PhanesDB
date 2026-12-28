"""图库预览作品填充与封面/视频按需像素探测回填 (core/db/cover_prober.py)。"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from ..media_probe import probe_media_file
from .rating_filter import rating_filter_exists_clause


class _CoverProberMixin:
    def attach_gallery_previews(self, items: list[dict[str, Any]], *, per_creator: int = 4) -> None:
        """仅为当前分页最终展示的创作者卡片填充预览作品（默认 4 张；EHentai 每张预览代表一本完整图集）。"""
        if not items:
            return
        limit_n = max(1, min(12, int(per_creator or 4)))
        conn = self._get_conn()
        rf_clause = rating_filter_exists_clause(getattr(self, "_allowed_ratings", None), "w.id")
        rf_sql = f" AND {rf_clause}" if rf_clause else ""
        all_preview_ids: list[int] = []
        pending_assign: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []

        creators_with_series: set[int] = set()
        if hasattr(self, "has_any_series") and self.has_any_series():
            cids = [int(cd["id"]) for cd in items if cd.get("id") is not None]
            if cids:
                sr = conn.execute(
                    "SELECT DISTINCT creator_id FROM work_series WHERE creator_id IN (SELECT value FROM json_each(?))",
                    (json.dumps(cids),),
                ).fetchall()
                creators_with_series = {int(r[0]) for r in sr}

        def _format_preview_row(wr: Any) -> dict[str, Any]:
            wd = dict(wr)
            wd["is_favorite"] = bool(wd["is_favorite"])
            wd["has_audio"] = bool(wd.get("has_audio"))
            raw_tj = wd.pop("tags_json", "[]")
            if raw_tj and raw_tj != "[]":
                try:
                    wd["tags"] = json.loads(raw_tj)
                except Exception:
                    wd["tags"] = []
            else:
                wd["tags"] = []
            if wd.get("series_id") is not None:
                wd["series_id"] = int(wd["series_id"])
                wd["series_title"] = str(wd.get("series_title") or wd.get("title") or "")
                wd["series_work_count"] = int(wd.get("series_work_count") or 0)
                wd["series_chapter_count"] = int(wd.get("series_chapter_count") or wd["series_work_count"])
                wd["series_origin"] = str(wd.get("series_origin") or "llm")
                wd["series_is_locked"] = bool(wd.get("series_is_locked"))
            else:
                for sk in (
                    "series_id",
                    "series_title",
                    "series_work_count",
                    "series_chapter_count",
                    "series_origin",
                    "series_is_locked",
                ):
                    wd.pop(sk, None)
            return wd

        plain_cids = list(
            dict.fromkeys(
                int(cd["id"])
                for cd in items
                if cd.get("id") is not None and int(cd["id"]) not in creators_with_series
            )
        )
        plain_rows_by_cid: dict[int, list[Any]] = {}
        if plain_cids:
            batch_rows = conn.execute(
                f"""
                WITH ranked AS (
                    SELECT w.id, w.source, w.work_id, w.creator_id, w.title, w.content_text,
                           w.is_favorite, w.published_at, w.media_count, w.has_video,
                           CASE
                               WHEN w.extra_metadata_json != '{{}}'
                                AND COALESCE(json_extract(w.extra_metadata_json, '$.audio.rel_path'), '') != ''
                               THEN 1 ELSE 0
                           END AS has_audio,
                           w.cover_rel_path, w.cover_type, w.cover_width, w.cover_height,
                           w.cover_duration_ms, w.tags_json, w.author_handle, w.author_name,
                           w.like_count, w.retweet_count, w.view_count,
                           ROW_NUMBER() OVER (
                               PARTITION BY w.creator_id
                               ORDER BY w.published_at DESC, w.id DESC
                           ) AS _rn
                    FROM works w
                    WHERE w.creator_id IN (SELECT value FROM json_each(?))
                      AND w.trashed_at = 0{rf_sql}
                )
                SELECT id, source, work_id, creator_id, title, content_text,
                       is_favorite, published_at, media_count, has_video, has_audio,
                       cover_rel_path, cover_type, cover_width, cover_height,
                       cover_duration_ms, tags_json, author_handle, author_name,
                       like_count, retweet_count, view_count
                FROM ranked
                WHERE _rn <= ?
                ORDER BY creator_id ASC, _rn ASC
                """,
                (json.dumps(plain_cids), limit_n),
            ).fetchall()
            for wr in batch_rows:
                plain_rows_by_cid.setdefault(int(wr["creator_id"]), []).append(wr)

        for cd in items:
            cid = int(cd["id"])
            if cid in creators_with_series:
                w_rows = conn.execute(
                    f"""
                    WITH folder_works AS (
                        SELECT
                            w.id, w.source, w.work_id, w.creator_id, w.title, w.content_text,
                            w.is_favorite, w.published_at, w.media_count, w.has_video,
                            CASE
                                WHEN w.extra_metadata_json != '{{}}'
                                 AND COALESCE(json_extract(w.extra_metadata_json, '$.audio.rel_path'), '') != ''
                                THEN 1 ELSE 0
                            END AS has_audio,
                            CASE
                                WHEN w.extra_metadata_json != '{{}}'
                                 AND json_type(w.extra_metadata_json, '$.chapters') = 'array'
                                 AND json_array_length(w.extra_metadata_json, '$.chapters') > 0
                                THEN json_array_length(w.extra_metadata_json, '$.chapters')
                                ELSE 1
                            END AS internal_chapter_count,
                            w.cover_rel_path, w.cover_type, w.cover_width, w.cover_height,
                            w.cover_duration_ms, w.tags_json, w.author_handle, w.author_name,
                            w.like_count, w.retweet_count, w.view_count,
                            wsi.series_id,
                            wsi.sort_order
                        FROM works w
                        LEFT JOIN work_series_items wsi ON wsi.work_id = w.id
                        WHERE w.creator_id = ? AND w.trashed_at = 0{rf_sql}
                    ),
                    series_ranked AS (
                        SELECT
                            fw.*,
                            ROW_NUMBER() OVER (
                                PARTITION BY fw.series_id
                                ORDER BY fw.sort_order ASC, fw.id ASC
                            ) AS member_rn
                        FROM folder_works fw
                        WHERE fw.series_id IS NOT NULL
                    ),
                    series_agg AS (
                        SELECT
                            series_id,
                            COUNT(*) AS series_work_count,
                            SUM(internal_chapter_count) AS series_chapter_count,
                            MAX(published_at) AS max_published_at,
                            MAX(is_favorite) AS any_favorite,
                            SUM(media_count) AS sum_media_count,
                            MAX(has_video) AS any_video,
                            MAX(has_audio) AS any_audio,
                            MAX(like_count) AS max_like_count,
                            MAX(retweet_count) AS max_retweet_count,
                            MAX(view_count) AS max_view_count
                        FROM series_ranked
                        GROUP BY series_id
                    ),
                    folded AS (
                        SELECT
                            sr.id, sr.source, sr.work_id, sr.creator_id,
                            CASE WHEN ws.title != '' THEN ws.title ELSE sr.title END AS title,
                            sr.content_text,
                            sa.any_favorite AS is_favorite,
                            sa.max_published_at AS published_at,
                            sa.sum_media_count AS media_count,
                            sa.any_video AS has_video,
                            sa.any_audio AS has_audio,
                            sr.cover_rel_path, sr.cover_type, sr.cover_width, sr.cover_height,
                            sr.cover_duration_ms, sr.tags_json, sr.author_handle, sr.author_name,
                            sa.max_like_count AS like_count,
                            sa.max_retweet_count AS retweet_count,
                            sa.max_view_count AS view_count,
                            ws.id AS series_id,
                            ws.title AS series_title,
                            sa.series_work_count AS series_work_count,
                            sa.series_chapter_count AS series_chapter_count,
                            ws.origin AS series_origin,
                            ws.is_locked AS series_is_locked
                        FROM series_ranked sr
                        JOIN series_agg sa ON sa.series_id = sr.series_id
                        JOIN work_series ws ON ws.id = sr.series_id
                        WHERE sr.member_rn = 1 AND sa.series_work_count >= 2
                        UNION ALL
                        SELECT
                            fw.id, fw.source, fw.work_id, fw.creator_id, fw.title, fw.content_text,
                            fw.is_favorite, fw.published_at, fw.media_count, fw.has_video, fw.has_audio,
                            fw.cover_rel_path, fw.cover_type, fw.cover_width, fw.cover_height,
                            fw.cover_duration_ms, fw.tags_json, fw.author_handle, fw.author_name,
                            fw.like_count, fw.retweet_count, fw.view_count,
                            NULL AS series_id,
                            NULL AS series_title,
                            NULL AS series_work_count,
                            NULL AS series_chapter_count,
                            NULL AS series_origin,
                            NULL AS series_is_locked
                        FROM folder_works fw
                        WHERE fw.series_id IS NULL
                           OR fw.series_id NOT IN (SELECT series_id FROM series_agg WHERE series_work_count >= 2)
                    )
                    SELECT * FROM folded
                    ORDER BY published_at DESC, id DESC
                    LIMIT ?
                    """,
                    (cid, limit_n),
                ).fetchall()
            else:
                w_rows = plain_rows_by_cid.get(cid, [])
            previews = []
            for wr in w_rows:
                wd = _format_preview_row(wr)
                previews.append(wd)
                all_preview_ids.append(int(wd["id"]))
            cd["preview_works"] = previews
            pending_assign.append((cd, previews))

        if all_preview_ids:
            probed_map = self._ensure_works_covers_probed(all_preview_ids, max_probe=48, time_budget_sec=0.12)
            if probed_map:
                for cd in items:
                    for wd in cd.get("preview_works") or []:
                        if wd["id"] in probed_map:
                            wd.update(probed_map[wd["id"]])

    def _ensure_works_covers_probed(
        self,
        work_ids: list[int],
        max_probe: int = 48,
        time_budget_sec: float = 0.12,
    ) -> dict[int, dict[str, Any]]:
        """
        按需即时探测尚未读取真实像素宽高或视频时长的作品封面/视频文件，并立即回写 SQLite。
        带时间预算上限，确保切换排序或刷新列表时永不卡死界面。
        """
        if not work_ids or max_probe <= 0:
            return {}
        conn = self._get_conn()
        target_ids = work_ids[:max_probe]
        rf_probe = rating_filter_exists_clause(getattr(self, "_allowed_ratings", None), "media_files.work_id")
        rf_probe_sql = f"\n              AND {rf_probe}" if rf_probe else ""
        rows = conn.execute(
            f"""
            SELECT id, work_id, media_index, rel_path,
                   media_type, width, height, duration_ms, file_size
            FROM media_files
            WHERE work_id IN (SELECT value FROM json_each(?))
              AND (media_index = 0 OR media_type = 'video')
              AND (width <= 0 OR height <= 0 OR (media_type = 'video' AND duration_ms <= 0)){rf_probe_sql}
            """,
            (json.dumps(target_ids),),
        ).fetchall()
        if not rows:
            return {}

        t_start = time.perf_counter()
        media_updates: list[tuple[str, int, int, int, int, int]] = []
        touched_wids: set[int] = set()
        for r in rows:
            if time_budget_sec > 0 and (time.perf_counter() - t_start) >= time_budget_sec:
                break
            full_p = self._join_library_path(r["rel_path"])
            if not os.path.isfile(full_p):
                continue
            try:
                pr = probe_media_file(full_p, r["media_type"], int(r["file_size"] or 0) or None)
            except Exception:
                continue
            orig_w = int(r["width"] or 0)
            orig_h = int(r["height"] or 0)
            orig_dur = int(r["duration_ms"] or 0)
            is_default_video_dims = (
                pr.media_type == "video" and pr.width == 1280 and pr.height == 720
            )
            new_w = orig_w if (is_default_video_dims and orig_w > 0) else pr.width
            new_h = orig_h if (is_default_video_dims and orig_h > 0) else pr.height
            new_dur = pr.duration_ms if pr.duration_ms > 0 else orig_dur
            fsize = int(r["file_size"] or 0)
            new_bitrate = pr.bitrate if pr.bitrate > 0 else (
                int((fsize * 8 * 1000) / new_dur) if (new_dur > 0 and fsize > 0) else 0
            )
            if (
                pr.media_type == r["media_type"]
                and new_w == orig_w
                and new_h == orig_h
                and new_dur == orig_dur
                and new_bitrate == 0
            ):
                continue
            media_updates.append((pr.media_type, new_w, new_h, new_dur, new_bitrate, int(r["id"])))
            touched_wids.add(int(r["work_id"]))

        if not media_updates:
            return {}

        patched: dict[int, dict[str, Any]] = {}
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
                for wid in touched_wids:
                    self._refresh_work_cover_and_counts(wconn, wid)
                    crow = wconn.execute(
                        "SELECT cover_type, cover_width, cover_height, cover_duration_ms FROM works WHERE id = ?",
                        (wid,),
                    ).fetchone()
                    if crow:
                        patched[wid] = dict(crow)
                wconn.commit()
            except Exception:
                wconn.rollback()
        return patched
