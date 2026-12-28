"""多源分库并发查询结果归并、排序与时间轴聚合辅助 (core/db/hub_merge.py)。"""

from __future__ import annotations

import os
import shutil
import sqlite3
import time
from typing import Any

from .helpers import normalize_gallery_sort_by, parse_search_query
from .queries_works import build_timeline_buckets


def migrate_legacy_shared_db(legacy_db_path: str, twitter_db_path: str) -> bool:
    """
    将旧版全局单库 data/mediahub.db 无损平滑搬运至 Twitter 爬虫专属目录 plugins/twitter/data/twitter.db。
    搬运前先执行 WAL checkpoint(TRUNCATE)，确保全部近期抓取的推文、标签与收藏零丢失。
    """
    legacy_abs = os.path.abspath(legacy_db_path)
    target_abs = os.path.abspath(twitter_db_path)
    if os.path.normcase(legacy_abs) == os.path.normcase(target_abs):
        return False
    if not os.path.isfile(legacy_abs) or os.path.isfile(target_abs):
        return False

    os.makedirs(os.path.dirname(target_abs), exist_ok=True)
    try:
        conn = sqlite3.connect(legacy_abs, timeout=15.0)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass

    shutil.move(legacy_abs, target_abs)
    for suffix in ("-wal", "-shm"):
        aux = legacy_abs + suffix
        if os.path.exists(aux):
            try:
                os.remove(aux)
            except OSError:
                pass
    return True


def build_summary_counts_payload(summaries: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    if not summaries:
        return {
            "creator_count": 0, "work_count": 0, "media_count": 0,
            "photo_count": 0, "video_count": 0, "total_bytes": 0,
            "favorite_count": 0, "trash_count": 0, "tag_count": 0,
            "db_path": "", "db_size_bytes": 0, "db_size_mb": 0.0, "databases": [],
        }
    tot = {
        "creator_count": 0, "work_count": 0, "media_count": 0,
        "photo_count": 0, "video_count": 0, "total_bytes": 0,
        "favorite_count": 0, "trash_count": 0, "tag_count": 0,
        "db_size_bytes": 0,
    }
    db_entries: list[dict[str, Any]] = []
    for src, s in summaries:
        for k in tot:
            tot[k] += int(s.get(k) or 0)
        db_entries.append(
            {
                "source": src,
                "db_path": s["db_path"],
                "db_size_bytes": s["db_size_bytes"],
                "db_size_mb": s["db_size_mb"],
                "work_count": s["work_count"],
                "media_count": s["media_count"],
                "tag_count": s["tag_count"],
            }
        )
    primary_paths = " ; ".join(e["db_path"] for e in db_entries)
    return {
        **tot,
        "db_path": primary_paths,
        "db_size_mb": round(tot["db_size_bytes"] / (1024 * 1024), 2),
        "databases": db_entries,
    }


def sort_and_slice_gallery_creators(
    all_items: list[dict[str, Any]],
    *,
    sort_by: str,
    offset: int,
    limit: int,
) -> list[dict[str, Any]]:
    norm_sort = normalize_gallery_sort_by(sort_by)
    if norm_sort == "published_desc":
        all_items.sort(
            key=lambda c: (
                -int(c.get("latest_published_at") or 0),
                -int(c.get("work_count") or 0),
                str(c.get("display_name") or c.get("handle") or "").lower(),
            )
        )
    elif norm_sort == "crawled_desc":
        all_items.sort(
            key=lambda c: (
                -int(c.get("latest_crawled_at") or c.get("latest_updated_at") or 0),
                -int(c.get("work_count") or 0),
                str(c.get("display_name") or c.get("handle") or "").lower(),
            )
        )
    elif norm_sort == "name_asc":
        all_items.sort(key=lambda c: str(c.get("display_name") or c.get("handle") or "").lower())
    else:
        all_items.sort(
            key=lambda c: (
                -int(c.get("work_count") or 0),
                str(c.get("display_name") or c.get("handle") or "").lower(),
            )
        )
    return all_items[offset : offset + limit]


def merge_works_stream_results(
    merged_items: list[dict[str, Any]],
    *,
    total: int,
    sort_by: str,
    offset: int,
    limit: int,
    query: str,
    t0: float,
    query_parsed: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if sort_by == "published_asc":
        merged_items.sort(key=lambda w: (int(w.get("published_at") or 0), int(w.get("id") or 0)))
    elif sort_by == "page_asc":
        merged_items.sort(key=lambda w: (str(w.get("work_id") or ""), int(w.get("id") or 0)))
    elif sort_by == "likes_desc":
        merged_items.sort(key=lambda w: (int(w.get("like_count") or 0), int(w.get("published_at") or 0)), reverse=True)
    elif sort_by == "crawled_desc":
        merged_items.sort(key=lambda w: (int(w.get("crawled_at") or 0), int(w.get("id") or 0)), reverse=True)
    elif sort_by == "favorited_desc":
        merged_items.sort(key=lambda w: (int(w.get("favorited_at") or 0), int(w.get("published_at") or 0)), reverse=True)
    else:
        merged_items.sort(key=lambda w: (int(w.get("published_at") or 0), int(w.get("id") or 0)), reverse=True)

    sliced = merged_items[offset : offset + limit]
    timeline, date_range = build_timeline_buckets(sliced, sort_by)

    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "items": sliced,
        "timeline": timeline,
        "date_range": date_range,
        "query_parsed": query_parsed if query_parsed is not None else parse_search_query(query),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


def merge_search_suggestions_results(
    results: list[dict[str, Any]],
    limit: int,
) -> dict[str, Any]:
    creators: list[dict[str, Any]] = []
    tags: list[dict[str, Any]] = []
    for sub in results:
        creators.extend(sub.get("creators") or [])
        tags.extend(sub.get("tags") or [])
    creators.sort(
        key=lambda c: (1 if c.get("has_folder") else 0, int(c.get("work_count") or 0)),
        reverse=True,
    )
    dedup_creators: list[dict[str, Any]] = []
    seen_creators: set[tuple[str, str]] = set()
    for c in creators:
        c_key = (str(c.get("source") or "").strip().lower(), str(c.get("handle") or "").strip().lower())
        if c_key[1] and c_key in seen_creators:
            continue
        if c_key[1]:
            seen_creators.add(c_key)
        dedup_creators.append(c)
    merged_tags: dict[str, dict[str, Any]] = {}
    for t in tags:
        name = str(t.get("name") or "").strip()
        if not name:
            continue
        key = name.lower()
        cnt = int(t.get("work_count") or 0)
        tr = str(t.get("translated_name") or "").strip()
        if key not in merged_tags:
            merged_tags[key] = {"name": name, "translated_name": tr, "work_count": cnt}
        else:
            merged_tags[key]["work_count"] += cnt
            if not merged_tags[key]["translated_name"] and tr:
                merged_tags[key]["translated_name"] = tr
    dedup_tags = sorted(
        merged_tags.values(),
        key=lambda t: (-int(t.get("work_count") or 0), str(t.get("name") or "").lower()),
    )
    return {
        "creators": dedup_creators[: max(3, limit // 2 + 2)],
        "tags": dedup_tags[: max(3, limit // 2 + 1)],
    }
