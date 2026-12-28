"""
Pixiv 本地内存 PID 去重索引与画师目录管理 (plugins/pixiv/dedup.py)。
"""

from __future__ import annotations

import os
import re
import time
from typing import Any

from core.creeper import logger
from core.plugin_sdk import sanitize_filename

_FOLDER_UID_RE = re.compile(r"\((\d+)\)$")
_PIXIV_FILE_RE = re.compile(r"^(\d+)(?:_p(\d+))?\.([A-Za-z0-9]+)$")


class PixivDedupIndex:
    """
    内存极速 PID 去重索引：
    - 扫描 `library_path`，按文件名提取 `pid` 与页码，
      既支持快速跳过/硬链接复用旧图，又不强制把几十万历史旧图写入搜索库。
    """

    def __init__(self) -> None:
        self.pid_files: dict[str, dict[str, str]] = {}
        self.uid_to_folder: dict[str, str] = {}
        self.folder_pids: dict[str, set[str]] = {}
        self.total_files: int = 0

    def load(self, library_path: str) -> None:
        t0 = time.monotonic()
        self.pid_files.clear()
        self.uid_to_folder.clear()
        self.folder_pids.clear()
        self.total_files = 0

        abs_lib = os.path.abspath(library_path)
        if os.path.isdir(abs_lib):
            self._scan_root(abs_lib, is_primary=True)

        logger.info(
            "PixivDedup",
            "load",
            f"已建立内存 PID 去重索引: {len(self.pid_files)} 作品 / {self.total_files} 文件 (耗时 {time.monotonic() - t0:.2f}s)",
        )

    def _scan_root(self, root_dir: str, *, is_primary: bool) -> None:
        try:
            with os.scandir(root_dir) as top_ents:
                for dent in top_ents:
                    if not dent.is_dir(follow_symlinks=False) or dent.name.startswith("."):
                        continue
                    folder_name = dent.name
                    if is_primary:
                        m_uid = _FOLDER_UID_RE.search(folder_name)
                        if m_uid:
                            self.uid_to_folder[m_uid.group(1)] = folder_name
                    self._scan_dir_files(dent.path, folder_name if is_primary else "")
        except OSError:
            pass

    def _scan_dir_files(self, dir_path: str, primary_folder: str) -> None:
        try:
            with os.scandir(dir_path) as ents:
                for ent in ents:
                    if ent.is_dir(follow_symlinks=False):
                        self._scan_dir_files(ent.path, primary_folder)
                        continue
                    if not ent.is_file(follow_symlinks=False) or ent.name.endswith(".part"):
                        continue
                    m = _PIXIV_FILE_RE.match(ent.name)
                    if not m:
                        continue
                    pid = m.group(1)
                    self.total_files += 1
                    bucket = self.pid_files.setdefault(pid, {})
                    bucket.setdefault(ent.name, ent.path)
                    if primary_folder:
                        self.folder_pids.setdefault(primary_folder, set()).add(pid)
        except OSError:
            pass

    def ensure_user_folder(self, library_path: str, uid: str, display_name: str) -> tuple[str, str]:
        """定位或创建/重命名 `{username}({uid})` 文件夹，返回 (folder_rel_path, abs_dir)。"""
        abs_lib = os.path.abspath(library_path)
        os.makedirs(abs_lib, exist_ok=True)
        safe_name = sanitize_filename(display_name, fallback=uid)
        desired_folder = f"{safe_name}({uid})"
        desired_abs = os.path.join(abs_lib, desired_folder)

        existing = self.uid_to_folder.get(uid)
        if existing and existing != desired_folder:
            old_abs = os.path.join(abs_lib, existing)
            if os.path.isdir(old_abs) and not os.path.exists(desired_abs):
                try:
                    os.rename(old_abs, desired_abs)
                    self.uid_to_folder[uid] = desired_folder
                    if existing in self.folder_pids:
                        self.folder_pids[desired_folder] = self.folder_pids.pop(existing)
                except OSError:
                    desired_folder = existing
                    desired_abs = old_abs

        os.makedirs(desired_abs, exist_ok=True)
        self.uid_to_folder[uid] = desired_folder
        return desired_folder, desired_abs

    def check_work_in_dir(self, pid: str, target_dir: str, page_count: int, is_ugoira: bool) -> dict[str, Any]:
        """
        检查某 PID 是否已在 target_dir 或其他去重目录完整存在。
        返回 {"complete_in_target": bool, "existing_target_files": list[str], "reusable_files": list[str]}
        """
        existing_in_target: list[str] = []
        if os.path.isdir(target_dir):
            if is_ugoira:
                for ext in (".mp4", ".gif"):
                    cand = os.path.join(target_dir, f"{pid}{ext}")
                    if os.path.isfile(cand) and os.path.getsize(cand) > 0:
                        existing_in_target.append(cand)
                        return {
                            "complete_in_target": True,
                            "existing_target_files": existing_in_target,
                            "reusable_files": [],
                        }
            else:
                for idx in range(page_count):
                    found = ""
                    for ext in (".jpg", ".png", ".gif", ".webp"):
                        cand = os.path.join(target_dir, f"{pid}_p{idx}{ext}")
                        if os.path.isfile(cand) and os.path.getsize(cand) > 0:
                            found = cand
                            break
                    if found:
                        existing_in_target.append(found)
                if len(existing_in_target) >= page_count:
                    return {
                        "complete_in_target": True,
                        "existing_target_files": existing_in_target,
                        "reusable_files": [],
                    }

        pool = self.pid_files.get(pid) or {}
        if pool:
            if is_ugoira:
                ugo_files = [p for fn, p in pool.items() if fn.lower().endswith((".mp4", ".gif")) and os.path.isfile(p)]
                if ugo_files:
                    return {
                        "complete_in_target": False,
                        "existing_target_files": existing_in_target,
                        "reusable_files": [ugo_files[0]],
                    }
            else:
                reusable: list[str] = []
                for idx in range(page_count):
                    matched_p = ""
                    for fn, fpath in pool.items():
                        if fn.startswith(f"{pid}_p{idx}.") and os.path.isfile(fpath):
                            matched_p = fpath
                            break
                    if matched_p:
                        reusable.append(matched_p)
                if len(reusable) >= page_count:
                    return {
                        "complete_in_target": False,
                        "existing_target_files": existing_in_target,
                        "reusable_files": reusable,
                    }

        return {
            "complete_in_target": False,
            "existing_target_files": existing_in_target,
            "reusable_files": [],
        }

    def record_saved_file(self, pid: str, file_path: str, folder_rel: str) -> None:
        fn = os.path.basename(file_path)
        self.pid_files.setdefault(pid, {})[fn] = file_path
        if folder_rel:
            self.folder_pids.setdefault(folder_rel, set()).add(pid)
