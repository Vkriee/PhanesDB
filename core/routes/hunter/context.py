"""Hunter 路由共享上下文、惰性模块加载、事件钩子与暂存目录清理 (core/routes/hunter/context.py)。"""

from __future__ import annotations

import os
import shutil
from typing import Any


def _is_strictly_inside(path: str, root: str) -> bool:
    try:
        abs_p = os.path.abspath(path)
        abs_r = os.path.abspath(root)
        return abs_p != abs_r and os.path.commonpath([abs_p, abs_r]) == abs_r
    except ValueError:
        return False


def cleanup_session_folders(
    plugin_dir: str,
    sid: str,
    session: dict[str, Any] | None = None,
) -> list[str]:
    """删除会话时同步清理该会话的 staging 暂存目录。"""
    removed: list[str] = []
    staging_root = os.path.abspath(os.path.join(plugin_dir, "data", "staging"))
    target = os.path.abspath(os.path.join(staging_root, sid))
    if _is_strictly_inside(target, staging_root) and os.path.isdir(target):
        shutil.rmtree(target, ignore_errors=True)
        removed.append(target)
    return removed


_hunter_modules_cache: dict[str, Any] = {}


def _load_hunter_modules(plugin_dir: str) -> tuple[Any, Any, Any]:
    """按包路径惰性加载 plugins/hunter 各业务模块，零冷启动开销，完整支持子包相对导入。"""
    if "store_mod" not in _hunter_modules_cache:
        import importlib
        import sys

        project_root = os.path.abspath(os.path.join(plugin_dir, "..", ".."))
        if project_root not in sys.path:
            sys.path.insert(0, project_root)

        _hunter_modules_cache["store_mod"] = importlib.import_module("plugins.hunter.session_store")
        _hunter_modules_cache["chat_mod"] = importlib.import_module("plugins.hunter.chat_service")
        _hunter_modules_cache["promote_mod"] = importlib.import_module("plugins.hunter.promote_service")
        _hunter_modules_cache["tag_resolver_mod"] = importlib.import_module("plugins.hunter.tag_resolver")
    return (
        _hunter_modules_cache["store_mod"],
        _hunter_modules_cache["chat_mod"],
        _hunter_modules_cache["promote_mod"],
    )


def _get_hunter_store(srv: Any):
    plugin = srv.plugin_manager.get_plugin("hunter")
    store_mod, _, _ = _load_hunter_modules(plugin.plugin_dir)
    store = getattr(srv, "_hunter_session_store", None)
    if store is None:
        db_path = os.path.join(plugin.plugin_dir, "data", "hunter_sessions.db")
        store = store_mod.HunterSessionStore(db_path)
        srv._hunter_session_store = store
        _register_hunter_event_hooks(srv, store)
    return plugin, store


def _register_hunter_event_hooks(srv: Any, store: Any) -> None:
    def _on_mascot_state(_plugin: Any, inst: Any, data: dict[str, Any]) -> None:
        sid = str(data.get("session_id") or inst.instance_id or "")
        mstate = str(data.get("mascot_state") or "waiting")
        if sid and sid != "default":
            store.update_session(sid, {"stats": {"mascot_state": mstate}})
        srv.broadcast_sync(
            {
                "type": "hunt_mascot_state",
                "plugin_id": "hunter",
                "session_id": sid,
                "data": {
                    "session_id": sid,
                    "mascot_state": mstate,
                    "cooldown_sec": data.get("cooldown_sec"),
                },
            }
        )

    def _on_candidate_added(_plugin: Any, inst: Any, data: dict[str, Any]) -> None:
        sid = str(data.get("session_id") or inst.instance_id or "")
        cand = data.get("candidate")
        if sid and cand:
            srv.broadcast_sync(
                {
                    "type": "hunt_candidate_added",
                    "plugin_id": "hunter",
                    "session_id": sid,
                    "data": {"session_id": sid, "candidate": cand},
                }
            )

    srv.plugin_manager.register_event_handler("hunt_mascot_state", _on_mascot_state)
    srv.plugin_manager.register_event_handler("hunt_candidate_added", _on_candidate_added)


def _attach_runtime_state(plugin: Any, session: dict[str, Any]) -> dict[str, Any]:
    sid = session["id"]
    inst = plugin.instances.get(sid)
    running = bool(inst and inst.is_running())
    out = dict(session)
    out["running"] = running
    out["runtime_state"] = inst.status.get("state", "stopped") if inst else "stopped"
    if not running and out.get("stats", {}).get("mascot_state") in ("starting", "hunting", "paused", "chewing_gum"):
        out["stats"] = {**out["stats"], "mascot_state": "waiting"}
    try:
        tr_mod = _hunter_modules_cache.get("tag_resolver_mod")
        if tr_mod is not None:
            out["tag_previews"] = tr_mod.default_tag_resolver().build_policy_previews(out.get("policy"))
    except Exception:
        pass
    return out
