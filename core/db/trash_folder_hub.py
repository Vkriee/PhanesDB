"""多库文件夹回收站并发聚合与转发辅助"""

from __future__ import annotations

from typing import Any

from . import trash_folder_ops as _tfo


class TrashFolderHubMixin:
    """为 MultiSourceDatabaseHub 提供多库文件夹回收站聚合与单库转发接口。"""

    def count_trash_folders(self, *, source: str | None = None) -> int:
        return (
            _tfo.count_trash_folders(self.get_db(source), source=source)  # type: ignore[attr-defined]
            if source
            else sum(_tfo.count_trash_folders(db, source=s) for s, db in self.all_dbs())  # type: ignore[attr-defined]
        )

    def list_trash_folders(self, *, source: str | None = None, now_ts: int | None = None) -> list[dict[str, Any]]:
        if source:
            return _tfo.list_trash_folders(self.get_db(source), source=source, now_ts=now_ts)  # type: ignore[attr-defined]
        return sorted(
            [it for s, db in self.all_dbs() for it in _tfo.list_trash_folders(db, source=s, now_ts=now_ts)],  # type: ignore[attr-defined]
            key=lambda it: (int(it.get("trashed_at") or 0), int(it.get("id") or 0)),
            reverse=True,
        )

    def get_trash_folder_works(
        self,
        folder_id: int,
        *,
        source: str,
        offset: int = 0,
        limit: int = 60,
        now_ts: int | None = None,
    ) -> dict[str, Any] | None:
        src = str(source or "").strip().lower()
        if not src:
            raise ValueError("get_trash_folder_works requires non-empty 'source'")
        return _tfo.get_trash_folder_works(
            self.get_db(src),  # type: ignore[attr-defined]
            folder_id,
            offset=offset,
            limit=limit,
            now_ts=now_ts,
        )

    def get_folder_trash_preview(self, creator_id: int, *, source: str) -> dict[str, Any] | None:
        return _tfo.get_folder_trash_preview(self.get_db(source), creator_id)  # type: ignore[attr-defined]

    def move_folder_to_trash(self, creator_id: int, *, source: str, **kw: Any) -> dict[str, Any]:
        return _tfo.move_folder_to_trash(self.get_db(source), creator_id, **kw)  # type: ignore[attr-defined]

    def restore_trash_folder(self, folder_trash_id: int, *, source: str) -> dict[str, Any]:
        return _tfo.restore_trash_folder(self.get_db(source), folder_trash_id)  # type: ignore[attr-defined]

    def collect_folder_purge_candidates(
        self,
        folder_ids: list[int] | None = None,
        *,
        source: str | None = None,
        only_expired: bool = False,
        now_ts: int | None = None,
    ) -> list[dict[str, Any]]:
        dbs = [(source, self.get_db(source))] if source else self.all_dbs()  # type: ignore[attr-defined]
        return [
            it
            for _, db in dbs
            for it in _tfo.collect_folder_purge_candidates(db, folder_ids, only_expired=only_expired, now_ts=now_ts)
        ]

    def purge_trash_folder(self, folder_id: int, *, source: str, delete_disk: bool = True) -> dict[str, Any]:
        return _tfo.purge_trash_folder(self.get_db(source), folder_id, delete_disk=delete_disk)  # type: ignore[attr-defined]

    def defer_trash_folder_expiry(self, folder_id: int, *, source: str, **kw: Any) -> bool:
        return _tfo.defer_trash_folder_expiry(self.get_db(source), folder_id, **kw)  # type: ignore[attr-defined]

    def resolve_trashed_folder_media_path(
        self,
        work_row_id: int,
        media_index: int = 0,
        *,
        source: str | None = None,
    ) -> dict[str, Any] | None:
        if source:
            return _tfo.resolve_trashed_folder_media_path(self.get_db(source), work_row_id, media_index)  # type: ignore[attr-defined]
        return next(
            (r for _, db in self.all_dbs() if (r := _tfo.resolve_trashed_folder_media_path(db, work_row_id, media_index)) is not None),  # type: ignore[attr-defined]
            None,
        )
