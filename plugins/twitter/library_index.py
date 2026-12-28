"""
Twitter / X 本地媒体库 O(1) 内存索引、目录命名清洗与硬链接复用工具 (plugins/twitter/library_index.py)。
"""

from __future__ import annotations

import asyncio
import os
import re
import time

from core.creeper import logger
from core.plugin_sdk import atomic_link_or_copy

import config
from utils import makeIfNotExists

_INVALID_WIN_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_FOLDER_XID_RE = re.compile(r"\(([^()]+)\)$")


def sanitize_folder_name(name: str, fallback: str = "unknown") -> str:
    sanitized = _INVALID_WIN_CHARS.sub("nya", name)
    sanitized = sanitized.strip(" .")
    return sanitized if sanitized else fallback


class Library:
    """
    本地媒体库 O(1) 内存索引：
    100% 兼容 <library_path>\\{username}({xid})\\{entryId}-{i}.jpg/.mp4
    """

    _loaded_path: str | None = None
    paths: set[str] = set()
    xid_to_dir: dict[str, str] = {}
    files: dict[str, str] = {}
    dir_files: dict[str, set[str]] = {}

    @classmethod
    def load(cls, library_path: str | None = None, force: bool = False) -> None:
        base_path = os.path.abspath(library_path or config.library_path)
        if not force and cls._loaded_path == base_path:
            return

        start = time.monotonic()
        cls.paths = set()
        cls.xid_to_dir = {}
        cls.files = {}
        cls.dir_files = {}

        if not os.path.exists(base_path):
            try:
                makeIfNotExists(base_path)
            except Exception as e:
                logger.fatal("Library", "load", f"库路径设置错误 ({base_path}): {e}")

        dir_count = 0
        file_count = 0
        try:
            with os.scandir(base_path) as entries:
                for entry in entries:
                    if not entry.is_dir(follow_symlinks=False) or entry.name.startswith("."):
                        continue
                    dir_path = entry.path
                    dir_count += 1
                    cls.paths.add(dir_path)
                    cls._index_dir_name(entry.name, dir_path)

                    fset: set[str] = set()
                    try:
                        with os.scandir(dir_path) as sub_entries:
                            for fentry in sub_entries:
                                if not fentry.is_file(follow_symlinks=False):
                                    continue
                                if fentry.name.endswith(".part"):
                                    continue
                                try:
                                    if fentry.stat(follow_symlinks=False).st_size <= 0:
                                        continue
                                except OSError:
                                    continue
                                fset.add(fentry.name)
                                cls.files.setdefault(fentry.name, fentry.path)
                                file_count += 1
                    except OSError as ex:
                        logger.warning("Library", "load", f"扫描目录失败 {dir_path}: {ex}")
                    cls.dir_files[dir_path] = fset
        except OSError as ex:
            logger.fatal("Library", "load", f"无法读取库目录 ({base_path}): {ex}")

        cls._loaded_path = base_path
        elapsed = time.monotonic() - start
        logger.info(
            "Library",
            "load",
            f"本地媒体库索引加载完成: {dir_count} 个目录, {file_count} 个有效文件, 耗时 {elapsed:.2f}s",
        )

    @classmethod
    def _index_dir_name(cls, dirname: str, full_path: str) -> None:
        m = _FOLDER_XID_RE.search(dirname)
        if m:
            cls.xid_to_dir[m.group(1).lower()] = full_path
        else:
            cls.xid_to_dir.setdefault(dirname.lower(), full_path)

    @classmethod
    def find_user_dir(cls, xid: str) -> str | None:
        if cls._loaded_path is None:
            cls.load()
        return cls.xid_to_dir.get(xid.lower())

    @classmethod
    def exists_in_dir(cls, dir_path: str, filename: str) -> bool:
        fset = cls.dir_files.get(dir_path)
        if fset is not None:
            return filename in fset
        full = os.path.join(dir_path, filename)
        try:
            return os.path.isfile(full) and os.path.getsize(full) > 0
        except OSError:
            return False

    @classmethod
    def exists(cls, filename: str) -> str | None:
        if cls._loaded_path is None:
            cls.load()
        return cls.files.get(filename)

    @classmethod
    def register_dir(cls, dir_path: str, xid: str | None = None) -> None:
        cls.paths.add(dir_path)
        cls.dir_files.setdefault(dir_path, set())
        if xid:
            cls.xid_to_dir[xid.lower()] = dir_path
        else:
            cls._index_dir_name(os.path.basename(dir_path), dir_path)

    @classmethod
    def register_file(cls, dir_path: str, filename: str, full_path: str) -> None:
        cls.dir_files.setdefault(dir_path, set()).add(filename)
        cls.files.setdefault(filename, full_path)

    @classmethod
    def rename_dir(cls, old_path: str, new_path: str, xid: str) -> str:
        if os.path.normcase(os.path.abspath(old_path)) == os.path.normcase(os.path.abspath(new_path)):
            cls.xid_to_dir[xid.lower()] = old_path
            return old_path
        if os.path.exists(new_path):
            cls.register_dir(new_path, xid)
            return new_path
        try:
            os.rename(old_path, new_path)
        except OSError as ex:
            logger.warning("Library", "rename_dir", f"重命名目录失败 ({old_path} -> {new_path}): {ex}，继续使用原目录")
            return old_path

        cls.paths.discard(old_path)
        cls.paths.add(new_path)
        cls.xid_to_dir[xid.lower()] = new_path
        fset = cls.dir_files.pop(old_path, set())
        cls.dir_files[new_path] = fset
        old_prefix = old_path + os.sep
        for fname in fset:
            if cls.files.get(fname, "").startswith(old_prefix):
                cls.files[fname] = os.path.join(new_path, fname)
        return new_path

    @classmethod
    async def copy_async(cls, source: str, destination: str) -> bool:
        try:
            await asyncio.to_thread(atomic_link_or_copy, source, destination)
            return True
        except Exception as ex:
            logger.error("Library", "copy", f"硬链接/复制复用失败 ({source} -> {destination}): <{ex.__class__.__name__}:{ex}>")
            return False

    @staticmethod
    def copy(source: str, destination: str) -> None:
        try:
            atomic_link_or_copy(source, destination)
        except Exception as ex:
            logger.error("Library", "copy", f"硬链接/复制复用失败 ({source} -> {destination}): <{ex.__class__.__name__}:{ex}>")
