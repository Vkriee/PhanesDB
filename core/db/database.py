"""组合完整的 MediaDatabase 类（由各高内聚 Mixin 装配，回收站委托至独立 trash_ops 协作模块）。"""

from __future__ import annotations

from typing import Any, Callable

from .ingest import _IngestMixin
from .queries_gallery import _GalleryQueryMixin
from .queries_works import _WorksQueryMixin
from .scanner import _ScannerMixin
from .schema import _MediaDatabaseBase
from . import ai_tag_ops as _ai_tag_ops
from . import move_ops as _move_ops
from . import series_ops as _series_ops
from . import trash_ops as _trash_ops


class MediaDatabase(
    _ScannerMixin,
    _IngestMixin,
    _GalleryQueryMixin,
    _WorksQueryMixin,
    _MediaDatabaseBase,
):
    """线程安全的 SQLite 3 (WAL) + FTS5 无损媒体元数据库。"""

    def move_works_to_trash(
        self,
        work_row_ids: list[int],
        *,
        action_type: str,
        action_payload: dict[str, Any] | None = None,
        retention_days: int = _trash_ops.DEFAULT_TRASH_RETENTION_DAYS,
        cascade_favorite_folders: bool = False,
        cascade_all_siblings: bool = False,
        folder_role_checker: Callable[[dict[str, Any]], bool] | None = None,
        series_ids: list[int] | None = None,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        return _trash_ops.move_works_to_trash(
            self,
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
        return _trash_ops.count_trash_items(self, source=source, action_type=action_type)

    def list_trash_items(
        self,
        *,
        source: str | None = None,
        action_type: str | None = None,
        offset: int = 0,
        limit: int = 200,
    ) -> dict[str, Any]:
        return _trash_ops.list_trash_items(
            self,
            source=source,
            action_type=action_type,
            offset=offset,
            limit=limit,
        )

    def restore_trash_items(self, work_row_ids: list[int]) -> dict[str, Any]:
        return _trash_ops.restore_trash_items(self, work_row_ids)

    def collect_purge_groups(
        self,
        work_row_ids: list[int] | None = None,
        *,
        only_expired: bool = False,
        now_ts: int | None = None,
    ) -> list[dict[str, Any]]:
        return _trash_ops.collect_purge_groups(
            self,
            work_row_ids,
            only_expired=only_expired,
            now_ts=now_ts,
        )

    def defer_trash_expiry(
        self,
        work_row_ids: list[int],
        *,
        defer_seconds: int = 86400,
        last_error: str = "",
        now_ts: int | None = None,
    ) -> int:
        return _trash_ops.defer_trash_expiry(
            self,
            work_row_ids,
            defer_seconds=defer_seconds,
            last_error=last_error,
            now_ts=now_ts,
        )

    def list_creators_for_source(self, source: str) -> list[dict[str, Any]]:
        return _move_ops.list_creators_for_source(self, source)

    def move_work_to_creator(
        self,
        work_row_id: int,
        target_folder: dict[str, Any],
        *,
        extra_metadata_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return _move_ops.move_work_to_creator(
            self,
            work_row_id,
            target_folder,
            extra_metadata_patch=extra_metadata_patch,
        )

    def move_series_to_creator(
        self,
        series_id: int,
        target_folder: dict[str, Any],
        *,
        extra_metadata_patch: dict[str, Any] | None = None,
        extra_metadata_patches: dict[int, dict[str, Any]] | None = None,
        only_work_ids: set[int] | None = None,
    ) -> dict[str, Any]:
        return _move_ops.move_series_to_creator(
            self,
            series_id,
            target_folder,
            extra_metadata_patch=extra_metadata_patch,
            extra_metadata_patches=extra_metadata_patches,
            only_work_ids=only_work_ids,
        )

    # ---------------- 多话系列操作 ----------------
    def has_any_series(self) -> bool:
        return _series_ops.has_any_series(self)

    def get_series_work_ids(self, series_id: int) -> list[int]:
        return _series_ops.get_series_work_ids(self, series_id)

    def get_work_series_info(self, work_row_id: int) -> dict[str, Any] | None:
        return _series_ops.get_work_series_info(self, work_row_id)

    def list_folder_series_summary(self, creator_id: int) -> list[dict[str, Any]]:
        return _series_ops.list_folder_series_summary(self, creator_id)

    def list_folder_exclusions(self, creator_id: int) -> set[tuple[int, int]]:
        return _series_ops.list_folder_exclusions(self, creator_id)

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
        return _series_ops.create_series(
            self,
            source=source,
            creator_id=creator_id,
            work_ids=work_ids,
            title=title,
            origin=origin,
            is_locked=is_locked,
            chapter_labels=chapter_labels,
        )

    def get_series_detail(self, series_id: int) -> dict[str, Any] | None:
        return _series_ops.get_series_detail(self, series_id)

    def rename_series(
        self,
        series_id: int,
        title: str,
        *,
        lock: bool = True,
    ) -> dict[str, Any] | None:
        return _series_ops.rename_series(self, series_id, title, lock=lock)

    def reorder_series_items(
        self,
        series_id: int,
        ordered_work_ids: list[int],
        *,
        lock: bool = True,
    ) -> dict[str, Any] | None:
        return _series_ops.reorder_series_items(self, series_id, ordered_work_ids, lock=lock)

    def add_works_to_series(
        self,
        series_id: int,
        work_ids: list[int],
        *,
        ordered_work_ids: list[int] | None = None,
        lock: bool = True,
        chapter_labels: dict[int, str] | None = None,
    ) -> dict[str, Any] | None:
        return _series_ops.add_works_to_series(
            self,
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
        record_exclusions: bool = True,
    ) -> dict[str, Any] | None:
        return _series_ops.remove_work_from_series(
            self,
            series_id,
            work_row_id,
            record_exclusions=record_exclusions,
        )

    def dissolve_series(
        self,
        series_id: int,
        *,
        record_exclusions: bool = True,
    ) -> dict[str, Any] | None:
        return _series_ops.dissolve_series(self, series_id, record_exclusions=record_exclusions)

    def rename_creator_folder(
        self,
        source: str,
        *,
        handle: str = "",
        favcat: int | None = None,
        new_folder_rel: str,
        new_display_name: str = "",
        new_favcat_name: str = "",
        external_id: str = "",
        extra_metadata_updates: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return _move_ops.rename_creator_folder(
            self,
            source,
            handle=handle,
            favcat=favcat,
            new_folder_rel=new_folder_rel,
            new_display_name=new_display_name,
            new_favcat_name=new_favcat_name,
            external_id=external_id,
            extra_metadata_updates=extra_metadata_updates,
        )

    # ---------------- 本地 AI 打标与轻元数据操作 ----------------
    def get_ai_tag_thresholds(self) -> dict[str, float]:
        return _ai_tag_ops.resolve_ai_tag_thresholds(self)

    def set_ai_tag_thresholds(self, thresholds: dict[str, float] | None) -> dict[str, float]:
        if thresholds is None:
            self._ai_tag_thresholds = None
        else:
            self._ai_tag_thresholds = {
                str(k).strip().lower(): float(v)
                for k, v in thresholds.items()
                if v is not None
            }
        return self.get_ai_tag_thresholds()

    def has_any_ai_data(self) -> bool:
        return _ai_tag_ops.has_any_ai_data(self)

    def has_any_ai_summary(self) -> bool:
        return _ai_tag_ops.has_any_ai_summary(self)

    def upsert_media_ai_batch(
        self,
        media_items: list[dict[str, Any]],
        *,
        work_tags: list[dict[str, Any]] | None = None,
        work_summaries: list[dict[str, Any]] | None = None,
        replace_tag_sources: dict[int, list[str]] | list[str] | tuple[str, ...] | None = None,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        return _ai_tag_ops.upsert_media_ai_batch(
            self,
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
        chunk_size: int = 64,
    ) -> dict[str, Any]:
        return _ai_tag_ops.sync_works_fts_batch(
            self,
            work_ids,
            thresholds=thresholds,
            chunk_size=chunk_size,
        )

    def clear_folder_ai_data(
        self,
        creator_id: int,
        work_ids: list[int] | None = None,
        *,
        thresholds: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        return _ai_tag_ops.clear_folder_ai_data(
            self,
            creator_id,
            work_ids=work_ids,
            thresholds=thresholds,
        )

    def set_work_rating_locked(
        self,
        work_id: int,
        rating_level: str,
        *,
        locked: bool = True,
        now_ts: int | None = None,
    ) -> dict[str, Any] | None:
        return _ai_tag_ops.set_work_rating_locked(
            self,
            work_id,
            rating_level,
            locked=locked,
            now_ts=now_ts,
        )

    def get_model_coverage_stats(self) -> dict[str, Any]:
        return _ai_tag_ops.get_model_coverage_stats(self)
