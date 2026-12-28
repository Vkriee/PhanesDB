"""系统控制、健康检查、设置、缓存、更新与本地打开路由。"""

from __future__ import annotations

import asyncio
import inspect
import os

from ..app_config import (
    PROJECT_ROOT,
    load_app_settings,
    mask_app_settings_for_display,
    mask_plugins_global_for_display,
    reset_app_settings,
    update_app_settings,
)
from ..autostart import reconcile_autostart_setting, set_autostart_enabled
from ..db.helpers import normalize_gallery_sort_by
from ..db.rating_filter import (
    TEEN_MODE_ALLOWED_RATINGS,
    normalize_content_filter_ratings,
    resolve_effective_allowed_ratings,
)
from ..updater import launch_apply_update_helper
from ..llm.models_catalog import fetch_llm_models_catalog
from tools.migrations.runner import (
    clear_all_migration_backups,
    delete_migration_backup,
    list_migration_backups,
)
from .context import RequestContext


def _build_backups_payload(root: str) -> dict:
    backups = list_migration_backups(root)
    return {
        "backups": backups,
        "total_count": len(backups),
        "total_bytes": sum(int(item.get("size_bytes") or 0) for item in backups),
    }


async def handle_system_routes(ctx: RequestContext) -> bool:
    srv = ctx.server
    path = ctx.path
    method = ctx.method

    if path == "/api/health" and method == "GET":
        await ctx.send_json(
            {
                "ok": True,
                "pid": os.getpid(),
                "base_url": srv.base_url,
                "ws_url": srv.ws_url,
                "windows": len(srv._ws_clients),
            }
        )
        return True

    if path == "/api/window/new" and method == "POST":
        if srv._on_new_window is None:
            await ctx.send_json({"ok": False, "error": "当前模式不支持新建桌面窗口"})
            return True
        payload = ctx.json_body()
        prefer_restore = bool(payload.get("prefer_restore_hidden", False))
        try:
            sig = inspect.signature(srv._on_new_window)
            if len(sig.parameters) >= 1:
                res_w = srv._on_new_window(prefer_restore)
            else:
                res_w = srv._on_new_window()
        except (ValueError, TypeError):
            res_w = srv._on_new_window()
        if inspect.isawaitable(res_w):
            res_w = await res_w
        await ctx.send_json({"ok": bool(res_w)})
        return True

    if path == "/api/app-icon" and method in ("GET", "HEAD"):
        svg_path = os.path.join(PROJECT_ROOT, "host", "phanesdb.svg")
        ico_path = os.path.join(PROJECT_ROOT, "host", "phanesdb.ico")
        icon_path = svg_path if os.path.isfile(svg_path) else ico_path
        await ctx.stream_file(
            icon_path,
            head_only=(method == "HEAD"),
            cache_control="public, max-age=3600",
        )
        return True

    if path == "/api/library/scan" and method == "POST":
        asyncio.create_task(srv.trigger_library_scan())
        await ctx.send_json({"ok": True, "started": True})
        return True

    if path == "/api/settings":
        if method == "GET":
            srv.settings = reconcile_autostart_setting(load_app_settings())
            await ctx.send_json(mask_app_settings_for_display(srv.settings))
            return True
        if method == "POST":
            patch = ctx.json_body()
            if isinstance(patch, dict) and isinstance(patch.get("preferences"), dict):
                prefs_patch = patch["preferences"]
                if "auto_start" in prefs_patch:
                    actual_as = await asyncio.to_thread(
                        set_autostart_enabled, bool(prefs_patch["auto_start"])
                    )
                    prefs_patch["auto_start"] = actual_as
                # 双向原子一致性：
                # 1) 显式 teen_mode=True 时强制 content_filter_ratings=['all_ages']（含同时传非 ['all_ages'] 的安全兜底）
                # 2) 更新 content_filter_ratings 为非 ['all_ages'] 集合且未显式传入 teen_mode=True 时自动置 teen_mode=False
                if "teen_mode" in prefs_patch and prefs_patch["teen_mode"] is True:
                    prefs_patch["content_filter_ratings"] = list(TEEN_MODE_ALLOWED_RATINGS)
                elif "content_filter_ratings" in prefs_patch and isinstance(
                    prefs_patch["content_filter_ratings"], (list, tuple, set, frozenset)
                ):
                    norm_ratings = normalize_content_filter_ratings(prefs_patch["content_filter_ratings"])
                    prefs_patch["content_filter_ratings"] = norm_ratings
                    if norm_ratings != list(TEEN_MODE_ALLOWED_RATINGS):
                        prefs_patch["teen_mode"] = False
            prev_prefs = (srv.settings or {}).get("preferences") or {}
            prev_allowed = resolve_effective_allowed_ratings(
                prev_prefs.get("teen_mode", False),
                prev_prefs.get("content_filter_ratings"),
            )
            prev_gal_sort = normalize_gallery_sort_by(
                ((srv.settings or {}).get("ui_state") or {}).get("gallery_sort_by")
            )
            srv.settings = await asyncio.to_thread(update_app_settings, patch)
            if isinstance(patch, dict) and "ui_state" in patch:
                new_gal_sort = normalize_gallery_sort_by(
                    ((srv.settings or {}).get("ui_state") or {}).get("gallery_sort_by")
                )
                if new_gal_sort != prev_gal_sort and hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
                    srv.schedule_bootstrap_snapshot_refresh(delay_sec=1.5)
            if isinstance(patch, dict) and "preferences" in patch:
                new_prefs = srv.settings.get("preferences", {})
                new_allowed = resolve_effective_allowed_ratings(
                    new_prefs.get("teen_mode", False),
                    new_prefs.get("content_filter_ratings"),
                )
                filter_changed = (
                    bool(srv.db.set_allowed_ratings(new_allowed))
                    if hasattr(srv.db, "set_allowed_ratings")
                    else (new_allowed != prev_allowed)
                )
                if filter_changed:
                    if hasattr(srv, "invalidate_bootstrap_snapshot"):
                        srv.invalidate_bootstrap_snapshot()
                    if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
                        srv.schedule_bootstrap_snapshot_refresh(delay_sec=0.0)
                srv.broadcast_sync(
                    {
                        "type": "preferences_updated",
                        "data": new_prefs,
                    }
                )
            if isinstance(patch, dict) and "plugins_global" in patch:
                lib_changed = False
                for plugin in list(srv.plugin_manager.plugins.values()):
                    new_lib = plugin.get_library_path()
                    if hasattr(srv.db, "set_library_root"):
                        if srv.db.set_library_root(plugin.source, new_lib):
                            lib_changed = True
                srv.broadcast_sync(
                    {
                        "type": "plugins_global_updated",
                        "data": mask_plugins_global_for_display(srv.settings.get("plugins_global", {})),
                    }
                )
                if lib_changed:
                    srv.broadcast_sync({"type": "library_updated", "data": {}})
                    srv.schedule_bootstrap_snapshot_refresh()
            if isinstance(patch, dict) and "ai_tagging" in patch:
                new_ai = srv.settings.get("ai_tagging") or {}
                worker_cli = getattr(srv, "ai_worker_client", None)
                if worker_cli is not None and hasattr(worker_cli, "update_runtime_config"):
                    models_dir = str(new_ai.get("models_dir") or "").strip()
                    if models_dir and not os.path.isabs(models_dir):
                        models_dir = os.path.join(srv.project_root, models_dir) if hasattr(srv, "project_root") else models_dir
                    await worker_cli.update_runtime_config(
                        ai_venv_path=new_ai.get("ai_venv_path"),
                        models_root=models_dir or None,
                        pacing_mode=new_ai.get("pacing_mode"),
                        fp16_enabled=bool(new_ai.get("fp16_enabled", False)),
                    )
                srv.broadcast_sync({"type": "ai_tagging_updated", "data": {"config": new_ai}})
            await ctx.send_json(mask_app_settings_for_display(srv.settings))
            return True

    if path == "/api/llm/models" and method == "POST":
        try:
            payload = ctx.json_body()
        except Exception:
            await ctx.send_json(
                {"ok": False, "error_code": "invalid_json", "error": "请求体 JSON 格式无效"},
                status=400,
            )
            return True
        if not isinstance(payload, dict):
            await ctx.send_json(
                {"ok": False, "error_code": "invalid_json", "error": "请求体必须为 JSON 对象"},
                status=400,
            )
            return True
        result = await fetch_llm_models_catalog(payload)
        await ctx.send_json(result)
        return True

    if path == "/api/settings/reset" and method == "POST":
        await asyncio.to_thread(set_autostart_enabled, False)
        srv.settings = await asyncio.to_thread(reset_app_settings)
        new_prefs = srv.settings.get("preferences", {})
        if hasattr(srv.db, "set_allowed_ratings") and srv.db.set_allowed_ratings(None):
            if hasattr(srv, "invalidate_bootstrap_snapshot"):
                srv.invalidate_bootstrap_snapshot()
            if hasattr(srv, "schedule_bootstrap_snapshot_refresh"):
                srv.schedule_bootstrap_snapshot_refresh(delay_sec=0.0)
        srv.broadcast_sync(
            {
                "type": "preferences_updated",
                "data": new_prefs,
            }
        )
        srv.broadcast_sync(
            {
                "type": "plugins_global_updated",
                "data": mask_plugins_global_for_display(srv.settings.get("plugins_global", {})),
            }
        )
        await ctx.send_json({"ok": True, "settings": mask_app_settings_for_display(srv.settings)})
        return True

    if path == "/api/backups" and method == "GET":
        data = await asyncio.to_thread(_build_backups_payload, PROJECT_ROOT)
        await ctx.send_json({"ok": True, **data})
        return True

    if path == "/api/backups/delete" and method == "POST":
        payload = ctx.json_body()
        raw_id = payload.get("backup_id")
        backup_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if not backup_id:
            await ctx.send_json({"ok": False, "error": "缺少有效的 backup_id"}, status=400)
            return True
        try:
            del_res = await asyncio.to_thread(delete_migration_backup, PROJECT_ROOT, backup_id)
        except ValueError as ex:
            await ctx.send_json({"ok": False, "error": str(ex)}, status=400)
            return True
        if del_res.get("not_found"):
            await ctx.send_json({"ok": False, "error": del_res.get("error") or "未找到对应的备份"}, status=404)
            return True
        data = await asyncio.to_thread(_build_backups_payload, PROJECT_ROOT)
        await ctx.send_json(
            {
                "ok": True,
                "deleted_dirs": int(del_res.get("deleted_dirs") or 0),
                "freed_bytes": int(del_res.get("freed_bytes") or 0),
                **data,
            }
        )
        return True

    if path == "/api/backups/clear" and method == "POST":
        clr_res = await asyncio.to_thread(clear_all_migration_backups, PROJECT_ROOT)
        data = await asyncio.to_thread(_build_backups_payload, PROJECT_ROOT)
        await ctx.send_json(
            {
                "ok": True,
                "deleted_dirs": int(clr_res.get("deleted_dirs") or 0),
                "freed_bytes": int(clr_res.get("freed_bytes") or 0),
                **data,
            }
        )
        return True

    if path == "/api/update/status" and method == "GET":
        await ctx.send_json(srv.updater.get_status())
        return True

    if path == "/api/update/check" and method == "POST":
        status = await srv.updater.check_async(
            timeout=10.0,
            on_enriched=lambda st: srv.broadcast_sync({"type": "update_available", "data": st}),
        )
        if status.get("has_update"):
            srv.broadcast_sync({"type": "update_available", "data": status})
        await ctx.send_json(status)
        return True

    if path == "/api/update/apply" and method == "POST":
        launch_res = await asyncio.to_thread(
            launch_apply_update_helper, PROJECT_ROOT, wait_pid=os.getpid()
        )
        if not launch_res.get("ok"):
            await ctx.send_json(launch_res, status=400)
            return True
        await ctx.send_json(launch_res)
        if srv._on_request_shutdown is not None:
            async def _delayed_shutdown():
                await asyncio.sleep(0.35)
                res_cb = srv._on_request_shutdown()
                if inspect.isawaitable(res_cb):
                    await res_cb

            asyncio.create_task(_delayed_shutdown())
        return True

    if path == "/api/system/open" and method == "POST":
        payload = ctx.json_body()
        action = str(payload.get("action") or "")
        target = str(payload.get("target") or "")
        await asyncio.to_thread(srv._handle_system_open, action, target)
        await ctx.send_json({"ok": True})
        return True

    if path == "/api/system/pick-folder" and method == "POST":
        payload = ctx.json_body()
        initial_dir = str(payload.get("initial_dir") or "").strip()
        title = str(payload.get("title") or "选择文件夹").strip()

        def _pick_folder_sync() -> str:
            init_d = initial_dir if (initial_dir and os.path.isdir(initial_dir)) else ""
            try:
                import tkinter as tk
                from tkinter import filedialog

                root = tk.Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                chosen = filedialog.askdirectory(
                    title=title,
                    initialdir=init_d or None,
                    mustexist=True,
                )
                root.destroy()
                return str(chosen or "").strip()
            except Exception:
                import subprocess

                ps_script = (
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
                    f"$dlg.Description = '{title.replace(chr(39), chr(39) * 2)}'; "
                    + (
                        f"$dlg.SelectedPath = '{init_d.replace(chr(39), chr(39) * 2)}'; "
                        if init_d
                        else ""
                    )
                    + "if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) "
                    "{ [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; Write-Output $dlg.SelectedPath }"
                )
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                    timeout=180,
                )
                return (proc.stdout or "").strip()

        selected = await asyncio.to_thread(_pick_folder_sync)
        await ctx.send_json({"ok": True, "path": selected, "cancelled": not bool(selected)})
        return True

    return False
