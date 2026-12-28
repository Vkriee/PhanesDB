"""文件夹回收站文件系统隔离与路径安全原语"""

from __future__ import annotations

import logging
import os
import re
import shutil

logger = logging.getLogger(__name__)

TRASH_DIR_NAME = ".phanes_trash"
_INVALID_DIR_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def _safe_dir_name(raw: str) -> str:
    cleaned = _INVALID_DIR_CHARS_RE.sub("_", str(raw or "").strip())
    cleaned = cleaned.strip(" .")
    if not cleaned:
        return "folder"
    return cleaned[:60].rstrip(" .") or "folder"


def _is_link_or_junction(path: str) -> bool:
    if os.path.islink(path):
        return True
    is_junc = getattr(os.path, "isjunction", None)
    if callable(is_junc):
        try:
            if is_junc(path):
                return True
        except OSError:
            pass
    return False


def _validate_rel_inside_root(library_root: str, rel_path: str, *, reject_trash_dir: bool = True) -> tuple[str, str]:
    """校验相对路径严格位于 library_root 内部且不含穿越/符号链接/junction，返回 (norm_rel, abs_path)。"""
    root_raw = str(library_root or "").strip()
    if not root_raw:
        raise ValueError("插件图库根目录未配置，无法执行文件夹操作")
    abs_root = os.path.abspath(root_raw)
    real_root = os.path.realpath(abs_root)

    raw_rel = str(rel_path or "").strip()
    if not raw_rel:
        raise ValueError("文件夹相对路径为空，拒绝操作")
    if raw_rel.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", raw_rel):
        raise ValueError("非法绝对路径，拒绝操作")

    parts = [p for p in raw_rel.replace("\\", "/").split("/") if p != ""]
    if not parts:
        raise ValueError("文件夹路径不能为图库根目录本身")
    for seg in parts:
        if seg in (".", ".."):
            raise ValueError("检测到非法路径穿越片段，拒绝操作")
    if reject_trash_dir and parts[0].lower() == TRASH_DIR_NAME.lower():
        raise ValueError("目标已在回收站隔离目录内，拒绝操作")

    # 逐级检查符号链接 / junction
    cur = abs_root
    for seg in parts:
        cur = os.path.join(cur, seg)
        if _is_link_or_junction(cur):
            raise ValueError("拒绝操作符号链接或目录联接（junction）")

    norm_rel = "/".join(parts)
    abs_target = os.path.join(abs_root, *parts)
    real_target = os.path.realpath(abs_target) if os.path.exists(abs_target) else os.path.abspath(abs_target)
    try:
        common = os.path.commonpath([os.path.normcase(real_root), os.path.normcase(real_target)])
    except ValueError as exc:
        raise ValueError("目标路径不在图库根目录盘符内，拒绝操作") from exc
    if common != os.path.normcase(real_root) or os.path.normcase(real_target) == os.path.normcase(real_root):
        raise ValueError("目标路径越出图库根目录边界，拒绝操作")

    return norm_rel, abs_target


def _cleanup_empty_parents(start_dir: str, stop_root: str) -> None:
    """自下而上清理空父目录，严格停在 stop_root 之前，绝不删除根目录。"""
    if not start_dir or not stop_root:
        return
    root_norm = os.path.normcase(os.path.abspath(stop_root))
    cur = os.path.abspath(start_dir)
    for _ in range(16):
        cur_norm = os.path.normcase(cur)
        if cur_norm == root_norm:
            break
        try:
            if os.path.commonpath([root_norm, cur_norm]) != root_norm:
                break
        except ValueError:
            break
        if os.path.basename(cur).lower() == TRASH_DIR_NAME.lower():
            break
        try:
            if not os.path.isdir(cur) or os.listdir(cur):
                break
            os.rmdir(cur)
        except OSError:
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent


def _cleanup_empty_trash_root(library_root: str) -> None:
    if not library_root:
        return
    trash_root = os.path.join(os.path.abspath(library_root), TRASH_DIR_NAME)
    try:
        if os.path.isdir(trash_root) and not _is_link_or_junction(trash_root) and not os.listdir(trash_root):
            os.rmdir(trash_root)
    except OSError:
        pass


def _safe_remove_trashed_dir(library_root: str, trashed_rel_path: str) -> int:
    """安全移除 .phanes_trash/ 下的隔离目录并统计移除的普通文件数（不跟随符号链接）。"""
    if not library_root or not trashed_rel_path:
        return 0
    try:
        norm_rel, abs_dir = _validate_rel_inside_root(
            library_root, trashed_rel_path, reject_trash_dir=False
        )
    except ValueError:
        logger.warning("拒绝删除越界回收站目录: %s", trashed_rel_path)
        return 0
    if not norm_rel.startswith(f"{TRASH_DIR_NAME}/"):
        logger.warning("拒绝删除非隔离目录路径: %s", norm_rel)
        return 0
    if not os.path.exists(abs_dir):
        _cleanup_empty_trash_root(library_root)
        return 0
    if _is_link_or_junction(abs_dir):
        logger.warning("拒绝删除符号链接隔离目录: %s", norm_rel)
        return 0

    removed_files = 0
    for dirpath, dirnames, filenames in os.walk(abs_dir, topdown=False, followlinks=False):
        for fn in filenames:
            fp = os.path.join(dirpath, fn)
            try:
                os.unlink(fp)
                removed_files += 1
            except OSError:
                pass
        for dn in dirnames:
            dp = os.path.join(dirpath, dn)
            if _is_link_or_junction(dp):
                try:
                    os.unlink(dp)
                except OSError:
                    try:
                        os.rmdir(dp)
                    except OSError:
                        pass
            else:
                try:
                    os.rmdir(dp)
                except OSError:
                    pass
    try:
        shutil.rmtree(abs_dir)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("清理回收站隔离目录未完全成功 (%s): %s", norm_rel, exc)
    _cleanup_empty_trash_root(library_root)
    return removed_files
