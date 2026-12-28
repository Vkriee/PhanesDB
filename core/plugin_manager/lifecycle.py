"""Cats 插件多槽位子进程启停、控制指令与 Cookies 同步 (core/plugin_manager/lifecycle.py)。"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Callable
import uuid

from .browser_connect import (
    cancel_browser_connect_locked,
    should_preconnect_browser,
    wait_and_connect_browser_then_spawn,
)
from .helpers import DEFAULT_INSTANCE_ID, _get_nested, extract_masked_schema_keys
from .models import ManagedPlugin, PluginInstance
from .queue_ops import CrawlTask, _FULL_CRAWL_DEDUP_KEY


class _PluginLifecycleMixin:
    async def start_plugin(
        self,
        plugin_id: str,
        *,
        mode: str | None = None,
        single_creator: str | None = None,
        max_pages: int | None = None,
        instance_id: str = DEFAULT_INSTANCE_ID,
        extra_args: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
        entry_override: str | None = None,
        persist_mode: bool = True,
        _task: CrawlTask | None = None,
    ) -> dict[str, Any]:
        plugin = self.get_plugin(plugin_id)
        iid = str(instance_id or DEFAULT_INSTANCE_ID).strip() or DEFAULT_INSTANCE_ID
        lock = self._get_instance_lock(plugin.id, iid)
        async with lock:
            return await self._start_plugin_locked(
                plugin_id,
                mode=mode,
                single_creator=single_creator,
                max_pages=max_pages,
                instance_id=iid,
                extra_args=extra_args,
                extra_env=extra_env,
                entry_override=entry_override,
                persist_mode=persist_mode,
                _task=_task,
            )

    async def _start_plugin_locked(
        self,
        plugin_id: str,
        *,
        mode: str | None = None,
        single_creator: str | None = None,
        max_pages: int | None = None,
        instance_id: str = DEFAULT_INSTANCE_ID,
        extra_args: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
        entry_override: str | None = None,
        persist_mode: bool = True,
        _task: CrawlTask | None = None,
    ) -> dict[str, Any]:
        plugin = self.get_plugin(plugin_id)
        iid = str(instance_id or DEFAULT_INSTANCE_ID).strip() or DEFAULT_INSTANCE_ID
        inst = plugin.get_instance(iid, create=True)

        if inst.is_running():
            out = dict(inst.status)
            out["already_running"] = True
            return out

        if iid == DEFAULT_INSTANCE_ID:
            self._clear_startup_incremental_waiter(plugin.id)

        cfg = plugin.load_config()
        eff_mode = mode or cfg.get("run_mode") or "update"
        if (
            persist_mode
            and iid == DEFAULT_INSTANCE_ID
            and mode
            and not single_creator
            and mode in ("traverse", "update")
        ):
            plugin.save_config({"run_mode": mode})

        entry_path = (
            os.path.join(plugin.plugin_dir, entry_override)
            if entry_override
            else plugin.entry_path
        )
        cmd = [sys.executable, "-u", entry_path, "--mode", eff_mode]
        if single_creator:
            cmd.extend(["--single-creator", single_creator])
        if max_pages is not None and max_pages > 0:
            cmd.extend(["--max-pages", str(max_pages)])
        if extra_args:
            cmd.extend(str(a) for a in extra_args)

        child_env = {
            **os.environ,
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PHANES_PLUGIN_ID": plugin.id,
            "PHANES_INSTANCE_ID": iid,
        }
        if self.extra_env_provider is not None:
            try:
                provided = self.extra_env_provider() or {}
                for k, v in provided.items():
                    if v is not None:
                        child_env[str(k)] = str(v)
            except Exception:
                pass
        if extra_env:
            for k, v in extra_env.items():
                if v is not None:
                    child_env[str(k)] = str(v)

        if should_preconnect_browser(self, plugin, inst, cfg):
            self._init_running_state_locked(
                plugin, inst, eff_mode=eff_mode, single_creator=single_creator, max_pages=max_pages, _task=_task
            )
            inst.connect_task = asyncio.create_task(
                wait_and_connect_browser_then_spawn(
                    self, plugin, inst, cmd=cmd, child_env=child_env, eff_mode=eff_mode, single_creator=single_creator
                )
            )
            return inst.status

        await self._spawn_plugin_process_locked(
            plugin,
            inst,
            cmd=cmd,
            child_env=child_env,
            eff_mode=eff_mode,
            single_creator=single_creator,
            max_pages=max_pages,
            _task=_task,
            init_state=True,
        )
        return inst.status

    def _init_running_state_locked(
        self,
        plugin: ManagedPlugin,
        inst: PluginInstance,
        *,
        eff_mode: str,
        single_creator: str | None,
        max_pages: int | None,
        _task: CrawlTask | None,
    ) -> None:
        iid = inst.instance_id
        if iid == DEFAULT_INSTANCE_ID:
            for k in ("stop_reason", "last_fatal_auth_error", "auth_error_hint"):
                inst.meta.pop(k, None)
            now_ts = time.time()
            if _task is not None:
                inst.active_task = _task
                if inst.active_task.started_at is None:
                    inst.active_task.started_at = now_ts
            else:
                is_single = bool(single_creator)
                inst.active_task = CrawlTask(
                    task_id=uuid.uuid4().hex[:12],
                    plugin_id=plugin.id,
                    is_single=is_single,
                    mode=eff_mode,
                    cli_token=str(single_creator) if is_single else None,
                    dedup_key=str(single_creator) if is_single else _FULL_CRAWL_DEDUP_KEY,
                    display_label=str(single_creator) if is_single else f"{plugin.name} 全量爬取",
                    target_kind="creator" if is_single else "full",
                    trigger="manual" if is_single else "full",
                    enqueued_at=now_ts,
                    started_at=now_ts,
                    max_pages=max_pages,
                )
        inst.status.update(
            {
                "state": "running",
                "mode": eff_mode,
                "round": 1,
                "db_works_saved": 0,
                "db_tags_saved": 0,
                "downloaded": 0,
                "copied": 0,
                "skipped": 0,
                "failed": 0,
                "bytes": 0,
                "speed_mb_s": 0.0,
                "stubbed_images": 0,
                "single_creator": single_creator,
                "verification": None,
            }
        )
        if iid == DEFAULT_INSTANCE_ID:
            self.sync_instance_queue_status(plugin, inst)
        # 系统保留槽位（如 __model__）不覆盖面向用户的插件运行状态，避免无任务时侧栏绿点常亮
        if not iid.startswith("__"):
            self._emit_ws("plugin_status", plugin.id, inst.status, instance_id=iid)
            if iid != DEFAULT_INSTANCE_ID:
                self._sync_multi_instance_status(plugin)

    async def _spawn_plugin_process_locked(
        self,
        plugin: ManagedPlugin,
        inst: PluginInstance,
        *,
        cmd: list[str],
        child_env: dict[str, str],
        eff_mode: str,
        single_creator: str | None,
        max_pages: int | None = None,
        _task: CrawlTask | None = None,
        init_state: bool = False,
    ) -> None:
        iid = inst.instance_id
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=plugin.plugin_dir,
            env=child_env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
            creationflags=creationflags,
        )
        inst.process = proc
        if init_state:
            self._init_running_state_locked(
                plugin,
                inst,
                eff_mode=eff_mode,
                single_creator=single_creator,
                max_pages=max_pages,
                _task=_task,
            )
        target_label = (
            inst.active_task.display_label
            if iid == DEFAULT_INSTANCE_ID and inst.active_task is not None and inst.active_task.is_single
            else single_creator
        )
        target_desc = f" (单目标: {target_label})" if single_creator else ""
        slot_desc = f" [槽位={iid}]" if iid != DEFAULT_INSTANCE_ID else ""
        self._append_log(
            plugin,
            "INFO",
            f"已启动 {plugin.name} 子进程 (PID={proc.pid}, 模式={eff_mode}){slot_desc}{target_desc}",
            instance=inst,
        )
        stderr_task = asyncio.create_task(self._read_stderr_loop(plugin, inst, proc))
        inst.stderr_task = stderr_task
        inst.reader_task = asyncio.create_task(
            self._read_stdout_loop(plugin, inst, proc, stderr_task=stderr_task)
        )

    def _sync_multi_instance_status(
        self,
        plugin: ManagedPlugin,
        latest_data: dict[str, Any] | None = None,
    ) -> None:
        """聚合多会话插件（如 hunter）所有非系统会话槽位的真实状态至 plugin.status。"""
        sess_insts = [
            it
            for k, it in plugin.instances.items()
            if k != DEFAULT_INSTANCE_ID and not k.startswith("__")
        ]
        running_cnt = sum(1 for it in sess_insts if it.is_running())
        total_bytes = sum(int(it.status.get("bytes") or 0) for it in sess_insts)
        total_dl = sum(int(it.status.get("downloaded") or 0) for it in sess_insts)
        total_speed = round(
            sum(float(it.status.get("speed_mb_s") or 0.0) for it in sess_insts if it.is_running()),
            2,
        )
        patch: dict[str, Any] = {
            "state": "running" if running_cnt > 0 else "stopped",
            "downloaded": total_dl,
            "bytes": total_bytes,
            "speed_mb_s": total_speed,
            "tweets": sum(int(it.status.get("tweets") or 0) for it in sess_insts),
            "tags": sum(int(it.status.get("tags") or 0) for it in sess_insts),
            "skipped": sum(int(it.status.get("skipped") or 0) for it in sess_insts),
            "failed": sum(int(it.status.get("failed") or 0) for it in sess_insts),
        }
        if latest_data is not None:
            patch.update(
                {
                    "users": int(latest_data.get("users") or plugin.status.get("users") or 0),
                    "completed_users": int(latest_data.get("completed_users") or 0),
                    "active_target": str(latest_data.get("active_target") or ""),
                    "active_page": int(latest_data.get("active_page") or 1),
                    "copied": int(latest_data.get("copied") or 0),
                    "elapsed": int(latest_data.get("elapsed") or 0),
                }
            )
        elif running_cnt == 0:
            patch["speed_mb_s"] = 0.0
        plugin.status.update(patch)
        self._emit_ws("plugin_status", plugin.id, plugin.status)

    def has_running_instance(self, plugin_id: str, *, exclude_system: bool = True) -> bool:
        """检查指定插件是否存在正在运行的子进程实例。"""
        plugin = self.plugins.get(plugin_id)
        if plugin is None:
            return False
        return bool(plugin.list_running_instances(exclude_system=exclude_system))

    async def request_plugin_rpc(
        self,
        plugin_id: str,
        command: str,
        payload: dict[str, Any],
        result_event: str,
        *,
        timeout: float = 20.0,
        instance_id: str | None = None,
    ) -> dict[str, Any]:
        """向运行中的插件子进程发送通用 stdin JSON RPC 指令，并等待对应的 @@EVENT@@ 结果事件。"""
        plugin = self.plugins.get(plugin_id)
        if plugin is None:
            return {"ok": False, "status_code": -1, "message": "crawler_not_running", "error": "crawler_not_running"}

        if instance_id:
            cand = plugin.instances.get(instance_id)
            running = (
                [cand]
                if (
                    cand is not None
                    and cand.is_running()
                    and cand.process is not None
                    and cand.process.stdin is not None
                )
                else []
            )
        else:
            running = [
                inst
                for inst in plugin.list_running_instances(exclude_system=True)
                if inst.process is not None and inst.process.stdin is not None
            ]
        if not running:
            return {"ok": False, "status_code": -1, "message": "crawler_not_running", "error": "crawler_not_running"}

        inst = running[0]
        req_id = str((payload or {}).get("req_id") or "").strip() or uuid.uuid4().hex
        wire_payload = {**(payload or {}), "req_id": req_id}
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()

        pending: dict[tuple[str, str, str], tuple[str, asyncio.Future[dict[str, Any]]]] = getattr(
            self, "_pending_rpc", None
        )
        if pending is None:
            pending = {}
            self._pending_rpc = pending

        key = (plugin.id, str(result_event), req_id)
        pending[key] = (inst.instance_id, fut)
        try:
            body_str = json.dumps(wire_payload, ensure_ascii=False, separators=(",", ":"))
            cmd_line = f"{command.strip()} {body_str}" if command and command.strip() else body_str
            sent = await self.send_command(plugin.id, cmd_line, instance_id=inst.instance_id)
            if not sent:
                return {
                    "ok": False,
                    "status_code": -1,
                    "message": "send_command_failed",
                    "error": "send_command_failed",
                }
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            return {
                "ok": False,
                "status_code": -1,
                "message": "crawler_rpc_timeout",
                "error": "crawler_rpc_timeout",
            }
        finally:
            pending.pop(key, None)

    async def send_command(
        self,
        plugin_id: str,
        command: str,
        *,
        instance_id: str = DEFAULT_INSTANCE_ID,
    ) -> bool:
        """向指定插件槽位子进程 stdin 发送单行控制指令（如 PAUSE / RESUME / UPDATE_POLICY ...）。"""
        plugin = self.get_plugin(plugin_id)
        iid = str(instance_id or DEFAULT_INSTANCE_ID).strip() or DEFAULT_INSTANCE_ID
        inst = plugin.instances.get(iid)
        if inst is None or not inst.is_running() or inst.process is None or inst.process.stdin is None:
            return False
        payload = (command.rstrip("\r\n") + "\n").encode("utf-8")
        try:
            inst.process.stdin.write(payload)
            await inst.process.stdin.drain()
            return True
        except Exception:
            return False

    @staticmethod
    def _sanitize_resume_error(raw_msg: str, plugin: ManagedPlugin) -> str:
        text = str(raw_msg or "").strip() or "同步 Cookies 失败"
        cfg = plugin.load_config()
        for dotted_key in extract_masked_schema_keys(plugin.load_schema()):
            val = _get_nested(cfg, dotted_key, "")
            if isinstance(val, str) and len(val.strip()) >= 4:
                text = text.replace(val.strip(), "[REDACTED]")
        text = re.sub(
            r"(?i)(\b(?:Bearer|Cookie)\s*[:=]?\s*)(?!\[REDACTED\])([^\s;,'\"}\]]+)",
            r"\1[REDACTED]",
            text,
        )
        return text

    async def resume_plugin(
        self,
        plugin_id: str,
        *,
        sync_cookies: bool = False,
        instance_id: str = DEFAULT_INSTANCE_ID,
    ) -> dict[str, Any]:
        """人工验证完成后可选重同步 Cookies，清除验证态并向子进程发送 RESUME。"""
        plugin = self.get_plugin(plugin_id)
        iid = str(instance_id or DEFAULT_INSTANCE_ID).strip() or DEFAULT_INSTANCE_ID
        inst = plugin.instances.get(iid)
        if inst is None or inst.process is None or inst.process.returncode is not None:
            return {
                "ok": False,
                "error": "插件当前未在运行",
                "status": dict(inst.status) if inst is not None else {},
            }

        synced_ok = False
        if sync_cookies and plugin.manifest.get("supports_cookie_sync"):
            try:
                sync_res = await self.sync_plugin_cookies(plugin.id)
            except Exception as exc:
                err_msg = self._sanitize_resume_error(str(exc), plugin)
                self._append_log(plugin, "WARN", f"恢复前同步 Cookies 失败: {err_msg}", instance=inst)
                return {"ok": False, "error": err_msg, "synced_cookies": False, "status": dict(inst.status)}
            if not isinstance(sync_res, dict) or not sync_res.get("ok", False):
                raw_err = str(sync_res.get("error") or "") if isinstance(sync_res, dict) else ""
                err_msg = self._sanitize_resume_error(raw_err, plugin)
                self._append_log(plugin, "WARN", f"恢复前同步 Cookies 失败: {err_msg}", instance=inst)
                return {"ok": False, "error": err_msg, "synced_cookies": False, "status": dict(inst.status)}
            synced_ok = True
            if inst.process is None or inst.process.returncode is not None:
                return {
                    "ok": False,
                    "error": "插件当前未在运行",
                    "synced_cookies": True,
                    "status": dict(inst.status),
                    "plugin": plugin.serialize(probe_env=False),
                }

        inst.status["verification"] = None
        await self.send_command(plugin.id, "RESUME", instance_id=iid)
        self._append_log(
            plugin,
            "INFO",
            "已同步 Cookies 并发送恢复指令 (RESUME)" if synced_ok else "已发送恢复指令 (RESUME)",
            instance=inst,
        )
        self._emit_ws("plugin_status", plugin.id, inst.status, instance_id=iid)
        return {
            "ok": True,
            "synced_cookies": synced_ok,
            "status": dict(inst.status),
            "plugin": plugin.serialize(probe_env=False) if synced_ok else None,
        }

    async def stop_plugin(
        self,
        plugin_id: str,
        *,
        instance_id: str = DEFAULT_INSTANCE_ID,
        timeout: float = 8.0,
        clear_queue: bool = True,
    ) -> dict[str, Any]:
        plugin = self.get_plugin(plugin_id)
        iid = str(instance_id or DEFAULT_INSTANCE_ID).strip() or DEFAULT_INSTANCE_ID
        lock = self._get_instance_lock(plugin.id, iid)

        # 阶段一：持锁原子设置停止原因、按需清空队列并快照当前进程句柄（等待正在进行的 spawn 完成）
        async with lock:
            inst = plugin.get_instance(iid, create=True)
            if iid == DEFAULT_INSTANCE_ID:
                self._clear_startup_incremental_waiter(plugin.id)
                inst.meta["stop_reason"] = "stop_all" if clear_queue else "skip_current"
                if clear_queue and inst.task_queue:
                    inst.task_queue.clear()
            proc = inst.process
            reader_task = inst.reader_task
            stderr_task = inst.stderr_task
            cancelled_connect: asyncio.Task[Any] | None = None
            stopped_status: dict[str, Any] | None = None
            if proc is None or proc.returncode is not None:
                cancelled_connect, stopped_status = cancel_browser_connect_locked(self, plugin, inst, proc)

        if proc is None or proc.returncode is not None:
            if cancelled_connect is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(cancelled_connect), timeout=2.0)
                except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                    pass
            return stopped_status if stopped_status is not None else inst.status

        # 阶段二：释放锁后再执行跨秒等待（避免阻塞队列 API 及与 reader_task 收尾抢锁死锁）
        slot_desc = f" [槽位={iid}]" if iid != DEFAULT_INSTANCE_ID else ""
        self._append_log(plugin, "INFO", f"正在向爬虫子进程发送平滑停止指令 (STOP){slot_desc}...", instance=inst)
        try:
            if proc.stdin is not None:
                proc.stdin.write(b"STOP\n")
                await proc.stdin.drain()
        except Exception:
            pass

        try:
            await asyncio.wait_for(proc.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            self._append_log(
                plugin,
                "WARN",
                f"子进程未在 {timeout:.0f}s 内完成平滑停止，已强制终止{slot_desc}",
                instance=inst,
            )
            try:
                if os.name == "nt" and proc.pid:
                    tk = await asyncio.create_subprocess_exec(
                        "taskkill",
                        "/F",
                        "/T",
                        "/PID",
                        str(proc.pid),
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    try:
                        await asyncio.wait_for(tk.wait(), timeout=3.0)
                    except Exception:
                        pass
                if proc.returncode is None:
                    proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass

        # 等待 stderr/stdout 读取协程排空剩余事件并自然完成收尾广播
        if stderr_task is not None and not stderr_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(stderr_task), timeout=2.0)
            except Exception:
                pass
        if reader_task is not None and not reader_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(reader_task), timeout=2.0)
            except Exception:
                pass

        # 阶段三：持锁兜底清理（仅当 reader_task 超时未能完成收尾时生效）
        need_library_notify = False
        async with lock:
            if inst.process is proc:
                inst.process = None
                inst.status["state"] = "stopped"
                inst.status["single_creator"] = None
                inst.status["verification"] = None
                if iid == DEFAULT_INSTANCE_ID:
                    self._handle_default_slot_exit_queue(plugin, inst, proc.returncode)
                if not iid.startswith("__"):
                    self._emit_ws("plugin_status", plugin.id, inst.status, instance_id=iid)
                    if iid != DEFAULT_INSTANCE_ID:
                        self._sync_multi_instance_status(plugin)
                    need_library_notify = True
            status_snapshot = inst.status

        if need_library_notify:
            await self._notify_library_updated(plugin.id, immediate=True, include_summary=True)
        return status_snapshot

    async def stop_all_instances(self, plugin_id: str, *, timeout: float = 8.0) -> None:
        plugin = self.get_plugin(plugin_id)
        running_ids = [iid for iid, inst in list(plugin.instances.items()) if inst.is_running()]
        if not running_ids:
            return
        await asyncio.gather(
            *(self.stop_plugin(plugin_id, instance_id=iid, timeout=timeout) for iid in running_ids),
            return_exceptions=True,
        )

    @staticmethod
    def _startup_incremental_state_path(plugin: ManagedPlugin) -> str:
        return os.path.join(os.path.dirname(plugin.db_path), "startup_incremental_state.json")

    def _read_startup_incremental_last_date(
        self,
        plugin: ManagedPlugin,
        *,
        inst: Any = None,
    ) -> str | None:
        state_path = self._startup_incremental_state_path(plugin)
        if not os.path.isfile(state_path):
            return None
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if not isinstance(payload, dict):
                raise ValueError("state payload is not a JSON object")
            last_date = payload.get("last_triggered_date")
            return str(last_date).strip() if isinstance(last_date, str) and last_date.strip() else None
        except Exception as ex:
            self._append_log(
                plugin,
                "WARN",
                f"读取每日增量启动状态失败，已降级为今日未触发: {ex}",
                instance=inst,
            )
            return None

    def _write_startup_incremental_last_date(
        self,
        plugin: ManagedPlugin,
        today_str: str,
        *,
        inst: Any = None,
    ) -> None:
        state_path = self._startup_incremental_state_path(plugin)
        tmp_path = f"{state_path}.{uuid.uuid4().hex[:8]}.tmp"
        payload = {
            "last_triggered_date": today_str,
            "last_triggered_at": datetime.now().isoformat(timespec="seconds"),
        }
        try:
            os.makedirs(os.path.dirname(state_path), exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, state_path)
        except Exception as ex:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            self._append_log(
                plugin,
                "WARN",
                f"写入每日增量启动状态失败: {ex}",
                instance=inst,
            )

    async def start_startup_incremental_plugins(
        self,
        *,
        stagger_sec: float = 2.0,
        stop_event: Any = None,
        today_provider: Callable[[], str] | None = None,
    ) -> list[str]:
        """每天首次打开应用后错峰自动运行增量插件；依赖未启动调试浏览器的插件转后台安静等待。"""
        return await self._schedule_startup_incremental_plugins(
            stagger_sec=stagger_sec,
            stop_event=stop_event,
            today_provider=today_provider,
        )

    async def shutdown_all(self) -> None:
        await self._stop_startup_incremental_watcher()
        tasks = [self.stop_all_instances(pid) for pid in list(self.plugins.keys())]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._cancel_library_emit_tasks()
