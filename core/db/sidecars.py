"""通用视频伴随资产 (.sidecars/{work_id}/) 管理与目录标记协作模块 (core/db/sidecars.py)。"""

from __future__ import annotations

import json
import os
import re
import shutil
from typing import Any

from ..plugin_sdk import atomic_link_or_copy_tree
from .move_fs import rewrite_rel_prefix
from .queries_audio import is_path_within_root
from .trash_folder_queries import remap_rel_path_to_trash_folder

SIDECARS_DIR_NAME = ".sidecars"
FOLDER_MARKER_FILENAME = ".phanes_folder.json"
SUBTITLE_LAN_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}\Z")
_STATS_EXTRA_KEY_RE = re.compile(r"^[a-z0-9_]{1,40}\Z")

_COVER_EXTS = ("jpg", "jpeg", "png", "webp")
_DANMAKU_RE = re.compile(r"^p(\d+)\.danmaku\.json$", re.IGNORECASE)
_SUBTITLE_RE = re.compile(r"^p(\d+)\.sub\.([A-Za-z0-9_-]{1,32})\.json$", re.IGNORECASE)
_COMMENTS_FILENAME = "comments.json"
_TEMP_SUFFIXES = (".tmp", ".part", ".downloading")
_FILE_LOCAL_KEYS = frozenset({"rel_path", "width", "height", "file_size"})


def _norm_rel(path: str) -> str: return str(path or "").replace("\\", "/").strip("/")
def _to_library_rel(abs_path: str, library_root: str) -> str: return os.path.relpath(os.path.abspath(abs_path), os.path.abspath(library_root)).replace("\\", "/")
def _pick_rel_path(prev_val: Any, inc_val: Any, *, is_primary: bool) -> str:
  prev_rel, inc_rel = str(prev_val or "").strip(), str(inc_val or "").strip()
  return prev_rel if not is_primary else (inc_rel or prev_rel)

def _is_safe_work_id(work_id: str) -> bool:
  wid = str(work_id or "").strip()
  return bool(wid and wid not in (".", "..") and not any(ch in wid for ch in ("/", "\\", "\x00")) and ".." not in wid)

def _is_safe_rel_path(raw_path: str) -> str | None:
  raw = str(raw_path or "")
  if not raw or "\x00" in raw or os.path.isabs(raw) or raw.replace("\\", "/").startswith("/"):
    return None
  parts = raw.replace("\\", "/").split("/")
  if ":" in parts[0] or ".." in parts:
    return None
  clean = [seg for seg in parts if seg not in ("", ".")]
  return "/".join(clean) if clean else None

def _safe_int(value: Any, default: int = 0) -> int:
  try: return int(value)
  except (TypeError, ValueError): return default


def sanitize_stats_extra(raw: Any) -> dict[str, int]:
  """校验并清洗扩展互动计数（仅保留最多 16 个合法非负整数键，拒绝 bool）。"""
  if not isinstance(raw, dict):
    return {}
  out: dict[str, int] = {}
  for key, val in raw.items():
    if not isinstance(key, str) or not _STATS_EXTRA_KEY_RE.match(key):
      continue
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
      continue
    out[key] = int(val)
    if len(out) >= 16:
      break
  return out


def merge_stats_extra(existing: Any, incoming: Any) -> dict[str, int]:
  """合并既有与新增扩展互动计数，清洗非法值并在超过 16 键时优先保留最新键。"""
  merged: dict[str, int] = {}
  for src in (existing, incoming):
    if not isinstance(src, dict):
      continue
    for key, val in src.items():
      if not isinstance(key, str) or not _STATS_EXTRA_KEY_RE.match(key):
        continue
      if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        continue
      merged.pop(key, None)
      merged[key] = int(val)
  if len(merged) > 16:
    merged = dict(list(merged.items())[-16:])
  return merged

def _prune_empty_dir(path: str) -> None:
  try:
    if os.path.isdir(path) and not os.path.islink(path) and not os.listdir(path): os.rmdir(path)
  except OSError: pass

def _probe_image_dims(abs_path: str) -> tuple[int, int]:
  try:
    from PIL import Image
    with Image.open(abs_path) as im: return max(0, int(im.width)), max(0, int(im.height))
  except Exception: return 0, 0

def _move_path(src: str, dst: str) -> None:
  try: os.replace(src, dst)
  except OSError: shutil.move(src, dst)


def read_folder_marker(folder_abs: str) -> dict[str, str] | None:
  """读取收藏夹目录内的 `.phanes_folder.json` 身份标记；缺失或损坏时返回 None。"""
  mpath = os.path.join(folder_abs, FOLDER_MARKER_FILENAME) if folder_abs else ""
  if not mpath or not os.path.isfile(mpath):
    return None
  try:
    with open(mpath, "r", encoding="utf-8") as f:
      raw = json.load(f)
  except Exception:
    return None
  if not isinstance(raw, dict):
    return None
  keys = ("handle", "external_id", "display_name", "group_type")
  res = {k: str(raw.get(k) or "").strip() for k in keys}
  return res if any(res.values()) else None


def write_folder_marker(folder_abs: str, *, handle: str, external_id: str, display_name: str, group_type: str) -> None:
  """原子写入收藏夹 `.phanes_folder.json` 标记（`.tmp` + `os.replace`）。"""
  os.makedirs(folder_abs, exist_ok=True)
  mpath = os.path.join(folder_abs, FOLDER_MARKER_FILENAME)
  tmp_path = f"{mpath}.tmp"
  payload = {k: str(v or "").strip() for k, v in (
    ("handle", handle), ("external_id", external_id), ("display_name", display_name), ("group_type", group_type),
  )}
  try:
    with open(tmp_path, "w", encoding="utf-8") as f:
      json.dump(payload, f, ensure_ascii=False, indent=2)
      f.flush()
    os.replace(tmp_path, mpath)
  except Exception:
    if os.path.exists(tmp_path):
      try: os.remove(tmp_path)
      except OSError: pass
    raise


def resolve_sidecar_abs_path(library_root: str, rel_path: str, *, folder_rel_path: str = "",
  trash_folder_rel: str = "") -> str | None:
  """规范化并校验伴随文件绝对路径严格位于 library_root 内；缺失且在回收站时自动重映射。"""
  safe_rel = _is_safe_rel_path(rel_path) if library_root else None
  if not safe_rel:
    return None
  abs_root = os.path.realpath(library_root)
  cand = os.path.realpath(os.path.join(abs_root, *safe_rel.split("/")))
  if not is_path_within_root(cand, abs_root):
    return None
  if os.path.isfile(cand):
    return cand
  if folder_rel_path and trash_folder_rel:
    mapped = _is_safe_rel_path(remap_rel_path_to_trash_folder(safe_rel, folder_rel_path, trash_folder_rel) or "")
    if mapped:
      mapped_abs = os.path.realpath(os.path.join(abs_root, *mapped.split("/")))
      if is_path_within_root(mapped_abs, abs_root) and os.path.isfile(mapped_abs):
        return mapped_abs
  return None


def extract_sidecar_cover_override(extra_metadata: dict[str, Any], library_root: str, *, folder_rel_path: str = "",
  trash_folder_rel: str = "") -> dict[str, Any] | None:
  """若作品存在合法磁盘伴随封面文件，返回供缩略图路由与预热使用的图像源描述。"""
  cover = extra_metadata.get("cover") if isinstance(extra_metadata, dict) else None
  if not isinstance(cover, dict) or not library_root:
    return None
  full_path = resolve_sidecar_abs_path(library_root, str(cover.get("rel_path") or "").strip(),
    folder_rel_path=folder_rel_path, trash_folder_rel=trash_folder_rel)
  if full_path is None:
    return None
  try:
    st = os.stat(full_path)
  except OSError:
    return None
  width, height = max(0, _safe_int(cover.get("width"))), max(0, _safe_int(cover.get("height")))
  if width <= 0 or height <= 0:
    width, height = _probe_image_dims(full_path)
  return {"full_path": full_path, "rel_path": _to_library_rel(full_path, library_root), "media_type": "image",
    "width": width, "height": height, "file_size": int(st.st_size), "file_mtime": int(st.st_mtime),
    "is_sidecar_cover": True}


def extract_sidecar_rel_path(extra_metadata: dict[str, Any], kind: str, *, media_index: int = 0,
  lan: str = "") -> str:
  """按伴随类型与分 P/语言提取 extra_metadata 中的相对路径（非法 kind/lan 返回空串）。"""
  if not isinstance(extra_metadata, dict):
    return ""
  if kind == "comments":
    cm = extra_metadata.get("comments")
    return str(cm.get("rel_path") or "").strip() if isinstance(cm, dict) else ""
  if kind not in ("danmaku", "subtitle") or (kind == "subtitle" and not SUBTITLE_LAN_RE.match(str(lan or ""))):
    return ""
  parts = extra_metadata.get("parts")
  if not isinstance(parts, list):
    return ""
  for pos, part in enumerate(parts):
    if not isinstance(part, dict) or _safe_int(part.get("index", pos), -1) != int(media_index):
      continue
    if kind == "danmaku":
      return str(part.get("danmaku_rel_path") or "").strip()
    for sub in part.get("subtitles") or []:
      if isinstance(sub, dict) and str(sub.get("lan") or "") == lan:
        return str(sub.get("rel_path") or "").strip()
    return ""
  return ""


def _scan_sidecar_dir(sidecar_dir: str) -> tuple[str | None, dict[int, str], dict[int, dict[str, str]], str | None] | None:
  if not os.path.isdir(sidecar_dir):
    return None, {}, {}, None
  cover_candidates: dict[str, str] = {}
  danmaku_by_idx: dict[int, str] = {}
  subs_by_idx: dict[int, dict[str, str]] = {}
  comments_file: str | None = None
  try:
    with os.scandir(sidecar_dir) as entries:
      for entry in entries:
        if not entry.is_file(follow_symlinks=False):
          continue
        name, low = entry.name, entry.name.lower()
        if low.startswith(".") or low.endswith(_TEMP_SUFFIXES):
          continue
        if low == _COMMENTS_FILENAME:
          comments_file = entry.path
        elif low.startswith("cover.") and (ext := low.rsplit(".", 1)[-1]) in _COVER_EXTS:
          cover_candidates[ext] = entry.path
        elif dm := _DANMAKU_RE.match(name):
          danmaku_by_idx[int(dm.group(1))] = entry.path
        elif (sm := _SUBTITLE_RE.match(name)) and SUBTITLE_LAN_RE.match(sm.group(2)):
          subs_by_idx.setdefault(int(sm.group(1)), {})[sm.group(2)] = entry.path
  except OSError:
    return None
  cover_file = next((cover_candidates[ext] for ext in _COVER_EXTS if ext in cover_candidates), None)
  return cover_file, danmaku_by_idx, subs_by_idx, comments_file


def _reconcile_file_dict(cur: Any, disk_file: str | None, library_root: str, *, probe_dims: bool) -> dict[str, Any] | None:
  cur_d = cur if isinstance(cur, dict) else None
  if disk_file is None:
    if cur_d is None or not str(cur_d.get("rel_path") or "").strip():
      return cur_d
    drop = ("rel_path", "width", "height", "file_size") if probe_dims else ("rel_path", "file_size")
    cleaned = {k: v for k, v in cur_d.items() if k not in drop}
    return cleaned or None
  rel_p = _to_library_rel(disk_file, library_root)
  try:
    fsize = int(os.path.getsize(disk_file))
  except OSError:
    fsize = 0
  nxt = dict(cur_d or {})
  if probe_dims:
    same = (
      cur_d is not None and _norm_rel(str(cur_d.get("rel_path") or "")) == rel_p
      and _safe_int(cur_d.get("file_size"), -1) == fsize
      and _safe_int(cur_d.get("width")) > 0 and _safe_int(cur_d.get("height")) > 0
    )
    if not same:
      nxt["width"], nxt["height"] = _probe_image_dims(disk_file)
  nxt["rel_path"] = rel_p
  nxt["file_size"] = fsize
  return nxt


def reconcile_work_video_sidecars(folder_abs: str, library_root: str, work_id: str,
  existing_extra: dict[str, Any]) -> dict[str, Any]:
  """扫描 `{folder_abs}/.sidecars/{work_id}/` 并无损对账 cover/parts/comments，保留既有标题、cid 与统计字段。"""
  base = dict(existing_extra) if isinstance(existing_extra, dict) else {}
  if not folder_abs or not library_root or not _is_safe_work_id(work_id):
    return base
  sidecar_dir = os.path.join(folder_abs, SIDECARS_DIR_NAME, work_id)
  if not is_path_within_root(sidecar_dir, library_root):
    return base
  scanned = _scan_sidecar_dir(sidecar_dir)
  if scanned is None:
    return base
  cover_file, danmaku_by_idx, subs_by_idx, comments_file = scanned

  for key, fpath, probe in (("cover", cover_file, True), ("comments", comments_file, False)):
    updated = _reconcile_file_dict(base.get(key), fpath, library_root, probe_dims=probe)
    if updated is not None:
      base[key] = updated
    else:
      base.pop(key, None)

  parts_map: dict[int, dict[str, Any]] = {}
  for pos, raw_p in enumerate(base.get("parts") if isinstance(base.get("parts"), list) else []):
    if isinstance(raw_p, dict):
      p_idx = _safe_int(raw_p.get("index", pos), pos)
      parts_map[p_idx] = {**raw_p, "index": p_idx}
  all_indices = sorted(set(parts_map) | set(danmaku_by_idx) | set(subs_by_idx))
  if all_indices:
    rebuilt: list[dict[str, Any]] = []
    for p_idx in all_indices:
      part = dict(parts_map.get(p_idx, {"index": p_idx}))
      if p_idx in danmaku_by_idx:
        part["danmaku_rel_path"] = _to_library_rel(danmaku_by_idx[p_idx], library_root)
      else:
        part.pop("danmaku_rel_path", None)
      prev_subs = {str(s["lan"]): dict(s) for s in (part.get("subtitles") or []) if isinstance(s, dict) and s.get("lan")}
      if p_idx in subs_by_idx:
        part["subtitles"] = [
          {**{k: v for k, v in prev_subs.get(lan, {}).items() if k != "rel_path"}, "lan": lan,
           "rel_path": _to_library_rel(subs_by_idx[p_idx][lan], library_root)}
          for lan in sorted(subs_by_idx[p_idx])
        ]
      else:
        part.pop("subtitles", None)
      rebuilt.append(part)
    base["parts"] = rebuilt
  return base


def _merge_local_rel_dict(prev_raw: Any, inc_raw: dict[str, Any], *, is_primary: bool) -> dict[str, Any]:
  prev_d = prev_raw if isinstance(prev_raw, dict) else {}
  out = dict(prev_d)
  for k, v in inc_raw.items():
    if k == "rel_path":
      if rel := _pick_rel_path(prev_d.get("rel_path"), v, is_primary=is_primary): out["rel_path"] = rel
      else: out.pop("rel_path", None)
    elif not is_primary and k in _FILE_LOCAL_KEYS: continue
    elif v not in ("", None, 0) or k not in out: out[k] = v
  return out


def merge_sibling_video_sidecars_extra(cur: dict[str, Any], inc: dict[str, Any], *,
  is_primary: bool) -> dict[str, Any]:
  """合并同作品跨文件夹副本的伴随索引，非主行保留本地路径并回填共享元数据。"""
  out = dict(cur) if isinstance(cur, dict) else {}
  if not isinstance(inc, dict): return out
  for key in ("cover", "comments"):
    if isinstance(inc.get(key), dict):
      if merged_d := _merge_local_rel_dict(out.get(key), inc[key], is_primary=is_primary): out[key] = merged_d
      else: out.pop(key, None)

  if isinstance(inc.get("parts"), list):
    prev_by_idx = {
      _safe_int(p.get("index", pos), pos): dict(p)
      for pos, p in enumerate(out.get("parts") if isinstance(out.get("parts"), list) else []) if isinstance(p, dict)
    }
    for pos, inc_p in enumerate(inc["parts"]):
      if not isinstance(inc_p, dict): continue
      p_idx = _safe_int(inc_p.get("index", pos), pos)
      prev_p = prev_by_idx.get(p_idx, {"index": p_idx})
      merged_p = {**prev_p, "index": p_idx}
      for pk, pv in inc_p.items():
        if pk == "danmaku_rel_path":
          if dm := _pick_rel_path(prev_p.get("danmaku_rel_path"), pv, is_primary=is_primary): merged_p["danmaku_rel_path"] = dm
          else: merged_p.pop("danmaku_rel_path", None)
        elif pk == "subtitles" and isinstance(pv, list):
          sub_map = {str(ps["lan"]): dict(ps) for ps in (prev_p.get("subtitles") or []) if isinstance(ps, dict) and ps.get("lan")}
          for ins in pv:
            if not isinstance(ins, dict) or not ins.get("lan"): continue
            lan = str(ins["lan"])
            if not is_primary and lan not in sub_map: continue
            sub_map[lan] = _merge_local_rel_dict(sub_map.get(lan), ins, is_primary=is_primary)
          if sub_map: merged_p["subtitles"] = [sub_map[k] for k in sorted(sub_map)]
          else: merged_p.pop("subtitles", None)
        elif pv not in ("", None, 0) or pk not in merged_p: merged_p[pk] = pv
      prev_by_idx[p_idx] = merged_p
    out["parts"] = [prev_by_idx[k] for k in sorted(prev_by_idx)]

  if isinstance(inc.get("stats_extra"), dict):
    merged_stats = dict(out.get("stats_extra") if isinstance(out.get("stats_extra"), dict) else {})
    for sk, sv in inc["stats_extra"].items():
      pv = merged_stats.get(sk)
      if isinstance(sv, (int, float)) and not isinstance(sv, bool) and isinstance(pv, (int, float)) and not isinstance(pv, bool):
        merged_stats[sk] = max(pv, sv)
      elif sv not in ("", None, 0) or sk not in merged_stats:
        merged_stats[sk] = sv
    out["stats_extra"] = merged_stats

  if "total_duration_ms" in inc:
    inc_dur, cur_dur = max(0, _safe_int(inc.get("total_duration_ms"))), max(0, _safe_int(out.get("total_duration_ms")))
    if inc_dur > 0 and (is_primary or cur_dur <= 0):
      out["total_duration_ms"] = inc_dur
    elif cur_dur > 0:
      out["total_duration_ms"] = cur_dur
  return out


def remove_work_video_sidecars(detail: dict[str, Any], *, library_root: str, allowed_dirs_norm: set[str]) -> int:
  """仅删除属于 allowed_dirs_norm 且严格位于 library_root 内的 `{creator_dir}/.sidecars/{work_id}/`。"""
  wid = str(detail.get("work_id") or "").strip()
  if not library_root or not allowed_dirs_norm or not _is_safe_work_id(wid):
    return 0
  abs_root = os.path.abspath(library_root)
  candidate_dirs: dict[str, str] = {}

  def _add_dir(dpath: str) -> None:
    if dpath:
      abs_d = os.path.abspath(dpath)
      norm_d = os.path.normcase(abs_d)
      if norm_d in allowed_dirs_norm and is_path_within_root(abs_d, abs_root):
        candidate_dirs.setdefault(norm_d, abs_d)

  folder_rel = _is_safe_rel_path(str(detail.get("creator_folder_rel_path") or ""))
  if folder_rel:
    _add_dir(os.path.join(abs_root, *folder_rel.split("/")))
  for mf in detail.get("media_files") or []:
    if isinstance(mf, dict) and mf.get("full_path"):
      _add_dir(os.path.dirname(str(mf["full_path"])))

  removed = 0
  for creator_dir in candidate_dirs.values():
    sc_root = os.path.join(creator_dir, SIDECARS_DIR_NAME)
    target_dir = os.path.join(sc_root, wid)
    if not is_path_within_root(target_dir, abs_root) or os.path.islink(sc_root) or os.path.islink(target_dir):
      continue
    if os.path.isdir(target_dir):
      for root, dirs, files in os.walk(target_dir, topdown=False):
        for fname in files:
          try: os.remove(os.path.join(root, fname)); removed += 1
          except OSError: pass
        for dname in dirs: _prune_empty_dir(os.path.join(root, dname))
      _prune_empty_dir(target_dir)
    _prune_empty_dir(sc_root)
  return removed


def _json_has_sidecar_prefix(obj: Any, marker_prefix: str) -> bool:
  if isinstance(obj, str):
    return obj.replace("\\", "/").lstrip("/").lower().startswith(marker_prefix)
  if isinstance(obj, dict):
    return any(_json_has_sidecar_prefix(v, marker_prefix) for v in obj.values())
  if isinstance(obj, list):
    return any(_json_has_sidecar_prefix(v, marker_prefix) for v in obj)
  return False


def is_work_sidecars_shared(conn: Any, source: str, work_id: str, exclude_row_id: int, old_folder_rel: str) -> bool:
  """判定同库其他活跃作品是否共享同一 `.sidecars/{work_id}/` 目录。"""
  norm_old = _norm_rel(old_folder_rel).lower()
  if not norm_old or not work_id:
    return False
  marker_prefix = f"{norm_old}/{SIDECARS_DIR_NAME}/{work_id.lower()}/"
  rows = conn.execute(
    "SELECT w.extra_metadata_json, c.folder_rel_path FROM works w JOIN creators c ON c.id = w.creator_id "
    "WHERE w.source = ? AND w.work_id = ? AND w.id != ? AND w.trashed_at = 0 AND c.trashed_at = 0",
    (source, work_id, int(exclude_row_id)),
  ).fetchall()
  for r in rows:
    if _norm_rel(str(r["folder_rel_path"] or "")).lower() == norm_old:
      return True
    try:
      extra = json.loads(str(r["extra_metadata_json"] or "{}"))
    except (ValueError, TypeError):
      continue
    if _json_has_sidecar_prefix(extra, marker_prefix):
      return True
  return False


def move_or_link_work_video_sidecars(src_folder_abs: str, dst_folder_abs: str, work_id: str, *, keep_source: bool,
  rollback_ops: list[tuple[str, str, bool]]) -> bool:
  """移动或硬链接/原子复制 `{folder}/.sidecars/{work_id}/`，并追加回滚记录。"""
  if not src_folder_abs or not dst_folder_abs or not _is_safe_work_id(work_id):
    return False
  src_sc_root = os.path.join(src_folder_abs, SIDECARS_DIR_NAME)
  src_dir = os.path.join(src_sc_root, work_id)
  dst_sc_root = os.path.join(dst_folder_abs, SIDECARS_DIR_NAME)
  dst_dir = os.path.join(dst_sc_root, work_id)
  if not os.path.isdir(src_dir) or os.path.normcase(os.path.abspath(src_dir)) == os.path.normcase(os.path.abspath(dst_dir)):
    return False

  dst_existed = os.path.exists(dst_dir)
  if keep_source:
    stats = atomic_link_or_copy_tree(src_dir, dst_dir)
    if not dst_existed and os.path.isdir(dst_dir):
      rollback_ops.append((src_dir, dst_dir, True))
    return bool(stats.get("linked_or_copied", 0) > 0)

  os.makedirs(dst_sc_root, exist_ok=True)
  if not dst_existed:
    _move_path(src_dir, dst_dir)
    rollback_ops.append((src_dir, dst_dir, False))
    _prune_empty_dir(src_sc_root)
    return True

  moved_any = False
  for root, _dirs, files in os.walk(src_dir):
    rel = os.path.relpath(root, src_dir)
    target_root = dst_dir if rel == "." else os.path.join(dst_dir, rel)
    os.makedirs(target_root, exist_ok=True)
    for fname in files:
      src_fp, dst_fp = os.path.join(root, fname), os.path.join(target_root, fname)
      if not os.path.exists(dst_fp):
        _move_path(src_fp, dst_fp)
        rollback_ops.append((src_fp, dst_fp, False))
        moved_any = True
  for root, dirs, _files in os.walk(src_dir, topdown=False):
    for dname in dirs:
      _prune_empty_dir(os.path.join(root, dname))
    _prune_empty_dir(root)
  _prune_empty_dir(src_sc_root)
  return moved_any


def rollback_move_ops_entries(rollback_ops: list[tuple[str, str, bool]]) -> None:
  """逆序回滚文件与伴随目录迁移记录（兼容原 3 元组格式）。"""
  for orig_abs, moved_abs, copied_only in reversed(rollback_ops):
    try:
      if copied_only:
        if os.path.isdir(moved_abs): shutil.rmtree(moved_abs, ignore_errors=True)
        elif os.path.isfile(moved_abs): os.remove(moved_abs)
      elif os.path.isdir(moved_abs) and not os.path.exists(orig_abs):
        os.makedirs(os.path.dirname(orig_abs), exist_ok=True)
        _move_path(moved_abs, orig_abs)
      elif os.path.isfile(moved_abs) and not os.path.exists(orig_abs):
        os.makedirs(os.path.dirname(orig_abs), exist_ok=True)
        shutil.move(moved_abs, orig_abs)
      if os.path.basename(os.path.dirname(moved_abs)) == SIDECARS_DIR_NAME:
        _prune_empty_dir(os.path.dirname(moved_abs))
    except OSError: pass


def rewrite_sidecar_extra_metadata_paths(extra: dict[str, Any], old_folder_rel: str,
  new_folder_rel: str) -> dict[str, Any]:
  """重写 extra_metadata 中 cover/comments/parts 的伴随文件路径前缀（不修改原字典）。"""
  out = dict(extra) if isinstance(extra, dict) else {}
  if not out or not old_folder_rel or not new_folder_rel:
    return out
  for key in ("cover", "comments"):
    if isinstance(entry := out.get(key), dict) and entry.get("rel_path"):
      out[key] = {**entry, "rel_path": rewrite_rel_prefix(str(entry["rel_path"]), old_folder_rel, new_folder_rel)}
  if isinstance(out.get("parts"), list):
    patched_parts: list[Any] = []
    for part in out["parts"]:
      if not isinstance(part, dict): patched_parts.append(part); continue
      cp = dict(part)
      if cp.get("danmaku_rel_path"):
        cp["danmaku_rel_path"] = rewrite_rel_prefix(str(cp["danmaku_rel_path"]), old_folder_rel, new_folder_rel)
      if isinstance(cp.get("subtitles"), list):
        cp["subtitles"] = [{**s, "rel_path": rewrite_rel_prefix(str(s["rel_path"]), old_folder_rel, new_folder_rel)}
          if isinstance(s, dict) and s.get("rel_path") else s for s in cp["subtitles"]]
      patched_parts.append(cp)
    out["parts"] = patched_parts
  return out
