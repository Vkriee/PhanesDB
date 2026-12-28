# @role: 插件通用后台任务 REST API 路由（状态查询、启动、协作取消）
"""插件通用后台异步任务 REST API 薄路由层。

端点：
- GET  /api/plugins/{plugin_id}/jobs/{job_type}
- POST /api/plugins/{plugin_id}/jobs/{job_type}
- POST /api/plugins/{plugin_id}/jobs/{job_type}/cancel
"""

from __future__ import annotations

import re

from ..llm import LlmConfigError, redact_llm_secrets
from ..llm.batch_title_job import PluginJobConflictError, PluginJobNotFoundError
from .context import RequestContext

_RE_PLUGIN_JOB = re.compile(r"^/api/plugins/([^/]+)/jobs/([^/]+)$")
_RE_PLUGIN_JOB_CANCEL = re.compile(r"^/api/plugins/([^/]+)/jobs/([^/]+)/cancel$")
_RE_JOB_TYPE = re.compile(r"^[a-z0-9_]+$")


async def handle_plugin_jobs_routes(ctx: RequestContext) -> bool:
    """处理 /api/plugins/{id}/jobs/{job_type} 系列请求。"""
    srv = ctx.server
    path = ctx.path
    method = ctx.method

    m_cancel = _RE_PLUGIN_JOB_CANCEL.match(path)
    if m_cancel and method == "POST":
        pid, job_type = m_cancel.group(1), m_cancel.group(2)
        if not _RE_JOB_TYPE.match(job_type):
            await ctx.send_json({"ok": False, "error": "invalid_job_type"}, status=400)
            return True
        try:
            plugin = srv.plugin_manager.get_plugin(pid)
        except KeyError as exc:
            await ctx.send_json({"ok": False, "error": "plugin_not_found", "message": str(exc)}, status=404)
            return True
        try:
            snap = await srv.title_translate_job_manager.cancel_job(plugin.id, job_type)
        except PluginJobNotFoundError as exc:
            await ctx.send_json({"ok": False, "error": "job_not_found", "message": str(exc)}, status=404)
            return True
        await ctx.send_json({"ok": True, **snap})
        return True

    m_job = _RE_PLUGIN_JOB.match(path)
    if not m_job:
        return False

    pid, job_type = m_job.group(1), m_job.group(2)
    if not _RE_JOB_TYPE.match(job_type):
        await ctx.send_json({"ok": False, "error": "invalid_job_type"}, status=400)
        return True

    try:
        plugin = srv.plugin_manager.get_plugin(pid)
    except KeyError as exc:
        await ctx.send_json({"ok": False, "error": "plugin_not_found", "message": str(exc)}, status=404)
        return True

    if method == "GET":
        try:
            snap = await srv.title_translate_job_manager.get_status(plugin, job_type)
        except PluginJobNotFoundError as exc:
            await ctx.send_json({"ok": False, "error": "job_not_found", "message": str(exc)}, status=404)
            return True
        await ctx.send_json({"ok": True, **snap})
        return True

    if method == "POST":
        body = ctx.json_body()
        if not isinstance(body, dict):
            await ctx.send_json({"ok": False, "error": "invalid_request", "message": "请求体必须为 JSON 对象"}, status=400)
            return True

        payload = body.get("payload")
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            await ctx.send_json({"ok": False, "error": "invalid_request", "message": "payload 必须为 JSON 对象"}, status=400)
            return True

        config_override = body.get("config_override")
        if config_override is not None and not isinstance(config_override, dict):
            await ctx.send_json(
                {"ok": False, "error": "invalid_request", "message": "config_override 必须为 JSON 对象"},
                status=400,
            )
            return True

        action_params = body.get("action_params")
        if action_params is not None and not isinstance(action_params, dict):
            await ctx.send_json(
                {"ok": False, "error": "invalid_request", "message": "action_params 必须为 JSON 对象"},
                status=400,
            )
            return True

        try:
            snap = await srv.title_translate_job_manager.start_job(
                plugin,
                job_type,
                payload=payload,
                config_override=config_override,
                action_params=action_params,
            )
        except PluginJobNotFoundError as exc:
            await ctx.send_json({"ok": False, "error": "job_not_found", "message": str(exc)}, status=404)
            return True
        except PluginJobConflictError as exc:
            await ctx.send_json(
                {
                    "ok": False,
                    "error": "job_already_running",
                    "message": str(exc),
                    "active_job_id": exc.active_job_id,
                },
                status=409,
            )
            return True
        except LlmConfigError as exc:
            await ctx.send_json(
                {"ok": False, "error": "llm_not_configured", "message": redact_llm_secrets(str(exc))},
                status=400,
            )
            return True
        except ValueError as exc:
            await ctx.send_json(
                {"ok": False, "error": "invalid_request", "message": redact_llm_secrets(str(exc))},
                status=400,
            )
            return True

        await ctx.send_json({"ok": True, **snap}, status=202)
        return True

    return False


__all__ = ["handle_plugin_jobs_routes"]
