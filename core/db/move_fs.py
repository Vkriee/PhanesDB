"""跨收藏夹本地文件与目录原子迁移纯文件系统原语 (core/db/move_fs.py)。

职责：
- 单文件硬链接优先 / `.tmp` + `os.replace` 原子复制与安全移动（支持保留共享源文件）；
- 目录递归安全合并（保留大体积完好文件、跳过临时残片）与多层空源目录安全清理；
- 图集目录相对路径解析、前缀重写与 `extra_metadata_json`（`chapters[].folder_rel_path` / `audio.rel_path`）同步重写。
"""

from __future__ import annotations

import os
import shutil
from typing import Any

from ..plugin_sdk import atomic_link_or_copy
from .queries_audio import is_path_within_root


def _cleanup_empty_work_dirs(
    dir_entries: list[tuple[str, int]],
    *,
    library_root: str,
    protected_dirs: set[str],
) -> None:
    """
    在 work_as_folder 作品磁盘文件删除后，按「由深到浅」顺序安全清理空目录：
    - 先删除空章节子目录，再判断父级本子目录是否为空并删除；
    - 严格校验目录位于 library_root 内且深度大于收藏夹/创作者目录（至少 >= 2），
      绝不删除收藏夹目录或媒体库根目录。
    """
    if not dir_entries or not library_root:
        return
    abs_root = os.path.abspath(library_root)
    norm_root = os.path.normcase(abs_root)
    protected = set(protected_dirs)
    protected.add(norm_root)

    candidates: dict[str, tuple[int, str]] = {}
    for raw_dir, min_depth in dir_entries:
        if not raw_dir:
            continue
        cur = os.path.abspath(raw_dir)
        eff_min_depth = max(2, int(min_depth))
        while True:
            if not is_path_within_root(cur, abs_root):
                break
            norm_cur = os.path.normcase(cur)
            if norm_cur in protected:
                break
            try:
                rel = os.path.relpath(cur, abs_root)
            except ValueError:
                break
            parts = [p for p in rel.replace("\\", "/").split("/") if p and p != "."]
            depth = len(parts)
            if depth < eff_min_depth:
                break
            candidates[norm_cur] = (depth, cur)
            parent = os.path.dirname(cur)
            if not parent or os.path.normcase(parent) == norm_cur:
                break
            cur = parent

    for _depth, dpath in sorted(candidates.values(), key=lambda x: (x[0], x[1]), reverse=True):
        try:
            if os.path.isdir(dpath) and not os.listdir(dpath):
                os.rmdir(dpath)
        except OSError:
            pass


def norm_rel(path: str) -> str:
    return str(path or "").replace("\\", "/").strip("/")


def is_temp_artifact(filename: str) -> bool:
    low = filename.lower()
    return low.endswith((".part", ".tmp", ".downloading")) or ".tmp." in low or ".part." in low


def atomic_copy_file(src_abs: str, dst_abs: str) -> None:
    """将 src_abs 通过硬链接优先或 .part + os.replace 原子复制到 dst_abs。"""
    atomic_link_or_copy(src_abs, dst_abs, overwrite=True)


def move_or_copy_single_file(
    src_abs: str,
    dst_abs: str,
    *,
    keep_source: bool = False,
) -> tuple[bool, bool]:
    """
    安全移动或复制单个文件到 dst_abs。
    返回 `(changed, copied_only)`：
    - `changed=True` 表示目标文件已就绪；
    - `copied_only=True` 表示源文件被保留（回滚时仅需删除 dst_abs，无需移回）。
    """
    if not os.path.isfile(src_abs):
        return False, False
    if os.path.normcase(os.path.abspath(src_abs)) == os.path.normcase(os.path.abspath(dst_abs)):
        return False, False

    parent = os.path.dirname(dst_abs)
    if parent:
        os.makedirs(parent, exist_ok=True)

    if os.path.isfile(dst_abs):
        try:
            if os.path.samefile(src_abs, dst_abs):
                if not keep_source:
                    os.remove(src_abs)
                return True, keep_source
        except OSError:
            pass
        try:
            src_sz = os.path.getsize(src_abs)
            dst_sz = os.path.getsize(dst_abs)
        except OSError:
            src_sz, dst_sz = 0, 0
        if dst_sz > 0 and dst_sz >= src_sz:
            if not keep_source:
                os.remove(src_abs)
            return True, keep_source
        if keep_source:
            atomic_copy_file(src_abs, dst_abs)
            return True, True
        os.replace(src_abs, dst_abs)
        return True, False

    if keep_source:
        atomic_copy_file(src_abs, dst_abs)
        return True, True

    try:
        os.replace(src_abs, dst_abs)
    except OSError:
        shutil.move(src_abs, dst_abs)
    return True, False


def safe_merge_dirs(src_dir: str, dst_dir: str) -> None:
    """递归安全合并 src_dir 到 dst_dir（保留大体积完好文件，跳过临时残片）。"""
    os.makedirs(dst_dir, exist_ok=True)
    for root, _dirs, files in os.walk(src_dir, topdown=True):
        rel = os.path.relpath(root, src_dir)
        target_root = dst_dir if rel == "." else os.path.join(dst_dir, rel)
        os.makedirs(target_root, exist_ok=True)
        for fname in files:
            src_fp = os.path.join(root, fname)
            dst_fp = os.path.join(target_root, fname)
            if is_temp_artifact(fname):
                try:
                    os.remove(src_fp)
                except OSError:
                    pass
                continue
            move_or_copy_single_file(src_fp, dst_fp, keep_source=False)

    for root, _dirs, _files in os.walk(src_dir, topdown=False):
        try:
            if os.path.isdir(root) and not os.listdir(root):
                os.rmdir(root)
        except OSError:
            pass


def move_work_dir_safely(
    old_abs: str,
    new_abs: str,
    *,
    library_root: str,
    old_fav_root_abs: str = "",
) -> bool:
    """原子移动或合并目录，并由深到浅清理空源目录（绝不删库根或受保护目录）。"""
    if not os.path.isdir(old_abs):
        return False
    if os.path.normcase(os.path.abspath(old_abs)) == os.path.normcase(os.path.abspath(new_abs)):
        return False

    os.makedirs(os.path.dirname(new_abs), exist_ok=True)
    if os.path.isdir(new_abs):
        safe_merge_dirs(old_abs, new_abs)
    else:
        try:
            os.replace(old_abs, new_abs)
        except OSError:
            shutil.move(old_abs, new_abs)

    protected = {os.path.normcase(os.path.abspath(library_root))}
    if old_fav_root_abs:
        protected.add(os.path.normcase(os.path.abspath(old_fav_root_abs)))
    _cleanup_empty_work_dirs(
        [(os.path.dirname(old_abs), 2)],
        library_root=library_root,
        protected_dirs=protected,
    )
    return True


def resolve_work_folder_rel(
    media_rels: list[str],
    cover_rel: str,
    old_creator_folder_rel: str,
) -> str:
    """
    在 `work_as_folder=True` 模式下，解析当前作品的图集根目录相对路径（支持 2 级单话与 3 级多话）。
    例如：
    - `0_Fav/MyGallery(123)/001.jpg` + `0_Fav` -> `0_Fav/MyGallery(123)`
    - `精选/MyBook(456)/第1话/001.jpg` + `精选` -> `精选/MyBook(456)`
    """
    sample = ""
    for rel in media_rels:
        clean = norm_rel(rel)
        if clean:
            sample = clean
            break
    if not sample:
        sample = norm_rel(cover_rel)
    if not sample:
        return ""

    old_prefix = norm_rel(old_creator_folder_rel)
    if old_prefix:
        prefix_slash = f"{old_prefix}/"
        if sample.lower().startswith(prefix_slash.lower()):
            tail = sample[len(prefix_slash) :]
            first_seg = tail.split("/", 1)[0]
            if first_seg:
                return f"{old_prefix}/{first_seg}"

    parts = [p for p in sample.split("/") if p]
    if len(parts) >= 3:
        return f"{parts[0]}/{parts[1]}"
    if len(parts) == 2:
        return parts[0]
    return ""


def rewrite_rel_prefix(rel_path: str, old_prefix: str, new_prefix: str) -> str:
    clean = norm_rel(rel_path)
    op = norm_rel(old_prefix)
    np = norm_rel(new_prefix)
    if not clean or not op or not np:
        return clean
    if clean.lower() == op.lower():
        return np
    if clean.lower().startswith(f"{op.lower()}/"):
        return f"{np}/{clean[len(op) + 1:]}"
    return clean


def rewrite_extra_metadata_paths(
    extra_meta: dict[str, Any],
    old_prefix: str,
    new_prefix: str,
) -> tuple[dict[str, Any], bool]:
    """重写 extra_metadata 中的 `chapters[].folder_rel_path` 与 `audio.rel_path` 前缀。"""
    if not isinstance(extra_meta, dict) or not old_prefix or not new_prefix:
        return dict(extra_meta) if isinstance(extra_meta, dict) else {}, False

    out = dict(extra_meta)
    changed = False

    if isinstance(out.get("chapters"), list):
        patched_chapters = []
        for ch in out["chapters"]:
            if isinstance(ch, dict) and ch.get("folder_rel_path"):
                old_ch_rel = str(ch["folder_rel_path"])
                new_ch_rel = rewrite_rel_prefix(old_ch_rel, old_prefix, new_prefix)
                if new_ch_rel != old_ch_rel:
                    ch_copy = dict(ch)
                    ch_copy["folder_rel_path"] = new_ch_rel
                    patched_chapters.append(ch_copy)
                    changed = True
                else:
                    patched_chapters.append(ch)
            else:
                patched_chapters.append(ch)
        if changed:
            out["chapters"] = patched_chapters

    audio_info = out.get("audio")
    if isinstance(audio_info, dict) and audio_info.get("rel_path"):
        old_a_rel = str(audio_info["rel_path"])
        new_a_rel = rewrite_rel_prefix(old_a_rel, old_prefix, new_prefix)
        if new_a_rel != old_a_rel:
            a_copy = dict(audio_info)
            a_copy["rel_path"] = new_a_rel
            out["audio"] = a_copy
            changed = True

    return out, changed
