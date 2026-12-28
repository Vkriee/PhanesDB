"""Cats 爬虫插件发现、配置、Cookie 同步与启停调度路由。"""

from __future__ import annotations

import asyncio
import inspect
import os
import re

from typing import Any

from ..chrome_profiles import list_chrome_profiles_passive
from ..plugin_manager.helpers import (
    _deep_merge,
    _get_nested,
    extract_masked_schema_keys,
    probe_chrome_port_passive,
    restore_masked_secrets,
)
from ..plugin_sdk import apply_global_plugin_fallback
from .context import RequestContext
from .move_actions import handle_list_favorite_folders

_RE_PLUGIN_CFG = re.compile(r"^/api/plugins/([^/]+)/config$")
_RE_PLUGIN_SYNC = re.compile(r"^/api/plugins/([^/]+)/sync-cookies$")
_RE_PLUGIN_SYNC_COLLECTS = re.compile(r"^/api/plugins/([^/]+)/sync-collects$")
_RE_PLUGIN_FAV_FOLDERS = re.compile(r"^/api/plugins/([^/]+)/favorite-folders$")
_RE_PLUGIN_PREVIEWS = re.compile(r"^/api/plugins/([^/]+)/target-previews$")
_RE_PLUGIN_RESOLVE_TARGETS = re.compile(r"^/api/plugins/([^/]+)/resolve-targets$")
_RE_PLUGIN_ACTION = re.compile(r"^/api/plugins/([^/]+)/actions/([^/]+)$")
_RE_ACTION_NAME = re.compile(r"^[a-z0-9_]+$")
_RE_PLUGIN_CRAWL_TARGET = re.compile(r"^/api/plugins/([^/]+)/crawl-target$")
_RE_PLUGIN_QUEUE_ITEM = re.compile(r"^/api/plugins/([^/]+)/queue/([^/]+)$")
_RE_PLUGIN_QUEUE_CLEAR = re.compile(r"^/api/plugins/([^/]+)/queue/clear$")
_RE_PLUGIN_RESUME = re.compile(r"^/api/plugins/([^/]+)/resume$")
_RE_PLUGIN_ACT = re.compile(r"^/api/plugins/([^/]+)/(start|stop)$")
_RE_BEARER_TOKEN = re.compile(r"(?i)(\bBearer\s+)(?!\[REDACTED\])([^\s;,&'\"}\]]+)")


def _redact_action_error(
    raw_msg: str,
    effective_cfg: dict[str, Any],
    schema: dict[str, Any],
) -> str:
    """对插件动作异常文本做通用密钥脱敏，防止脱敏配置项或 Bearer 凭证泄露。"""
    text = str(raw_msg or "")
    if not text:
        return "插件动作执行失败"
    for dotted_key in extract_masked_schema_keys(schema):
        val = _get_nested(effective_cfg, dotted_key, "")
        if isinstance(val, str):
            secret = val.strip()
            if len(secret) >= 4:
                text = text.replace(secret, "[REDACTED]")
    text = _RE_BEARER_TOKEN.sub(r"\1[REDACTED]", text)
    return text


def _build_action_effective_config(
    plugin: Any,
    config_override: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """构造只读生效配置（不落盘）：合并前端内存覆盖项前强制还原脱敏哨兵，再回退全局配置。"""
    schema = plugin.load_schema()
    if isinstance(config_override, dict) and config_override:
        current = plugin.load_raw_config()
        sanitized = restore_masked_secrets(config_override, current, schema)
        merged = _deep_merge(current, sanitized)
        effective_cfg = apply_global_plugin_fallback(merged, project_root=plugin.project_root)
    else:
        effective_cfg = plugin.load_config(resolve_global=True)
    return (effective_cfg if isinstance(effective_cfg, dict) else {}), schema


async def handle_plugin_routes(ctx: RequestContext) -> bool:
    srv = ctx.server
    path = ctx.path
    method = ctx.method

    if path == "/api/plugins" and method == "GET":
        srv.plugin_manager.discover_plugins()
        plugins_payload = await asyncio.to_thread(srv.plugin_manager.list_plugins, probe_env=True)
        await ctx.send_json({"plugins": plugins_payload})
        return True

    if path == "/api/plugins/probe-chrome" and method == "POST":
        payload = ctx.json_body()
        addr = str(payload.get("addr") or "").strip()
        if not addr:
            pg = (srv.settings.get("plugins_global") or {}).get("chrome") or {}
            addr = str(pg.get("chrome_debug_addr") or "127.0.0.1:9222").strip() or "127.0.0.1:9222"
        env_info = await asyncio.to_thread(probe_chrome_port_passive, addr)
        for p in list(srv.plugin_manager.plugins.values()):
            if p.manifest.get("supports_browser_probe"):
                p._last_env = dict(env_info)
        srv.plugin_manager.on_cdp_status_changed()
        await ctx.send_json({"ok": True, "env": env_info})
        return True

    if path == "/api/plugins/chrome-profiles" and method == "GET":
        addr = ctx.q_str("addr", "").strip()
        if not addr:
            pg = (srv.settings.get("plugins_global") or {}).get("chrome") or {}
            addr = str(pg.get("chrome_debug_addr") or "127.0.0.1:9222").strip() or "127.0.0.1:9222"
        data = await asyncio.to_thread(list_chrome_profiles_passive, addr)
        await ctx.send_json({"ok": True, **data})
        return True

    if path == "/api/plugins/cdp-status" and method == "GET":
        # 纯内存只读快照，严禁主动探测或握手 9222
        await ctx.send_json({"ok": True, "status": srv.cdp_hub.get_status_snapshot()})
        return True

    if path == "/api/plugins/cdp-disconnect" and method == "POST":
        payload = ctx.json_body()
        addr = str(payload.get("addr") or "").strip() or None
        disconnected = await srv.cdp_hub.disconnect(addr=addr)
        await ctx.send_json(
            {
                "ok": True,
                "disconnected": disconnected,
                "status": srv.cdp_hub.get_status_snapshot(),
            }
        )
        return True

    m_p_cfg = _RE_PLUGIN_CFG.match(path)
    if m_p_cfg and method == "POST":
        pid = m_p_cfg.group(1)
        plugin = srv.plugin_manager.get_plugin(pid)
        old_lib = plugin.get_library_path()
        saved = await asyncio.to_thread(plugin.save_config, ctx.json_body())
        new_lib = plugin.get_library_path()
        lib_changed = os.path.normcase(old_lib) != os.path.normcase(new_lib)
        if hasattr(srv.db, "set_library_root"):
            lib_changed = srv.db.set_library_root(plugin.source, new_lib) or lib_changed
        serialized = srv.plugin_manager.serialize_plugin(plugin, probe_env=False)
        srv.broadcast_sync({"type": "plugin_updated", "data": serialized})
        if lib_changed:
            srv.broadcast_sync({"type": "library_updated", "plugin_id": pid, "data": {}})
        await ctx.send_json({"ok": True, "config": saved, "plugin": serialized})
        return True

    m_p_sync = _RE_PLUGIN_SYNC.match(path)
    if m_p_sync and method == "POST":
        pid = m_p_sync.group(1)
        res = await srv.plugin_manager.sync_plugin_cookies(pid)
        if isinstance(res, dict) and res.get("plugin"):
            srv.broadcast_sync({"type": "plugin_updated", "data": res["plugin"]})
        await ctx.send_json(res)
        return True

    m_p_col = _RE_PLUGIN_SYNC_COLLECTS.match(path)
    if m_p_col and method == "POST":
        pid = m_p_col.group(1)
        res = await srv.plugin_manager.sync_plugin_collects(pid)
        if isinstance(res, dict) and res.get("plugin"):
            srv.broadcast_sync({"type": "plugin_updated", "data": res["plugin"]})
        await ctx.send_json(res)
        return True

    m_p_prev = _RE_PLUGIN_PREVIEWS.match(path)
    if m_p_prev and method == "POST":
        pid = m_p_prev.group(1)
        plugin = srv.plugin_manager.get_plugin(pid)
        payload = ctx.json_body()
        raw_targets = payload.get("targets")
        handles: list[str] | None = (
            [str(t).strip() for t in raw_targets if str(t).strip()]
            if isinstance(raw_targets, list)
            else None
        )
        preview_limit = max(1, min(12, int(payload.get("preview_limit") or 6)))
        items = await asyncio.to_thread(
            srv.db.query_creators_by_handles,
            source=plugin.source,
            handles=handles,
            preview_limit=preview_limit,
        )
        await ctx.send_json({"ok": True, "source": plugin.source, "items": items})
        return True

    m_p_resolve = _RE_PLUGIN_RESOLVE_TARGETS.match(path)
    if m_p_resolve and method == "POST":
        pid = m_p_resolve.group(1)
        plugin = srv.plugin_manager.get_plugin(pid)
        payload = ctx.json_body()
        raw_text = str(payload.get("text") if payload.get("text") is not None else (payload.get("raw") or ""))
        list_key = str(payload.get("list_key") or "").strip()
        resolve_fn = plugin.get_hooks().get("resolve_targets")
        if resolve_fn is not None:
            cfg = await asyncio.to_thread(plugin.load_config)
            cfg_dict = cfg if isinstance(cfg, dict) else {}
            sig = inspect.signature(resolve_fn)
            accepts_list_key = "list_key" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if accepts_list_key:
                res = await resolve_fn(raw_text, cfg_dict, list_key=list_key)
            else:
                res = await resolve_fn(raw_text, cfg_dict)
            await ctx.send_json(
                {
                    "ok": True,
                    "targets": list(res.get("targets") or []),
                    "resolved": list(res.get("resolved") or []),
                    "failed": list(res.get("failed") or []),
                }
            )
            return True
        targets = [t.strip() for t in re.split(r"[\r\n,;，；\s]+", raw_text) if t.strip()]
        await ctx.send_json({"ok": True, "targets": targets, "resolved": [], "failed": []})
        return True

    m_p_action = _RE_PLUGIN_ACTION.match(path)
    if m_p_action and method == "POST":
        pid, action = m_p_action.group(1), m_p_action.group(2)
        if not _RE_ACTION_NAME.match(action):
            await ctx.send_json({"ok": False, "error": f"非法的插件动作名: {action}"}, status=400)
            return True
        try:
            plugin = srv.plugin_manager.get_plugin(pid)
        except KeyError as exc:
            await ctx.send_json({"ok": False, "error": str(exc)}, status=404)
            return True

        run_action_fn = plugin.get_hooks().get("run_action")
        if run_action_fn is None:
            await ctx.send_json({"ok": False, "error": f"插件 {pid} 未实现动作接口"}, status=404)
            return True

        body = ctx.json_body()
        if not isinstance(body, dict):
            await ctx.send_json({"ok": False, "error": "请求体必须为 JSON 对象"}, status=400)
            return True

        action_payload = body.get("payload")
        if action_payload is None:
            action_payload = {}
        if not isinstance(action_payload, dict):
            await ctx.send_json({"ok": False, "error": "payload 必须为 JSON 对象"}, status=400)
            return True

        config_override = body.get("config_override")
        if config_override is not None and not isinstance(config_override, dict):
            await ctx.send_json({"ok": False, "error": "config_override 必须为 JSON 对象"}, status=400)
            return True

        effective_cfg, schema = await asyncio.to_thread(
            _build_action_effective_config, plugin, config_override
        )
        action_ctx = {
            "plugin_id": plugin.id,
            "source": plugin.source,
            "plugin_dir": plugin.plugin_dir,
            "db_path": plugin.db_path,
            "library_path": await asyncio.to_thread(plugin.get_library_path),
            "project_root": plugin.project_root,
            "save_config": getattr(plugin, "save_config", None),
        }

        llm_timeout = _get_nested(effective_cfg, "llm.timeout_sec", 60)
        try:
            timeout_sec = max(60.0, min(240.0, float(llm_timeout or 60.0) + 60.0))
        except (TypeError, ValueError):
            timeout_sec = 180.0

        try:
            if inspect.iscoroutinefunction(run_action_fn):
                coro = run_action_fn(action, action_payload, effective_cfg, action_ctx)
                result = await asyncio.wait_for(coro, timeout=timeout_sec)
            else:
                raw_res = await asyncio.wait_for(
                    asyncio.to_thread(run_action_fn, action, action_payload, effective_cfg, action_ctx),
                    timeout=timeout_sec,
                )
                if inspect.isawaitable(raw_res):
                    result = await asyncio.wait_for(raw_res, timeout=timeout_sec)
                else:
                    result = raw_res
        except asyncio.TimeoutError:
            await ctx.send_json(
                {"ok": False, "error": f"插件动作 {action} 执行超时 ({timeout_sec:.0f}s)"},
                status=504,
            )
            return True
        except ValueError as exc:
            await ctx.send_json(
                {"ok": False, "error": _redact_action_error(str(exc), effective_cfg, schema)},
                status=400,
            )
            return True
        except KeyError as exc:
            await ctx.send_json(
                {"ok": False, "error": _redact_action_error(str(exc), effective_cfg, schema)},
                status=404,
            )
            return True
        except Exception as exc:
            await ctx.send_json(
                {"ok": False, "error": _redact_action_error(str(exc), effective_cfg, schema)},
                status=500,
            )
            return True

        response_payload: dict[str, Any] = {"ok": True, "status": "ok", "data": result}
        if isinstance(result, dict):
            if result.get("ok") is False and result.get("error"):
                result = {
                    **result,
                    "error": _redact_action_error(str(result.get("error")), effective_cfg, schema),
                }
                response_payload["data"] = result
            config_patch = result.get("config_patch")
            save_fn = getattr(plugin, "save_config", None)
            if (
                result.get("ok") is not False
                and isinstance(config_patch, dict)
                and config_patch
                and callable(save_fn)
            ):
                await asyncio.to_thread(save_fn, config_patch)
                serialized = srv.plugin_manager.serialize_plugin(plugin, probe_env=False)
                srv.broadcast_sync({"type": "plugin_updated", "data": serialized})
                response_payload["config_saved"] = True
                response_payload["plugin"] = serialized
                response_payload["config"] = (
                    serialized.get("config") if isinstance(serialized, dict) else {}
                )

        await ctx.send_json(response_payload)
        return True

    m_p_favs = _RE_PLUGIN_FAV_FOLDERS.match(path)
    if m_p_favs and method == "GET":
        pid = m_p_favs.group(1)
        await handle_list_favorite_folders(ctx, pid)
        return True

    m_p_crawl = _RE_PLUGIN_CRAWL_TARGET.match(path)
    if m_p_crawl and method == "POST":
        pid = m_p_crawl.group(1)
        payload = ctx.json_body()
        if not isinstance(payload, dict):
            await ctx.send_json({"ok": False, "error": "请求体必须为 JSON 对象"}, status=400)
            return True
        raw_targets = payload.get("targets")
        if isinstance(raw_targets, list):
            target_refs = [t for t in raw_targets if isinstance(t, dict)]
        elif isinstance(payload.get("target_ref"), dict):
            target_refs = [payload["target_ref"]]
        else:
            target_refs = []
        try:
            res = await srv.plugin_manager.enqueue_single_targets(
                pid,
                target_refs,
                mode=str(payload.get("mode") or "update"),
                trigger=str(payload.get("trigger") or "manual"),
                max_pages=payload.get("max_pages"),
            )
            await ctx.send_json(res)
        except KeyError as exc:
            await ctx.send_json({"ok": False, "error": str(exc)}, status=404)
        except ValueError as exc:
            await ctx.send_json({"ok": False, "error": str(exc)}, status=400)
        return True

    m_p_qclear = _RE_PLUGIN_QUEUE_CLEAR.match(path)
    if m_p_qclear and method == "POST":
        pid = m_p_qclear.group(1)
        try:
            res = await srv.plugin_manager.clear_plugin_queue(pid, reason="手动清空")
            await ctx.send_json(res)
        except KeyError as exc:
            await ctx.send_json({"ok": False, "error": str(exc)}, status=404)
        return True

    m_p_qitem = _RE_PLUGIN_QUEUE_ITEM.match(path)
    if m_p_qitem and method == "DELETE":
        pid, task_id = m_p_qitem.group(1), m_p_qitem.group(2)
        try:
            res = await srv.plugin_manager.remove_queued_task(pid, task_id)
            await ctx.send_json(res)
        except KeyError as exc:
            await ctx.send_json({"ok": False, "error": str(exc)}, status=404)
        return True

    m_p_resume = _RE_PLUGIN_RESUME.match(path)
    if m_p_resume and method == "POST":
        pid = m_p_resume.group(1)
        raw_payload = ctx.json_body()
        payload = raw_payload if isinstance(raw_payload, dict) else {}
        sync_cookies = bool(payload.get("sync_cookies", False))
        try:
            res = await srv.plugin_manager.resume_plugin(pid, sync_cookies=sync_cookies)
        except KeyError as exc:
            await ctx.send_json({"ok": False, "error": str(exc)}, status=404)
            return True
        except ValueError as exc:
            await ctx.send_json({"ok": False, "error": str(exc)}, status=400)
            return True
        if isinstance(res, dict) and res.get("plugin"):
            srv.broadcast_sync({"type": "plugin_updated", "data": res["plugin"]})
        if not isinstance(res, dict) or not res.get("ok"):
            err_text = str((res or {}).get("error") or "") if isinstance(res, dict) else ""
            if "未在运行" in err_text:
                status_code = 409
            elif sync_cookies:
                status_code = 502
            else:
                status_code = 400
            await ctx.send_json(
                res if isinstance(res, dict) else {"ok": False, "error": "恢复插件失败"},
                status=status_code,
            )
            return True
        await ctx.send_json(res)
        return True

    m_p_act = _RE_PLUGIN_ACT.match(path)
    if m_p_act and method == "POST":
        pid, act = m_p_act.group(1), m_p_act.group(2)
        raw_payload = ctx.json_body()
        payload = raw_payload if isinstance(raw_payload, dict) else {}
        try:
            if act == "start":
                st = await srv.plugin_manager.start_plugin(
                    pid,
                    mode=payload.get("mode"),
                    single_creator=payload.get("single_creator"),
                    max_pages=payload.get("max_pages"),
                )
                already_running = bool(st.pop("already_running", False))
                await ctx.send_json({"ok": True, "already_running": already_running, "status": st})
            else:
                clear_q = bool(payload.get("clear_queue", True))
                st = await srv.plugin_manager.stop_plugin(pid, clear_queue=clear_q)
                await ctx.send_json({"ok": True, "status": st})
        except KeyError as exc:
            await ctx.send_json({"ok": False, "error": str(exc)}, status=404)
        return True

    return False
