"""批量无损作品元数据入库 (core/db/ingest.py)。"""

from __future__ import annotations

import json
import time
from typing import Any

from .ingest_creator import _CreatorIngestMixin
from .ingest_helpers import (
    _merge_work_tags_json,
    _normalize_item_tags,
    _upsert_work_media_files,
    _upsert_work_tags,
    resolve_inherited_favorite,
)

_SIBLING_PRIVATE_EXTRA_KEYS = frozenset(
    {
        "chapters",
        "fav_fid",
        "fav_name",
        "favcat",
        "favcat_name",
        "gallery_folder",
        "download_completed",
    }
)


def _merge_work_extra_metadata_json(
    conn: Any,
    work_row_id: int,
    incoming_json: str,
    *,
    is_primary: bool,
) -> str:
    """无损合并 extra_metadata_json，保留既有键且不将跨文件夹 sibling 的 audio.rel_path 互相覆盖。"""
    if not incoming_json or incoming_json == "{}":
        return "{}"
    try:
        inc = json.loads(incoming_json)
        if not isinstance(inc, dict) or not inc:
            return "{}"
    except Exception:
        return incoming_json

    row = conn.execute(
        "SELECT extra_metadata_json FROM works WHERE id = ?",
        (work_row_id,),
    ).fetchone()
    try:
        cur = json.loads((row["extra_metadata_json"] if row else "") or "{}")
        if not isinstance(cur, dict):
            cur = {}
    except Exception:
        cur = {}

    merged = dict(cur)
    for k, v in inc.items():
        if k == "audio" and isinstance(v, dict):
            prev_audio = cur.get("audio") if isinstance(cur.get("audio"), dict) else {}
            next_audio = dict(prev_audio)
            for ak, av in v.items():
                if ak == "rel_path":
                    prev_rel = str(prev_audio.get("rel_path") or "").strip()
                    inc_rel = str(av or "").strip()
                    if not is_primary and prev_rel:
                        next_audio["rel_path"] = prev_rel
                    elif inc_rel:
                        next_audio["rel_path"] = inc_rel
                    elif prev_rel:
                        next_audio["rel_path"] = prev_rel
                    else:
                        next_audio["rel_path"] = ""
                elif av not in ("", None, 0) or ak not in next_audio:
                    next_audio[ak] = av
            merged["audio"] = next_audio
        elif not is_primary and k in _SIBLING_PRIVATE_EXTRA_KEYS:
            continue
        else:
            merged[k] = v
    return json.dumps(merged, ensure_ascii=False)


class _IngestMixin(_CreatorIngestMixin):
    def upsert_crawled_works_batch(self, works_payload: list[dict[str, Any]]) -> dict[str, int]:
        """
        事务批量无损写入或回填爬虫抓取的推文/图集元数据（含完整正文、展开外链、#标签、互动数、原推作者、媒体信息）。
        绝对保留用户原有的 is_favorite / favorited_at 收藏状态！
        """
        if not works_payload:
            return {"works": 0, "tags": 0}

        upserted_works = 0
        upserted_tags = 0
        touched_creators: set[int] = set()
        touched_work_ids: set[int] = set()
        now_ts = int(time.time())

        with self._write_lock:
            conn = self._get_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for item in works_payload:
                    source = str(item.get("source") or "").strip().lower()
                    if not source:
                        raise ValueError("upsert_crawled_works_batch item requires non-empty 'source'")
                    work_id = str(item.get("work_id") or "").strip()
                    creator_handle = str(item.get("creator_handle") or "").strip()
                    if not work_id or not creator_handle:
                        continue
                    caps = self.get_capabilities(source)

                    if (
                        conn.execute(
                            "SELECT 1 FROM work_blacklist WHERE source = ? AND work_id = ? LIMIT 1",
                            (source, work_id),
                        ).fetchone()
                        is not None
                    ):
                        continue

                    # 回收站防误拉回兜底：先查回收站与既有 creator，在 UPDATE/INSERT creators 之前完成拦截
                    trashed_rows = conn.execute(
                        """
                        SELECT w.id, w.creator_id,
                               COALESCE(t.action_type, 'delete') AS action_type,
                               COALESCE(c.group_type, '') AS group_type
                        FROM works w
                        LEFT JOIN trash_items t ON t.work_row_id = w.id
                        LEFT JOIN creators c ON c.id = w.creator_id
                        WHERE w.source = ? AND w.work_id = ? AND w.trashed_at > 0
                        """,
                        (source, work_id),
                    ).fetchall()
                    trashed_creator_ids = {int(tr["creator_id"]) for tr in trashed_rows}

                    folder_rel = str(item.get("folder_rel_path") or "").replace("\\", "/").strip("/")
                    c_grp_name = str(item.get("creator_group_name") or "")
                    c_grp_type = str(item.get("creator_group_type") or "")
                    crow = conn.execute(
                        "SELECT id, handle, folder_rel_path, display_name, group_type, trashed_at FROM creators WHERE source = ? AND handle = ?",
                        (source, creator_handle),
                    ).fetchone()
                    matched_by_folder = False
                    if crow is None and caps.match_favorites_by_folder and c_grp_type == "favorites" and folder_rel:
                        crow = conn.execute(
                            "SELECT id, handle, folder_rel_path, display_name, group_type, trashed_at FROM creators WHERE source = ? AND folder_rel_path = ? ORDER BY id ASC LIMIT 1",
                            (source, folder_rel),
                        ).fetchone()
                        matched_by_folder = crow is not None
                    if crow is not None and int(crow["trashed_at"] or 0) > 0:
                        continue
                    effective_gt = (
                        c_grp_type or (str(crow["group_type"] or "") if crow is not None else "")
                    ).strip().lower()

                    if trashed_rows:
                        if any(str(tr["action_type"] or "").lower() == "blacklist" for tr in trashed_rows):
                            continue
                        if crow is not None and int(crow["id"]) in trashed_creator_ids:
                            continue
                        if effective_gt in ("", "favorites"):
                            has_fav_side_trash = any(
                                str(tr["group_type"] or "").strip().lower() in ("", "favorites")
                                for tr in trashed_rows
                            )
                            has_fav_side_unfav = any(
                                str(tr["action_type"] or "").lower() == "unfavorite"
                                and str(tr["group_type"] or "").strip().lower() in ("", "favorites")
                                for tr in trashed_rows
                            )
                            if has_fav_side_unfav or (caps.work_moves_across_creators and has_fav_side_trash):
                                continue

                    item_lib_root = str(item.get("library_root") or "").strip()
                    if item_lib_root and not self.get_library_root():
                        self.set_library_root(item_lib_root)
                    lib_root_val = self.get_library_root() or item_lib_root

                    if matched_by_folder and crow is not None and str(crow["handle"] or "") != creator_handle:
                        conn.execute(
                            "UPDATE creators SET handle = ?, updated_at = ? WHERE id = ?",
                            (creator_handle, now_ts, int(crow["id"])),
                        )
                    if crow is None:
                        eff_folder_rel = folder_rel or f"{creator_handle}({creator_handle})"
                        disp = str(item.get("creator_display_name") or creator_handle)
                        c_favcat = int(item["creator_favcat"]) if item.get("creator_favcat") is not None else -1
                        c_fav_name = str(item.get("creator_favcat_name") or "")
                        ccur = conn.execute(
                            """
                            INSERT INTO creators(
                                source, handle, display_name, folder_rel_path,
                                group_name, group_type, favcat, favcat_name, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (source, creator_handle, disp, eff_folder_rel, c_grp_name, c_grp_type, c_favcat, c_fav_name, now_ts),
                        )
                        creator_id = int(ccur.lastrowid)
                    else:
                        creator_id = int(crow["id"])
                    if creator_id in trashed_creator_ids:
                        continue
                    touched_creators.add(creator_id)

                    author_ext_id = str(item.get("author_external_id") or "")
                    author_handle = str(item.get("author_handle") or creator_handle)
                    author_name = str(item.get("author_name") or author_handle)
                    author_avatar = str(item.get("author_avatar_url") or "")
                    source_url = str(
                        item.get("source_url")
                        or caps.format_work_url(work_id, author_handle=author_handle)
                    )
                    title = str(item.get("title") or "").strip()
                    content_text = str(item.get("content_text") or "")
                    if not title and content_text:
                        first_line = content_text.splitlines()[0].strip()
                        title = first_line[:64]

                    exp_urls = item.get("expanded_urls")
                    exp_urls_json = (
                        json.dumps(exp_urls, ensure_ascii=False)
                        if isinstance(exp_urls, list)
                        else str(item.get("expanded_urls_json") or "[]")
                    )
                    lang = str(item.get("lang") or "")
                    reply_count = int(item.get("reply_count") or 0)
                    retweet_count = int(item.get("retweet_count") or 0)
                    like_count = int(item.get("like_count") or 0)
                    bookmark_count = int(item.get("bookmark_count") or 0)
                    view_count = int(item.get("view_count") or 0)
                    is_retweet = 1 if item.get("is_retweet") else 0
                    quoted_work_id = str(item.get("quoted_work_id") or "")
                    is_sensitive = 1 if item.get("is_sensitive") else 0
                    published_at = int(
                        item.get("published_at")
                        or caps.decode_work_timestamp(work_id)
                        or 0
                    )
                    extra_meta = item.get("extra_metadata")
                    extra_json = (
                        json.dumps(extra_meta, ensure_ascii=False)
                        if isinstance(extra_meta, dict)
                        else str(item.get("extra_metadata_json") or "{}")
                    )

                    norm_tags = _normalize_item_tags(item.get("tags"))
                    tags_json_str = json.dumps(norm_tags, ensure_ascii=False)

                    # 检查该画师下是否已有此 work（仅从同 (source, work_id) 未删活跃行继承收藏状态）
                    inh_fav, inh_fav_at = resolve_inherited_favorite(conn, source, work_id)

                    wrow = conn.execute(
                        "SELECT id, creator_id FROM works WHERE source = ? AND creator_id = ? AND work_id = ?",
                        (source, creator_id, work_id),
                    ).fetchone()
                    if wrow is None and caps.work_moves_across_creators and effective_gt in ("", "favorites"):
                        # 仅在双侧均属收藏夹/空 group_type 时原地迁移既有活跃 work 的 creator_id，避免劫持 author 独立副本
                        moved_row = conn.execute(
                            """
                            SELECT w.id, w.creator_id
                            FROM works w
                            JOIN creators c ON c.id = w.creator_id
                            WHERE w.source = ? AND w.work_id = ? AND w.trashed_at = 0
                              AND COALESCE(c.group_type, '') IN ('', 'favorites')
                            ORDER BY w.id ASC
                            LIMIT 1
                            """,
                            (source, work_id),
                        ).fetchone()
                        if moved_row is not None:
                            old_cid = int(moved_row["creator_id"])
                            conn.execute(
                                "UPDATE works SET creator_id = ? WHERE id = ?",
                                (creator_id, int(moved_row["id"])),
                            )
                            touched_creators.add(old_cid)
                            wrow = moved_row

                    if wrow is None:
                        wcur = conn.execute(
                            """
                            INSERT INTO works(
                                source, work_id, source_url, creator_id,
                                author_external_id, author_handle, author_name, author_avatar_url,
                                title, content_text, expanded_urls_json, lang,
                                reply_count, retweet_count, like_count, bookmark_count, view_count,
                                is_retweet, quoted_work_id, is_sensitive,
                                is_favorite, favorited_at,
                                published_at, crawled_at, tags_json, extra_metadata_json
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                source, work_id, source_url, creator_id,
                                author_ext_id, author_handle, author_name, author_avatar,
                                title, content_text, exp_urls_json, lang,
                                reply_count, retweet_count, like_count, bookmark_count, view_count,
                                is_retweet, quoted_work_id, is_sensitive,
                                inh_fav, inh_fav_at,
                                published_at, now_ts, tags_json_str, extra_json,
                            ),
                        )
                        target_work_ids = [int(wcur.lastrowid)]
                    else:
                        target_work_ids = [int(wrow["id"])]

                    # 同步将无损推文元数据回填至所有共享同一 (source, work_id) 的本地行（例如 Likes 与 Medias 重合作品）
                    sibling_rows = conn.execute(
                        "SELECT id FROM works WHERE source = ? AND work_id = ?",
                        (source, work_id),
                    ).fetchall()
                    all_matching_ids = list({int(r["id"]) for r in sibling_rows} | set(target_work_ids))

                    primary_wid = target_work_ids[0]
                    for wid in all_matching_ids:
                        merged_tags_json_str = _merge_work_tags_json(conn, wid, norm_tags, tags_json_str)
                        merged_extra_json_str = _merge_work_extra_metadata_json(
                            conn, wid, extra_json, is_primary=(wid == primary_wid)
                        )
                        conn.execute(
                            """
                            UPDATE works
                            SET source_url = CASE WHEN ? != '' THEN ? ELSE source_url END,
                                author_external_id = CASE WHEN ? != '' THEN ? ELSE author_external_id END,
                                author_handle = CASE WHEN ? != '' THEN ? ELSE author_handle END,
                                author_name = CASE WHEN ? != '' THEN ? ELSE author_name END,
                                author_avatar_url = CASE WHEN ? != '' THEN ? ELSE author_avatar_url END,
                                title = CASE WHEN ? != '' THEN ? ELSE title END,
                                content_text = CASE WHEN ? != '' THEN ? ELSE content_text END,
                                expanded_urls_json = CASE WHEN ? != '[]' THEN ? ELSE expanded_urls_json END,
                                lang = CASE WHEN ? != '' THEN ? ELSE lang END,
                                reply_count = MAX(reply_count, ?),
                                retweet_count = MAX(retweet_count, ?),
                                like_count = MAX(like_count, ?),
                                bookmark_count = MAX(bookmark_count, ?),
                                view_count = MAX(view_count, ?),
                                is_retweet = MAX(is_retweet, ?),
                                quoted_work_id = CASE WHEN ? != '' THEN ? ELSE quoted_work_id END,
                                is_sensitive = MAX(is_sensitive, ?),
                                published_at = CASE WHEN ? > 0 THEN ? ELSE published_at END,
                                tags_json = CASE WHEN ? != '[]' THEN ? ELSE tags_json END,
                                extra_metadata_json = CASE WHEN ? != '{}' THEN ? ELSE extra_metadata_json END
                            WHERE id = ?
                            """,
                            (
                                source_url, source_url,
                                author_ext_id, author_ext_id,
                                author_handle, author_handle,
                                author_name, author_name,
                                author_avatar, author_avatar,
                                title, title,
                                content_text, content_text,
                                exp_urls_json, exp_urls_json,
                                lang, lang,
                                reply_count,
                                retweet_count,
                                like_count,
                                bookmark_count,
                                view_count,
                                is_retweet,
                                quoted_work_id, quoted_work_id,
                                is_sensitive,
                                published_at, published_at,
                                merged_tags_json_str, merged_tags_json_str,
                                merged_extra_json_str, merged_extra_json_str,
                                wid,
                            ),
                        )

                    _upsert_work_media_files(
                        conn, primary_wid, all_matching_ids, item.get("media_files") or [], lib_root_val, now_ts
                    )
                    upserted_tags += _upsert_work_tags(conn, all_matching_ids, norm_tags)

                    for wid in all_matching_ids:
                        self._refresh_work_cover_and_counts(conn, wid)
                        tr_row = conn.execute("SELECT trashed_at FROM works WHERE id = ?", (wid,)).fetchone()
                        if tr_row is None or int(tr_row["trashed_at"] or 0) == 0:
                            self._sync_work_fts(conn, wid)
                        touched_work_ids.add(wid)

                    upserted_works += 1

                for cid in touched_creators:
                    self._refresh_creator_stats(conn, cid)

                if upserted_works >= 500:
                    try:
                        conn.execute("INSERT INTO works_fts(works_fts) VALUES('optimize')")
                        conn.execute("INSERT INTO works_fts_short(works_fts_short) VALUES('optimize')")
                    except Exception:
                        pass

                conn.commit()
            except Exception:
                conn.rollback()
                raise

        for wid in touched_work_ids:
            self._invalidate_media_path_cache(wid)

        return {"works": upserted_works, "tags": upserted_tags}
