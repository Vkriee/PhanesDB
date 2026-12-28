"""Hunter 会话 CRUD、哈基米策略对话与捕猎进程控制路由 (core/routes/hunter/session_routes.py)。"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from ..context import RequestContext
from .context import _attach_runtime_state, _load_hunter_modules, cleanup_session_folders

_RE_SESSION = re.compile(r"^/api/plugins/hunter/sessions/([^/]+)$")
_RE_SESSION_SUB = re.compile(r"^/api/plugins/hunter/sessions/([^/]+)/(messages|chat|results|start|pause|stop)$")


async def handle_hunter_session_routes(
    ctx: RequestContext,
    plugin: Any,
    store: Any,
) -> bool:
    srv = ctx.server
    path = ctx.path
    method = ctx.method

    # 1. 会话列表与新建
    if path == "/api/plugins/hunter/sessions":
        if method == "GET":
            include_archived = ctx.q_str("include_archived") in ("1", "true")
            sessions = await asyncio.to_thread(store.list_sessions, include_archived=include_archived)
            enriched = [_attach_runtime_state(plugin, s) for s in sessions]
            await ctx.send_json({"sessions": enriched})
            return True
        if method == "POST":
            body = ctx.json_body()
            created = await asyncio.to_thread(
                store.create_session,
                title=body.get("title"),
                policy=body.get("policy"),
            )
            enriched = _attach_runtime_state(plugin, created)
            srv.broadcast_sync(
                {
                    "type": "hunt_session_updated",
                    "plugin_id": "hunter",
                    "session_id": created["id"],
                    "data": {"action": "created", "session": enriched},
                }
            )
            await ctx.send_json({"ok": True, "session": enriched})
            return True

    # 2. 单会话读取、更新与删除
    m_s = _RE_SESSION.match(path)
    if m_s:
        sid = m_s.group(1)
        if method == "GET":
            sess = await asyncio.to_thread(store.get_session, sid)
            if sess is None:
                await ctx.send_json({"error": "会话不存在"}, status=404)
                return True
            await ctx.send_json({"session": _attach_runtime_state(plugin, sess)})
            return True
        if method == "PATCH":
            body = ctx.json_body()
            updated = await asyncio.to_thread(store.update_session, sid, body)
            if updated is None:
                await ctx.send_json({"error": "会话不存在"}, status=404)
                return True
            enriched = _attach_runtime_state(plugin, updated)
            srv.broadcast_sync(
                {
                    "type": "hunt_session_updated",
                    "plugin_id": "hunter",
                    "session_id": sid,
                    "data": {"action": "updated", "session": enriched},
                }
            )
            await ctx.send_json({"ok": True, "session": enriched})
            return True
        if method == "DELETE":
            sess_before = await asyncio.to_thread(store.get_session, sid)
            if sid in plugin.instances and plugin.instances[sid].is_running():
                await srv.plugin_manager.stop_plugin("hunter", instance_id=sid)
            deleted = await asyncio.to_thread(store.delete_session, sid)
            if not deleted:
                await ctx.send_json({"error": "会话不存在"}, status=404)
                return True
            await asyncio.to_thread(cleanup_session_folders, plugin.plugin_dir, sid, sess_before)
            srv.broadcast_sync(
                {
                    "type": "hunt_session_updated",
                    "plugin_id": "hunter",
                    "session_id": sid,
                    "data": {"action": "deleted", "session_id": sid},
                }
            )
            await ctx.send_json({"ok": True, "deleted": True})
            return True

    # 3. 会话子资源：messages / chat / results / start / pause / stop
    m_sub = _RE_SESSION_SUB.match(path)
    if m_sub:
        sid, action = m_sub.group(1), m_sub.group(2)
        sess = await asyncio.to_thread(store.get_session, sid)
        if sess is None:
            await ctx.send_json({"error": "会话不存在"}, status=404)
            return True

        if action == "messages" and method == "GET":
            lim = ctx.q_int("limit", 100)
            before_id = ctx.q_int("before_id", 0)
            msgs = await asyncio.to_thread(store.list_messages, sid, limit=lim, before_id=before_id)
            await ctx.send_json({"messages": msgs})
            return True

        if action == "results" and method == "GET":
            dec = ctx.q_str("decision") or None
            lim = ctx.q_int("limit", 200)
            items = await asyncio.to_thread(store.list_candidates, sid, decision=dec, limit=lim)
            await ctx.send_json({"items": items})
            return True

        if action == "chat" and method == "POST":
            body = ctx.json_body()
            content = str(body.get("content") or "").strip()
            if not content:
                await ctx.send_json({"error": "消息内容不能为空"}, status=400)
                return True
            attached = body.get("attached_work_ids") or []
            user_msg = await asyncio.to_thread(
                store.add_message,
                sid,
                "user",
                content,
                attached_work_ids=attached,
            )
            history = await asyncio.to_thread(store.list_messages, sid, limit=20)
            _, chat_mod, _ = _load_hunter_modules(plugin.plugin_dir)
            cfg = plugin.load_config()
            stream_msg_id = f"stream_{user_msg['id']}"

            def _emit_delta(chunk: str) -> None:
                srv.broadcast_sync(
                    {
                        "type": "hunt_chat_delta",
                        "plugin_id": "hunter",
                        "session_id": sid,
                        "data": {
                            "session_id": sid,
                            "message_id": stream_msg_id,
                            "delta": chunk,
                        },
                    }
                )

            reply_text, next_policy, applied_diff = await chat_mod.run_hajimi_chat(
                user_message=content,
                history=history[:-1],
                current_policy=sess["policy"],
                plugin_config=cfg,
                on_delta=_emit_delta,
            )
            updated = await asyncio.to_thread(store.update_session, sid, {"policy": next_policy})
            assistant_msg = await asyncio.to_thread(
                store.add_message,
                sid,
                "assistant",
                reply_text,
                policy_diff=applied_diff,
            )
            enriched = _attach_runtime_state(plugin, updated or sess)
            srv.broadcast_sync(
                {
                    "type": "hunt_session_updated",
                    "plugin_id": "hunter",
                    "session_id": sid,
                    "data": {"action": "updated", "session": enriched},
                }
            )
            await ctx.send_json(
                {
                    "ok": True,
                    "user_message": user_msg,
                    "assistant_message": assistant_msg,
                    "session": enriched,
                    "policy_diff": applied_diff,
                }
            )
            return True

        if action == "start" and method == "POST":
            try:
                st = await srv.plugin_manager.start_plugin(
                    "hunter",
                    mode="once",
                    instance_id=sid,
                    extra_args=["--session-id", sid],
                )
            except RuntimeError as ex:
                await ctx.send_json({"error": str(ex)}, status=409)
                return True
            await ctx.send_json({"ok": True, "status": st})
            return True

        if action == "pause" and method == "POST":
            inst = plugin.instances.get(sid)
            if inst is None or not inst.is_running():
                await ctx.send_json({"error": "当前会话未在运行"}, status=400)
                return True
            is_paused = inst.status.get("state") == "paused"
            cmd = "RESUME" if is_paused else "PAUSE"
            inst.status["state"] = "running" if is_paused else "paused"
            await srv.plugin_manager.send_command("hunter", cmd, instance_id=sid)
            await ctx.send_json({"ok": True, "paused": not is_paused, "status": inst.status})
            return True

        if action == "stop" and method == "POST":
            st = await srv.plugin_manager.stop_plugin("hunter", instance_id=sid)
            await asyncio.to_thread(store.update_session, sid, {"stats": {"mascot_state": "waiting"}})
            srv.broadcast_sync(
                {
                    "type": "hunt_mascot_state",
                    "plugin_id": "hunter",
                    "session_id": sid,
                    "data": {"session_id": sid, "mascot_state": "aborted"},
                }
            )
            await ctx.send_json({"ok": True, "status": st})
            return True

    return False
