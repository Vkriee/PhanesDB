# @role: 调整 WD14 标签展示阈值后的后台异步低优先级 FTS 刷新器
"""调整本地 AI 标签展示阈值后的异步 FTS 刷新器。

职责与不变量：
- 仅筛选含 `ai_work_tags` 且未移入回收站的作品，按微批低优先级异步刷新 `works_fts` / `works_fts_short`。
- 连续拖动阈值滑块时自动取消旧任务（latest-wins），不阻塞主事件循环或前台交互。
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from ..db.ai_tag_ops import resolve_ai_tag_thresholds, sync_works_fts_batch
from ..db.database import MediaDatabase


class ThresholdFtsRefresher:
    """调整 AI 标签展示阈值后的低优先级后台异步 FTS 刷新器（latest-wins，零卡顿）。"""

    def __init__(self, *, chunk_size: int = 32, pause_ms: float = 20.0) -> None:
        self._chunk_size = max(1, int(chunk_size))
        self._pause_s = max(0.0, float(pause_ms) / 1000.0)
        self._task: asyncio.Task[dict[str, Any]] | None = None
        self._version: int = 0

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def schedule_refresh(
        self,
        dbs: dict[str, MediaDatabase],
        thresholds: dict[str, float],
        *,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> asyncio.Task[dict[str, Any]]:
        """安排一次低优先级分批 FTS 刷新；若前次刷新未结束则取消旧任务并按最新阈值重启。"""
        self._version += 1
        cur_ver = self._version
        if self._task is not None and not self._task.done():
            self._task.cancel()
        loop = asyncio.get_running_loop()
        eff_th = resolve_ai_tag_thresholds(None, thresholds)
        self._task = loop.create_task(
            self._run_refresh(cur_ver, dict(dbs), eff_th, on_progress=on_progress),
            name=f"ai-threshold-fts-refresh-v{cur_ver}",
        )
        return self._task

    async def _run_refresh(
        self,
        version: int,
        dbs: dict[str, MediaDatabase],
        thresholds: dict[str, float],
        *,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        total_synced = 0
        per_source: dict[str, int] = {}
        try:
            work_plan: list[tuple[str, MediaDatabase, list[int]]] = []
            for source, db in dbs.items():
                if version != self._version:
                    return {"cancelled": True, "synced_count": total_synced, "per_source": per_source}

                def _fetch_wids(target_db: MediaDatabase = db) -> list[int]:
                    conn = target_db._get_conn()
                    rows = conn.execute(
                        "SELECT DISTINCT t.work_id FROM ai_work_tags t "
                        "JOIN works w ON w.id = t.work_id WHERE w.trashed_at = 0 ORDER BY t.work_id ASC"
                    ).fetchall()
                    return [int(r[0]) for r in rows]

                wids = await asyncio.to_thread(_fetch_wids)
                if not wids:
                    per_source[source] = 0
                    continue
                work_plan.append((source, db, wids))

            grand_total = sum(len(w) for _, _, w in work_plan)

            for source, db, wids in work_plan:
                if version != self._version:
                    return {"cancelled": True, "synced_count": total_synced, "per_source": per_source}
                synced_src = 0
                for i in range(0, len(wids), self._chunk_size):
                    if version != self._version:
                        return {"cancelled": True, "synced_count": total_synced, "per_source": per_source}
                    chunk = wids[i : i + self._chunk_size]
                    res = await asyncio.to_thread(
                        sync_works_fts_batch, db, chunk, thresholds, chunk_size=self._chunk_size
                    )
                    synced_src += int(res.get("synced_count") or 0)
                    total_synced += int(res.get("synced_count") or 0)
                    if on_progress is not None:
                        try:
                            on_progress(
                                {
                                    "status": "running",
                                    "done": total_synced,
                                    "total": grand_total,
                                    "source": source,
                                    "synced_source": synced_src,
                                    "total_source": len(wids),
                                    "synced_total": total_synced,
                                }
                            )
                        except Exception:
                            pass
                    if self._pause_s > 0:
                        await asyncio.sleep(self._pause_s)
                per_source[source] = synced_src

            if version != self._version:
                return {"cancelled": True, "synced_count": total_synced, "per_source": per_source}
            if on_progress is not None:
                try:
                    on_progress(
                        {
                            "status": "done",
                            "done": total_synced,
                            "total": grand_total,
                            "synced_total": total_synced,
                        }
                    )
                except Exception:
                    pass
        except asyncio.CancelledError:
            return {"cancelled": True, "synced_count": total_synced, "per_source": per_source}
        return {"cancelled": False, "synced_count": total_synced, "per_source": per_source}

    async def cancel(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except BaseException:
                pass
        self._task = None
