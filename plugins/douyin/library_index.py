"""抖音本地媒体库 O(1) 内存索引、目录命名清洗与原子复用工具 (plugins/douyin/library_index.py)。"""

from __future__ import annotations

import asyncio
from collections import Counter
import os
import re
import time
from typing import Any, Sequence

from core.creeper import logger
from core.plugin_sdk import atomic_link_or_copy, sanitize_filename

try:
  from . import config
except ImportError:
  import config

FAVORITES_ROOT_DIR = "收藏夹"
_FOLDER_ID_RE = re.compile(r"\(([^()]+)\)$")

def sanitize_folder_name(name: str, fallback: str = "unknown") -> str:
  return sanitize_filename(name, fallback=fallback, replacement="nya", max_len=96)

def build_creator_folder_name(nickname: str, sec_user_id: str) -> str:
  safe_uid = sanitize_folder_name(sec_user_id, fallback="unknown")
  safe_nick = sanitize_folder_name(nickname, fallback=safe_uid)
  if safe_nick == safe_uid:
    return f"{safe_uid}({safe_uid})"
  return f"{safe_nick}({safe_uid})"

def build_collection_rel_path(collects_name: str, fallback: str = "默认收藏", *,
  disambiguate_id: str = "") -> str:
  safe_name = sanitize_folder_name(collects_name, fallback=fallback)
  cid = str(disambiguate_id or "").strip()
  if cid and not safe_name.endswith(f"({cid})"):
    safe_name = f"{safe_name}({cid})"
  return f"{FAVORITES_ROOT_DIR}/{safe_name}"

def build_collection_rel_paths(collections: Sequence[Any]) -> dict[str, str]:
  """批量生成收藏夹相对目录：非重名沿用 `收藏夹/{名称}`，同名夹自动附加 `({collects_id})` 防覆盖。"""
  entries: list[tuple[str, str, str]] = []
  for col in collections or ():
    if isinstance(col, dict):
      cid = str(col.get("id") or col.get("collects_id") or col.get("external_id") or "").strip()
      name = str(col.get("name") or col.get("collects_name") or "").strip()
    else:
      cid = str(getattr(col, "collects_id", "") or "").strip()
      name = str(getattr(col, "name", "") or "").strip()
    if not cid:
      continue
    safe = sanitize_folder_name(name, fallback=cid)
    entries.append((cid, name, safe))
  counts = Counter(safe.lower() for _, _, safe in entries)
  out: dict[str, str] = {}
  for cid, name, safe in entries:
    suffix = cid if counts[safe.lower()] > 1 else ""
    out[cid] = build_collection_rel_path(name, fallback=cid, disambiguate_id=suffix)
  return out

class Library:
  """
    抖音本地媒体库 O(1) 内存索引：
    - 顶层创作者目录：<library_path>/{昵称}({sec_user_id})/{aweme_id}-{idx}.{ext}
    - 二级收藏夹目录：<library_path>/收藏夹/{收藏夹名称}/{aweme_id}-{idx}.{ext}
    - 伴随音频文件：{aweme_id}-audio.{mp3|m4a}（同目录落盘，同样纳入索引以便查重复用）
    """

  _loaded_path: str | None = None
  paths: set[str] = set()
  handle_to_dir: dict[str, str] = {}
  files: dict[str, str] = {}
  dir_files: dict[str, set[str]] = {}

  @classmethod
  def _scan_leaf_dir(cls, dir_path: str) -> int:
    fset: set[str] = set()
    count = 0
    try:
      with os.scandir(dir_path) as sub_entries:
        for fentry in sub_entries:
          if not fentry.is_file(follow_symlinks=False):
            continue
          if fentry.name.endswith((".part", ".tmp")):
            continue
          try:
            if fentry.stat(follow_symlinks=False).st_size <= 0:
              continue
          except OSError:
            continue
          fset.add(fentry.name)
          cls.files.setdefault(fentry.name, fentry.path)
          count += 1
    except OSError as ex:
      logger.warning("DouyinLibrary", "load", f"扫描目录失败 {dir_path}: {ex}")
    cls.dir_files[dir_path] = fset
    return count

  @classmethod
  def load(cls, library_path: str | None = None, force: bool = False) -> None:
    base_path = os.path.abspath(library_path or config.library_path)
    if not force and cls._loaded_path == base_path:
      return

    t0 = time.monotonic()
    cls.paths = set()
    cls.handle_to_dir = {}
    cls.files = {}
    cls.dir_files = {}

    if not os.path.exists(base_path):
      try:
        os.makedirs(base_path, exist_ok=True)
      except OSError as ex:
        logger.error("DouyinLibrary", "load", f"创建媒体库目录失败 ({base_path}): {ex}")
        cls._loaded_path = base_path
        return

    dir_count = 0
    file_count = 0
    try:
      with os.scandir(base_path) as entries:
        for entry in entries:
          if not entry.is_dir(follow_symlinks=False) or entry.name.startswith("."):
            continue
          if entry.name == FAVORITES_ROOT_DIR:
            try:
              with os.scandir(entry.path) as fav_entries:
                for fdir in fav_entries:
                  if not fdir.is_dir(follow_symlinks=False) or fdir.name.startswith("."):
                    continue
                  dir_count += 1
                  cls.paths.add(fdir.path)
                  cls.handle_to_dir[f"fav:{fdir.name.lower()}"] = fdir.path
                  file_count += cls._scan_leaf_dir(fdir.path)
            except OSError as ex:
              logger.warning("DouyinLibrary", "load", f"扫描收藏夹目录失败: {ex}")
            continue

          dir_count += 1
          cls.paths.add(entry.path)
          cls._index_creator_dir_name(entry.name, entry.path)
          file_count += cls._scan_leaf_dir(entry.path)
    except OSError as ex:
      logger.error("DouyinLibrary", "load", f"读取媒体库目录失败 ({base_path}): {ex}")

    cls._loaded_path = base_path
    elapsed = time.monotonic() - t0
    logger.info("DouyinLibrary", "load", f"本地媒体库索引加载完成: {dir_count} 个目录, {file_count} 个有效文件, 耗时 {elapsed:.2f}s")

  @classmethod
  def _index_creator_dir_name(cls, dirname: str, full_path: str) -> None:
    m = _FOLDER_ID_RE.search(dirname)
    if m:
      cls.handle_to_dir[m.group(1).lower()] = full_path
    else:
      cls.handle_to_dir.setdefault(dirname.lower(), full_path)

  @classmethod
  def find_creator_dir(cls, sec_user_id: str) -> str | None:
    if cls._loaded_path is None:
      cls.load()
    return cls.handle_to_dir.get(sec_user_id.lower())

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
  def find_audio_in_dir(cls, dir_path: str, aweme_id: str) -> str | None:
    """检查目标目录是否已落盘 {aweme_id}-audio.{mp3|m4a}，返回已存在的文件名或 None。"""
    for ext in ("mp3", "m4a"):
      fname = f"{aweme_id}-audio.{ext}"
      if cls.exists_in_dir(dir_path, fname):
        return fname
    return None

  @classmethod
  def find_audio_anywhere(cls, aweme_id: str) -> tuple[str, str] | None:
    """在全局媒体库索引中查找已存在的伴随音频 (filename, full_path)。"""
    if cls._loaded_path is None:
      cls.load()
    for ext in ("mp3", "m4a"):
      fname = f"{aweme_id}-audio.{ext}"
      existing = cls.files.get(fname)
      if existing and os.path.isfile(existing):
        return fname, existing
    return None

  @classmethod
  def exists(cls, filename: str) -> str | None:
    if cls._loaded_path is None:
      cls.load()
    return cls.files.get(filename)

  @classmethod
  def register_dir(cls, dir_path: str, handle: str | None = None) -> None:
    os.makedirs(dir_path, exist_ok=True)
    cls.paths.add(dir_path)
    cls.dir_files.setdefault(dir_path, set())
    if handle:
      cls.handle_to_dir[handle.lower()] = dir_path
    else:
      cls._index_creator_dir_name(os.path.basename(dir_path), dir_path)

  @classmethod
  def register_file(cls, dir_path: str, filename: str, full_path: str) -> None:
    cls.dir_files.setdefault(dir_path, set()).add(filename)
    cls.files.setdefault(filename, full_path)

  @classmethod
  def rename_dir(cls, old_path: str, new_path: str, handle: str) -> str:
    if os.path.normcase(os.path.abspath(old_path)) == os.path.normcase(os.path.abspath(new_path)):
      cls.handle_to_dir[handle.lower()] = old_path
      return old_path
    if os.path.exists(new_path):
      cls.register_dir(new_path, handle)
      return new_path
    try:
      os.rename(old_path, new_path)
    except OSError as ex:
      logger.warning("DouyinLibrary", "rename_dir", f"重命名目录失败 ({old_path} -> {new_path}): {ex}")
      return old_path

    cls.paths.discard(old_path)
    cls.paths.add(new_path)
    cls.handle_to_dir[handle.lower()] = new_path
    fset = cls.dir_files.pop(old_path, set())
    cls.dir_files[new_path] = fset
    old_prefix = old_path + os.sep
    for fname in fset:
      if cls.files.get(fname, "").startswith(old_prefix):
        cls.files[fname] = os.path.join(new_path, fname)
    return new_path

  @classmethod
  async def reuse_file_async(cls, source: str, destination: str) -> bool:
    """同盘硬链接、跨盘原子复制复用本地已有媒体或伴随音频文件。"""
    try:
      await asyncio.to_thread(atomic_link_or_copy, source, destination)
      return True
    except Exception as ex:
      logger.error("DouyinLibrary", "copy", f"复用本地文件失败 ({source} -> {destination}): <{ex.__class__.__name__}:{ex}>")
      return False
