"""插件单目标串行去重队列、就绪判定与异常熔断调度 (core/plugin_manager/queue_ops.py)。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
import time
from typing import Any
import uuid

from .helpers import (
    DEFAULT_INSTANCE_ID,
    _call_hook_flexible,
    _get_nested,
    call_cdp_status_provider,
    plugin_requires_debug_browser,
    resolve_plugin_chrome_target,
)
from .models import ManagedPlugin, PluginInstance
from .queue_folder_ops import remove_folder_tasks_from_plugin

_FULL_CRAWL_DEDUP_KEY = "__full__"

# 仅匹配明确表示站点认证失效或浏览器 CDP 断连的日志/stderr 关键词，绝不包含敏感字段
_AUTH_OR_BROWSER_FATAL_PATTERNS = (
    re.compile(r"(?:cookie|cookies|登录|凭据|会话|session).{0,12}(?:失效|无效|过期|未登录|为空|未配置|缺失|失败)", re.I),
    re.compile(r"(?:未登录|请先同步\s*cookies|请先登录|认证失败|鉴权失败|登录态已失效|需要登录\s*X\s*账号|账号登录失败)", re.I),
    re.compile(
        r"(?:无法连接\s*chrome|cdp\s*(?:websocket\s*)?(?:连接失败|连接中断|已断开|已关闭|不可用|超时)"
        r"|chrome\s*调试端口.{0,8}(?:未开启|不可达|连接失败)|browser\s+has\s+been\s+closed)",
        re.I,
    ),
    re.compile(r"(?:http|状态码)\s*(?:401|403).{0,24}(?:登录|未登录|鉴权|认证|cookie|cookies|失效)", re.I),
)


@dataclass
class CrawlTask:
    """插件默认槽位的单个爬取任务（支持单目标与全量任务统一表达）。"""

    task_id: str
    plugin_id: str
    is_single: bool
    mode: str
    cli_token: str | None
    dedup_key: str
    display_label: str
    target_kind: str
    trigger: str
    enqueued_at: float
    started_at: float | None = None
    max_pages: int | None = None
    creator_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "plugin_id": self.plugin_id,
            "is_single": self.is_single,
            "mode": self.mode,
            "cli_token": self.cli_token,
            "dedup_key": self.dedup_key,
            "display_label": self.display_label,
            "target_kind": self.target_kind,
            "trigger": self.trigger,
            "enqueued_at": self.enqueued_at,
            "started_at": self.started_at,
            "max_pages": self.max_pages,
            "creator_id": self.creator_id,
        }


def is_auth_or_browser_fatal_message(message: str) -> bool:
    """判断日志或报错文本是否指向认证失效/浏览器断连（用于队列熔断）。"""
    text = str(message or "").strip()
    if not text:
        return False
    return any(pat.search(text) for pat in _AUTH_OR_BROWSER_FATAL_PATTERNS)


class _PluginQueueOpsMixin:
    def _get_queue_lock(self, plugin_id: str) -> asyncio.Lock:
        locks: dict[str, asyncio.Lock] = getattr(self, "_queue_locks", None)
        if locks is None:
            locks = {}
            self._queue_locks = locks
        lock = locks.get(plugin_id)
        if lock is None:
            lock = asyncio.Lock()
            locks[plugin_id] = lock
        return lock

    def _get_instance_lock(self, plugin_id: str, instance_id: str) -> asyncio.Lock:
        iid = str(instance_id or DEFAULT_INSTANCE_ID).strip() or DEFAULT_INSTANCE_ID
        if iid == DEFAULT_INSTANCE_ID:
            return self._get_queue_lock(plugin_id)
        locks: dict[tuple[str, str], asyncio.Lock] = getattr(self, "_instance_locks", None)
        if locks is None:
            locks = {}
            self._instance_locks = locks
        key = (plugin_id, iid)
        lock = locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            locks[key] = lock
        return lock

    def _is_cdp_connected(self, addr: str = "", user_data_dir: str = "") -> bool:
        return call_cdp_status_provider(getattr(self, "cdp_status_provider", None), addr, user_data_dir)

    def evaluate_plugin_readiness(
        self,
        plugin: ManagedPlugin,
        *,
        target_kind: str = "",
        cfg: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """纯本地/内存零延迟判定插件是否具备立即开爬条件（零网络请求、零站点硬编码）。"""
        eff_cfg = cfg if isinstance(cfg, dict) else plugin.load_config()
        addr, user_dir = resolve_plugin_chrome_target(plugin, eff_cfg)
        cdp_connected = self._is_cdp_connected(addr, user_dir)
        last_env = dict(getattr(plugin, "_last_env", {}) or {})
        chrome_probed = bool(
            plugin.manifest.get("supports_browser_probe")
            and last_env.get("ready")
            and str(last_env.get("mode") or "") not in ("", "pending", "offline", "not_required")
        )

        hooks = plugin.get_hooks()
        hook_fn = hooks.get("inspect_crawl_readiness")
        if hook_fn is not None:
            try:
                res = _call_hook_flexible(
                    hook_fn,
                    eff_cfg,
                    cdp_connected=cdp_connected,
                    chrome_probed=chrome_probed,
                    target_kind=str(target_kind or ""),
                )
                if isinstance(res, dict):
                    return {
                        "ready": bool(res.get("ready")),
                        "auth_kind": str(res.get("auth_kind") or "none"),
                        "reason": str(res.get("reason") or ""),
                    }
            except Exception as exc:
                return {
                    "ready": False,
                    "auth_kind": "none",
                    "reason": f"就绪状态检测异常: {type(exc).__name__}",
                }

        # 通用 manifest 兜底（不依赖任何站点名）
        if plugin.manifest.get("supports_browser_probe"):
            if cdp_connected or chrome_probed:
                return {
                    "ready": True,
                    "auth_kind": "browser",
                    "reason": "已连接到调试浏览器" if cdp_connected else "检测到调试浏览器端口在线",
                }
        if plugin.manifest.get("supports_cookie_sync"):
            inspect_ck = hooks.get("inspect_cookies")
            cookie_str = str(_get_nested(eff_cfg, "auth.cookies", "") or "").strip()
            if inspect_ck is not None and cookie_str:
                try:
                    info = inspect_ck(cookie_str)
                    if isinstance(info, dict) and info.get("logged_in"):
                        return {
                            "ready": True,
                            "auth_kind": "cookies",
                            "reason": "已配置本地 Cookies",
                        }
                except Exception:
                    pass
            elif cookie_str:
                return {
                    "ready": True,
                    "auth_kind": "cookies",
                    "reason": "已配置本地 Cookies",
                }

        if plugin.manifest.get("supports_browser_probe") and plugin.manifest.get("supports_cookie_sync"):
            reason = "请先同步 Cookies 或连接调试浏览器"
        elif plugin.manifest.get("supports_browser_probe"):
            reason = "请先启动并连接调试浏览器"
        elif plugin.manifest.get("supports_cookie_sync"):
            reason = "请先配置或同步站点 Cookies"
        else:
            reason = "当前未满足自动爬取就绪条件"
        return {"ready": False, "auth_kind": "none", "reason": reason}

    def sync_instance_queue_status(
        self,
        plugin: ManagedPlugin,
        inst: PluginInstance | None = None,
        *,
        refresh_readiness: bool = True,
    ) -> dict[str, Any]:
        """同步队列/活动任务/就绪态快照至 PluginInstance.status。"""
        target_inst = inst or plugin.get_instance(DEFAULT_INSTANCE_ID, create=True)
        if target_inst.instance_id != DEFAULT_INSTANCE_ID:
            return target_inst.status
        active_task = getattr(target_inst, "active_task", None)
        task_queue: list[CrawlTask] = getattr(target_inst, "task_queue", [])
        target_inst.status["active_task"] = active_task.to_dict() if active_task is not None else None
        target_inst.status["queue"] = [t.to_dict() for t in task_queue]
        target_inst.status["queue_size"] = len(task_queue)
        if refresh_readiness:
            target_inst.status["readiness"] = self.evaluate_plugin_readiness(plugin)
        return target_inst.status

    def serialize_plugin(
        self,
        plugin_or_id: ManagedPlugin | str,
        *,
        probe_env: bool = True,
    ) -> dict[str, Any]:
        plugin = (
            self.get_plugin(plugin_or_id)
            if isinstance(plugin_or_id, str)
            else plugin_or_id
        )
        payload = plugin.serialize(probe_env=probe_env)
        readiness = self.evaluate_plugin_readiness(plugin)
        self.sync_instance_queue_status(plugin, refresh_readiness=False)
        plugin.status["readiness"] = readiness
        payload["readiness"] = readiness
        payload["status"] = dict(plugin.status)
        return payload

    def on_cdp_status_changed(self, status: dict[str, Any] | None = None) -> None:
        """CDP Hub 上游连接态变化时，刷新依赖浏览器的插件就绪态、推送 WS 并唤醒启动等待协程。"""
        for plugin in list(self.plugins.values()):
            if not plugin.manifest.get("supports_browser_probe"):
                continue
            addr, user_dir = resolve_plugin_chrome_target(plugin)
            cdp_connected = self._is_cdp_connected(addr, user_dir)
            if status is not None and not cdp_connected:
                prev_env = dict(getattr(plugin, "_last_env", {}) or {})
                if prev_env.get("ready"):
                    prev_env["ready"] = False
                    prev_env["mode"] = "offline"
                    plugin._last_env = prev_env
            readiness = self.evaluate_plugin_readiness(plugin)
            prev = plugin.status.get("readiness")
            if prev != readiness:
                self.sync_instance_queue_status(plugin, refresh_readiness=False)
                plugin.status["readiness"] = readiness
                self._emit_ws("plugin_status", plugin.id, plugin.status, instance_id=DEFAULT_INSTANCE_ID)
        wake = getattr(self, "_wake_startup_incremental_watcher", None)
        if wake is not None:
            wake()
        wake_conn = getattr(self, "_wake_browser_connect_waiters", None)
        if wake_conn is not None:
            wake_conn()

    def resolve_single_crawl_target(
        self,
        plugin: ManagedPlugin,
        target_ref: dict[str, Any],
    ) -> dict[str, Any]:
        """通过插件 Hook 将前端结构化目标引用解析为标准 CLI token、去重键与展示文案。"""
        if not isinstance(target_ref, dict):
            raise ValueError("target_ref 必须为 JSON 对象")
        cfg = plugin.load_config()
        creator_row: dict[str, Any] | None = None
        ref_kind = str(target_ref.get("kind") or "").strip().lower()
        if ref_kind == "creator" and target_ref.get("creator_id") is not None:
            try:
                cid = int(target_ref["creator_id"])
            except (TypeError, ValueError) as exc:
                raise ValueError("无效的 creator_id") from exc
            if self.db is not None and hasattr(self.db, "get_creator_detail"):
                # 严守多库 (source, id) 联合寻址红线
                try:
                    creator_row = self.db.get_creator_detail(cid, source=plugin.source)
                except TypeError:
                    creator_row = self.db.get_creator_detail(cid)
            if creator_row is None:
                raise KeyError(f"未在 {plugin.source} 库中找到画师/收藏夹 (ID={cid})")

        hooks = plugin.get_hooks()
        resolve_fn = hooks.get("resolve_single_crawl_target")
        resolved: dict[str, Any] | None = None
        if resolve_fn is not None:
            res = _call_hook_flexible(
                resolve_fn,
                cfg,
                target_ref,
                creator_row=creator_row,
            )
            if isinstance(res, dict):
                resolved = res
        else:
            raw_val = str(
                target_ref.get("value")
                or (creator_row.get("handle") if isinstance(creator_row, dict) else "")
                or ""
            ).strip()
            if raw_val:
                case_insensitive = bool((plugin.manifest.get("target_ui") or {}).get("case_insensitive"))
                dkey = raw_val.lower() if case_insensitive else raw_val
                label = str(
                    target_ref.get("label")
                    or (creator_row.get("display_name") if isinstance(creator_row, dict) else "")
                    or raw_val
                ).strip() or raw_val
                resolved = {
                    "cli_token": raw_val,
                    "dedup_key": dkey,
                    "display_label": label,
                    "target_kind": ref_kind or "creator",
                }

        if not resolved or not str(resolved.get("cli_token") or "").strip():
            raise ValueError("无法解析有效的单目标爬取标识")

        cli_token = str(resolved["cli_token"]).strip()
        dedup_key = str(resolved.get("dedup_key") or cli_token).strip()
        display_label = str(resolved.get("display_label") or cli_token).strip()
        target_kind = str(resolved.get("target_kind") or ref_kind or "creator").strip()
        return {
            "cli_token": cli_token,
            "dedup_key": dedup_key,
            "display_label": display_label,
            "target_kind": target_kind,
        }

    async def enqueue_single_targets(
        self,
        plugin_id: str,
        target_refs: list[dict[str, Any]],
        *,
        mode: str = "update",
        trigger: str = "manual",
        max_pages: int | None = None,
    ) -> dict[str, Any]:
        """对单个或多个结构化目标执行就绪校验、去重与串行启动/排队。"""
        plugin = self.get_plugin(plugin_id)
        if not plugin.manifest.get("supports_single_creator_crawl"):
            raise ValueError(f"插件 {plugin.name} 不支持单目标爬取")

        eff_mode = str(mode or "update").strip().lower()
        if eff_mode not in ("update", "traverse"):
            eff_mode = "update"
        eff_trigger = str(trigger or "manual").strip().lower() or "manual"
        refs = [r for r in (target_refs or []) if isinstance(r, dict)]
        if not refs:
            raise ValueError("请提供至少一个待爬取目标")

        lock = self._get_queue_lock(plugin.id)
        results: list[dict[str, Any]] = []
        last_readiness = self.evaluate_plugin_readiness(plugin)

        async with lock:
            inst = plugin.get_instance(DEFAULT_INSTANCE_ID, create=True)
            for ref in refs:
                try:
                    resolved = await asyncio.to_thread(self.resolve_single_crawl_target, plugin, ref)
                except (ValueError, KeyError) as exc:
                    results.append(
                        {
                            "status": "invalid",
                            "reason": str(exc),
                        }
                    )
                    continue

                readiness = self.evaluate_plugin_readiness(
                    plugin,
                    target_kind=resolved["target_kind"],
                )
                last_readiness = readiness
                if not readiness.get("ready"):
                    results.append(
                        {
                            "status": "not_ready",
                            "dedup_key": resolved["dedup_key"],
                            "display_label": resolved["display_label"],
                            "target_kind": resolved["target_kind"],
                            "reason": readiness.get("reason") or "当前未满足爬取就绪条件",
                            "readiness": readiness,
                        }
                    )
                    continue

                dedup_key = resolved["dedup_key"]
                cli_token = resolved["cli_token"]
                display_label = resolved["display_label"]
                target_kind = resolved["target_kind"]

                # 1. 若当前正在运行相同目标
                active: CrawlTask | None = getattr(inst, "active_task", None)
                if inst.is_running() and active is not None and active.is_single and active.dedup_key == dedup_key:
                    if active.mode == eff_mode or active.mode == "traverse":
                        results.append(
                            {
                                "status": "already_running",
                                "task_id": active.task_id,
                                "dedup_key": dedup_key,
                                "display_label": active.display_label,
                                "mode": active.mode,
                                "position": 0,
                            }
                        )
                        continue

                # 2. 若排队队列中已存在相同目标 -> 幂等去重（支持 update -> traverse 升级）
                existing_idx = next(
                    (i for i, t in enumerate(inst.task_queue) if t.dedup_key == dedup_key),
                    None,
                )
                if existing_idx is not None:
                    existing_task = inst.task_queue[existing_idx]
                    upgraded = False
                    if existing_task.mode == "update" and eff_mode == "traverse":
                        existing_task.mode = "traverse"
                        upgraded = True
                        self.sync_instance_queue_status(plugin, inst)
                        self._emit_ws("plugin_status", plugin.id, inst.status, instance_id=DEFAULT_INSTANCE_ID)
                    results.append(
                        {
                            "status": "deduped",
                            "upgraded": upgraded,
                            "task_id": existing_task.task_id,
                            "dedup_key": dedup_key,
                            "display_label": existing_task.display_label,
                            "mode": existing_task.mode,
                            "position": existing_idx + 1,
                        }
                    )
                    continue

                now = time.time()
                raw_cid = ref.get("creator_id") if isinstance(ref, dict) else None
                try:
                    task_creator_id = int(raw_cid) if raw_cid is not None and int(raw_cid) > 0 else None
                except (TypeError, ValueError):
                    task_creator_id = None
                task = CrawlTask(
                    task_id=uuid.uuid4().hex[:12],
                    plugin_id=plugin.id,
                    is_single=True,
                    mode=eff_mode,
                    cli_token=cli_token,
                    dedup_key=dedup_key,
                    display_label=display_label,
                    target_kind=target_kind,
                    trigger=eff_trigger,
                    enqueued_at=now,
                    max_pages=max_pages,
                    creator_id=task_creator_id,
                )

                if not inst.is_running():
                    task.started_at = now
                    await self._start_plugin_locked(
                        plugin.id,
                        mode=eff_mode,
                        single_creator=cli_token,
                        max_pages=max_pages,
                        persist_mode=False,
                        _task=task,
                    )
                    results.append(
                        {
                            "status": "started",
                            "task_id": task.task_id,
                            "dedup_key": dedup_key,
                            "display_label": display_label,
                            "mode": eff_mode,
                            "position": 0,
                        }
                    )
                else:
                    # 若当前进程正处于 stop_all 收尾中，用户新追加的任务属于后续新意图，降级为 skip_current 避免被旧进程退出误清空
                    if inst.meta.get("stop_reason") == "stop_all":
                        inst.meta["stop_reason"] = "skip_current"
                    inst.task_queue.append(task)
                    pos = len(inst.task_queue)
                    self.sync_instance_queue_status(plugin, inst)
                    self._append_log(
                        plugin,
                        "INFO",
                        f"已加入单目标爬取队列 (#{pos}): {display_label} (模式={eff_mode})",
                        instance=inst,
                    )
                    self._emit_ws("plugin_status", plugin.id, inst.status, instance_id=DEFAULT_INSTANCE_ID)
                    results.append(
                        {
                            "status": "queued",
                            "task_id": task.task_id,
                            "dedup_key": dedup_key,
                            "display_label": display_label,
                            "mode": eff_mode,
                            "position": pos,
                        }
                    )

            self.sync_instance_queue_status(plugin, inst)
            status_snapshot = dict(inst.status)

        return {
            "ok": True,
            "plugin_id": plugin.id,
            "readiness": last_readiness,
            "results": results,
            "status": status_snapshot,
        }

    async def remove_queued_task(self, plugin_id: str, task_id: str) -> dict[str, Any]:
        """从插件待跑队列中移除指定任务。"""
        plugin = self.get_plugin(plugin_id)
        tid = str(task_id or "").strip()
        lock = self._get_queue_lock(plugin.id)
        removed: CrawlTask | None = None
        async with lock:
            inst = plugin.get_instance(DEFAULT_INSTANCE_ID, create=True)
            for idx, task in enumerate(inst.task_queue):
                if task.task_id == tid:
                    removed = inst.task_queue.pop(idx)
                    break
            self.sync_instance_queue_status(plugin, inst)
            if removed is not None:
                self._append_log(
                    plugin,
                    "INFO",
                    f"已从待跑队列移除目标: {removed.display_label}",
                    instance=inst,
                )
                self._emit_ws("plugin_status", plugin.id, inst.status, instance_id=DEFAULT_INSTANCE_ID)
            return {
                "ok": True,
                "removed": removed is not None,
                "task_id": tid,
                "status": dict(inst.status),
            }

    async def remove_queued_tasks_for_folder(self, plugin_id: str, creator_info: dict[str, Any]) -> list[dict[str, Any]]:
        """从插件待跑队列中自动移除匹配指定文件夹（creator_id/handle/external_id/favcat）的排队任务。"""
        return await remove_folder_tasks_from_plugin(self, plugin_id, creator_info)

    async def clear_plugin_queue(self, plugin_id: str, *, reason: str = "") -> dict[str, Any]:
        """清空插件待跑队列（不影响当前正在运行的任务）。"""
        plugin = self.get_plugin(plugin_id)
        lock = self._get_queue_lock(plugin.id)
        async with lock:
            inst = plugin.get_instance(DEFAULT_INSTANCE_ID, create=True)
            cleared = len(inst.task_queue)
            inst.task_queue.clear()
            self.sync_instance_queue_status(plugin, inst)
            if cleared > 0:
                suffix = f"（{reason}）" if reason else ""
                self._append_log(
                    plugin,
                    "INFO",
                    f"已清空 {plugin.name} 待跑队列，共取消 {cleared} 个任务{suffix}",
                    instance=inst,
                )
                self._emit_ws("plugin_status", plugin.id, inst.status, instance_id=DEFAULT_INSTANCE_ID)
            return {
                "ok": True,
                "cleared": cleared,
                "status": dict(inst.status),
            }

    def _record_auth_error_signal(
        self,
        inst: PluginInstance,
        *,
        message: str,
        explicit: bool = False,
    ) -> None:
        if inst.instance_id != DEFAULT_INSTANCE_ID:
            return
        if explicit:
            inst.meta["last_fatal_auth_error"] = str(message or "认证或浏览器连接异常")
        elif is_auth_or_browser_fatal_message(message):
            if not inst.meta.get("auth_error_hint"):
                inst.meta["auth_error_hint"] = str(message)[:200]

    def _handle_default_slot_exit_queue(
        self,
        plugin: ManagedPlugin,
        inst: PluginInstance,
        returncode: int | None,
    ) -> None:
        """在默认槽位子进程退出后决定：停止清空、认证异常熔断、或调度下一个排队任务。"""
        if inst.instance_id != DEFAULT_INSTANCE_ID:
            return

        stop_reason = inst.meta.pop("stop_reason", None)
        explicit_auth_err = inst.meta.pop("last_fatal_auth_error", None)
        hint_auth_err = inst.meta.pop("auth_error_hint", None)
        inst.active_task = None

        if stop_reason == "stop_all":
            if inst.task_queue:
                inst.task_queue.clear()
            self.sync_instance_queue_status(plugin, inst)
            return

        # 认证失败 / 浏览器断连 -> 熔断清空剩余队列，避免连环撞风控
        # 注：creeper 引擎与多插件 runner 捕获异常后常以退出码 0 正常收尾，故显式 auth_error 与致命日志信号均触发熔断
        fatal_auth_reason = explicit_auth_err or hint_auth_err
        if fatal_auth_reason and stop_reason != "skip_current":
            dropped = len(inst.task_queue)
            if dropped > 0:
                inst.task_queue.clear()
                self._append_log(
                    plugin,
                    "WARN",
                    f"检测到认证或浏览器连接异常，已自动熔断并清空后续 {dropped} 个排队任务，请修复认证后重试",
                    instance=inst,
                )
                self._emit_ws(
                    "plugin_queue_halted",
                    plugin.id,
                    {
                        "dropped": dropped,
                        "reason": str(fatal_auth_reason),
                    },
                    instance_id=DEFAULT_INSTANCE_ID,
                )
            self.sync_instance_queue_status(plugin, inst)
            return

        self.sync_instance_queue_status(plugin, inst)
        if inst.task_queue:
            asyncio.create_task(self._drain_next_queued_task(plugin.id))

    async def _drain_next_queued_task(self, plugin_id: str) -> None:
        """加锁弹出队首任务并顺序拉起下一个子进程。"""
        try:
            plugin = self.get_plugin(plugin_id)
        except KeyError:
            return

        lock = self._get_queue_lock(plugin.id)
        async with lock:
            inst = plugin.get_instance(DEFAULT_INSTANCE_ID, create=True)
            if inst.is_running() or not inst.task_queue:
                return
            next_task = inst.task_queue.pop(0)
            readiness = self.evaluate_plugin_readiness(plugin, target_kind=next_task.target_kind)
            if next_task.is_single and not readiness.get("ready"):
                dropped = 1 + len(inst.task_queue)
                inst.task_queue.clear()
                self.sync_instance_queue_status(plugin, inst)
                self._append_log(
                    plugin,
                    "WARN",
                    f"队列下一项启动前检测到未就绪（{readiness.get('reason') or '认证失效'}），已熔断清空剩余 {dropped} 个任务",
                    instance=inst,
                )
                self._emit_ws("plugin_status", plugin.id, inst.status, instance_id=DEFAULT_INSTANCE_ID)
                self._emit_ws(
                    "plugin_queue_halted",
                    plugin.id,
                    {
                        "dropped": dropped,
                        "reason": str(readiness.get("reason") or "认证或浏览器未就绪"),
                    },
                    instance_id=DEFAULT_INSTANCE_ID,
                )
                return

            next_task.started_at = time.time()
            # 出队后立即占位 active_task，消除 pop(0) 至 subprocess 创建完成期间的“任务短暂消失”窗口
            inst.active_task = next_task
            try:
                await self._start_plugin_locked(
                    plugin.id,
                    mode=next_task.mode,
                    single_creator=next_task.cli_token if next_task.is_single else None,
                    max_pages=next_task.max_pages,
                    persist_mode=not next_task.is_single,
                    _task=next_task,
                )
            except Exception as exc:
                self._append_log(
                    plugin,
                    "ERROR",
                    f"启动队列任务 {next_task.display_label} 失败: {exc}",
                    instance=inst,
                )
                inst.active_task = None
                self.sync_instance_queue_status(plugin, inst)
                self._emit_ws("plugin_status", plugin.id, inst.status, instance_id=DEFAULT_INSTANCE_ID)
                if inst.task_queue:
                    asyncio.create_task(self._drain_next_queued_task(plugin.id))
