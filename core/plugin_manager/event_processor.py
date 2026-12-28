"""Cats 插件子进程 stdout/stderr 事件流消费与数据库落盘 (core/plugin_manager/event_processor.py)。"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import time
from typing import Any
from urllib.parse import urlparse

from ..db import MultiSourceDatabaseHub
from ..media_probe import probe_media_file
from ..tag_dict import default_tag_dict
from .helpers import DEFAULT_INSTANCE_ID, EVENT_PREFIX
from .models import ManagedPlugin, PluginInstance


_LIBRARY_UPDATE_THROTTLE_SEC = 1.5


class _PluginEventMixin:
    def set_on_works_ingested(self, cb: Any) -> None:
        self._on_works_ingested = cb

    def _notify_works_ingested(
        self,
        source: str,
        *,
        external_work_ids: list[str] | None = None,
        rel_path: str | None = None,
    ) -> None:
        cb = getattr(self, "_on_works_ingested", None)
        if not callable(cb):
            return
        try:
            cb(
                source=source,
                external_work_ids=external_work_ids,
                rel_path=rel_path,
            )
        except Exception:
            pass

    def _mark_library_changed(self) -> None:
        cb = getattr(self, "on_library_changed", None)
        if callable(cb):
            try:
                cb()
            except Exception:
                pass

    def _cancel_library_emit_tasks(self, plugin_id: str | None = None) -> None:
        tasks = getattr(self, "_library_emit_tasks", None)
        if not isinstance(tasks, dict):
            return
        keys = [plugin_id] if plugin_id is not None else list(tasks.keys())
        for key in keys:
            task = tasks.pop(key, None)
            if task is not None and not task.done():
                task.cancel()

    async def _notify_library_updated(
        self,
        plugin_id: str,
        *,
        immediate: bool = False,
        include_summary: bool = False,
    ) -> None:
        self._mark_library_changed()
        last_map = getattr(self, "_last_library_emit_ts", None)
        if not isinstance(last_map, dict):
            last_map = {}
            self._last_library_emit_ts = last_map
        tasks = getattr(self, "_library_emit_tasks", None)
        if not isinstance(tasks, dict):
            tasks = {}
            self._library_emit_tasks = tasks

        if immediate:
            self._cancel_library_emit_tasks(plugin_id)
            last_map[plugin_id] = time.monotonic()
            payload: Any = {}
            if include_summary:
                try:
                    payload = await asyncio.to_thread(self.db.get_summary_counts)
                except Exception:
                    payload = {}
            self._emit_ws("library_updated", plugin_id, payload)
            return

        now = time.monotonic()
        elapsed = now - float(last_map.get(plugin_id, 0.0))
        if elapsed >= _LIBRARY_UPDATE_THROTTLE_SEC:
            self._cancel_library_emit_tasks(plugin_id)
            last_map[plugin_id] = now
            self._emit_ws("library_updated", plugin_id, {})
            return

        existing = tasks.get(plugin_id)
        if existing is not None and not existing.done():
            return

        delay = max(0.05, _LIBRARY_UPDATE_THROTTLE_SEC - elapsed)

        async def _delayed_emit() -> None:
            try:
                await asyncio.sleep(delay)
                last_map[plugin_id] = time.monotonic()
                self._emit_ws("library_updated", plugin_id, {})
            except asyncio.CancelledError:
                raise
            finally:
                if tasks.get(plugin_id) is asyncio.current_task():
                    tasks.pop(plugin_id, None)

        tasks[plugin_id] = asyncio.create_task(_delayed_emit())

    async def _read_stdout_loop(
        self,
        plugin: ManagedPlugin,
        inst: PluginInstance,
        proc: asyncio.subprocess.Process,
        *,
        stderr_task: asyncio.Task[Any] | None = None,
    ) -> None:
        assert proc.stdout is not None
        try:
            while True:
                try:
                    raw_line = await proc.stdout.readline()
                except ValueError as ex:
                    self._append_log(plugin, "WARN", f"插件 stdout 单行超长被截断: {ex}", instance=inst)
                    continue
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if line.startswith(EVENT_PREFIX):
                    try:
                        ev = json.loads(line[len(EVENT_PREFIX) :])
                        await self._handle_plugin_event(plugin, inst, ev)
                    except Exception as ex:
                        self._append_log(plugin, "WARN", f"解析插件事件失败: {ex}", instance=inst)
                else:
                    self._append_log(plugin, "INFO", line, instance=inst)
        finally:
            await proc.wait()
            eff_stderr_task = stderr_task if stderr_task is not None else (
                inst.stderr_task if inst.process is proc else None
            )
            if eff_stderr_task is not None and not eff_stderr_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(eff_stderr_task), timeout=2.0)
                except Exception:
                    pass
            pending_rpc = getattr(self, "_pending_rpc", None)
            if isinstance(pending_rpc, dict):
                for key, (piid, fut) in list(pending_rpc.items()):
                    if key[0] == plugin.id and piid == inst.instance_id:
                        pending_rpc.pop(key, None)
                        if not fut.done():
                            fut.set_result(
                                {
                                    "ok": False,
                                    "status_code": -1,
                                    "message": "crawler_exited",
                                    "error": "crawler_exited",
                                }
                            )
            need_library_notify = False
            lock = self._get_instance_lock(plugin.id, inst.instance_id)
            async with lock:
                if inst.process is proc:
                    inst.process = None
                    inst.status["state"] = "stopped"
                    inst.status["single_creator"] = None
                    inst.status["verification"] = None
                    if inst.instance_id == DEFAULT_INSTANCE_ID:
                        self._handle_default_slot_exit_queue(plugin, inst, proc.returncode)
                    slot_desc = f" [槽位={inst.instance_id}]" if inst.instance_id != DEFAULT_INSTANCE_ID else ""
                    self._append_log(
                        plugin,
                        "INFO",
                        f"{plugin.name} 任务已结束{slot_desc} (退出码 {proc.returncode})",
                        instance=inst,
                    )
                    if not inst.instance_id.startswith("__"):
                        self._emit_ws("plugin_status", plugin.id, inst.status, instance_id=inst.instance_id)
                        if inst.instance_id != DEFAULT_INSTANCE_ID:
                            self._sync_multi_instance_status(plugin)
                        need_library_notify = True
            if need_library_notify:
                await self._notify_library_updated(plugin.id, immediate=True, include_summary=True)

    async def _read_stderr_loop(
        self,
        plugin: ManagedPlugin,
        inst: PluginInstance,
        proc: asyncio.subprocess.Process,
    ) -> None:
        assert proc.stderr is not None
        while True:
            raw_line = await proc.stderr.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if line:
                self._record_auth_error_signal(inst, message=line)
                self._append_log(plugin, "ERROR", line, instance=inst)

    async def _handle_plugin_event(
        self,
        plugin: ManagedPlugin,
        inst: PluginInstance,
        ev: dict[str, Any],
    ) -> None:
        etype = str(ev.get("type") or "")
        data = ev.get("data") or {}
        iid = inst.instance_id

        if etype == "log":
            lvl = str(data.get("level") or "INFO")
            msg = str(data.get("message") or "")
            if lvl.upper() in ("ERROR", "WARN", "WARNING"):
                self._record_auth_error_signal(inst, message=msg)
            self._append_log(
                plugin,
                lvl,
                msg,
                ts=data.get("time"),
                instance=inst,
            )
            return

        if etype == "auth_error":
            err_msg = str(data.get("message") or data.get("reason") or "认证或浏览器连接异常")
            self._record_auth_error_signal(inst, message=err_msg, explicit=True)
            self._append_log(plugin, "ERROR", err_msg, instance=inst)
            return

        if etype == "verification_required":
            raw_url = str(data.get("url") or "").strip()
            parsed = urlparse(raw_url)
            url = raw_url if parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc) else ""
            msg = str(data.get("message") or "").strip()
            reason = str(data.get("reason") or "").strip()
            inst.status["verification"] = {
                "required": True,
                "url": url,
                "message": msg,
                "reason": reason,
                "supports_cookie_sync": bool(
                    data.get(
                        "supports_cookie_sync",
                        plugin.manifest.get("supports_cookie_sync", False),
                    )
                ),
            }
            inst.status["state"] = "running"
            warn_detail = msg or reason or "插件触发人工验证，已暂停等待处理"
            self._append_log(plugin, "WARN", f"需要人工验证: {warn_detail}", instance=inst)
            self._emit_ws("plugin_status", plugin.id, inst.status, instance_id=iid)
            return

        if etype == "status":
            keep_w = inst.status.get("db_works_saved", 0)
            keep_t = inst.status.get("db_tags_saved", 0)
            keep_sc = inst.status.get("single_creator")
            keep_active = inst.status.get("active_task")
            keep_queue = inst.status.get("queue")
            keep_qsize = inst.status.get("queue_size", 0)
            keep_readiness = inst.status.get("readiness")
            prev_verification = inst.status.get("verification")
            inst.status.update(data)
            inst.status["db_works_saved"] = keep_w
            inst.status["db_tags_saved"] = keep_t
            inst.status["active_task"] = keep_active
            inst.status["queue"] = keep_queue if isinstance(keep_queue, list) else []
            inst.status["queue_size"] = keep_qsize
            inst.status["readiness"] = keep_readiness
            if "verification" not in data:
                inst.status["verification"] = prev_verification
            if inst.status.get("state") != "stopped":
                inst.status["single_creator"] = keep_sc
            if iid.startswith("__"):
                return
            if iid != DEFAULT_INSTANCE_ID:
                # 多会话插件（如 hunter）同步聚合各会话流量与进度至默认状态视图，便于「底层代码」实时监控
                self._sync_multi_instance_status(plugin, latest_data=data)
            else:
                self._emit_ws("plugin_status", plugin.id, inst.status, instance_id=iid)
            return

        if etype == "creator_profile":
            cid = await asyncio.to_thread(self.db.upsert_creator_profile, data)
            ava_url = str(data.get("avatar_url") or "")
            handle = str(data.get("handle") or "")
            if ava_url and handle:
                asyncio.create_task(self._cache_avatar_bg(plugin.source, handle, ava_url, cid))
            self._mark_library_changed()
            self._emit_ws("creator_updated", plugin.id, {"creator_id": cid, "handle": handle}, instance_id=iid)
            return

        if etype == "works_batch":
            items = data.get("items") or []
            if items:
                t0 = time.perf_counter()
                res = await asyncio.to_thread(self.db.upsert_crawled_works_batch, items)
                ms = (time.perf_counter() - t0) * 1000
                inst.status["db_works_saved"] = inst.status.get("db_works_saved", 0) + res["works"]
                tag_count_in_batch = sum(len(it.get("tags") or []) for it in items)
                inst.status["db_tags_saved"] = inst.status.get("db_tags_saved", 0) + tag_count_in_batch
                work_noun = plugin.capabilities.work_noun
                self._append_log(
                    plugin,
                    "DB",
                    f"SQLite 已无损保存 {res['works']} 条完整{work_noun}、外链与 {tag_count_in_batch} 个 #标签 (耗时 {ms:.1f}ms)",
                    instance=inst,
                )
                self._emit_ws("plugin_status", plugin.id, inst.status, instance_id=iid)
                if res["works"] > 0 and not iid.startswith("__"):
                    await self._notify_library_updated(plugin.id, immediate=False)
                    ext_ids = [
                        str(it.get("work_id") or "").strip()
                        for it in items
                        if isinstance(it, dict) and str(it.get("work_id") or "").strip()
                    ]
                    self._notify_works_ingested(
                        plugin.source,
                        external_work_ids=ext_ids or None,
                    )
            return

        if etype == "tag_translations":
            entries = data.get("entries") or {}
            if isinstance(entries, dict) and entries:
                tdict = default_tag_dict()
                added = await asyncio.to_thread(tdict.merge_pixiv_translations, entries)
                if added > 0:
                    stats = tdict.get_stats()
                    self._append_log(
                        plugin,
                        "DB",
                        f"多语言标签词典已新增/更新 {added} 条映射 (累计 {stats['count']} 条)",
                        instance=inst,
                    )
            return

        if etype == "file_saved":
            updated = await asyncio.to_thread(
                self._update_saved_file_probe,
                data,
                default_source=plugin.source,
            )
            if updated and not iid.startswith("__"):
                await self._notify_library_updated(plugin.id, immediate=False)
                raw_wid = str(data.get("work_id") or "").strip()
                rel_p = str(data.get("rel_path") or "").strip() or None
                self._notify_works_ingested(
                    plugin.source,
                    external_work_ids=[raw_wid] if raw_wid else None,
                    rel_path=rel_p,
                )
            return

        if etype == "cookies_synced":
            status_text = str(data.get("status_text") or "").strip()
            cookie_count = int(data.get("cookie_count") or 0)
            summary = (
                f"爬取任务顺便更新 Cookies：{status_text}"
                if status_text
                else "爬取任务顺便更新 Cookies 完成"
            )
            if cookie_count > 0:
                summary = f"{summary} (共 {cookie_count} 项)"
            self._append_log(plugin, "SAVE", summary, instance=inst)
            serialize_fn = getattr(self, "serialize_plugin", None)
            serialized = (
                serialize_fn(plugin, probe_env=False)
                if callable(serialize_fn)
                else plugin.serialize(probe_env=False)
            )
            self._emit_ws("plugin_updated", plugin.id, serialized, instance_id=iid)
            return

        if etype == "collects_synced":
            count = int(data.get("count") or 0)
            status_text = str(data.get("status_text") or "").strip() or f"已同步 {count} 个收藏夹分组"
            self._append_log(plugin, "SAVE", status_text, instance=inst)
            serialize_fn = getattr(self, "serialize_plugin", None)
            serialized = (
                serialize_fn(plugin, probe_env=False)
                if callable(serialize_fn)
                else plugin.serialize(probe_env=False)
            )
            self._emit_ws("plugin_updated", plugin.id, serialized, instance_id=iid)
            return

        if etype == "config_updated":
            summary = str(data.get("message") or data.get("status_text") or "").strip()
            if summary:
                self._append_log(plugin, "SAVE", summary, instance=inst)
            serialize_fn = getattr(self, "serialize_plugin", None)
            serialized = (
                serialize_fn(plugin, probe_env=False)
                if callable(serialize_fn)
                else plugin.serialize(probe_env=False)
            )
            self._emit_ws("plugin_updated", plugin.id, serialized, instance_id=iid)
            return

        if etype == "works_relocated":
            await self._handle_works_relocated(plugin, inst, data)
            return

        req_id = str(data.get("req_id") or "").strip() if isinstance(data, dict) else ""
        if req_id:
            pending_rpc = getattr(self, "_pending_rpc", None)
            if isinstance(pending_rpc, dict):
                entry = pending_rpc.pop((plugin.id, etype, req_id), None)
                if entry is not None:
                    _piid, fut = entry
                    if not fut.done():
                        fut.set_result(dict(data))
                    return

        # 透传至已注册的自定义事件处理器
        handlers = self._custom_event_handlers.get(etype) or []
        for fn in list(handlers):
            try:
                ret = fn(plugin, inst, data)
                if inspect.isawaitable(ret):
                    await ret
            except Exception as ex:
                self._append_log(plugin, "WARN", f"自定义事件 {etype} 处理异常: {ex}", instance=inst)

    async def _cache_avatar_bg(self, source: str, handle: str, avatar_url: str, creator_id: int) -> None:
        try:
            cached = await self.thumbs.ensure_creator_avatar(source, handle, avatar_url=avatar_url)
            if cached:
                await asyncio.to_thread(
                    self.db.upsert_creator_profile,
                    {
                        "source": source,
                        "handle": handle,
                        "avatar_rel_path": os.path.basename(cached),
                    },
                )
        except Exception:
            pass

    def _update_saved_file_probe(self, data: dict[str, Any], *, default_source: str = "") -> bool:
        source = str(data.get("source") or default_source).strip().lower()
        if not source:
            raise ValueError("file_saved event requires non-empty 'source'")
        target_db = self.db.get_db(source) if isinstance(self.db, MultiSourceDatabaseHub) else self.db
        lib_root = str(data.get("library_root") or "") or target_db.get_library_root()
        rel_path = str(data.get("rel_path") or "")
        if not lib_root or not rel_path:
            return False
        full_path = os.path.join(lib_root, rel_path.replace("/", os.sep))
        if not os.path.isfile(full_path):
            return False
        fsize = int(data.get("file_size") or os.path.getsize(full_path))
        pr = probe_media_file(full_path, file_size=fsize)
        touched_wids: set[int] = set()
        with target_db._write_lock:
            conn = target_db._get_conn()
            rows = conn.execute(
                "SELECT id, work_id FROM media_files WHERE rel_path = ?",
                (rel_path,),
            ).fetchall()
            for r in rows:
                wid = int(r["work_id"])
                touched_wids.add(wid)
                conn.execute(
                    """
                    UPDATE media_files
                    SET file_size = ?,
                        width = CASE WHEN width <= 0 OR width = 1000 THEN ? ELSE width END,
                        height = CASE WHEN height <= 0 OR height = 1000 THEN ? ELSE height END,
                        duration_ms = CASE WHEN duration_ms <= 0 THEN ? ELSE duration_ms END,
                        bitrate = CASE WHEN bitrate <= 0 THEN ? ELSE bitrate END
                    WHERE id = ?
                    """,
                    (fsize, pr.width, pr.height, pr.duration_ms, pr.bitrate, int(r["id"])),
                )
                target_db._refresh_work_cover_and_counts(conn, wid)
            creator_handle = str(data.get("creator_handle") or "")
            if creator_handle:
                crow = conn.execute(
                    "SELECT id FROM creators WHERE source = ? AND handle = ?",
                    (source, creator_handle),
                ).fetchone()
                if crow:
                    target_db._refresh_creator_stats(conn, int(crow["id"]))
            conn.commit()
        for wid in touched_wids:
            target_db._invalidate_media_path_cache(wid)
        return bool(touched_wids)

    async def _handle_works_relocated(
        self,
        plugin: ManagedPlugin,
        inst: PluginInstance,
        data: dict[str, Any],
    ) -> None:
        source = str(data.get("source") or plugin.source).strip().lower()
        if not source:
            return
        raw_work_ids = data.get("work_ids") or []
        work_ids: list[int] = []
        for item in raw_work_ids:
            try:
                wid = int(item)
                if wid > 0:
                    work_ids.append(wid)
            except (TypeError, ValueError):
                continue
        raw_from = data.get("from_creator_ids") or []
        from_creator_ids = sorted({int(x) for x in raw_from if str(x).isdigit() and int(x) > 0})
        raw_to = data.get("to_creator_ids") or []
        to_creator_ids = sorted({int(x) for x in raw_to if str(x).isdigit() and int(x) > 0})
        to_creator_id = data.get("to_creator_id")
        if to_creator_id is None and len(to_creator_ids) == 1:
            to_creator_id = to_creator_ids[0]
        invalidate_all = bool(data.get("invalidate_all")) or not work_ids
        moved_count = int(data.get("moved_count") or len(work_ids) or 0)

        try:
            target_db = self.db.get_db(source) if isinstance(self.db, MultiSourceDatabaseHub) else self.db
            if invalidate_all:
                target_db._invalidate_media_path_cache(None)
            else:
                for wid in work_ids:
                    target_db._invalidate_media_path_cache(wid)
        except Exception:
            pass

        self._mark_library_changed()
        iid = inst.instance_id
        if not iid.startswith("__"):
            self._emit_ws(
                "work_moved",
                plugin.id,
                {
                    "source": source,
                    "work_ids": work_ids,
                    "from_creator_ids": from_creator_ids,
                    "to_creator_id": to_creator_id,
                    "to_creator_ids": to_creator_ids,
                    "moved_count": moved_count,
                    "remote_sync": True,
                },
                instance_id=iid,
            )
            await self._notify_library_updated(plugin.id, immediate=False)
