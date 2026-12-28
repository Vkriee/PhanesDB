"""核心服务生命周期、WebSocket 实时同步与后台维护调度 (core/server/lifecycle.py)。"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import traceback
from typing import Any

from websockets.asyncio.server import ServerConnection, serve as ws_serve

from ..app_config import PROJECT_ROOT

logger = logging.getLogger(__name__)
_CLOSE_TIMEOUT_SEC = 5.0


class _LifecycleMixin:
    def broadcast_sync(self, message: dict[str, Any]) -> None:
        if self._loop is None or not self._ws_clients:
            return
        raw = json.dumps(message, ensure_ascii=False)

        async def _push():
            dead: list[ServerConnection] = []
            for client in list(self._ws_clients):
                try:
                    await client.send(raw)
                except Exception:
                    dead.append(client)
            for d in dead:
                self._ws_clients.discard(d)

        try:
            self._loop.call_soon_threadsafe(lambda: asyncio.create_task(_push()))
        except RuntimeError:
            pass

    async def _ws_handler(self, websocket: ServerConnection) -> None:
        self._ws_clients.add(websocket)
        try:
            await websocket.send(
                json.dumps(
                    {
                        "type": "connected",
                        "data": {
                            "scan_state": self.scan_state,
                            "plugins": self.plugin_manager.list_plugins(probe_env=False),
                        },
                    },
                    ensure_ascii=False,
                )
            )
            # 若冷启动后台实时快照校对早于 WS 建连已完成，立即向新客户端补发一次 overview_snapshot，彻底消除丢包竞态
            if self._bootstrap_live_ready and self._bootstrap_snapshot is not None:
                snap = self._bootstrap_snapshot
                await websocket.send(
                    json.dumps(
                        {
                            "type": "overview_snapshot",
                            "data": {
                                "summary": snap["summary"],
                                "creators_tree": snap["creators_tree"],
                                "initial_gallery": snap["initial_gallery"],
                            },
                        },
                        ensure_ascii=False,
                    )
                )
            async for raw in websocket:
                try:
                    msg = json.loads(raw)
                    if msg.get("type") == "ping":
                        await websocket.send(json.dumps({"type": "pong"}))
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            self._ws_clients.discard(websocket)

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        from ..cdp_hub import set_active_cdp_hub

        await self.cdp_hub.start()
        set_active_cdp_hub(self.cdp_hub)

        self._ws_server = await ws_serve(self._ws_handler, self.host, self.ws_port)
        for sock in self._ws_server.sockets:
            self.ws_port = sock.getsockname()[1]
            break

        self._http_server = await asyncio.start_server(
            self._handle_http_connection,
            self.host,
            self.http_port,
            backlog=256,
        )
        for sock in self._http_server.sockets:
            self.http_port = sock.getsockname()[1]
            break

        self._init_ai_library_and_auto_tagger()

        # 常规启动 1s 后仅读单文件 JSON 零 SQL 水合词库快照（不依赖 auto_scan_on_start / --autostart / --silent）
        self._nl_vocab_hydrate_task = asyncio.create_task(self._hydrate_nl_vocab_from_disk_safe(delay_sec=1.0))

        if self.auto_scan_on_start:
            # 保护冷启动前 15 秒首屏渲染与首次文件夹点击流畅度；将目录对账与 FTS5 索引预热串行化，避免冷盘期并发抢盘
            self._auto_sync_task = asyncio.create_task(self._startup_maintenance_pipeline())
            self._update_check_task = asyncio.create_task(self._background_check_update(delay_sec=12.0))
            self._trash_cleanup_task = asyncio.create_task(self._periodic_trash_cleanup_loop())

    async def _hydrate_nl_vocab_from_disk_safe(self, *, delay_sec: float = 1.0) -> bool:
        """冷启动后延迟轻量水合 AI 词库磁盘快照（严格零 SQLite 查询与扫盘）。"""
        if delay_sec > 0:
            try:
                stopped = await asyncio.to_thread(self._stop_event.wait, delay_sec)
            except asyncio.CancelledError:
                return False
            if stopped:
                return False
        if self._stop_event.is_set():
            return False
        nl_svc = getattr(self, "nl_tag_search", None)
        if nl_svc is None:
            return False
        try:
            from ..app_config import load_app_settings

            cfg = await asyncio.to_thread(load_app_settings)
            if self._stop_event.is_set():
                return False
            ai_th = ((cfg.get("ai_tagging") or {}).get("tag_thresholds")) or None
            return bool(await asyncio.to_thread(nl_svc.vocab_index.hydrate_from_disk, ai_thresholds=ai_th))
        except asyncio.CancelledError:
            return False
        except Exception as exc:
            logger.warning("冷启动磁盘水合 AI 词库快照失败: %s", exc)
            return False

    async def _startup_maintenance_pipeline(
        self,
        *,
        sync_delay_sec: float = 15.0,
        warmup_gap_sec: float = 5.0,
        plugin_stagger_sec: float = 2.0,
    ) -> None:
        if sync_delay_sec > 0:
            await asyncio.sleep(sync_delay_sec)
        if self._stop_event.is_set():
            return
        await self._ensure_ai_vocab_covering_indexes_safe()
        if self._stop_event.is_set():
            return
        await self._startup_auto_sync(delay_sec=0.0)
        if self._stop_event.is_set():
            return
        await self._run_expired_trash_cleanup_safe()
        if self._stop_event.is_set():
            return
        await self._cleanup_expired_migration_backups_safe()
        if self._stop_event.is_set():
            return
        await self.plugin_manager.start_startup_incremental_plugins(
            stagger_sec=plugin_stagger_sec,
            stop_event=self._stop_event,
        )
        if self._stop_event.is_set():
            return
        await self._background_warmup_search_indexes(delay_sec=warmup_gap_sec)
        if self._stop_event.is_set():
            return
        await self._prewarm_nl_vocab_snapshot_safe()

    async def _ensure_ai_vocab_covering_indexes_safe(self) -> dict[str, bool]:
        if self._stop_event.is_set():
            return {}
        results: dict[str, bool] = {}
        try:
            dbs = list(self.db.all_dbs())
        except Exception as exc:
            logger.warning("枚举分库以补齐 AI 词库覆盖索引失败: %s", exc)
            return results
        for idx, (source, sub_db) in enumerate(dbs):
            if self._stop_event.is_set():
                break
            try:
                created = await asyncio.to_thread(sub_db.ensure_ai_vocab_covering_index)
                results[str(source)] = bool(created)
            except Exception as exc:
                logger.warning("补齐 AI 词库覆盖索引失败（source=%s）: %s", source, exc)
                results[str(source)] = False
            if self._stop_event.is_set():
                break
            if idx + 1 < len(dbs):
                await asyncio.sleep(0.05)
        return results

    async def _prewarm_nl_vocab_snapshot_safe(self) -> bool:
        if self._stop_event.is_set():
            return False
        nl_svc = getattr(self, "nl_tag_search", None)
        if nl_svc is None:
            return False
        try:
            from ..app_config import load_app_settings

            cfg = await asyncio.to_thread(load_app_settings)
            if self._stop_event.is_set():
                return False
            ai_th = ((cfg.get("ai_tagging") or {}).get("tag_thresholds")) or None
            await asyncio.to_thread(nl_svc.vocab_index.get_snapshot, ai_thresholds=ai_th)
            return True
        except Exception as exc:
            logger.warning("预热 AI 词库快照失败: %s", exc)
            return False

    async def _cleanup_expired_migration_backups_safe(
        self,
        *,
        retention_days: int = 7,
    ) -> dict[str, Any]:
        if self._stop_event.is_set() or getattr(self, "_migration_backup_cleanup_done", False):
            return {}
        try:
            from tools.migrations.runner import cleanup_expired_migration_backups

            result = await asyncio.to_thread(
                cleanup_expired_migration_backups,
                PROJECT_ROOT,
                retention_days=retention_days,
            )
            self._migration_backup_cleanup_done = True
            return result
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return {}

    async def _run_expired_trash_cleanup_safe(self) -> dict[str, Any]:
        if self._stop_event.is_set():
            return {}
        try:
            from ..routes.trash import run_expired_trash_cleanup

            return await run_expired_trash_cleanup(self)
        except Exception:
            return {}

    async def _periodic_trash_cleanup_loop(self, *, interval_sec: float = 21600.0) -> None:
        """长运行期间每 6 小时错峰检查并清理已满 30 天到期的回收站条目。"""
        while not self._stop_event.is_set():
            try:
                await asyncio.sleep(interval_sec)
            except asyncio.CancelledError:
                return
            if self._stop_event.is_set():
                return
            await self._run_expired_trash_cleanup_safe()

    async def _background_warmup_search_indexes(self, *, delay_sec: float = 3.5) -> dict[str, Any]:
        if delay_sec > 0:
            await asyncio.sleep(delay_sec)
        if self._stop_event.is_set():
            return {}
        try:
            return await asyncio.to_thread(
                self.db.warmup_search_indexes,
                stop_event=self._stop_event,
                serial=True,
                pause_between_sec=1.0,
            )
        except Exception:
            return {}

    async def _background_check_update(self, *, delay_sec: float = 4.5) -> dict[str, Any]:
        if delay_sec > 0:
            await asyncio.sleep(delay_sec)
        status = await self.updater.check_async(
            timeout=10.0,
            on_enriched=lambda st: self.broadcast_sync({"type": "update_available", "data": st}),
        )
        if status.get("has_update"):
            self.broadcast_sync({"type": "update_available", "data": status})
        return status

    async def stop(self) -> None:
        # 先发出协作停止信号，并立即关闭 AI 词库索引以中止在途查询/冷建与唤醒等待者
        self._stop_event.set()
        nl_svc = getattr(self, "nl_tag_search", None)
        if nl_svc is not None:
            vocab_idx = getattr(nl_svc, "vocab_index", None)
            if vocab_idx is not None and callable(getattr(vocab_idx, "close", None)):
                try:
                    vocab_idx.close()
                except Exception as exc:
                    logger.warning("关闭 AI 词库索引失败: %s", exc)
        for task_attr in (
            "_auto_sync_task",
            "_prewarm_task",
            "_snapshot_refresh_task",
            "_snapshot_persist_task",
            "_update_check_task",
            "_search_warmup_task",
            "_trash_cleanup_task",
            "_nl_vocab_hydrate_task",
        ):
            t = getattr(self, task_attr, None)
            if t is not None and not t.done():
                t.cancel()
                try:
                    await asyncio.wait_for(t, timeout=3.0)
                except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                    pass
            setattr(self, task_attr, None)

        # 若仍有通过 HTTP 手动触发的扫描在收尾提交，保留充足窗口等待其安全释放锁与数据库句柄
        if self._scan_lock.locked():
            try:
                await asyncio.wait_for(self._scan_lock.acquire(), timeout=15.0)
                self._scan_lock.release()
            except Exception:
                pass

        series_mgr = getattr(self, "series_job_manager", None)
        if series_mgr is not None:
            try:
                await asyncio.wait_for(series_mgr.cancel_all(), timeout=5.0)
            except Exception:
                pass

        title_job_mgr = getattr(self, "title_translate_job_manager", None)
        if title_job_mgr is not None:
            try:
                await asyncio.wait_for(title_job_mgr.cancel_all(), timeout=5.0)
            except Exception:
                pass

        ai_lib_mgr = getattr(self, "ai_library_tagger", None)
        if ai_lib_mgr is not None:
            try:
                await asyncio.wait_for(ai_lib_mgr.shutdown(), timeout=5.0)
            except Exception:
                pass

        ai_auto = getattr(self, "ai_auto_tagger", None)
        if ai_auto is not None:
            try:
                await asyncio.wait_for(ai_auto.shutdown(), timeout=3.0)
            except Exception:
                pass

        pm_ref = getattr(self, "plugin_manager", None)
        if pm_ref is not None and hasattr(pm_ref, "set_on_works_ingested"):
            try:
                pm_ref.set_on_works_ingested(None)
            except Exception:
                pass

        ai_job_mgr = getattr(self, "ai_job_manager", None)
        if ai_job_mgr is not None:
            try:
                await asyncio.wait_for(ai_job_mgr.cancel_all(), timeout=5.0)
            except Exception:
                pass

        ai_worker = getattr(self, "ai_worker_client", None)
        if ai_worker is not None:
            try:
                await asyncio.wait_for(ai_worker.close(), timeout=3.0)
            except Exception:
                pass

        ai_refresher = getattr(self, "ai_threshold_refresher", None)
        if ai_refresher is not None:
            try:
                await asyncio.wait_for(ai_refresher.cancel(), timeout=3.0)
            except Exception:
                pass

        ai_recomputer = getattr(self, "ai_rating_recomputer", None)
        if ai_recomputer is not None:
            try:
                await asyncio.wait_for(ai_recomputer.stop(), timeout=5.0)
            except Exception:
                pass

        for dl in list((getattr(self, "_ai_model_downloads", None) or {}).values()):
            ev = dl.get("cancel_event")
            if ev is not None:
                try:
                    ev.set()
                except Exception:
                    pass
            t_dl = dl.get("task")
            if t_dl is not None and not t_dl.done():
                t_dl.cancel()

        try:
            await asyncio.wait_for(self.plugin_manager.shutdown_all(), timeout=12.0)
        except Exception:
            pass

        try:
            from ..cdp_hub import get_active_cdp_hub, set_active_cdp_hub

            if get_active_cdp_hub() is self.cdp_hub:
                set_active_cdp_hub(None)
            await asyncio.wait_for(self.cdp_hub.stop(), timeout=5.0)
        except Exception:
            pass

        await self.flush_dirty_bootstrap_snapshot()

        # 先主动断开所有活跃 HTTP Keep-Alive 连接，避免 Python 3.12+/3.14 的 wait_closed() 长时间阻塞
        for w in list(self._http_writers):
            try:
                w.close()
            except Exception:
                pass
        self._http_writers.clear()
        if self._http_server is not None:
            http_srv = self._http_server
            self._http_server = None
            try:
                http_srv.close()
                close_clients = getattr(http_srv, "close_clients", None)
                if callable(close_clients):
                    close_clients()
                await asyncio.wait_for(http_srv.wait_closed(), timeout=2.0)
            except Exception:
                abort_clients = getattr(http_srv, "abort_clients", None)
                if callable(abort_clients):
                    try:
                        abort_clients()
                    except Exception:
                        pass

        # 先主动关闭所有活跃 WebSocket 客户端，再关闭 WS 服务端
        if self._ws_clients:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(ws.close() for ws in list(self._ws_clients)), return_exceptions=True),
                    timeout=1.5,
                )
            except Exception:
                pass
            self._ws_clients.clear()
        if self._ws_server is not None:
            ws_srv = self._ws_server
            self._ws_server = None
            try:
                ws_srv.close()
                await asyncio.wait_for(ws_srv.wait_closed(), timeout=2.0)
            except Exception:
                pass

        # 在独立线程中带超时执行同步关缓存与关库，绝不阻塞 asyncio 事件循环
        close_timeout = float(_CLOSE_TIMEOUT_SEC)
        try:
            await asyncio.wait_for(asyncio.to_thread(self.thumbs.close), timeout=close_timeout)
        except asyncio.TimeoutError:
            logger.warning("关闭缩略图缓存超时（%.1fs），继续退出收尾", close_timeout)
        except Exception as exc:
            logger.warning("关闭缩略图缓存失败: %s", exc)
        try:
            await asyncio.wait_for(asyncio.to_thread(self.db.close_all), timeout=close_timeout)
        except asyncio.TimeoutError:
            logger.warning("关闭数据库hub超时（%.1fs），继续退出收尾", close_timeout)
        except Exception as exc:
            logger.warning("关闭数据库hub失败: %s", exc)
        hunter_store = getattr(self, "_hunter_session_store", None)
        if hunter_store is not None:
            hunter_close = getattr(hunter_store, "close_all", None) or getattr(hunter_store, "close", None)
            if callable(hunter_close):
                try:
                    await asyncio.wait_for(asyncio.to_thread(hunter_close), timeout=close_timeout)
                except asyncio.TimeoutError:
                    logger.warning("关闭 Hunter 会话库超时（%.1fs），继续退出收尾", close_timeout)
                except Exception as exc:
                    logger.warning("关闭 Hunter 会话库失败: %s", exc)

    def _init_ai_library_and_auto_tagger(self) -> None:
        from ..app_config import load_app_settings
        from ..tagger.auto_tagger import AutoIngestTagger
        from ..tagger.library_job import AiLibraryTaggingManager
        from ..tagger.rating_recompute import AiRatingRecomputeManager

        if getattr(self, "ai_library_tagger", None) is None:
            self.ai_library_tagger = AiLibraryTaggingManager(
                hub=self.db,
                worker_client=getattr(self, "ai_worker_client", None),
                settings_provider=load_app_settings,
                broadcast_cb=self.broadcast_sync,
                on_library_changed=self.schedule_bootstrap_snapshot_refresh,
                job_manager=getattr(self, "ai_job_manager", None),
            )
        if getattr(self, "ai_rating_recomputer", None) is None:
            def _is_other_ai_busy() -> bool | str:
                lib_mgr = getattr(self, "ai_library_tagger", None)
                if lib_mgr is not None and callable(getattr(lib_mgr, "is_busy", None)) and lib_mgr.is_busy():
                    snap = lib_mgr.get_job_snapshot() if callable(getattr(lib_mgr, "get_job_snapshot", None)) else {}
                    return str(snap.get("job_id") or "") or True
                jm = getattr(self, "ai_job_manager", None)
                if jm is not None and callable(getattr(jm, "list_jobs", None)):
                    for j in jm.list_jobs() or []:
                        if isinstance(j, dict) and str(j.get("status") or "") in ("queued", "running"):
                            return str(j.get("job_id") or "") or True
                refresher = getattr(self, "ai_threshold_refresher", None)
                if bool(getattr(refresher, "is_running", False)):
                    return True
                return False

            self.ai_rating_recomputer = AiRatingRecomputeManager(
                db_getter=lambda: self.db,
                ws_broadcaster=self.broadcast_sync,
                busy_checker=_is_other_ai_busy,
                on_snapshot_dirty=self.schedule_bootstrap_snapshot_refresh,
                settings_provider=load_app_settings,
            )
        if getattr(self, "ai_auto_tagger", None) is None:
            self.ai_auto_tagger = AutoIngestTagger(
                hub=self.db,
                worker_client=getattr(self, "ai_worker_client", None),
                settings_getter=load_app_settings,
                emit_ws=self.broadcast_sync,
                on_library_changed=self.schedule_bootstrap_snapshot_refresh,
                is_library_busy=self.ai_library_tagger.is_busy,
            )
        self.ai_auto_tagger.bind_loop(self._loop)
        pm = getattr(self, "plugin_manager", None)
        if pm is not None and hasattr(pm, "set_on_works_ingested"):
            pm.set_on_works_ingested(self.ai_auto_tagger.notify_work_event)
