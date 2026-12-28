from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import threading
import time
from typing import Any

from .capabilities import SourceCapabilities, db_matches_work_kind, normalize_work_kind
from .database import MediaDatabase
from .helpers import can_match_source, parse_search_query
from .rating_filter import resolve_effective_allowed_ratings
from .trash_folder_hub import TrashFolderHubMixin
from .hub_merge import (
    build_summary_counts_payload,
    merge_search_suggestions_results,
    merge_works_stream_results,
    migrate_legacy_shared_db,
    sort_and_slice_gallery_creators,
)


class MultiSourceDatabaseHub(TrashFolderHubMixin):
    """
    多爬虫独立数据库联邦调度器：
    - 每个 Cats 爬虫插件在自身专属目录维护独立的 SQLite + FTS5 数据库（如 plugins/twitter/data/twitter.db）
    - 彻底消除不同网站爬虫并发入库时的锁争用与表结构耦合
    - 对上层 UI 透明提供单源直查与跨源聚合查询（图库、收藏夹、全局搜索、统计面板）
    """

    def __init__(self, initial_dbs: dict[str, MediaDatabase] | None = None):
        self._lock = threading.RLock()
        self._dbs: dict[str, MediaDatabase] = dict(initial_dbs or {})
        self._allowed_ratings: frozenset[str] | None = None
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="dbhub")

    def register_db(
        self,
        source: str,
        db_path_or_instance: str | MediaDatabase,
        *,
        library_root: str = "",
        capabilities: SourceCapabilities | None = None,
    ) -> MediaDatabase:
        key = str(source or "").strip().lower()
        if not key:
            raise ValueError("register_db requires non-empty 'source'")
        with self._lock:
            existing = self._dbs.get(key)
            if isinstance(db_path_or_instance, MediaDatabase):
                if library_root:
                    db_path_or_instance.set_library_root(library_root)
                if capabilities is not None:
                    db_path_or_instance.set_capabilities(capabilities)
                db_path_or_instance.set_allowed_ratings(self._allowed_ratings)
                self._dbs[key] = db_path_or_instance
                return db_path_or_instance
            abs_p = os.path.abspath(db_path_or_instance)
            if existing is not None and os.path.normcase(existing.db_path) == os.path.normcase(abs_p):
                if library_root:
                    existing.set_library_root(library_root)
                if capabilities is not None:
                    existing.set_capabilities(capabilities)
                return existing
            if existing is not None:
                existing.close_all()
            inst = MediaDatabase(abs_p, library_root=library_root, capabilities=capabilities)
            inst.set_allowed_ratings(self._allowed_ratings)
            self._dbs[key] = inst
            return inst

    def set_library_root(self, source: str, library_root: str) -> bool:
        try:
            db = self.get_db(source)
        except KeyError:
            return False
        return db.set_library_root(library_root)

    def get_allowed_ratings(self) -> frozenset[str] | None:
        return self._allowed_ratings

    def set_allowed_ratings(self, allowed: frozenset[str] | None) -> bool:
        target = None if allowed is None else resolve_effective_allowed_ratings(False, allowed)
        with self._lock:
            changed = target != self._allowed_ratings
            self._allowed_ratings = target
            dbs = list(self._dbs.values())
        for db in dbs:
            changed = db.set_allowed_ratings(target) or changed
        return changed

    def get_db(self, source: str | None = None) -> MediaDatabase:
        key = str(source or "").strip().lower()
        if not key:
            raise ValueError("get_db requires non-empty 'source'")
        with self._lock:
            db = self._dbs.get(key)
            if db is not None:
                return db
        raise KeyError(f"未找到数据源数据库: {key}")

    def all_dbs(self) -> list[tuple[str, MediaDatabase]]:
        with self._lock:
            return list(self._dbs.items())

    def close_all(self) -> None:
        with self._lock:
            dbs = list(self._dbs.values())
        for db in dbs:
            db.close_all()
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    # ---------------- 写入与扫描路由（按 source 直达对应插件独立数据库） ----------------
    def scan_library_folder(self, source: str, library_root: str, **kwargs: Any) -> dict[str, Any]:
        return self.get_db(source).scan_library_folder(source, library_root, **kwargs)

    def scan_two_level_gallery_folder(self, source: str, library_root: str, **kwargs: Any) -> dict[str, Any]:
        return self.get_db(source).scan_two_level_gallery_folder(source, library_root, **kwargs)

    def scan_nested_gallery_folder(self, source: str, library_root: str, **kwargs: Any) -> dict[str, Any]:
        return self.get_db(source).scan_nested_gallery_folder(source, library_root, **kwargs)

    def upsert_creator_profile(self, payload: dict[str, Any]) -> int:
        src = str(payload.get("source") or "").strip().lower()
        if not src:
            raise ValueError("upsert_creator_profile requires non-empty 'source'")
        return self.get_db(src).upsert_creator_profile(payload)

    def upsert_crawled_works_batch(self, works_payload: list[dict[str, Any]], source: str | None = None) -> dict[str, int]:
        if not works_payload:
            return {"works": 0, "tags": 0}
        if source:
            return self.get_db(source).upsert_crawled_works_batch(works_payload)
        by_src: dict[str, list[dict[str, Any]]] = {}
        for it in works_payload:
            s = str(it.get("source") or "").strip().lower()
            if not s:
                raise ValueError("upsert_crawled_works_batch item requires non-empty 'source'")
            by_src.setdefault(s, []).append(it)
        tot_w = 0
        tot_t = 0
        for s, items in by_src.items():
            res = self.get_db(s).upsert_crawled_works_batch(items)
            tot_w += res["works"]
            tot_t += res["tags"]
        return {"works": tot_w, "tags": tot_t}

    # ---------------- 单记录定位操作（支持显式 source，未传时自动跨库寻址） ----------------
    def _resolve_db_for_work(self, work_row_id: int, source: str | None = None) -> MediaDatabase:
        if source:
            return self.get_db(source)
        dbs = self.all_dbs()
        if len(dbs) == 1:
            return dbs[0][1]
        for _, db in dbs:
            row = db._get_conn().execute("SELECT 1 FROM works WHERE id = ?", (work_row_id,)).fetchone()
            if row is not None:
                return db
        raise KeyError(f"作品不存在: id={work_row_id}")

    def _resolve_db_for_creator(self, creator_id: int, source: str | None = None) -> MediaDatabase:
        if source:
            return self.get_db(source)
        dbs = self.all_dbs()
        if len(dbs) == 1:
            return dbs[0][1]
        for _, db in dbs:
            row = db._get_conn().execute("SELECT 1 FROM creators WHERE id = ?", (creator_id,)).fetchone()
            if row is not None:
                return db
        raise KeyError(f"创作者不存在: id={creator_id}")

    def toggle_work_favorite(
        self, work_row_id: int, desired: bool | None = None, *, source: str | None = None
    ) -> dict[str, Any]:
        db = self._resolve_db_for_work(work_row_id, source)
        res = db.toggle_work_favorite(work_row_id, desired)
        res["favorite_count"] = self.get_favorite_works_count()
        return res

    def get_favorite_works_count(self) -> int:
        return sum(db.get_favorite_works_count() for _, db in self.all_dbs())

    def get_work_detail(
        self,
        work_row_id: int,
        *,
        source: str | None = None,
        ai_thresholds: dict[str, float] | None = None,
    ) -> dict[str, Any] | None:
        if source:
            return self.get_db(source).get_work_detail(work_row_id, ai_thresholds=ai_thresholds)
        for _, db in self.all_dbs():
            detail = db.get_work_detail(work_row_id, ai_thresholds=ai_thresholds)
            if detail is not None:
                return detail
        return None

    def get_creator_detail(self, creator_id: int, *, source: str | None = None) -> dict[str, Any] | None:
        if source:
            return self.get_db(source).get_creator_detail(creator_id)
        for _, db in self.all_dbs():
            detail = db.get_creator_detail(creator_id)
            if detail is not None:
                return detail
        return None

    def resolve_media_path_by_work(
        self, work_row_id: int, media_index: int = 0, *, source: str | None = None
    ) -> dict[str, Any] | None:
        if source:
            return self.get_db(source).resolve_media_path_by_work(work_row_id, media_index)
        for _, db in self.all_dbs():
            info = db.resolve_media_path_by_work(work_row_id, media_index)
            if info is not None:
                return info
        return None

    def resolve_audio_path_by_work(
        self, work_row_id: int, *, source: str | None = None
    ) -> dict[str, Any] | None:
        if source:
            return self.get_db(source).resolve_audio_path_by_work(work_row_id)
        for _, db in self.all_dbs():
            info = db.resolve_audio_path_by_work(work_row_id)
            if info is not None:
                return info
        return None

    def delete_work(
        self, work_row_id: int, *, delete_disk_files: bool = False, source: str | None = None
    ) -> dict[str, Any]:
        db = self._resolve_db_for_work(work_row_id, source)
        return db.delete_work(work_row_id, delete_disk_files=delete_disk_files)

    def blacklist_works(
        self,
        work_row_ids: list[int],
        *,
        source: str | None = None,
        delete_disk_files: bool = True,
        reason: str = "",
    ) -> dict[str, Any]:
        if source:
            return self.get_db(source).blacklist_works(
                work_row_ids,
                delete_disk_files=delete_disk_files,
                reason=reason,
            )
        if not work_row_ids:
            return {
                "blacklisted": [],
                "deleted_work_ids": [],
                "removed_disk_files": 0,
                "not_found_ids": [],
            }
        db = self._resolve_db_for_work(int(work_row_ids[0]), None)
        return db.blacklist_works(
            work_row_ids,
            delete_disk_files=delete_disk_files,
            reason=reason,
        )

    def is_work_blacklisted(self, source: str, work_id: str) -> bool:
        return self.get_db(source).is_work_blacklisted(source, work_id)

    def list_blacklisted_work_ids(self, source: str) -> set[str]:
        return self.get_db(source).list_blacklisted_work_ids(source)

    # ---------------- 回收站联邦操作 ----------------
    def move_works_to_trash(
        self,
        work_row_ids: list[int],
        *,
        source: str,
        action_type: str,
        action_payload: dict[str, Any] | None = None,
        retention_days: int = 30,
        cascade_favorite_folders: bool = False,
        cascade_all_siblings: bool = False,
        folder_role_checker: Any = None,
        series_ids: list[int] | None = None,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        return self.get_db(source).move_works_to_trash(
            work_row_ids,
            action_type=action_type,
            action_payload=action_payload,
            retention_days=retention_days,
            cascade_favorite_folders=cascade_favorite_folders,
            cascade_all_siblings=cascade_all_siblings,
            folder_role_checker=folder_role_checker,
            series_ids=series_ids,
            now_ts=now_ts,
        )

    def count_trash_items(
        self,
        *,
        source: str | None = None,
        action_type: str | None = None,
    ) -> int:
        if source:
            return self.get_db(source).count_trash_items(source=source, action_type=action_type)
        return sum(db.count_trash_items(source=src, action_type=action_type) for src, db in self.all_dbs())

    def list_trash_items(
        self,
        *,
        source: str | None = None,
        action_type: str | None = None,
        offset: int = 0,
        limit: int = 200,
    ) -> dict[str, Any]:
        if source:
            return self.get_db(source).list_trash_items(
                source=source, action_type=action_type, offset=offset, limit=limit
            )
        all_items: list[dict[str, Any]] = []
        dbs = self.all_dbs()
        if len(dbs) > 1:
            futs = [
                self._pool.submit(
                    db.list_trash_items,
                    source=src,
                    action_type=action_type,
                    offset=0,
                    limit=0,
                )
                for src, db in dbs
            ]
            for fut in futs:
                all_items.extend(fut.result().get("items") or [])
        else:
            for src, db in dbs:
                all_items.extend(
                    db.list_trash_items(
                        source=src, action_type=action_type, offset=0, limit=0
                    ).get("items")
                    or []
                )
        all_items.sort(
            key=lambda it: (int(it.get("trashed_at") or 0), int(it.get("trash_id") or 0)),
            reverse=True,
        )
        total = len(all_items)
        sliced = all_items[offset : offset + limit] if limit > 0 else all_items[offset:]
        return {"total": total, "offset": offset, "limit": limit, "items": sliced}

    def restore_trash_items(self, work_row_ids: list[int], *, source: str) -> dict[str, Any]:
        return self.get_db(source).restore_trash_items(work_row_ids)

    def collect_purge_groups(
        self,
        work_row_ids: list[int] | None = None,
        *,
        source: str | None = None,
        only_expired: bool = False,
        now_ts: int | None = None,
    ) -> list[dict[str, Any]]:
        if source:
            return self.get_db(source).collect_purge_groups(
                work_row_ids, only_expired=only_expired, now_ts=now_ts
            )
        out: list[dict[str, Any]] = []
        for _, db in self.all_dbs():
            out.extend(
                db.collect_purge_groups(
                    work_row_ids, only_expired=only_expired, now_ts=now_ts
                )
            )
        return out

    def defer_trash_expiry(
        self,
        work_row_ids: list[int],
        *,
        source: str,
        defer_seconds: int = 86400,
        last_error: str = "",
        now_ts: int | None = None,
    ) -> int:
        return self.get_db(source).defer_trash_expiry(
            work_row_ids,
            defer_seconds=defer_seconds,
            last_error=last_error,
            now_ts=now_ts,
        )

    # ---------------- 跨收藏夹移动联邦操作 ----------------
    def list_creators_for_source(self, source: str) -> list[dict[str, Any]]:
        return self.get_db(source).list_creators_for_source(source)

    def move_work_to_creator(
        self,
        work_row_id: int,
        target_folder: dict[str, Any],
        *,
        source: str,
        extra_metadata_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.get_db(source).move_work_to_creator(
            work_row_id,
            target_folder,
            extra_metadata_patch=extra_metadata_patch,
        )

    def move_series_to_creator(
        self,
        series_id: int,
        target_folder: dict[str, Any],
        *,
        source: str,
        extra_metadata_patch: dict[str, Any] | None = None,
        extra_metadata_patches: dict[int, dict[str, Any]] | None = None,
        only_work_ids: set[int] | None = None,
    ) -> dict[str, Any]:
        return self.get_db(source).move_series_to_creator(
            series_id,
            target_folder,
            extra_metadata_patch=extra_metadata_patch,
            extra_metadata_patches=extra_metadata_patches,
            only_work_ids=only_work_ids,
        )

    # ---------------- 多话系列联邦操作 ----------------
    def has_any_series(self, source: str) -> bool:
        return self.get_db(source).has_any_series()

    def get_series_work_ids(self, series_id: int, *, source: str) -> list[int]:
        return self.get_db(source).get_series_work_ids(series_id)

    def get_work_series_info(self, work_row_id: int, *, source: str) -> dict[str, Any] | None:
        return self.get_db(source).get_work_series_info(work_row_id)

    def list_folder_series_summary(self, creator_id: int, *, source: str) -> list[dict[str, Any]]:
        return self.get_db(source).list_folder_series_summary(creator_id)

    def list_folder_exclusions(self, creator_id: int, *, source: str) -> set[tuple[int, int]]:
        return self.get_db(source).list_folder_exclusions(creator_id)

    def create_series(
        self,
        *,
        source: str,
        creator_id: int,
        work_ids: list[int],
        title: str = "",
        origin: str = "manual",
        is_locked: bool | None = None,
        chapter_labels: dict[int, str] | None = None,
    ) -> dict[str, Any]:
        return self.get_db(source).create_series(
            source=source,
            creator_id=creator_id,
            work_ids=work_ids,
            title=title,
            origin=origin,
            is_locked=is_locked,
            chapter_labels=chapter_labels,
        )

    def get_series_detail(self, series_id: int, *, source: str) -> dict[str, Any] | None:
        return self.get_db(source).get_series_detail(series_id)

    def rename_series(
        self,
        series_id: int,
        title: str,
        *,
        source: str,
        lock: bool = True,
    ) -> dict[str, Any] | None:
        return self.get_db(source).rename_series(series_id, title, lock=lock)

    def reorder_series_items(
        self,
        series_id: int,
        ordered_work_ids: list[int],
        *,
        source: str,
        lock: bool = True,
    ) -> dict[str, Any] | None:
        return self.get_db(source).reorder_series_items(series_id, ordered_work_ids, lock=lock)

    def add_works_to_series(
        self,
        series_id: int,
        work_ids: list[int],
        *,
        source: str,
        ordered_work_ids: list[int] | None = None,
        lock: bool = True,
        chapter_labels: dict[int, str] | None = None,
    ) -> dict[str, Any] | None:
        return self.get_db(source).add_works_to_series(
            series_id,
            work_ids,
            ordered_work_ids=ordered_work_ids,
            lock=lock,
            chapter_labels=chapter_labels,
        )

    def remove_work_from_series(
        self,
        series_id: int,
        work_row_id: int,
        *,
        source: str,
        record_exclusions: bool = True,
    ) -> dict[str, Any] | None:
        return self.get_db(source).remove_work_from_series(
            series_id,
            work_row_id,
            record_exclusions=record_exclusions,
        )

    def dissolve_series(
        self,
        series_id: int,
        *,
        source: str,
        record_exclusions: bool = True,
    ) -> dict[str, Any] | None:
        return self.get_db(source).dissolve_series(series_id, record_exclusions=record_exclusions)

    def toggle_series_favorite(
        self,
        series_id: int,
        *,
        source: str,
        desired: bool | None = None,
    ) -> dict[str, Any] | None:
        res = self.get_db(source).toggle_series_favorite(series_id, desired=desired)
        if res is not None:
            res["favorite_count"] = self.get_favorite_works_count()
        return res

    # ---------------- 本地 AI 打标与轻元数据联邦操作 ----------------
    def set_ai_tag_thresholds(self, thresholds: dict[str, float] | None) -> dict[str, float]:
        res: dict[str, float] = {}
        for _, db in self.all_dbs():
            res = db.set_ai_tag_thresholds(thresholds)
        return res

    def upsert_media_ai_batch(
        self,
        media_items: list[dict[str, Any]],
        *,
        source: str,
        work_tags: list[dict[str, Any]] | None = None,
        work_summaries: list[dict[str, Any]] | None = None,
        replace_tag_sources: dict[int, list[str]] | list[str] | tuple[str, ...] | None = None,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        return self.get_db(source).upsert_media_ai_batch(
            media_items,
            work_tags=work_tags,
            work_summaries=work_summaries,
            replace_tag_sources=replace_tag_sources,
            now_ts=now_ts,
        )

    def sync_works_fts_batch(
        self,
        work_ids: list[int],
        thresholds: dict[str, float] | None = None,
        *,
        source: str,
        chunk_size: int = 64,
    ) -> dict[str, Any]:
        return self.get_db(source).sync_works_fts_batch(
            work_ids,
            thresholds=thresholds,
            chunk_size=chunk_size,
        )

    def clear_folder_ai_data(
        self,
        creator_id: int,
        *,
        source: str,
        work_ids: list[int] | None = None,
        thresholds: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        return self.get_db(source).clear_folder_ai_data(
            creator_id,
            work_ids=work_ids,
            thresholds=thresholds,
        )

    def set_work_rating_locked(
        self,
        work_id: int,
        rating_level: str,
        *,
        source: str,
        locked: bool = True,
        now_ts: int | None = None,
    ) -> dict[str, Any] | None:
        return self.get_db(source).set_work_rating_locked(
            work_id,
            rating_level,
            locked=locked,
            now_ts=now_ts,
        )

    def get_model_coverage_stats(self, *, source: str | None = None) -> dict[str, Any]:
        if source:
            return self.get_db(source).get_model_coverage_stats()
        totals: dict[str, Any] = {
            "total_works": 0,
            "total_media": 0,
            "tagged_works": 0,
            "faced_works": 0,
            "wd_models": {},
            "face_models": {},
            "by_source": {},
        }
        for src, db in self.all_dbs():
            sub = db.get_model_coverage_stats()
            totals["by_source"][src] = sub
            for k in ("total_works", "total_media", "tagged_works", "faced_works"):
                totals[k] += int(sub.get(k) or 0)
            for mkey in ("wd_models", "face_models"):
                agg = totals[mkey]
                for model_name, counts in (sub.get(mkey) or {}).items():
                    cur = agg.setdefault(model_name, {"works": 0, "media": 0})
                    cur["works"] += int(counts.get("works") or 0)
                    cur["media"] += int(counts.get("media") or 0)
        return totals

    # ---------------- 聚合查询操作 ----------------
    def get_summary_counts(self) -> dict[str, Any]:
        dbs = self.all_dbs()
        if not dbs:
            return build_summary_counts_payload([])
        if len(dbs) > 1:
            futs = [
                (src, self._pool.submit(db.get_summary_counts, source=src))
                for src, db in dbs
            ]
            summaries = [(src, fut.result()) for src, fut in futs]
        else:
            summaries = [(src, db.get_summary_counts(source=src)) for src, db in dbs]
        return build_summary_counts_payload(summaries)

    def list_creators_tree(self) -> dict[str, list[dict[str, Any]]]:
        merged: dict[str, list[dict[str, Any]]] = {}
        dbs = self.all_dbs()
        if len(dbs) > 1:
            futs = [(src, self._pool.submit(db.list_creators_tree)) for src, db in dbs]
            results = [(src, fut.result()) for src, fut in futs]
        else:
            results = [(src, db.list_creators_tree()) for src, db in dbs]
        for src, sub in results:
            lst = sub.get(src) or []
            if lst:
                merged.setdefault(src, []).extend(lst)
        return merged

    def query_gallery_creators(
        self,
        *,
        offset: int = 0,
        limit: int = 30,
        search: str = "",
        sort_by: str = "works_desc",
        source: str | None = None,
        preview_limit: int = 4,
    ) -> dict[str, Any]:
        safe_offset = max(0, int(offset))
        safe_limit = max(1, min(200, int(limit)))
        safe_preview_limit = max(1, min(12, int(preview_limit or 4)))
        src_key = str(source or "").strip().lower() or None
        dbs = [(src_key, self.get_db(src_key))] if src_key else self.all_dbs()
        if not dbs:
            return {"total": 0, "offset": safe_offset, "limit": safe_limit, "items": []}
        if len(dbs) == 1:
            return dbs[0][1].query_gallery_creators(
                offset=safe_offset,
                limit=safe_limit,
                search=search,
                sort_by=sort_by,
                source=dbs[0][0],
                preview_limit=safe_preview_limit,
            )

        all_items: list[dict[str, Any]] = []
        total = 0
        futs = [
            (
                src,
                self._pool.submit(
                    db.query_gallery_creators,
                    offset=0,
                    limit=(10000 if db.get_capabilities(src).gallery_order_by_favcat else (safe_offset + safe_limit)),
                    search=search,
                    sort_by=sort_by,
                    source=src,
                    fetch_previews=False,
                ),
            )
            for src, db in dbs
        ]
        for _, fut in futs:
            res = fut.result()
            total += int(res["total"])
            all_items.extend(res["items"])

        sliced = sort_and_slice_gallery_creators(
            all_items, sort_by=sort_by, offset=safe_offset, limit=safe_limit
        )
        by_src: dict[str, list[dict[str, Any]]] = {}
        for it in sliced:
            src = str(it.get("source") or "").strip().lower()
            if not src:
                raise ValueError("gallery creator item missing 'source'")
            by_src.setdefault(src, []).append(it)
        for src, group_items in by_src.items():
            self.get_db(src).attach_gallery_previews(group_items, per_creator=safe_preview_limit)

        return {
            "total": total,
            "offset": safe_offset,
            "limit": safe_limit,
            "items": sliced,
        }

    def query_creators_by_handles(
        self,
        *,
        source: str,
        handles: list[str] | None = None,
        preview_limit: int = 6,
    ) -> dict[str, dict[str, Any]]:
        return self.get_db(source).query_creators_by_handles(
            source=source,
            handles=handles,
            preview_limit=preview_limit,
        )

    def query_works_stream(
        self,
        *,
        creator_id: int | None = None,
        favorites_only: bool = False,
        source: str | None = None,
        media_type: str = "all",
        query: str = "",
        author_handle: str | None = None,
        sort_by: str = "published_desc",
        offset: int = 0,
        limit: int = 3000,
        rating_level: str | None = None,
        has_faces: bool | None = None,
        ai_thresholds: dict[str, float] | None = None,
        work_kind: str = "all",
    ) -> dict[str, Any]:
        kind = normalize_work_kind(work_kind)
        if source:
            db = self.get_db(source)
            if not db_matches_work_kind(db, source, kind):
                return merge_works_stream_results([], total=0, sort_by=sort_by, offset=offset, limit=limit, query=query, t0=time.perf_counter())
            return db.query_works_stream(
                creator_id=creator_id,
                favorites_only=favorites_only,
                source=source,
                media_type=media_type,
                query=query,
                author_handle=author_handle,
                sort_by=sort_by,
                offset=offset,
                limit=limit,
                rating_level=rating_level,
                has_faces=has_faces,
                ai_thresholds=ai_thresholds,
                work_kind=kind,
            )
        if creator_id is not None:
            db = self._resolve_db_for_creator(creator_id, None)
            src = next((s for s, d in self.all_dbs() if d is db), "")
            if not db_matches_work_kind(db, src, kind):
                return merge_works_stream_results([], total=0, sort_by=sort_by, offset=offset, limit=limit, query=query, t0=time.perf_counter())
            return db.query_works_stream(
                creator_id=creator_id,
                favorites_only=favorites_only,
                media_type=media_type,
                query=query,
                author_handle=author_handle,
                sort_by=sort_by,
                offset=offset,
                limit=limit,
                rating_level=rating_level,
                has_faces=has_faces,
                ai_thresholds=ai_thresholds,
                work_kind=kind,
            )

        t0 = time.perf_counter()
        parsed_q = parse_search_query(query)
        if parsed_q.get("errors"):
            return {
                "total": 0,
                "offset": offset,
                "limit": limit,
                "items": [],
                "timeline": [],
                "date_range": "",
                "query_parsed": parsed_q,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
            }

        dbs = [p for p in self.all_dbs() if can_match_source(parsed_q, p[0]) and db_matches_work_kind(p[1], p[0], kind)]
        if not dbs:
            return {
                "total": 0,
                "offset": offset,
                "limit": limit,
                "items": [],
                "timeline": [],
                "date_range": "",
                "query_parsed": parsed_q,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
            }
        if len(dbs) == 1:
            return dbs[0][1].query_works_stream(
                creator_id=None,
                favorites_only=favorites_only,
                source=dbs[0][0],
                media_type=media_type,
                query=query,
                author_handle=author_handle,
                sort_by=sort_by,
                offset=offset,
                limit=limit,
                rating_level=rating_level,
                has_faces=has_faces,
                ai_thresholds=ai_thresholds,
                work_kind=kind,
            )

        merged_items: list[dict[str, Any]] = []
        total = 0
        futs = [
            self._pool.submit(
                db.query_works_stream,
                creator_id=None,
                favorites_only=favorites_only,
                source=src,
                media_type=media_type,
                query=query,
                author_handle=author_handle,
                sort_by=sort_by,
                offset=0,
                limit=offset + limit,
                rating_level=rating_level,
                has_faces=has_faces,
                ai_thresholds=ai_thresholds,
                work_kind=kind,
            )
            for src, db in dbs
        ]
        for fut in futs:
            sub = fut.result()
            total += int(sub["total"])
            merged_items.extend(sub["items"])

        return merge_works_stream_results(
            merged_items,
            total=total,
            sort_by=sort_by,
            offset=offset,
            limit=limit,
            query=query,
            t0=t0,
            query_parsed=parsed_q,
        )

    def query_search_suggestions(
        self,
        raw_query: str,
        limit: int = 10,
        *,
        ai_thresholds: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        dbs = self.all_dbs()
        if len(dbs) > 1:
            futs = [
                self._pool.submit(
                    db.query_search_suggestions,
                    raw_query,
                    limit,
                    source=src,
                    ai_thresholds=ai_thresholds,
                )
                for src, db in dbs
            ]
            results = [fut.result() for fut in futs]
        else:
            results = [
                db.query_search_suggestions(
                    raw_query,
                    limit=limit,
                    source=src,
                    ai_thresholds=ai_thresholds,
                )
                for src, db in dbs
            ]
        return merge_search_suggestions_results(results, limit)

    def optimize_fts_indexes(self) -> None:
        dbs = self.all_dbs()
        if len(dbs) > 1:
            futs = [self._pool.submit(db.optimize_fts_indexes) for _, db in dbs]
            for fut in futs:
                fut.result()
        else:
            for _, db in dbs:
                db.optimize_fts_indexes()

    def warmup_search_indexes(
        self,
        *,
        stop_event: threading.Event | None = None,
        serial: bool = True,
        pause_between_sec: float = 0.0,
    ) -> dict[str, Any]:
        if stop_event is not None and stop_event.is_set():
            return {}
        dbs = self.all_dbs()
        out: dict[str, Any] = {}
        if not serial and len(dbs) > 1:
            futs = [(src, self._pool.submit(db.warmup_search_indexes, stop_event=stop_event)) for src, db in dbs]
            for src, fut in futs:
                out[src] = fut.result()
        else:
            for idx, (src, db) in enumerate(dbs):
                if stop_event is not None and stop_event.is_set():
                    break
                if idx > 0 and pause_between_sec > 0:
                    if stop_event is not None:
                        if stop_event.wait(pause_between_sec):
                            break
                    else:
                        time.sleep(pause_between_sec)
                out[src] = db.warmup_search_indexes(stop_event=stop_event)
        return out

    def patch_work_extra_metadata(
        self,
        work_row_id: int,
        patch: dict[str, Any],
        *,
        source: str | None = None,
    ) -> dict[str, Any]:
        return self._resolve_db_for_work(work_row_id, source).patch_work_extra_metadata(work_row_id, patch)

    def hydrate_works_by_keys(self, keys: list[tuple[str, int]]) -> dict[tuple[str, int], dict[str, Any]]:
        """跨源按 (source, work_id) 批量回表补全单页 WorkItem 卡片。"""
        by_source: dict[str, list[int]] = {}
        for src, wid in keys or ():
            s = str(src or "").strip().lower()
            w = int(wid or 0)
            if s and w > 0:
                by_source.setdefault(s, []).append(w)
        if not by_source:
            return {}
        out: dict[tuple[str, int], dict[str, Any]] = {}
        for s, wids in by_source.items():
            try:
                db = self.get_db(s)
            except KeyError:
                continue
            hydrated = db.hydrate_works_by_ids(wids)
            for wid, item in hydrated.items():
                item["source"] = s
                out[(s, wid)] = item
        return out
