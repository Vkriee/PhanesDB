"""冷启动首屏快照、后台低负载预热与目录扫描调度 (core/server/prewarm.py)。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import traceback
from typing import Any

from ..app_config import DATA_DIR, PROJECT_ROOT, load_app_settings
from ..db.helpers import normalize_gallery_sort_by
from ..db.scanner_local import (
    LOCAL_SOURCE_ID,
    discover_local_folders,
    scan_local_folders_into_db,
)
from ..tag_dict import default_tag_dict


BOOTSTRAP_SNAPSHOT_PATH = os.path.join(DATA_DIR, "bootstrap_snapshot.json")


class _PrewarmAndScanMixin:
    def _load_bootstrap_snapshot_sync(self) -> dict[str, Any] | None:
        if not os.path.isfile(self._snapshot_path):
            return None
        try:
            with open(self._snapshot_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("version") == 1 and isinstance(data.get("summary"), dict):
                return data
        except Exception:
            pass
        return None

    def _save_bootstrap_snapshot_sync(
        self,
        summary: dict[str, Any],
        tree: dict[str, Any],
        gallery_sort_by: str,
        initial_gallery: dict[str, Any],
    ) -> dict[str, Any]:
        norm_sort = normalize_gallery_sort_by(gallery_sort_by)
        payload = {
            "version": 1,
            "gallery_sort_by": norm_sort,
            "summary": summary,
            "creators_tree": tree,
            "initial_gallery": initial_gallery,
        }
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self._snapshot_path)), exist_ok=True)
            tmp = f"{self._snapshot_path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, self._snapshot_path)
        except Exception:
            pass
        return payload

    async def _build_live_bootstrap_data(self, gallery_sort_by: str) -> dict[str, Any]:
        norm_sort = normalize_gallery_sort_by(gallery_sort_by)
        summary, tree, gal_page1 = await asyncio.gather(
            asyncio.to_thread(self.db.get_summary_counts),
            asyncio.to_thread(self.db.list_creators_tree),
            asyncio.to_thread(
                self.db.query_gallery_creators,
                offset=0,
                limit=20,
                sort_by=norm_sort,
            ),
        )
        initial_gallery = {"sort_by": norm_sort, **gal_page1}
        snap = await asyncio.to_thread(
            self._save_bootstrap_snapshot_sync,
            summary,
            tree,
            norm_sort,
            initial_gallery,
        )
        self._bootstrap_snapshot = snap
        self._bootstrap_live_ready = True
        self._bootstrap_snapshot_dirty = False
        return snap

    def schedule_bootstrap_snapshot_refresh(self, *, delay_sec: float = 1.5) -> None:
        """在入库/删库/收藏等数据变更后防抖刷新磁盘冷启动快照，避免下次冷启动读到陈旧计数。"""
        self._bootstrap_snapshot_dirty = True
        if self._loop is None or self._stop_event.is_set():
            return

        async def _run_debounced() -> None:
            try:
                if delay_sec > 0:
                    await asyncio.sleep(delay_sec)
                if self._stop_event.is_set():
                    return
                gal_sort = normalize_gallery_sort_by((self.settings.get("ui_state") or {}).get("gallery_sort_by"))
                await self._build_live_bootstrap_data(gal_sort)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        def _schedule() -> None:
            if self._stop_event.is_set():
                return
            prev = getattr(self, "_snapshot_persist_task", None)
            if prev is not None and not prev.done():
                prev.cancel()
            self._snapshot_persist_task = asyncio.create_task(_run_debounced())

        try:
            self._loop.call_soon_threadsafe(_schedule)
        except RuntimeError:
            pass

    async def flush_dirty_bootstrap_snapshot(self) -> None:
        """服务退出前若快照已标脏，做一次快速落盘确保下次冷启动计数准确。"""
        if not getattr(self, "_bootstrap_snapshot_dirty", False):
            return
        try:
            gal_sort = normalize_gallery_sort_by((self.settings.get("ui_state") or {}).get("gallery_sort_by"))
            await asyncio.wait_for(self._build_live_bootstrap_data(gal_sort), timeout=3.0)
        except Exception:
            pass

    async def _refresh_live_snapshot_and_broadcast(self, gallery_sort_by: str) -> None:
        try:
            snap = await self._build_live_bootstrap_data(gallery_sort_by)
            self.broadcast_sync(
                {
                    "type": "overview_snapshot",
                    "data": {
                        "summary": snap["summary"],
                        "creators_tree": snap["creators_tree"],
                        "initial_gallery": snap["initial_gallery"],
                    },
                }
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    def start_background_prewarm(self, *, delay_sec: float = 8.0) -> None:
        if self._prewarm_task is None or self._prewarm_task.done():
            self._prewarm_task = asyncio.create_task(self.run_background_prewarm(delay_sec=delay_sec))

    async def run_background_prewarm(self, *, delay_sec: float = 8.0) -> dict[str, Any]:
        """开机自启动或后台待机时低负载预热最可能使用的数据与缓存。"""
        if delay_sec > 0:
            await asyncio.sleep(delay_sec)

        cfg = await asyncio.to_thread(load_app_settings)
        ui_cfg = cfg.get("ui_state", {})
        prefs_cfg = cfg.get("preferences", {})
        gal_sort = normalize_gallery_sort_by(ui_cfg.get("gallery_sort_by"))

        # 1. 预热本地多语言标签词典
        await asyncio.to_thread(lambda: default_tag_dict().get_stats())

        # 2. 预热核心统计、左侧树与图库首页 + 第 2 页
        snap = await self._build_live_bootstrap_data(gal_sort)
        await asyncio.to_thread(
            self.db.query_gallery_creators,
            offset=20,
            limit=20,
            sort_by=gal_sort,
        )

        # 2.5 预热自然语言搜图全库标签词库快照：先零 SQL 尝试磁盘水合；未命中时须先确保覆盖索引再冷建
        nl_svc = getattr(self, "nl_tag_search", None)
        if nl_svc is not None and not self._stop_event.is_set():
            ai_th = ((cfg.get("ai_tagging") or {}).get("tag_thresholds")) or None
            try:
                hydrated = await asyncio.to_thread(
                    nl_svc.vocab_index.hydrate_from_disk,
                    ai_thresholds=ai_th,
                )
                if not hydrated and not self._stop_event.is_set():
                    ensure_indexes = getattr(self, "_ensure_ai_vocab_covering_indexes_safe", None)
                    if callable(ensure_indexes):
                        await ensure_indexes()
                    else:
                        for _, sub_db in list(self.db.all_dbs()):
                            if self._stop_event.is_set():
                                break
                            ensure_fn = getattr(sub_db, "ensure_ai_vocab_covering_index", None)
                            if callable(ensure_fn):
                                await asyncio.to_thread(ensure_fn)
                    if not self._stop_event.is_set():
                        await asyncio.to_thread(
                            nl_svc.vocab_index.get_snapshot,
                            ai_thresholds=ai_th,
                        )
            except Exception:
                pass

        # 3. 若启用了“恢复上次退出时的栏目”，预热对应页面数据
        if bool(prefs_cfg.get("restore_last_session", True)):
            active_view = str(ui_cfg.get("active_view") or "gallery")
            if active_view == "artist" and ui_cfg.get("active_creator_id"):
                cid = int(ui_cfg["active_creator_id"])
                dbs = self.db.all_dbs()
                registered_sources = {s for s, _ in dbs}
                csrc = str(ui_cfg.get("active_creator_source") or "").strip().lower()
                if not csrc and dbs:
                    csrc = dbs[0][0]
                if csrc and csrc in registered_sources:
                    await asyncio.gather(
                        asyncio.to_thread(self.db.get_creator_detail, cid, source=csrc),
                        asyncio.to_thread(
                            self.db.query_works_stream,
                            creator_id=cid,
                            source=csrc,
                            sort_by=str(ui_cfg.get("artist_sort_by") or "published_desc"),
                            media_type=str(ui_cfg.get("artist_media_type") or "all"),
                            limit=200,
                        ),
                    )
            elif active_view == "favorites":
                await asyncio.to_thread(
                    self.db.query_works_stream,
                    favorites_only=True,
                    sort_by=str(ui_cfg.get("favorites_sort_by") or "published_desc"),
                    media_type=str(ui_cfg.get("favorites_media_type") or "all"),
                    limit=200,
                )

        # 4. 低并发预热首屏 35 位画师的头像与右侧最多 4 张预览缩略图
        first_creators = snap.get("initial_gallery", {}).get("items") or []

        def _collect_prewarm_jobs():
            media_jobs: list[dict[str, Any]] = []
            avatar_jobs: list[dict[str, Any]] = []
            seen_media: set[tuple[str, int]] = set()
            for c in first_creators[:35]:
                c_src = str(c.get("source") or "").strip().lower()
                if not c_src:
                    continue
                cid = int(c.get("id") or 0)
                if cid > 0 and not c.get("is_group_card"):
                    try:
                        cd = self.db.get_creator_detail(cid, source=c_src)
                    except Exception:
                        cd = None
                    if cd:
                        avatar_jobs.append(
                            {
                                "source": cd["source"],
                                "handle": cd["handle"],
                                "avatar_url": cd.get("avatar_url") or "",
                                "fallback_image_path": cd.get("fallback_avatar_media"),
                            }
                        )
                for w in (c.get("preview_works") or [])[:4]:
                    wid = int(w.get("id") or 0)
                    wsrc = str(w.get("source") or c_src)
                    if wid <= 0 or (wsrc, wid) in seen_media:
                        continue
                    seen_media.add((wsrc, wid))
                    try:
                        info = self.db.resolve_media_path_by_work(wid, 0, source=wsrc)
                    except Exception:
                        info = None
                    if info and info.get("full_path"):
                        media_jobs.append(
                            {
                                "full_path": info["full_path"],
                                "media_type": info.get("media_type") or "image",
                                "width": info.get("width") or 0,
                                "height": info.get("height") or 0,
                                "file_size": info.get("file_size") or 0,
                                "file_mtime": info.get("file_mtime") or 0,
                                "target_height": 420,
                            }
                        )
            return media_jobs, avatar_jobs

        media_jobs, avatar_jobs = await asyncio.to_thread(_collect_prewarm_jobs)
        if self._stop_event.is_set():
            return {"snapshot": True, "aborted": True}
        warmed = await self.thumbs.prewarm_files(
            media_jobs,
            avatar_jobs,
            max_concurrency=2,
            stop_event=self._stop_event,
        )
        if self._stop_event.is_set():
            return {"snapshot": True, "warmed": warmed, "aborted": True}
        evicted = await asyncio.to_thread(self.thumbs.enforce_cache_limit)

        # 5. 软件正常运行通过健康预热后，检查并清理正常运行满 7 天的历史数据迁移备份
        cleaned_backups: dict[str, Any] = {}
        if not self._stop_event.is_set():
            cleanup_fn = getattr(self, "_cleanup_expired_migration_backups_safe", None)
            if callable(cleanup_fn):
                cleaned_backups = await cleanup_fn(retention_days=7)
            else:
                try:
                    from tools.migrations.runner import cleanup_expired_migration_backups

                    cleaned_backups = await asyncio.to_thread(
                        cleanup_expired_migration_backups,
                        PROJECT_ROOT,
                        retention_days=7,
                    )
                except Exception:
                    traceback.print_exc(file=sys.stderr)

        return {"snapshot": True, "warmed": warmed, "evicted": evicted, "cleaned_backups": cleaned_backups}

    async def _startup_auto_sync(self, *, delay_sec: float = 6.0) -> None:
        if delay_sec > 0:
            await asyncio.sleep(delay_sec)
        if self._stop_event.is_set():
            return
        await self.trigger_library_scan(probe_dimensions=False)
        if self._stop_event.is_set():
            return
        await asyncio.sleep(1.5)
        if self._stop_event.is_set():
            return
        # 检查需要主动探测的插件专属数据库是否仍有未探测宽高或视频时长为 0 的文件，若有则后台低并发补齐
        skip_sources = {
            p.source
            for p in self.plugin_manager.plugins.values()
            if p.capabilities.skip_eager_dimension_probe
        }
        has_unprobed = False
        for src, pdb in self.db.all_dbs():
            if self._stop_event.is_set():
                return
            if src in skip_sources:
                continue
            cnt = await asyncio.to_thread(
                lambda d=pdb: d._get_conn().execute(
                    "SELECT COUNT(*) FROM media_files WHERE width <= 0 OR height <= 0 OR (media_type = 'video' AND duration_ms <= 0)"
                ).fetchone()[0]
            )
            if cnt > 0:
                has_unprobed = True
                break
        if has_unprobed and not self._stop_event.is_set():
            await self.trigger_library_scan(probe_dimensions=True)

    async def trigger_library_scan(self, *, probe_dimensions: bool = True) -> dict[str, Any]:
        if self._stop_event.is_set():
            return {"ok": False, "aborted": True, "scan_state": self.scan_state}
        if self._scan_lock.locked():
            return {"ok": True, "already_running": True, "scan_state": self.scan_state}

        async with self._scan_lock:
            self.scan_state = {"scanning": True, "stage": "starting", "last_result": None}
            self.broadcast_sync({"type": "scan_progress", "data": self.scan_state})
            results: list[dict[str, Any]] = []
            try:
                for plugin in self.plugin_manager.plugins.values():
                    if self._stop_event.is_set():
                        break
                    lib_path = plugin.get_library_path()
                    if not lib_path or not os.path.isdir(lib_path):
                        continue

                    def _on_prog(info: dict[str, Any], pid: str = plugin.id) -> None:
                        self.scan_state.update({"scanning": True, "plugin_id": pid, **info})
                        self.broadcast_sync({"type": "scan_progress", "data": self.scan_state})
                        if info.get("stage") == "indexed":
                            self.broadcast_sync({"type": "library_updated", "plugin_id": pid, "data": {}})

                    scan_mode = plugin.capabilities.scan_mode
                    eff_probe = probe_dimensions and not plugin.capabilities.skip_eager_dimension_probe

                    if scan_mode == "two_level_gallery":
                        res = await asyncio.to_thread(
                            self.db.scan_two_level_gallery_folder,
                            plugin.source,
                            lib_path,
                            probe_dimensions=eff_probe,
                            progress_cb=_on_prog,
                            stop_event=self._stop_event,
                        )
                    elif scan_mode == "nested_gallery":
                        res = await asyncio.to_thread(
                            self.db.scan_nested_gallery_folder,
                            plugin.source,
                            lib_path,
                            probe_dimensions=eff_probe,
                            progress_cb=_on_prog,
                            stop_event=self._stop_event,
                        )
                    else:
                        res = await asyncio.to_thread(
                            self.db.scan_library_folder,
                            plugin.source,
                            lib_path,
                            probe_dimensions=eff_probe,
                            probe_workers=2,
                            probe_batch_size=1000,
                            progress_cb=_on_prog,
                            stop_event=self._stop_event,
                        )
                    results.append(res)

                if not self._stop_event.is_set():
                    try:
                        local_db = self.db.get_db(LOCAL_SOURCE_ID)
                        cfg = await asyncio.to_thread(load_app_settings)
                        listing = await asyncio.to_thread(
                            discover_local_folders, cfg, self.plugin_manager, PROJECT_ROOT
                        )
                        local_res = await asyncio.to_thread(
                            scan_local_folders_into_db,
                            local_db,
                            listing["folders"],
                            stop_event=self._stop_event,
                        )
                        results.append(local_res)
                        if (
                            local_res.get("new_works")
                            or local_res.get("removed_works")
                            or local_res.get("removed_folders")
                        ):
                            self.broadcast_sync({"type": "library_updated", "plugin_id": LOCAL_SOURCE_ID, "data": {}})
                        if probe_dimensions and not self._stop_event.is_set():
                            probed_local, _ = await asyncio.to_thread(
                                local_db._probe_unprobed_media_batches,
                                LOCAL_SOURCE_ID,
                                listing["media_library_root"],
                                probe_workers=2,
                                probe_batch_size=1000,
                                stop_event=self._stop_event,
                            )
                            local_res["new_probed"] = probed_local
                    except KeyError:
                        pass
                    except Exception as local_ex:
                        results.append({"ok": False, "source": LOCAL_SOURCE_ID, "error": str(local_ex)})

                if self._stop_event.is_set():
                    self.scan_state = {
                        "scanning": False,
                        "stage": "aborted",
                        "results": results,
                    }
                    return self.scan_state

                gal_sort = normalize_gallery_sort_by((self.settings.get("ui_state") or {}).get("gallery_sort_by"))
                snap = await self._build_live_bootstrap_data(gal_sort)
                final_summary = snap["summary"]
                self.scan_state = {
                    "scanning": False,
                    "stage": "done",
                    "results": results,
                    "summary": final_summary,
                }
                self.broadcast_sync({"type": "scan_complete", "data": self.scan_state})
                return self.scan_state
            except Exception as ex:
                self.scan_state = {"scanning": False, "stage": "error", "error": str(ex)}
                self.broadcast_sync({"type": "scan_progress", "data": self.scan_state})
                return self.scan_state
