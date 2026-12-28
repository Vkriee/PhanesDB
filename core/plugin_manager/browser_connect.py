"""Core 前置浏览器 CDP 连接与就绪后再启动爬虫辅助 (core/plugin_manager/browser_connect.py)。

@role: core.plugin_manager.browser_connect

职责：
- 依赖调试浏览器的插件启动时，由 Core 统一经 `CDPHub` 发起浏览器连接；
- 连接未就绪或等待远程调试授权超时时持续在 Core 侧重试（可被 `stop_plugin` / `shutdown_all` 随时取消），
  绝不提前拉起爬虫子进程导致爬虫自身建连失败报错退出；
- 浏览器连接成功后持锁原子校验槽位未取消，再真正拉起爬虫子进程。
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

from .helpers import (
    DEFAULT_INSTANCE_ID,
    plugin_requires_debug_browser,
    resolve_plugin_chrome_target,
)
from .models import ManagedPlugin, PluginInstance


async def _invoke_cdp_connector(
    connector: Any,
    addr: str,
    user_dir: str,
    *,
    open_timeout: float,
) -> Any:
    """兼容 `CDPHub.acquire_upstream` 与精简签名的测试桩。"""
    try:
        sig = inspect.signature(connector)
        params = list(sig.parameters.values())
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        pos_params = [
            p
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        kwargs: dict[str, Any] = {}
        if has_var_kw or "open_timeout" in sig.parameters:
            kwargs["open_timeout"] = float(open_timeout)
        if has_var_pos or len(pos_params) >= 2:
            res = connector(addr, user_dir, **kwargs)
        elif len(pos_params) == 1:
            res = connector(addr, **kwargs)
        else:
            res = connector(**kwargs)
    except (TypeError, ValueError):
        res = connector(addr, user_dir, open_timeout=float(open_timeout))
    if inspect.isawaitable(res):
        return await res
    return res


def _format_connect_warn(addr: str, exc: Exception, retry_sec: float) -> str:
    err_text = str(exc).strip()
    is_timeout = isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timed out" in err_text.lower()
    wait_txt = f"{retry_sec:.0f}s" if retry_sec >= 1.0 else f"{retry_sec:.1f}s"
    if is_timeout:
        return (
            f"核心等待浏览器远程调试授权超时 ({addr})，将在 {wait_txt} 后重试，"
            "请在浏览器弹出的提示中点击【允许】（点击停止可取消）..."
        )
    short_err = err_text if err_text else type(exc).__name__
    if len(short_err) > 160:
        short_err = short_err[:157] + "..."
    return (
        f"核心暂未连上调试浏览器 ({addr}：{short_err})，将在 {wait_txt} 后自动重试，"
        "请确认浏览器已开启远程调试（点击停止可取消）..."
    )


async def _reset_stopped_locked(
    manager: Any,
    plugin: ManagedPlugin,
    inst: PluginInstance,
    *,
    clear_queue: bool = False,
) -> None:
    iid = inst.instance_id
    inst.status["state"] = "stopped"
    inst.status["single_creator"] = None
    inst.status["verification"] = None
    if iid == DEFAULT_INSTANCE_ID:
        inst.meta.pop("stop_reason", None)
        inst.active_task = None
        if clear_queue and inst.task_queue:
            inst.task_queue.clear()
        manager.sync_instance_queue_status(plugin, inst)
    if not iid.startswith("__"):
        manager._emit_ws("plugin_status", plugin.id, inst.status, instance_id=iid)
        if iid != DEFAULT_INSTANCE_ID:
            manager._sync_multi_instance_status(plugin)


def should_preconnect_browser(manager: Any, plugin: ManagedPlugin, inst: PluginInstance, cfg: dict[str, Any]) -> bool:
    """判断本次启动是否应先由 Core 经 CDPHub 建连调试浏览器后再启动子进程。"""
    if getattr(manager, "cdp_connector", None) is None or inst.instance_id.startswith("__"):
        return False
    if not plugin_requires_debug_browser(plugin, cfg):
        return False
    addr, user_dir = resolve_plugin_chrome_target(plugin, cfg)
    return not manager._is_cdp_connected(addr, user_dir)


def cancel_browser_connect_locked(
    manager: Any,
    plugin: ManagedPlugin,
    inst: PluginInstance,
    proc: Any,
) -> tuple[asyncio.Task[Any] | None, dict[str, Any]]:
    """持锁清理未启动子进程时的等待连接任务并广播停止态，返回 `(待等待取消的任务, status)`。"""
    iid = inst.instance_id
    connect_task = inst.connect_task
    had_connect = connect_task is not None and not connect_task.done()
    if had_connect and connect_task is not None:
        inst.connect_task = None
        connect_task.cancel()
    if inst.process is proc:
        inst.process = None
    inst.status["state"] = "stopped"
    inst.status["single_creator"] = None
    inst.status["verification"] = None
    if iid == DEFAULT_INSTANCE_ID:
        if had_connect:
            manager._handle_default_slot_exit_queue(plugin, inst, None)
        else:
            inst.meta.pop("stop_reason", None)
            inst.active_task = None
            manager.sync_instance_queue_status(plugin, inst)
    if had_connect:
        slot_desc = f" [槽位={iid}]" if iid != DEFAULT_INSTANCE_ID else ""
        manager._append_log(plugin, "INFO", f"已取消等待调试浏览器连接，爬虫未启动{slot_desc}", instance=inst)
    if not iid.startswith("__"):
        manager._emit_ws("plugin_status", plugin.id, inst.status, instance_id=iid)
        if iid != DEFAULT_INSTANCE_ID:
            manager._sync_multi_instance_status(plugin)
    return (connect_task if had_connect else None), inst.status


async def wait_and_connect_browser_then_spawn(
    manager: Any,
    plugin: ManagedPlugin,
    inst: PluginInstance,
    *,
    cmd: list[str],
    child_env: dict[str, str],
    eff_mode: str,
    single_creator: str | None,
) -> None:
    """由 Core 先行连接调试浏览器，连接成功后原子拉起爬虫子进程。"""
    current_task = asyncio.current_task()
    wake_ev = asyncio.Event()
    wake_events: set[asyncio.Event] | None = getattr(manager, "_browser_connect_wake_events", None)
    if isinstance(wake_events, set):
        wake_events.add(wake_ev)

    iid = inst.instance_id
    open_timeout = max(0.5, float(getattr(manager, "_browser_connect_open_timeout_sec", 60.0)))
    retry_sec = max(0.05, float(getattr(manager, "_browser_connect_retry_sec", 3.0)))
    logged_addr: str | None = None
    last_warn_msg = ""

    try:
        while True:
            if inst.connect_task is not current_task:
                return

            cur_cfg = plugin.load_config(resolve_global=True)
            if not plugin_requires_debug_browser(plugin, cur_cfg):
                manager._append_log(
                    plugin,
                    "INFO",
                    f"检测到 {plugin.name} 当前配置无需调试浏览器，正在直接启动爬虫...",
                    instance=inst,
                )
                break

            addr, user_dir = resolve_plugin_chrome_target(plugin, cur_cfg)
            if manager._is_cdp_connected(addr, user_dir):
                plugin._last_env = {"ready": True, "addr": addr, "mode": "cdp_hub", "browser": "Chrome"}
                manager._append_log(
                    plugin,
                    "INFO",
                    f"核心已复用调试浏览器连接 ({addr})，正在启动 {plugin.name} 爬虫...",
                    instance=inst,
                )
                break

            if logged_addr != addr:
                logged_addr = addr
                last_warn_msg = ""
                manager._append_log(
                    plugin,
                    "INFO",
                    f"正在由核心连接调试浏览器 CDP ({addr})，首次连接若弹出远程调试授权提示请点击【允许】，"
                    f"连接成功后将自动启动 {plugin.name} 爬虫（点击停止可取消）...",
                    instance=inst,
                )

            try:
                await _invoke_cdp_connector(
                    manager.cdp_connector,
                    addr,
                    user_dir,
                    open_timeout=open_timeout,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                err_text = str(exc)
                if "CDP Hub 正在关闭" in err_text:
                    lock = manager._get_instance_lock(plugin.id, iid)
                    async with lock:
                        if inst.connect_task is not current_task:
                            return
                        inst.connect_task = None
                        manager._append_log(
                            plugin,
                            "INFO",
                            "核心正在关闭，已取消等待调试浏览器连接",
                            instance=inst,
                        )
                        await _reset_stopped_locked(manager, plugin, inst, clear_queue=True)
                    return

                warn_msg = _format_connect_warn(addr, exc, retry_sec)
                if warn_msg != last_warn_msg:
                    last_warn_msg = warn_msg
                    manager._append_log(plugin, "WARN", warn_msg, instance=inst)

                wake_ev.clear()
                try:
                    await asyncio.wait_for(wake_ev.wait(), timeout=retry_sec)
                except asyncio.TimeoutError:
                    pass
                continue

            if inst.connect_task is not current_task:
                return

            plugin._last_env = {"ready": True, "addr": addr, "mode": "cdp_hub", "browser": "Chrome"}
            manager._append_log(
                plugin,
                "INFO",
                f"核心已成功连接调试浏览器 ({addr})，正在启动 {plugin.name} 爬虫...",
                instance=inst,
            )
            break

        lock = manager._get_instance_lock(plugin.id, iid)
        async with lock:
            if inst.connect_task is not current_task:
                return
            inst.connect_task = None
            if inst.process is not None and inst.process.returncode is None:
                return
            try:
                await manager._spawn_plugin_process_locked(
                    plugin,
                    inst,
                    cmd=cmd,
                    child_env=child_env,
                    eff_mode=eff_mode,
                    single_creator=single_creator,
                )
            except Exception as exc:
                manager._append_log(
                    plugin,
                    "ERROR",
                    f"浏览器已连接，但启动 {plugin.name} 爬虫子进程失败: {exc}",
                    instance=inst,
                )
                await _reset_stopped_locked(manager, plugin, inst, clear_queue=False)
    except asyncio.CancelledError:
        raise
    finally:
        if isinstance(wake_events, set):
            wake_events.discard(wake_ev)
        if inst.connect_task is current_task:
            inst.connect_task = None
