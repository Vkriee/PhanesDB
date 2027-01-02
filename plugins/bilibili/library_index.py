"""Bilibili 本地媒体库索引、收藏夹目录消歧标记与 NTFS 硬链接复用 (plugins/bilibili/library_index.py)。"""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any

from core.db.sidecars import SIDECARS_DIR_NAME, read_folder_marker, write_folder_marker
from core.plugin_sdk import atomic_link_or_copy, atomic_link_or_copy_tree, sanitize_filename

FAVORITES_DIR_NAME = "收藏夹"
_TRASH_DIR_NAME = ".phanes_trash"
_WORK_VIDEO_RE = re.compile(r"^(BV[A-Za-z0-9]+)-(\d+)\.(mp4|mkv|webm|flv)$", re.IGNORECASE)


def _norm_abs(path: Path | str) -> str:
  return os.path.normcase(os.path.abspath(os.fspath(path)))


def resolve_up_folder_path(library_root: Path, mid: str | int, name: str) -> tuple[Path, str]:
  """计算 UP 主投稿归档目录绝对路径与相对路径。"""
  safe_mid = sanitize_filename(str(mid or "").strip(), fallback="unknown")
  safe_name = sanitize_filename(str(name or "").strip(), fallback=safe_mid, max_len=80)
  folder_name = f"{safe_name}({safe_mid})"
  return Path(library_root) / folder_name, folder_name


def resolve_fav_folder_path(
  library_root: Path,
  media_id: str | int,
  title: str,
  *,
  used_names: dict[str, str] | None = None,
) -> tuple[Path, str]:
  """解析干净的 `收藏夹/{标题}` 目录（同名冲突时追加 `({media_id})`）并原子写入身份标记。"""
  root = Path(library_root)
  fav_root = root / FAVORITES_DIR_NAME
  fav_root.mkdir(parents=True, exist_ok=True)

  clean_id = sanitize_filename(str(media_id or "").strip(), fallback="0")
  display_name = str(title or "").strip() or f"收藏夹_{clean_id}"
  clean_title = sanitize_filename(display_name, fallback=f"收藏夹_{clean_id}", max_len=80)
  handle = f"fav_{clean_id}"

  # 优先复用已有相同身份标记的目录
  for entry in sorted(fav_root.iterdir(), key=lambda p: p.name.lower()):
    if not entry.is_dir() or entry.name.startswith("."):
      continue
    marker = read_folder_marker(str(entry))
    if marker and (marker.get("external_id") == clean_id or marker.get("handle") == handle):
      write_folder_marker(
        str(entry),
        handle=handle,
        external_id=clean_id,
        display_name=display_name,
        group_type="favorites",
      )
      if used_names is not None:
        used_names[entry.name.lower()] = clean_id
      return entry, f"{FAVORITES_DIR_NAME}/{entry.name}"

  candidate_name = clean_title
  candidate_path = fav_root / candidate_name
  has_collision = False
  if used_names is not None and candidate_name.lower() in used_names and used_names[candidate_name.lower()] != clean_id:
    has_collision = True
  elif candidate_path.exists():
    marker = read_folder_marker(str(candidate_path))
    if marker is None or (marker.get("external_id") != clean_id and marker.get("handle") != handle):
      has_collision = True

  if has_collision:
    candidate_name = f"{clean_title}({clean_id})"
    candidate_path = fav_root / candidate_name

  candidate_path.mkdir(parents=True, exist_ok=True)
  write_folder_marker(
    str(candidate_path),
    handle=handle,
    external_id=clean_id,
    display_name=display_name,
    group_type="favorites",
  )
  if used_names is not None:
    used_names[candidate_name.lower()] = clean_id
  return candidate_path, f"{FAVORITES_DIR_NAME}/{candidate_name}"


class BilibiliLibraryIndex:
  """扫描媒体库内已存在的 Bilibili 稿件与 `.sidecars/{bvid}/`，支持跨夹零拷贝硬链接复用。"""

  def __init__(self, library_root: Path | str) -> None:
    self.library_root = Path(library_root)
    self._works: dict[str, list[dict[str, Any]]] = {}
    self.fav_markers: dict[str, Path] = {}
    self.refresh()

  def refresh(self) -> None:
    """重新扫描媒体库中的 UP 目录与收藏夹目录。"""
    self._works.clear()
    self.fav_markers.clear()
    if not self.library_root.is_dir():
      return

    for entry in sorted(self.library_root.iterdir(), key=lambda p: p.name.lower()):
      if not entry.is_dir() or entry.name in (_TRASH_DIR_NAME, SIDECARS_DIR_NAME):
        continue
      if entry.name == FAVORITES_DIR_NAME:
        for fav_dir in sorted(entry.iterdir(), key=lambda p: p.name.lower()):
          if not fav_dir.is_dir() or fav_dir.name.startswith("."):
            continue
          marker = read_folder_marker(str(fav_dir))
          if marker and marker.get("external_id"):
            self.fav_markers[marker["external_id"]] = fav_dir
          self._scan_work_folder(fav_dir)
      elif not entry.name.startswith("."):
        self._scan_work_folder(entry)

  def _scan_work_folder(self, folder_abs: Path) -> None:
    by_bvid: dict[str, dict[int, Path]] = {}
    try:
      with os.scandir(folder_abs) as entries:
        for ent in entries:
          if not ent.is_file(follow_symlinks=False):
            continue
          match = _WORK_VIDEO_RE.match(ent.name)
          if not match:
            continue
          bvid = match.group(1)
          media_idx = int(match.group(2))
          by_bvid.setdefault(bvid, {})[media_idx] = Path(ent.path)
    except OSError:
      return

    for bvid, videos in by_bvid.items():
      sc_dir = folder_abs / SIDECARS_DIR_NAME / bvid
      self._works.setdefault(bvid, []).append(
        {
          "folder_abs": folder_abs,
          "videos": videos,
          "sidecar_dir": sc_dir if sc_dir.is_dir() else None,
        }
      )

  def register_work(
    self,
    bvid: str,
    folder_abs: Path,
    videos: dict[int, Path],
    sidecar_dir: Path | None = None,
  ) -> None:
    """在内存索引中增量登记已下载或已复用的作品，便于本轮后续目录直接硬链接。"""
    if not bvid or not videos:
      return
    sc = sidecar_dir if (sidecar_dir is not None and sidecar_dir.is_dir()) else None
    norm_dst = _norm_abs(folder_abs)
    bucket = self._works.setdefault(bvid, [])
    for rec in bucket:
      if _norm_abs(rec["folder_abs"]) == norm_dst:
        rec["videos"] = dict(videos)
        rec["sidecar_dir"] = sc
        return
    bucket.append({"folder_abs": folder_abs, "videos": dict(videos), "sidecar_dir": sc})

  def has_work(self, bvid: str) -> bool:
    return bool(self._works.get(str(bvid or "").strip()))

  def has_work_in_folder(self, bvid: str, folder_abs: Path) -> bool:
    norm_dst = _norm_abs(folder_abs)
    for rec in self._works.get(str(bvid or "").strip()) or []:
      if _norm_abs(rec["folder_abs"]) == norm_dst:
        if any(Path(p).is_file() for p in rec["videos"].values()):
          return True
    return False

  def try_reuse_work(self, bvid: str, dst_folder_abs: Path) -> dict[str, Any] | None:
    """跨文件夹复用已存在的视频文件与 `.sidecars/{bvid}/`（同盘硬链接，跨盘原子复制）。"""
    clean_bvid = str(bvid or "").strip()
    entries = self._works.get(clean_bvid) or []
    if not entries:
      return None

    dst_folder = Path(dst_folder_abs)
    norm_dst = _norm_abs(dst_folder)

    # 若已在目标目录内，直接返回原地状态
    for rec in entries:
      if _norm_abs(rec["folder_abs"]) == norm_dst:
        if any(Path(p).is_file() for p in rec["videos"].values()):
          return {
            "reused": True,
            "already_in_place": True,
            "videos": dict(rec["videos"]),
            "sidecar_dir": rec["sidecar_dir"],
            "files_reused": 0,
          }

    source_rec: dict[str, Any] | None = None
    for rec in entries:
      if any(Path(p).is_file() and Path(p).stat().st_size > 0 for p in rec["videos"].values()):
        source_rec = rec
        break
    if source_rec is None:
      return None

    dst_folder.mkdir(parents=True, exist_ok=True)
    reused_videos: dict[int, Path] = {}
    files_reused = 0
    for idx, src_vid in sorted(source_rec["videos"].items()):
      src_path = Path(src_vid)
      if not src_path.is_file() or src_path.stat().st_size == 0:
        continue
      dst_vid = dst_folder / src_path.name
      atomic_link_or_copy(str(src_path), str(dst_vid))
      reused_videos[idx] = dst_vid
      files_reused += 1

    if not reused_videos:
      return None

    src_sc: Path | None = source_rec.get("sidecar_dir")
    dst_sc: Path | None = None
    if src_sc is not None and src_sc.is_dir():
      dst_sc = dst_folder / SIDECARS_DIR_NAME / clean_bvid
      tree_stats = atomic_link_or_copy_tree(str(src_sc), str(dst_sc))
      files_reused += int(tree_stats.get("linked_or_copied") or 0)

    self.register_work(clean_bvid, dst_folder, reused_videos, dst_sc)
    return {
      "reused": True,
      "already_in_place": False,
      "videos": reused_videos,
      "sidecar_dir": dst_sc,
      "files_reused": files_reused,
    }
