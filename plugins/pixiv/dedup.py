"""
Pixiv 本地内存 PID 去重索引与画师目录管理 (plugins/pixiv/dedup.py)。

支持两阶段加载：
1. `load_top_level(library_path)`：同步极速扫描顶层画师目录，建立 `uid_to_folder` 映射（<50ms）。
2. `load_background(library_path, ...)`：结合目录 `mtime_ns` 磁盘缓存与有界线程池并发扫描，
   原子合并运行时 `record_saved_file` 新增记录并一次性替换 `pid_files` 引用。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import threading
import time
from typing import Any

from core.creeper import logger
from core.plugin_sdk import sanitize_filename

_FOLDER_UID_RE = re.compile(r"\((\d+)\)$")
_PIXIV_FILE_RE = re.compile(r"^(\d+)(?:_p(\d+))?\.([A-Za-z0-9]+)$")
_CACHE_VERSION = 1
_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DEDUP_CACHE_PATH = os.path.join(_PLUGIN_DIR, "data", "dedup_index_cache.json")


def _default_max_workers() -> int:
    return min(8, max(2, os.cpu_count() or 4))


def _norm_lib_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


class PixivDedupIndex:
    """
    内存极速 PID 去重索引：
    - 阶段 1 仅扫描顶层画师目录建立 `uid_to_folder`，使爬虫立刻开爬。
    - 阶段 2 在后台基于 `(dir_name, mtime_ns)` 缓存与有界线程池构建 `pid_files`，
      支持跨目录硬链接复用旧图，且不阻塞启动。
    """

    def __init__(self, *, cache_path: str | None = None) -> None:
        self.pid_files: dict[str, dict[str, str]] = {}
        self.uid_to_folder: dict[str, str] = {}
        self.total_files: int = 0
        self.cache_path: str | None = cache_path
        self.index_ready: bool = False
        self.last_stats: dict[str, Any] = {}
        self._lock = threading.RLock()
        self._runtime_records: dict[str, dict[str, str]] = {}

    def load(
        self,
        library_path: str,
        *,
        cache_path: str | None = None,
        max_workers: int | None = None,
    ) -> dict[str, Any]:
        """同步执行完整两阶段加载（向后兼容调用方与离线单测）。"""
        with self._lock:
            self.pid_files = {}
            self.uid_to_folder = {}
            self._runtime_records = {}
            self.total_files = 0
            self.index_ready = False

        top_dirs = self.load_top_level(library_path)
        return self.load_background(
            library_path,
            top_dirs=top_dirs,
            cache_path=cache_path,
            max_workers=max_workers,
        )

    def load_top_level(self, library_path: str) -> dict[str, int]:
        """阶段 1：仅扫描顶层画师目录建立 `uid_to_folder`，返回 `{folder_name: mtime_ns}`。"""
        t0 = time.monotonic()
        abs_lib = os.path.abspath(library_path)
        top_dirs: dict[str, int] = {}
        uid_map: dict[str, str] = {}

        if os.path.isdir(abs_lib):
            try:
                with os.scandir(abs_lib) as top_ents:
                    for dent in top_ents:
                        if not dent.is_dir(follow_symlinks=False) or dent.name.startswith("."):
                            continue
                        folder_name = dent.name
                        try:
                            mtime_ns = dent.stat(follow_symlinks=False).st_mtime_ns
                        except OSError:
                            continue
                        top_dirs[folder_name] = mtime_ns
                        m_uid = _FOLDER_UID_RE.search(folder_name)
                        if m_uid:
                            uid_map[m_uid.group(1)] = folder_name
            except OSError:
                pass

        with self._lock:
            self.uid_to_folder.update(uid_map)
            self.index_ready = False

        elapsed_ms = (time.monotonic() - t0) * 1000.0
        logger.info(
            "PixivDedup",
            "top_level",
            f"顶层画师目录就绪: {len(top_dirs)} 个目录 (耗时 {elapsed_ms:.1f}ms)",
        )
        return top_dirs

    def load_creator_by_uid(self, library_path: str, uid: str) -> int:
        """为 `--single-creator` 仅扫描目标画师目录并写入内存索引，跳过全库扫描。"""
        uid_s = str(uid or "").strip()
        if not uid_s:
            return 0
        with self._lock:
            folder_name = self.uid_to_folder.get(uid_s, "")
        if not folder_name:
            return 0
        return self.load_single_folder(library_path, folder_name)

    def load_single_folder(self, library_path: str, folder_name: str) -> int:
        """扫描单个画师子目录并将文件安全合并进 `pid_files`。"""
        abs_lib = os.path.abspath(library_path)
        folder_abs = os.path.join(abs_lib, folder_name)
        if not os.path.isdir(folder_abs):
            return 0
        pids_map, _has_subdirs = self._scan_dir_files(folder_abs)
        added_count = 0
        with self._lock:
            new_pid_files = {k: dict(v) for k, v in self.pid_files.items()}
            for pid, rel_names in pids_map.items():
                bucket = new_pid_files.setdefault(pid, {})
                for rel_name in rel_names:
                    fn = os.path.basename(rel_name)
                    full_p = os.path.join(folder_abs, rel_name.replace("/", os.sep)) if "/" in rel_name else os.path.join(folder_abs, rel_name)
                    if fn not in bucket:
                        bucket[fn] = full_p
                        added_count += 1
            for pid, fn_map in self._runtime_records.items():
                new_pid_files.setdefault(pid, {}).update(fn_map)
            self.pid_files = new_pid_files
            self.total_files = sum(len(v) for v in new_pid_files.values())
        return added_count

    def _load_cache(self, eff_cache_path: str, abs_lib: str) -> tuple[dict[str, dict[str, Any]], bool]:
        """读取并校验目录 mtime_ns 缓存，返回 `(cached_dirs, cache_valid)`。"""
        if not os.path.isfile(eff_cache_path):
            return {}, False
        try:
            with open(eff_cache_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception as exc:
            logger.warning(
                "PixivDedup",
                "cache",
                f"去重索引缓存读取失败 ({type(exc).__name__})，回退全量扫描: {eff_cache_path}",
            )
            return {}, False

        if not isinstance(raw, dict):
            logger.warning("PixivDedup", "cache", f"去重索引缓存根节点格式异常，回退全量扫描: {eff_cache_path}")
            return {}, False
        if raw.get("version") != _CACHE_VERSION:
            logger.warning(
                "PixivDedup",
                "cache",
                f"去重索引缓存版本不匹配 (got={raw.get('version')}, expect={_CACHE_VERSION})，回退全量扫描",
            )
            return {}, False
        cached_dirs = raw.get("dirs")
        cached_lib = raw.get("library_path")
        if not isinstance(cached_dirs, dict) or not isinstance(cached_lib, str):
            logger.warning("PixivDedup", "cache", f"去重索引缓存缺少必要字段，回退全量扫描: {eff_cache_path}")
            return {}, False
        if _norm_lib_key(cached_lib) != _norm_lib_key(abs_lib):
            logger.warning("PixivDedup", "cache", "去重索引缓存 library_path 不匹配，回退全量扫描")
            return {}, False
        return cached_dirs, True

    @staticmethod
    def _save_cache_atomic(eff_cache_path: str, abs_lib: str, dirs_data: dict[str, dict[str, Any]]) -> bool:
        """先写入 `.tmp` 再 `os.replace` 原子落盘缓存。"""
        parent = os.path.dirname(os.path.abspath(eff_cache_path))
        tmp_path = f"{eff_cache_path}.tmp"
        try:
            if parent:
                os.makedirs(parent, exist_ok=True)
            payload = {
                "version": _CACHE_VERSION,
                "library_path": abs_lib,
                "dirs": dirs_data,
            }
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp_path, eff_cache_path)
            return True
        except OSError as exc:
            logger.warning("PixivDedup", "cache", f"原子写入去重索引缓存失败: {exc}")
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            return False

    def load_background(
        self,
        library_path: str,
        *,
        top_dirs: dict[str, int] | None = None,
        cache_path: str | None = None,
        max_workers: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """
        阶段 2：基于缓存与有界线程池构建完整 `pid_files` 索引。
        - 后台构建完成后，合并运行期间 `record_saved_file` 新增记录，并原子替换 `self.pid_files` 引用。
        - 若 `cache_path` 未提供且实例 `self.cache_path` 为空，则仅内存构建不落盘缓存。
        """
        t0 = time.monotonic()
        abs_lib = os.path.abspath(library_path)
        if top_dirs is None:
            top_dirs = self.load_top_level(abs_lib)

        if cancel_event is not None and cancel_event.is_set():
            return {"cancelled": True, "cache_hits": 0, "rescanned_dirs": 0, "removed_dirs": 0}

        eff_cache_path = cache_path if cache_path is not None else self.cache_path
        cached_dirs: dict[str, dict[str, Any]] = {}
        cache_valid = False
        cache_changed = False
        if eff_cache_path:
            cached_dirs, cache_valid = self._load_cache(eff_cache_path, abs_lib)
            if not cache_valid:
                cache_changed = True

        removed_dirs = len(cached_dirs.keys() - top_dirs.keys()) if cached_dirs else 0
        if removed_dirs > 0:
            cache_changed = True

        new_cache_dirs: dict[str, dict[str, Any]] = {}
        to_scan: list[tuple[str, int]] = []
        cache_hits = 0

        for folder_name, mtime_ns in top_dirs.items():
            entry = cached_dirs.get(folder_name)
            if (
                isinstance(entry, dict)
                and type(entry.get("mtime_ns")) is int
                and entry.get("mtime_ns") == mtime_ns
                and not entry.get("has_subdirs", False)
                and isinstance(entry.get("pids"), dict)
            ):
                new_cache_dirs[folder_name] = entry
                cache_hits += 1
            else:
                to_scan.append((folder_name, mtime_ns))

        def _scan_one(item: tuple[str, int]) -> tuple[str, int, dict[str, list[str]], bool, bool]:
            fname, fmtime = item
            if cancel_event is not None and cancel_event.is_set():
                return fname, fmtime, {}, False, False
            fpath = os.path.join(abs_lib, fname)
            if not os.path.isdir(fpath):
                return fname, fmtime, {}, False, False
            # NTFS 上父目录 os.scandir() 的 mtime_ns 可能滞后于子目录自身索引项，
            # 重扫时取 os.stat(fpath) 真实时间戳写入缓存，避免二次启动误判过期。
            try:
                real_mtime = os.stat(fpath, follow_symlinks=False).st_mtime_ns
            except OSError:
                return fname, fmtime, {}, False, False
            pids_map, has_subdirs = self._scan_dir_files(fpath)
            return fname, real_mtime, pids_map, has_subdirs, True

        rescanned_dirs = 0
        if to_scan:
            workers = max_workers if max_workers is not None else _default_max_workers()
            if len(to_scan) <= 1 or workers <= 1:
                results_iter = (_scan_one(item) for item in to_scan)
                for fname, fmtime, pids_map, has_subdirs, exists in results_iter:
                    if cancel_event is not None and cancel_event.is_set():
                        return {"cancelled": True, "cache_hits": cache_hits, "rescanned_dirs": rescanned_dirs, "removed_dirs": removed_dirs}
                    if not exists:
                        continue
                    rescanned_dirs += 1
                    new_entry = {"mtime_ns": fmtime, "has_subdirs": has_subdirs, "pids": pids_map}
                    old_entry = cached_dirs.get(fname)
                    if old_entry != new_entry:
                        cache_changed = True
                    new_cache_dirs[fname] = new_entry
            else:
                pool_size = max(1, min(workers, len(to_scan)))
                with ThreadPoolExecutor(max_workers=pool_size) as executor:
                    futures = [executor.submit(_scan_one, item) for item in to_scan]
                    try:
                        for fut in futures:
                            if cancel_event is not None and cancel_event.is_set():
                                for pending in futures:
                                    pending.cancel()
                                return {
                                    "cancelled": True,
                                    "cache_hits": cache_hits,
                                    "rescanned_dirs": rescanned_dirs,
                                    "removed_dirs": removed_dirs,
                                }
                            fname, fmtime, pids_map, has_subdirs, exists = fut.result()
                            if not exists:
                                continue
                            rescanned_dirs += 1
                            new_entry = {"mtime_ns": fmtime, "has_subdirs": has_subdirs, "pids": pids_map}
                            old_entry = cached_dirs.get(fname)
                            if old_entry != new_entry:
                                cache_changed = True
                            new_cache_dirs[fname] = new_entry
                    finally:
                        if cancel_event is not None and cancel_event.is_set():
                            for pending in futures:
                                pending.cancel()

        if cancel_event is not None and cancel_event.is_set():
            return {"cancelled": True, "cache_hits": cache_hits, "rescanned_dirs": rescanned_dirs, "removed_dirs": removed_dirs}

        # 离线构建完整新字典，不触碰运行中的 self.pid_files
        new_pid_files: dict[str, dict[str, str]] = {}
        uid_updates: dict[str, str] = {}
        for folder_name, entry in new_cache_dirs.items():
            m_uid = _FOLDER_UID_RE.search(folder_name)
            if m_uid:
                uid_updates[m_uid.group(1)] = folder_name
            folder_abs = os.path.join(abs_lib, folder_name)
            pids_obj = entry.get("pids")
            if not isinstance(pids_obj, dict):
                continue
            for pid, rel_names in pids_obj.items():
                if not isinstance(pid, str) or not isinstance(rel_names, list):
                    continue
                bucket = new_pid_files.setdefault(pid, {})
                for rel_name in rel_names:
                    if not isinstance(rel_name, str) or not rel_name:
                        continue
                    if "/" in rel_name:
                        full_p = os.path.join(folder_abs, rel_name.replace("/", os.sep))
                        fn = os.path.basename(full_p)
                    else:
                        full_p = os.path.join(folder_abs, rel_name)
                        fn = rel_name
                    bucket.setdefault(fn, full_p)

        # 一次性加锁：合并运行期 record_saved_file 新增记录并原子替换引用
        with self._lock:
            for uid_k, fname_v in uid_updates.items():
                self.uid_to_folder.setdefault(uid_k, fname_v)
            for pid, fn_map in self._runtime_records.items():
                new_pid_files.setdefault(pid, {}).update(fn_map)
            self.pid_files = new_pid_files
            self.total_files = sum(len(v) for v in new_pid_files.values())
            self.index_ready = True
            works_count = len(self.pid_files)
            files_count = self.total_files

        cache_saved = False
        should_save_cache = bool(
            eff_cache_path
            and cache_changed
            and (new_cache_dirs or cache_valid)
            and not (cancel_event is not None and cancel_event.is_set())
        )
        if should_save_cache and eff_cache_path:
            cache_saved = self._save_cache_atomic(eff_cache_path, abs_lib, new_cache_dirs)

        elapsed = time.monotonic() - t0
        stats = {
            "cancelled": False,
            "works": works_count,
            "files": files_count,
            "total_dirs": len(top_dirs),
            "cache_hits": cache_hits,
            "rescanned_dirs": rescanned_dirs,
            "removed_dirs": removed_dirs,
            "cache_saved": cache_saved,
            "elapsed_s": elapsed,
        }
        self.last_stats = stats

        logger.info(
            "PixivDedup",
            "load",
            f"已建立内存 PID 去重索引: {works_count} 作品 / {files_count} 文件 "
            f"(缓存命中 {cache_hits} / 重扫 {rescanned_dirs} / 移除 {removed_dirs} 目录, 耗时 {elapsed:.2f}s)",
        )
        return stats

    @staticmethod
    def _scan_dir_files(dir_path: str) -> tuple[dict[str, list[str]], bool]:
        """
        扫描单个画师目录（含必要时的嵌套子目录），返回 `(pids_map, has_subdirs)`。
        - `pids_map`: `{pid: [rel_path_posix, ...]}`（直接子文件为纯文件名，嵌套文件带子目录相对路径）。
        """
        pids: dict[str, list[str]] = {}
        has_subdirs = False
        stack: list[tuple[str, str]] = [(dir_path, "")]

        while stack:
            cur_dir, rel_prefix = stack.pop()
            try:
                with os.scandir(cur_dir) as ents:
                    for ent in ents:
                        name = ent.name
                        if ent.is_dir(follow_symlinks=False):
                            if name.startswith("."):
                                continue
                            has_subdirs = True
                            next_prefix = name if not rel_prefix else f"{rel_prefix}/{name}"
                            stack.append((ent.path, next_prefix))
                            continue
                        # 轻量预筛：非数字开头、无扩展名分隔点或 .part 临时文件直接跳过正则
                        if (
                            not name
                            or not ("0" <= name[0] <= "9")
                            or "." not in name
                            or name.endswith(".part")
                        ):
                            continue
                        if not ent.is_file(follow_symlinks=False):
                            continue
                        m = _PIXIV_FILE_RE.match(name)
                        if not m:
                            continue
                        pid = m.group(1)
                        rel_name = name if not rel_prefix else f"{rel_prefix}/{name}"
                        pids.setdefault(pid, []).append(rel_name)
            except OSError:
                continue

        return pids, has_subdirs

    def ensure_user_folder(self, library_path: str, uid: str, display_name: str) -> tuple[str, str]:
        """定位或创建/重命名 `{username}({uid})` 文件夹，返回 (folder_rel_path, abs_dir)。"""
        abs_lib = os.path.abspath(library_path)
        os.makedirs(abs_lib, exist_ok=True)
        safe_name = sanitize_filename(display_name, fallback=uid)
        desired_folder = f"{safe_name}({uid})"
        desired_abs = os.path.join(abs_lib, desired_folder)

        with self._lock:
            existing = self.uid_to_folder.get(uid)
        if existing and existing != desired_folder:
            old_abs = os.path.join(abs_lib, existing)
            if os.path.isdir(old_abs) and not os.path.exists(desired_abs):
                try:
                    os.rename(old_abs, desired_abs)
                except OSError:
                    desired_folder = existing
                    desired_abs = old_abs

        os.makedirs(desired_abs, exist_ok=True)
        with self._lock:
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

        with self._lock:
            raw_pool = self.pid_files.get(pid)
            pool = dict(raw_pool) if raw_pool else None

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
        """记录运行时新下载/复用的文件；后台全库索引完成时将自动合并，不会被覆盖丢失。"""
        _ = folder_rel
        fn = os.path.basename(file_path)
        with self._lock:
            bucket = self.pid_files.get(pid)
            if bucket is None:
                self.pid_files[pid] = {fn: file_path}
                self.total_files += 1
            else:
                if fn not in bucket:
                    self.total_files += 1
                bucket[fn] = file_path
            self._runtime_records.setdefault(pid, {})[fn] = file_path
