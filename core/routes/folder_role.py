"""创作者文件夹角色标注与「长期同步」配置关联路由 (core/routes/folder_role.py)。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from ..db.scanner_local import LOCAL_SOURCE_ID
from .context import RequestContext

logger = logging.getLogger(__name__)

FOLDER_ROLE_LABELS: dict[str, str] = {
    "likes": "收藏",
    "favorite_folder": "收藏夹",
    "target_list": "目标列表",
    "local": "本地",
    "hunter": "",
    "unlinked": "",
}

_FAVORITE_FOLDER_KINDS = frozenset(
    {"favcat", "collect", "favorite_folder", "favorites", "local_favorites"}
)
_LIKES_KINDS = frozenset({"likes", "uncategorized_favorites", "bookmarks"})
_EXPLICIT_ROLES = frozenset(
    {"hunter", "local", "likes", "favorite_folder", "target_list"}
)


def _get_hook(hooks: Any, name: str) -> Any | None:
    if hooks is None:
        return None
    getter = getattr(hooks, "get", None)
    if callable(getter):
        try:
            fn = getter(name)
            return fn if callable(fn) else None
        except Exception:
            return None
    fn = getattr(hooks, name, None)
    return fn if callable(fn) else None


def _has_hook(hooks: Any, name: str) -> bool:
    if hooks is None:
        return False
    has_fn = getattr(hooks, "has", None)
    if callable(has_fn):
        try:
            return bool(has_fn(name))
        except Exception:
            return False
    return _get_hook(hooks, name) is not None


def _resolve_plugin_manager(ctx_or_srv: Any) -> Any | None:
    if ctx_or_srv is None:
        return None
    if hasattr(ctx_or_srv, "get_plugin"):
        return ctx_or_srv
    srv = getattr(ctx_or_srv, "server", ctx_or_srv)
    return getattr(srv, "plugin_manager", None)


def _load_plugin_config_snapshot(plugin: Any) -> dict[str, Any]:
    if plugin is None:
        return {}
    for attr in ("load_raw_config", "load_config"):
        fn = getattr(plugin, attr, None)
        if callable(fn):
            try:
                cfg = fn()
                return cfg if isinstance(cfg, dict) else {}
            except Exception as exc:
                logger.warning("读取插件配置快照失败 (%s): %s", getattr(plugin, "id", "?"), exc)
                return {}
    return {}


def _load_source_bundle(
    pm: Any | None,
    source: str,
    cache: dict[str, tuple[Any | None, dict[str, Any], Any | None, dict[str, Any]]],
) -> tuple[Any | None, dict[str, Any], Any | None, dict[str, Any]]:
    if source in cache:
        return cache[source]
    if pm is None or not source or source == LOCAL_SOURCE_ID:
        bundle: tuple[Any | None, dict[str, Any], Any | None, dict[str, Any]] = (None, {}, None, {})
        cache[source] = bundle
        return bundle
    plugin = None
    try:
        plugin = pm.get_plugin(source)
    except Exception:
        plugin = None
    manifest = getattr(plugin, "manifest", None)
    manifest_dict = manifest if isinstance(manifest, dict) else {}
    hooks = None
    if plugin is not None and callable(getattr(plugin, "get_hooks", None)):
        try:
            hooks = plugin.get_hooks()
        except Exception as exc:
            logger.warning("加载插件 Hook 失败 (%s): %s", source, exc)
            hooks = None
    cfg = _load_plugin_config_snapshot(plugin) if (plugin is not None and not manifest_dict.get("hide_generic_controls")) else {}
    bundle = (plugin, manifest_dict, hooks, cfg)
    cache[source] = bundle
    return bundle


def annotate_creator_folder_role(
    creator_info: dict[str, Any],
    source: str,
    config: dict[str, Any] | None,
    hooks: Any,
    *,
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """解析单个创作者文件夹的统一角色标注 4 字段（纯内存计算，异常安全降级）。"""
    src = str(source or (creator_info or {}).get("source") or "").strip().lower()
    if src == LOCAL_SOURCE_ID:
        return {
            "folder_role": "local",
            "folder_role_label": FOLDER_ROLE_LABELS["local"],
            "in_target_list": False,
            "can_link_to_config": False,
        }

    manifest_dict = manifest if isinstance(manifest, dict) else {}
    if bool(manifest_dict.get("hide_generic_controls")):
        return {
            "folder_role": "hunter",
            "folder_role_label": FOLDER_ROLE_LABELS["hunter"],
            "in_target_list": False,
            "can_link_to_config": False,
        }

    cfg = config if isinstance(config, dict) else {}
    info = creator_info if isinstance(creator_info, dict) else {}

    is_likes_flag = False
    explicit_role = ""
    role_fn = _get_hook(hooks, "resolve_folder_role")
    if role_fn is not None:
        try:
            role_res = role_fn(info, cfg) or {}
            if isinstance(role_res, dict):
                is_likes_flag = bool(role_res.get("is_likes_folder"))
                explicit_role = str(
                    role_res.get("folder_role")
                    or role_res.get("role")
                    or role_res.get("folder_kind")
                    or ""
                ).strip().lower()
        except Exception as exc:
            logger.warning("resolve_folder_role 降级 (%s): %s", src or "?", exc)
            is_likes_flag = False
            explicit_role = ""

    in_target_list = False
    link_kind = "none"
    inspect_fn = _get_hook(hooks, "inspect_folder_config_link")
    if inspect_fn is not None:
        try:
            link_res = inspect_fn(info, cfg) or {}
            if isinstance(link_res, dict):
                in_target_list = bool(link_res.get("in_target_list"))
                link_kind = str(link_res.get("kind") or "none").strip().lower()
        except Exception as exc:
            logger.warning("inspect_folder_config_link 降级 (%s): %s", src or "?", exc)
            in_target_list = False
            link_kind = "none"

    if explicit_role in _EXPLICIT_ROLES:
        folder_role = explicit_role
    elif link_kind == "local_favorites":
        folder_role = "favorite_folder"
    elif is_likes_flag:
        if link_kind in _FAVORITE_FOLDER_KINDS:
            folder_role = "favorite_folder"
        elif link_kind in _LIKES_KINDS:
            folder_role = "likes"
        elif bool(manifest_dict.get("supports_move_favorite")):
            handle_low = str(info.get("handle") or "").strip().lower()
            folder_role = "likes" if handle_low == "favorites" else "favorite_folder"
        else:
            folder_role = "likes"
    elif in_target_list:
        if link_kind in _FAVORITE_FOLDER_KINDS:
            folder_role = "favorite_folder"
        elif link_kind in _LIKES_KINDS:
            folder_role = "likes"
        else:
            folder_role = "target_list"
    else:
        folder_role = "unlinked"

    has_link_hook = _has_hook(hooks, "link_folder_to_config")
    can_link_to_config = bool(
        folder_role == "unlinked"
        and not in_target_list
        and has_link_hook
    )

    return {
        "folder_role": folder_role,
        "folder_role_label": FOLDER_ROLE_LABELS.get(folder_role, ""),
        "in_target_list": in_target_list,
        "can_link_to_config": can_link_to_config,
    }


def annotate_single_creator(ctx_or_srv: Any, creator_info: dict[str, Any]) -> dict[str, Any]:
    """为单个创作者详情返回角色标注 4 字段字典。"""
    pm = _resolve_plugin_manager(ctx_or_srv)
    src = str((creator_info or {}).get("source") or "").strip().lower()
    cache: dict[str, tuple[Any | None, dict[str, Any], Any | None, dict[str, Any]]] = {}
    _, manifest_dict, hooks, cfg = _load_source_bundle(pm, src, cache)
    return annotate_creator_folder_role(creator_info, src, cfg, hooks, manifest=manifest_dict)


def annotate_creators_list(
    creators: list[dict[str, Any]],
    ctx_or_srv: Any,
    *,
    _cache: dict[str, tuple[Any | None, dict[str, Any], Any | None, dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """批量为创作者列表附加 4 个角色标注字段（按 source 仅加载一次配置快照，返回浅拷贝列表）。"""
    if not creators:
        return []
    pm = _resolve_plugin_manager(ctx_or_srv)
    cache = _cache if _cache is not None else {}
    out: list[dict[str, Any]] = []
    for item in creators:
        if not isinstance(item, dict):
            continue
        src = str(item.get("source") or "").strip().lower()
        _, manifest_dict, hooks, cfg = _load_source_bundle(pm, src, cache)
        ann = annotate_creator_folder_role(item, src, cfg, hooks, manifest=manifest_dict)
        out.append({**item, **ann})
    return out


def annotate_creators_tree(
    tree: dict[str, list[dict[str, Any]]],
    ctx_or_srv: Any,
) -> dict[str, list[dict[str, Any]]]:
    """为 creators_tree 全部站点分组批量附加 4 个角色标注字段（跨分组共享单次配置快照）。"""
    if not isinstance(tree, dict) or not tree:
        return {}
    pm = _resolve_plugin_manager(ctx_or_srv)
    cache: dict[str, tuple[Any | None, dict[str, Any], Any | None, dict[str, Any]]] = {}
    out: dict[str, list[dict[str, Any]]] = {}
    for src_key, items in tree.items():
        if not isinstance(items, list):
            continue
        annotated_items: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            src = str(item.get("source") or src_key or "").strip().lower()
            _, manifest_dict, hooks, cfg = _load_source_bundle(pm, src, cache)
            ann = annotate_creator_folder_role(item, src, cfg, hooks, manifest=manifest_dict)
            annotated_items.append({**item, **ann})
        out[src_key] = annotated_items
    return out


def _broadcast_plugin_updated(srv: Any, plugin: Any) -> None:
    try:
        serialized = srv.plugin_manager.serialize_plugin(plugin, probe_env=False)
        srv.broadcast_sync({"type": "plugin_updated", "data": serialized})
    except Exception:
        pass


def _execute_link_config_sync(
    plugin: Any,
    manifest_dict: dict[str, Any],
    hooks: Any,
    link_fn: Any,
    detail: dict[str, Any],
    source: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw_cfg = _load_plugin_config_snapshot(plugin)
    link_res = link_fn(detail, raw_cfg)
    if not isinstance(link_res, dict):
        return (
            {
                "ok": False,
                "changed": False,
                "already_linked": False,
                "config_patch": {},
                "summary": "",
                "reason": "插件返回格式无效",
            },
            annotate_creator_folder_role(detail, source, raw_cfg, hooks, manifest=manifest_dict),
        )
    if not link_res.get("ok"):
        return (
            link_res,
            annotate_creator_folder_role(detail, source, raw_cfg, hooks, manifest=manifest_dict),
        )
    effective_cfg = raw_cfg
    patch = link_res.get("config_patch")
    if link_res.get("changed") and isinstance(patch, dict) and patch:
        saved = plugin.save_config(patch)
        if isinstance(saved, dict):
            effective_cfg = saved
        else:
            effective_cfg = _load_plugin_config_snapshot(plugin)
    ann = annotate_creator_folder_role(detail, source, effective_cfg, hooks, manifest=manifest_dict)
    return link_res, ann


async def handle_link_creator_config(ctx: RequestContext, creator_id: int) -> None:
    """POST /api/creators/{id}/link-config：将现存文件夹幂等加入插件长期同步配置。"""
    srv = ctx.server
    try:
        payload = ctx.json_body() if getattr(ctx, "body_bytes", b"") else {}
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    source = str(payload.get("source") or ctx.q_str("source", "")).strip().lower()
    if not source:
        await ctx.send_json({"ok": False, "error": "缺少必填的 source 参数"}, status=400)
        return

    try:
        detail = await asyncio.to_thread(srv.db.get_creator_detail, creator_id, source=source)
    except KeyError:
        await ctx.send_json({"ok": False, "error": f"未知数据源: {source}"}, status=404)
        return

    if detail is None:
        await ctx.send_json({"ok": False, "error": "画师或文件夹不存在"}, status=404)
        return

    if source == LOCAL_SOURCE_ID:
        await ctx.send_json({"ok": False, "error": "本地文件夹不支持加入长期同步目标"}, status=400)
        return

    plugin = None
    try:
        plugin = srv.plugin_manager.get_plugin(source)
    except Exception:
        plugin = None
    if plugin is None:
        await ctx.send_json({"ok": False, "error": f"站点 {source} 未安装对应插件"}, status=404)
        return

    manifest = getattr(plugin, "manifest", None)
    manifest_dict = manifest if isinstance(manifest, dict) else {}
    if bool(manifest_dict.get("hide_generic_controls")):
        await ctx.send_json({"ok": False, "error": "该插件图集不支持加入长期同步目标"}, status=400)
        return

    hooks = plugin.get_hooks() if callable(getattr(plugin, "get_hooks", None)) else None
    link_fn = _get_hook(hooks, "link_folder_to_config")
    if link_fn is None:
        await ctx.send_json({"ok": False, "error": f"站点 {source} 暂不支持长期同步关联"}, status=400)
        return

    try:
        link_res, ann = await asyncio.to_thread(
            _execute_link_config_sync,
            plugin,
            manifest_dict,
            hooks,
            link_fn,
            detail,
            source,
        )
    except Exception as exc:
        logger.warning("关联长期同步配置失败 (%s/%s): %s", source, creator_id, exc)
        await ctx.send_json({"ok": False, "error": f"关联长期同步失败: {type(exc).__name__}"}, status=500)
        return

    if not link_res.get("ok"):
        reason = str(link_res.get("reason") or "无法加入长期同步目标")
        await ctx.send_json({"ok": False, "error": reason, "reason": reason}, status=400)
        return

    changed = bool(link_res.get("changed"))
    if changed:
        _broadcast_plugin_updated(srv, plugin)
        srv.broadcast_sync(
            {
                "type": "library_updated",
                "plugin_id": source,
                "data": {"source": source, "creator_id": creator_id, "action": "link_config"},
            }
        )
        if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
            srv.schedule_bootstrap_snapshot_refresh()

    await ctx.send_json(
        {
            "ok": True,
            "changed": changed,
            "already_linked": bool(link_res.get("already_linked")),
            "summary": str(link_res.get("summary") or ""),
            "creator_id": creator_id,
            "source": source,
            **ann,
        }
    )
