"""Cats 动态插件调度管理器 (`PluginManager`)：发现、事件注册与编排入口。"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import os
import time
from typing import Any, Awaitable, Callable

from ..db import MediaDatabase, MultiSourceDatabaseHub
from ..thumbs import ThumbnailService
from .cookie_ops import _PluginCookieOpsMixin
from .event_processor import _PluginEventMixin
from .helpers import (
    DEFAULT_INSTANCE_ID,
    _get_nested,
    normalize_chrome_probe_key,
    plugin_requires_debug_browser,
    probe_chrome_port_passive,
    resolve_plugin_chrome_target,
)
from .lifecycle import _PluginLifecycleMixin
from .models import ManagedPlugin, PluginInstance
from .queue_ops import _PluginQueueOpsMixin

PluginEventHandler = Callable[
    [ManagedPlugin, PluginInstance, dict[str, Any]],
    Awaitable[None] | None,
]


class PluginManager(_PluginQueueOpsMixin, _PluginLifecycleMixin, _PluginCookieOpsMixin, _PluginEventMixin):
    """动态扫描 plugins/* 并统一调度各站点爬虫子进程与 SQLite 无损入库。"""

    def __init__(
        self,
        plugins_root: str,
        db: MediaDatabase | MultiSourceDatabaseHub,
        thumbs: ThumbnailService,
        broadcast_cb: Callable[[dict[str, Any]], None] | None = None,
        extra_env_provider: Callable[[], dict[str, str]] | None = None,
        on_library_changed: Callable[[], None] | None = None,
        cdp_status_provider: Callable[[], Any] | None = None,
        cdp_connector: Callable[..., Awaitable[Any]] | None = None,
    ):
        self.plugins_root = os.path.abspath(plugins_root)
        self.db = db
        self.thumbs = thumbs
        self.broadcast_cb = broadcast_cb
        self.extra_env_provider = extra_env_provider
        self.on_library_changed = on_library_changed
        self.cdp_status_provider = cdp_status_provider
        self.cdp_connector = cdp_connector
        self._browser_connect_wake_events: set[asyncio.Event] = set()
        self._browser_connect_open_timeout_sec: float = 60.0
        self._browser_connect_retry_sec: float = 3.0
        self.plugins: dict[str, ManagedPlugin] = {}
        self._custom_event_handlers: dict[str, list[PluginEventHandler]] = {}
        self._cookie_sync_locks: dict[str, asyncio.Lock] = {}
        self._queue_locks: dict[str, asyncio.Lock] = {}
        self._pending_rpc: dict[tuple[str, str, str], tuple[str, asyncio.Future[dict[str, Any]]]] = {}
        self._last_library_emit_ts: dict[str, float] = {}
        self._library_emit_tasks: dict[str, asyncio.Task[None]] = {}
        self._startup_inc_pending: dict[str, dict[str, Any]] = {}
        self._startup_inc_wake_event: asyncio.Event = asyncio.Event()
        self._startup_inc_watcher_task: asyncio.Task[None] | None = None
        self._startup_inc_stagger_sec: float = 2.0
        self._startup_inc_poll_interval_sec: float = 6.0
        self._startup_inc_stop_event: Any = None
        self._startup_inc_today_provider: Callable[[], str] | None = None
        self.discover_plugins(serialize=False)

    def register_event_handler(self, event_type: str, handler: PluginEventHandler) -> None:
        """注册自定义 `@@EVENT@@` 事件处理器（如 hunt_mascot_state / hunt_candidate_added）。"""
        key = str(event_type or "").strip()
        if not key:
            return
        handlers = self._custom_event_handlers.setdefault(key, [])
        if handler not in handlers:
            handlers.append(handler)

    def discover_plugins(self, serialize: bool = True) -> list[dict[str, Any]]:
        os.makedirs(self.plugins_root, exist_ok=True)
        discovered: dict[str, ManagedPlugin] = {}
        with os.scandir(self.plugins_root) as entries:
            for entry in entries:
                if not entry.is_dir(follow_symlinks=False) or entry.name.startswith("."):
                    continue
                mpath = os.path.join(entry.path, "manifest.json")
                if not os.path.isfile(mpath):
                    continue
                try:
                    with open(mpath, "r", encoding="utf-8") as f:
                        manifest = json.load(f)
                    pid = str(manifest.get("id") or entry.name)
                    if pid in self.plugins:
                        self.plugins[pid].refresh_manifest(manifest)
                        discovered[pid] = self.plugins[pid]
                    else:
                        discovered[pid] = ManagedPlugin(entry.path, manifest)
                    if isinstance(self.db, MultiSourceDatabaseHub):
                        self.db.register_db(
                            discovered[pid].source,
                            discovered[pid].db_path,
                            library_root=discovered[pid].get_library_path(),
                            capabilities=discovered[pid].capabilities,
                        )
                except Exception:
                    continue
        ordered_keys = sorted(
            discovered.keys(),
            key=lambda pid: (discovered[pid].capabilities.sort_order, pid),
        )
        self.plugins = {pid: discovered[pid] for pid in ordered_keys}
        if not serialize:
            return []
        return [self.serialize_plugin(p) for p in self.plugins.values()]

    def list_plugins(self, *, probe_env: bool = True) -> list[dict[str, Any]]:
        return [self.serialize_plugin(p, probe_env=probe_env) for p in self.plugins.values()]

    def get_plugin(self, plugin_id: str) -> ManagedPlugin:
        p = self.plugins.get(plugin_id)
        if p is None:
            raise KeyError(f"未找到爬虫插件: {plugin_id}")
        return p

    def _emit_ws(
        self,
        msg_type: str,
        plugin_id: str,
        payload: Any,
        *,
        instance_id: str | None = None,
    ) -> None:
        if self.broadcast_cb is None:
            return
        msg: dict[str, Any] = {"type": msg_type, "plugin_id": plugin_id, "data": payload}
        if instance_id and instance_id != DEFAULT_INSTANCE_ID:
            msg["instance_id"] = instance_id
        try:
            self.broadcast_cb(msg)
        except Exception:
            pass

    def _append_log(
        self,
        plugin: ManagedPlugin,
        level: str,
        message: str,
        ts: str | None = None,
        *,
        instance: PluginInstance | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "time": ts or datetime.now().strftime("%H:%M:%S"),
            "level": level,
            "message": message,
        }
        iid = instance.instance_id if instance is not None else DEFAULT_INSTANCE_ID
        if iid != DEFAULT_INSTANCE_ID:
            entry["instance_id"] = iid
            if instance is not None:
                instance.logs.append(entry)
        # 统一写入插件默认日志流，便于「底层代码」终端查看全部子进程日志
        plugin.logs.append(entry)
        self._emit_ws("plugin_log", plugin.id, entry, instance_id=iid)

    # ---------------- 每日首次启动增量：调试浏览器等待 watcher ----------------
    def _resolve_startup_today(self) -> str:
        provider = self._startup_inc_today_provider
        return str(provider()).strip() if provider is not None else datetime.now().date().isoformat()

    def _wake_startup_incremental_watcher(self) -> None:
        if self._startup_inc_pending and self._startup_inc_wake_event is not None:
            self._startup_inc_wake_event.set()

    def _wake_browser_connect_waiters(self) -> None:
        for ev in list(self._browser_connect_wake_events):
            ev.set()

    def _clear_startup_incremental_waiter(self, plugin_id: str) -> None:
        self._startup_inc_pending.pop(plugin_id, None)

    async def _stop_startup_incremental_watcher(self) -> None:
        self._startup_inc_pending.clear()
        task = self._startup_inc_watcher_task
        self._startup_inc_watcher_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    def _ensure_startup_incremental_watcher(self, *, initial_wait: bool = False) -> None:
        task = self._startup_inc_watcher_task
        if task is not None and not task.done():
            return
        self._startup_inc_watcher_task = asyncio.create_task(
            self._run_startup_incremental_watcher(initial_wait=initial_wait)
        )

    def _enqueue_startup_incremental_waiter(
        self,
        plugin: ManagedPlugin,
        addr: str,
        user_dir: str,
        inst: PluginInstance,
    ) -> None:
        existing = self._startup_inc_pending.get(plugin.id)
        if existing is not None:
            existing["addr"] = addr
            existing["user_data_dir"] = user_dir
            return
        self._startup_inc_pending[plugin.id] = {
            "enqueued_at": time.monotonic(),
            "addr": addr,
            "user_data_dir": user_dir,
        }
        self._append_log(
            plugin,
            "INFO",
            f"已开启「每天第一次打开时运行增量模式」，但调试浏览器（{addr}）尚未启动，正在后台安静等待浏览器就绪后自动运行。",
            instance=inst,
        )

    async def _probe_startup_targets_dedup(
        self,
        targets: dict[tuple[str, str], tuple[str, str]],
        stop_event: Any,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        results: dict[tuple[str, str], dict[str, Any]] = {}
        for key, (addr, user_dir) in targets.items():
            if stop_event is not None and stop_event.is_set():
                return results
            env_res = await asyncio.to_thread(probe_chrome_port_passive, addr, user_dir)
            if stop_event is not None and stop_event.is_set():
                return results
            results[key] = env_res
        return results

    async def _run_startup_incremental_watcher(self, *, initial_wait: bool = False) -> None:
        try:
            first_iter = True
            while self._startup_inc_pending:
                stop_ev = self._startup_inc_stop_event
                if stop_ev is not None and stop_ev.is_set():
                    self._startup_inc_pending.clear()
                    return

                if first_iter and initial_wait:
                    first_iter = False
                    await self._wait_startup_incremental_tick()
                    continue
                first_iter = False

                self._startup_inc_wake_event.clear()
                today_str = self._resolve_startup_today()
                ready_to_start: list[tuple[ManagedPlugin, str]] = []
                probe_targets: dict[tuple[str, str], tuple[str, str]] = {}
                browser_candidates: list[tuple[ManagedPlugin, tuple[str, str]]] = []

                for pid in list(self._startup_inc_pending.keys()):
                    plugin = self.plugins.get(pid)
                    if plugin is None or not plugin.supports_mode("update"):
                        self._startup_inc_pending.pop(pid, None)
                        continue
                    cfg = plugin.load_config(resolve_global=True)
                    if not bool(_get_nested(cfg, "crawler.auto_run_update_on_startup", False)):
                        self._startup_inc_pending.pop(pid, None)
                        continue
                    inst = plugin.get_instance(DEFAULT_INSTANCE_ID, create=True)
                    if inst.is_running():
                        self._startup_inc_pending.pop(pid, None)
                        continue
                    if self._read_startup_incremental_last_date(plugin, inst=inst) == today_str:
                        self._startup_inc_pending.pop(pid, None)
                        continue
                    if not plugin_requires_debug_browser(plugin, cfg):
                        ready_to_start.append((plugin, "config_changed"))
                        continue
                    addr, user_dir = resolve_plugin_chrome_target(plugin, cfg)
                    waiter = self._startup_inc_pending.get(pid)
                    if waiter is not None:
                        waiter["addr"] = addr
                        waiter["user_data_dir"] = user_dir
                    if self._is_cdp_connected(addr, user_dir):
                        plugin._last_env = {"ready": True, "addr": addr, "mode": "cdp_hub", "browser": "Chrome"}
                        ready_to_start.append((plugin, "cdp"))
                        continue
                    key = normalize_chrome_probe_key(addr, user_dir)
                    probe_targets.setdefault(key, (addr, user_dir))
                    browser_candidates.append((plugin, key))

                if probe_targets:
                    probe_results = await self._probe_startup_targets_dedup(probe_targets, stop_ev)
                    if stop_ev is not None and stop_ev.is_set():
                        self._startup_inc_pending.clear()
                        return
                    for plugin, key in browser_candidates:
                        if plugin.id not in self._startup_inc_pending:
                            continue
                        env_res = probe_results.get(key)
                        if isinstance(env_res, dict) and env_res.get("ready"):
                            plugin._last_env = env_res
                            ready_to_start.append((plugin, "probe"))

                started_in_round = False
                for plugin, trigger_src in ready_to_start:
                    if stop_ev is not None and stop_ev.is_set():
                        self._startup_inc_pending.clear()
                        return
                    if plugin.id not in self._startup_inc_pending:
                        continue
                    stagger = max(0.0, float(self._startup_inc_stagger_sec))
                    if started_in_round and stagger > 0:
                        await asyncio.sleep(stagger)
                        if stop_ev is not None and stop_ev.is_set():
                            self._startup_inc_pending.clear()
                            return
                        if plugin.id not in self._startup_inc_pending:
                            continue
                    cfg_now = plugin.load_config(resolve_global=True)
                    if not bool(_get_nested(cfg_now, "crawler.auto_run_update_on_startup", False)):
                        self._startup_inc_pending.pop(plugin.id, None)
                        continue
                    inst = plugin.get_instance(DEFAULT_INSTANCE_ID, create=True)
                    if inst.is_running():
                        self._startup_inc_pending.pop(plugin.id, None)
                        continue
                    cur_today = self._resolve_startup_today()
                    if self._read_startup_incremental_last_date(plugin, inst=inst) == cur_today:
                        self._startup_inc_pending.pop(plugin.id, None)
                        continue
                    reason = (
                        "配置已切换为无需调试浏览器"
                        if trigger_src == "config_changed"
                        else "检测到调试浏览器已就绪"
                    )
                    self._startup_inc_pending.pop(plugin.id, None)
                    try:
                        self._append_log(
                            plugin,
                            "INFO",
                            f"{reason}，正在自动触发今日（{cur_today}）增量任务...",
                            instance=inst,
                        )
                        res = await self.start_plugin(plugin.id, mode="update", persist_mode=False)
                        if isinstance(res, dict) and res.get("already_running"):
                            continue
                        self._write_startup_incremental_last_date(plugin, cur_today, inst=inst)
                        started_in_round = True
                    except asyncio.CancelledError:
                        raise
                    except Exception as ex:
                        self._append_log(
                            plugin,
                            "WARN",
                            f"等待浏览器后自动运行增量模式失败: {ex}",
                            instance=inst,
                        )

                if not self._startup_inc_pending:
                    return
                await self._wait_startup_incremental_tick()
        except asyncio.CancelledError:
            raise
        finally:
            if self._startup_inc_watcher_task is asyncio.current_task():
                self._startup_inc_watcher_task = None

    async def _wait_startup_incremental_tick(self) -> None:
        poll_sec = max(0.05, float(self._startup_inc_poll_interval_sec))
        try:
            await asyncio.wait_for(self._startup_inc_wake_event.wait(), timeout=poll_sec)
        except asyncio.TimeoutError:
            pass

    async def _schedule_startup_incremental_plugins(
        self,
        *,
        stagger_sec: float = 2.0,
        stop_event: Any = None,
        today_provider: Callable[[], str] | None = None,
    ) -> list[str]:
        self._startup_inc_stagger_sec = max(0.0, float(stagger_sec))
        self._startup_inc_stop_event = stop_event
        self._startup_inc_today_provider = today_provider
        today_str = self._resolve_startup_today()
        watcher_running = self._startup_inc_watcher_task is not None and not self._startup_inc_watcher_task.done()
        if not watcher_running:
            self._startup_inc_wake_event.clear()

        started: list[str] = []
        probe_cache: dict[tuple[str, str], dict[str, Any]] = {}
        for plugin in list(self.plugins.values()):
            if stop_event is not None and stop_event.is_set():
                break
            if not plugin.supports_mode("update"):
                continue
            cfg = plugin.load_config(resolve_global=True)
            if not bool(_get_nested(cfg, "crawler.auto_run_update_on_startup", False)):
                self._startup_inc_pending.pop(plugin.id, None)
                continue
            inst = plugin.get_instance(DEFAULT_INSTANCE_ID, create=True)
            if inst.is_running():
                self._startup_inc_pending.pop(plugin.id, None)
                continue
            last_date = self._read_startup_incremental_last_date(plugin, inst=inst)
            if last_date == today_str:
                self._startup_inc_pending.pop(plugin.id, None)
                self._append_log(
                    plugin,
                    "INFO",
                    f"今日（{today_str}）已自动触发过增量模式，跳过本次启动自动运行。",
                    instance=inst,
                )
                continue

            if plugin_requires_debug_browser(plugin, cfg):
                addr, user_dir = resolve_plugin_chrome_target(plugin, cfg)
                if not self._is_cdp_connected(addr, user_dir):
                    key = normalize_chrome_probe_key(addr, user_dir)
                    env_res = probe_cache.get(key)
                    if env_res is None:
                        env_res = await asyncio.to_thread(probe_chrome_port_passive, addr, user_dir)
                        if stop_event is not None and stop_event.is_set():
                            break
                        probe_cache[key] = env_res
                    if not (isinstance(env_res, dict) and env_res.get("ready")):
                        self._enqueue_startup_incremental_waiter(plugin, addr, user_dir, inst)
                        continue
                    plugin._last_env = env_res
                else:
                    plugin._last_env = {"ready": True, "addr": addr, "mode": "cdp_hub", "browser": "Chrome"}

            if started and stagger_sec > 0:
                await asyncio.sleep(stagger_sec)
                if stop_event is not None and stop_event.is_set():
                    break
                if inst.is_running():
                    self._startup_inc_pending.pop(plugin.id, None)
                    continue
            cur_today = self._resolve_startup_today()
            if self._read_startup_incremental_last_date(plugin, inst=inst) == cur_today:
                self._startup_inc_pending.pop(plugin.id, None)
                continue
            try:
                self._append_log(
                    plugin,
                    "INFO",
                    "已开启「每天第一次打开时运行增量模式」，正在自动触发今日增量任务...",
                    instance=inst,
                )
                self._startup_inc_pending.pop(plugin.id, None)
                res = await self.start_plugin(plugin.id, mode="update", persist_mode=False)
                if isinstance(res, dict) and res.get("already_running"):
                    continue
                self._write_startup_incremental_last_date(plugin, cur_today, inst=inst)
                started.append(plugin.id)
            except Exception as ex:
                self._append_log(
                    plugin,
                    "WARN",
                    f"每天第一次打开自动运行增量模式失败: {ex}",
                    instance=inst,
                )

        if self._startup_inc_pending and not (stop_event is not None and stop_event.is_set()):
            self._ensure_startup_incremental_watcher(initial_wait=True)
        return started
