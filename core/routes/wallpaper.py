"""动态壁纸媒体流与本地文件选择路由（GET/HEAD /api/wallpaper/media、POST /api/system/pick-file）。"""

from __future__ import annotations

import asyncio
import os
import subprocess

from ..app_config import (
    WALLPAPER_ALLOWED_EXTS,
    WALLPAPER_IMAGE_EXTS,
    WALLPAPER_VIDEO_EXTS,
    infer_wallpaper_media_kind,
)
from .context import RequestContext


def _ps_single_quoted(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _build_dialog_filters(kind: str) -> tuple[list[tuple[str, str]], str]:
    if kind == "wallpaper":
        all_exts = sorted(WALLPAPER_ALLOWED_EXTS)
        img_exts = sorted(WALLPAPER_IMAGE_EXTS)
        vid_exts = sorted(WALLPAPER_VIDEO_EXTS)
        tk_filters = [
            ("壁纸媒体", " ".join(f"*{ext}" for ext in all_exts)),
            ("图片文件", " ".join(f"*{ext}" for ext in img_exts)),
            ("视频文件", " ".join(f"*{ext}" for ext in vid_exts)),
            ("所有文件", "*.*"),
        ]
        ps_filter = "|".join(
            [
                "壁纸媒体",
                ";".join(f"*{ext}" for ext in all_exts),
                "图片文件",
                ";".join(f"*{ext}" for ext in img_exts),
                "视频文件",
                ";".join(f"*{ext}" for ext in vid_exts),
                "所有文件",
                "*.*",
            ]
        )
        return tk_filters, ps_filter
    return [("所有文件", "*.*")], "所有文件|*.*"


def _pick_file_sync(initial_dir: str, title: str, kind: str) -> str:
    init_d = initial_dir if (initial_dir and os.path.isdir(initial_dir)) else ""
    tk_filters, ps_filter = _build_dialog_filters(kind)
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        try:
            root.withdraw()
            root.attributes("-topmost", True)
            chosen = filedialog.askopenfilename(
                title=title,
                initialdir=init_d or None,
                filetypes=tk_filters,
            )
            return str(chosen or "").strip()
        finally:
            root.destroy()
    except Exception:
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$dlg = New-Object System.Windows.Forms.OpenFileDialog; "
            f"$dlg.Title = {_ps_single_quoted(title)}; "
            f"$dlg.Filter = {_ps_single_quoted(ps_filter)}; "
            + (f"$dlg.InitialDirectory = {_ps_single_quoted(init_d)}; " if init_d else "")
            + "if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) "
            "{ [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; Write-Output $dlg.FileName }"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=180,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            return ""
        return (proc.stdout or "").strip()


async def handle_wallpaper_routes(ctx: RequestContext) -> bool:
    """处理动态壁纸媒体读取（严禁接受外部路径参数）与本地文件选择对话框请求。"""
    path = ctx.path
    method = ctx.method

    if path == "/api/wallpaper/media" and method in ("GET", "HEAD"):
        raw_path = str(
            (((ctx.server.settings or {}).get("preferences") or {}).get("wallpaper") or {}).get(
                "media_path"
            )
            or ""
        ).strip()
        if not raw_path:
            await ctx.send_json({"ok": False, "error": "wallpaper_file_not_found"}, status=404)
            return True

        abs_path = os.path.abspath(raw_path)
        ext = os.path.splitext(abs_path)[1].lower()
        if ext not in WALLPAPER_ALLOWED_EXTS:
            await ctx.send_json(
                {"ok": False, "error": "unsupported_wallpaper_media_type"},
                status=403,
            )
            return True

        if not os.path.isfile(abs_path):
            await ctx.send_json({"ok": False, "error": "wallpaper_file_not_found"}, status=404)
            return True

        await ctx.stream_file(
            abs_path,
            head_only=(method == "HEAD"),
            cache_control="no-cache",
        )
        return True

    if path == "/api/system/pick-file" and method == "POST":
        payload = ctx.json_body()
        if not isinstance(payload, dict):
            payload = {}
        initial_dir = str(payload.get("initial_dir") or "").strip()
        title = str(payload.get("title") or "选择动态壁纸文件").strip() or "选择动态壁纸文件"
        kind = str(payload.get("kind") or "wallpaper").strip().lower() or "wallpaper"

        selected = await asyncio.to_thread(_pick_file_sync, initial_dir, title, kind)
        await ctx.send_json(
            {
                "ok": True,
                "path": selected,
                "media_kind": infer_wallpaper_media_kind(selected),
                "cancelled": not bool(selected),
            }
        )
        return True

    return False


__all__ = ["handle_wallpaper_routes"]
