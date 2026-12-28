"""伴随音频路径安全解析与作品磁盘文件/音频同步清理辅助 (core/db/queries_audio.py)。"""

from __future__ import annotations

import json
import os
from typing import Any, Callable

_AUDIO_SIDECAR_EXTS = ("mp3", "m4a")


def is_path_within_root(target_path: str, root_dir: str) -> bool:
    """校验 target_path 是否严格位于 root_dir 内部，防止路径穿越。"""
    if not target_path or not root_dir:
        return False
    try:
        abs_target = os.path.normcase(os.path.abspath(target_path))
        abs_root = os.path.normcase(os.path.abspath(root_dir))
        return os.path.commonpath([abs_target, abs_root]) == abs_root
    except ValueError:
        return False


def has_companion_audio(extra_metadata: Any) -> bool:
    if not isinstance(extra_metadata, dict):
        return False
    audio = extra_metadata.get("audio")
    return bool(isinstance(audio, dict) and str(audio.get("rel_path") or "").strip())


def resolve_audio_from_row(
    row: Any,
    *,
    library_root: str,
    join_fn: Callable[[str], str],
) -> dict[str, Any] | None:
    """从 works+creators 查询行解析伴随音频绝对路径（优先本创作者目录同名文件）。"""
    if row is None or not library_root:
        return None
    try:
        extra = json.loads(row["extra_metadata_json"] or "{}")
    except Exception:
        extra = {}
    audio = extra.get("audio") if isinstance(extra, dict) else None
    if not isinstance(audio, dict):
        return None
    rel_path = str(audio.get("rel_path") or "").replace("\\", "/").strip("/")
    if not rel_path:
        return None

    full_path = join_fn(rel_path)
    if not is_path_within_root(full_path, library_root):
        return None

    folder_rel = str(row["creator_folder_rel_path"] or "").replace("\\", "/").strip("/")
    if folder_rel:
        local_rel = f"{folder_rel}/{os.path.basename(rel_path)}"
        local_full = join_fn(local_rel)
        if is_path_within_root(local_full, library_root) and os.path.isfile(local_full):
            rel_path = local_rel
            full_path = local_full

    return {
        "work_row_id": int(row["id"]),
        "source": row["source"],
        "work_id": row["work_id"],
        "rel_path": rel_path,
        "full_path": full_path,
        "title": str(audio.get("title") or ""),
        "author": str(audio.get("author") or ""),
        "duration_ms": int(audio.get("duration_ms") or 0),
        "file_size": int(audio.get("file_size") or 0),
    }


def remove_work_disk_files(
    detail: dict[str, Any],
    *,
    library_root: str,
    join_fn: Callable[[str], str],
) -> tuple[int, set[str]]:
    """删除单条作品的视觉媒体文件及本目录伴随音频（绝不误删跨文件夹副本）。"""
    removed_files = 0
    removed_dirs: set[str] = set()
    allowed_dirs_norm: set[str] = set()
    allowed_dirs_raw: list[str] = []

    def _register_dir(dpath: str) -> None:
        if not dpath:
            return
        norm = os.path.normcase(os.path.abspath(dpath))
        if norm not in allowed_dirs_norm:
            allowed_dirs_norm.add(norm)
            allowed_dirs_raw.append(dpath)

    folder_rel = str(detail.get("creator_folder_rel_path") or "").strip()
    if folder_rel:
        _register_dir(join_fn(folder_rel))

    for mf in detail.get("media_files", []):
        fp = mf.get("full_path")
        if fp:
            _register_dir(os.path.dirname(fp))
        if fp and os.path.isfile(fp):
            try:
                os.remove(fp)
                removed_files += 1
                removed_dirs.add(os.path.dirname(fp))
            except OSError:
                pass

    removed_audio_norms: set[str] = set()
    extra = detail.get("extra_metadata") if isinstance(detail.get("extra_metadata"), dict) else {}
    audio = extra.get("audio") if isinstance(extra, dict) else None
    if isinstance(audio, dict):
        arel = str(audio.get("rel_path") or "").replace("\\", "/").strip("/")
        if arel and library_root:
            afull = join_fn(arel)
            if (
                is_path_within_root(afull, library_root)
                and os.path.normcase(os.path.abspath(os.path.dirname(afull))) in allowed_dirs_norm
                and os.path.isfile(afull)
            ):
                try:
                    os.remove(afull)
                    removed_files += 1
                    removed_audio_norms.add(os.path.normcase(os.path.abspath(afull)))
                except OSError:
                    pass

    wid_str = str(detail.get("work_id") or "").strip()
    if wid_str and library_root:
        for dpath in allowed_dirs_raw:
            for ext in _AUDIO_SIDECAR_EXTS:
                cand = os.path.join(dpath, f"{wid_str}-audio.{ext}")
                norm_cand = os.path.normcase(os.path.abspath(cand))
                if norm_cand in removed_audio_norms:
                    continue
                if is_path_within_root(cand, library_root) and os.path.isfile(cand):
                    try:
                        os.remove(cand)
                        removed_files += 1
                        removed_audio_norms.add(norm_cand)
                    except OSError:
                        pass

    return removed_files, removed_dirs
