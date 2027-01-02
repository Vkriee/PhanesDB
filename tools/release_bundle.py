"""PhanesDB 双包正式发布构建辅助模块 (tools/release_bundle.py)。

仅使用 Python 标准库：从 Git 已追踪快照导出纯净程序文件（完全不含 .git/ 与
export-ignore 目录），叠加预构建前端与桌面外壳产物，并生成双包发布资产：
- PhanesDB-<tag>-patch.zip（轻量更新包，不含便携 Python 环境）
- PhanesDB-<tag>-full.zip（完整安装包，含纯净便携 Python 环境）
- SHA256SUMS.txt（两包 SHA-256 校验清单）
- release-meta.json（发布资产与运行环境兼容元数据）
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any, Callable
import zipfile

try:
  from core.release_meta import (
    CHECKSUMS_FILE,
    RELEASE_ASSET_META_FILE,
    RELEASE_CHANNEL,
    RELEASE_INFO_FILE,
    RELEASE_MANIFEST_FILE,
    format_sha256sums,
    is_protected_rel_path,
    is_safe_rel_path,
    is_valid_github_repo,
    normalize_rel_path,
    normalize_tag,
    normalize_version,
  )
except ImportError:
  sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
  from core.release_meta import (  # type: ignore[no-redef]
    CHECKSUMS_FILE,
    RELEASE_ASSET_META_FILE,
    RELEASE_CHANNEL,
    RELEASE_INFO_FILE,
    RELEASE_MANIFEST_FILE,
    format_sha256sums,
    is_protected_rel_path,
    is_safe_rel_path,
    is_valid_github_repo,
    normalize_rel_path,
    normalize_tag,
    normalize_version,
  )

_WIN_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DEFAULT_FOLDER_NAME = "PhanesDB"
_METADATA_FILES: frozenset[str] = frozenset({RELEASE_INFO_FILE, RELEASE_MANIFEST_FILE})
_EXCLUDED_EXPORT_RELS: frozenset[str] = frozenset({
  ".gitattributes",
  ".gitignore",
  "THIRD-PARTY-LICENSES-REPORT.md",
})
_EXCLUDED_EXPORT_PREFIXES: tuple[str, ...] = (".github/", ".修改记录/")


def _default_log(msg: str) -> None:
  print(msg, flush=True)


def _run_git_bytes(git_bin: str, args: list[str], *, cwd: Path) -> bytes:
  proc = subprocess.run(
    [git_bin, *args],
    cwd=str(cwd),
    capture_output=True,
    check=False,
    creationflags=_WIN_CREATE_NO_WINDOW,
  )
  if proc.returncode != 0:
    detail = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="replace").strip()
    raise RuntimeError(f"Git 命令失败: git {' '.join(args)}\n{detail}")
  return proc.stdout


def sha256_file(path: Path) -> str:
  """流式计算文件的 SHA-256 十六进制摘要（小写）。"""
  h = hashlib.sha256()
  with path.open("rb") as f:
    while True:
      chunk = f.read(1024 * 1024)
      if not chunk:
        break
      h.update(chunk)
  return h.hexdigest().lower()


def resolve_release_asset_names(tag: str, *, folder_name: str = _DEFAULT_FOLDER_NAME) -> dict[str, str]:
  """生成规范的双包发布资产文件名。"""
  clean_tag = normalize_tag(tag)
  if not clean_tag:
    raise ValueError("版本号标签不能为空。")
  return {
    "full": f"{folder_name}-{clean_tag}-full.zip",
    "patch": f"{folder_name}-{clean_tag}-patch.zip",
    "checksums": CHECKSUMS_FILE,
    "meta": RELEASE_ASSET_META_FILE,
  }


def _should_skip_exported_rel(rel: str) -> bool:
  norm = normalize_rel_path(rel)
  if not norm or norm in _EXCLUDED_EXPORT_RELS or norm in _METADATA_FILES:
    return True
  if any(norm.startswith(p) for p in _EXCLUDED_EXPORT_PREFIXES):
    return True
  if is_protected_rel_path(norm):
    return True
  base = norm.rsplit("/", 1)[-1]
  if base == ".env" or base.startswith(".env.") or ".local." in base:
    return True
  return False


def export_clean_snapshot(
  root: Path,
  stage_dir: Path,
  git_bin: str,
  *,
  ref: str = "HEAD",
  log_cb: Callable[[str], None] = _default_log,
) -> None:
  """使用 `git archive` 导出不含 `.git/` 与 `export-ignore` 目录的纯净源码快照。"""
  log_cb("正在导出不含 Git 历史的纯净程序快照...")
  stage_dir.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory(prefix="phanes_rel_archive_") as td:
    tar_path = Path(td) / "snapshot.tar"
    archive_bytes = _run_git_bytes(git_bin, ["-c", "core.quotepath=false", "archive", "--format=tar", ref], cwd=root)
    tar_path.write_bytes(archive_bytes)
    with tarfile.open(tar_path, "r:") as tf:
      for member in tf.getmembers():
        if not member.isfile():
          continue
        rel = normalize_rel_path(member.name)
        if not is_safe_rel_path(rel) or _should_skip_exported_rel(rel):
          continue
        src = tf.extractfile(member)
        if src is None:
          continue
        dst = stage_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        with src, dst.open("wb") as out:
          shutil.copyfileobj(src, out, length=1024 * 1024)
        try:
          os.utime(dst, (member.mtime, member.mtime))
        except OSError:
          pass


def collect_app_manifest_files(stage_dir: Path) -> list[str]:
  """收集待写入 `release_manifest.json` 的全部程序文件相对路径（排除 `.venv/` 与自身元数据）。"""
  files: list[str] = []
  for dirpath, dirnames, filenames in os.walk(stage_dir):
    dirnames.sort()
    filenames.sort()
    base = Path(dirpath)
    rel_dir = base.relative_to(stage_dir).as_posix()
    if rel_dir == ".venv" or rel_dir.startswith(".venv/"):
      dirnames[:] = []
      continue
    if rel_dir == ".":
      dirnames[:] = [d for d in dirnames if d not in (".venv", ".git")]
    for fn in filenames:
      rel = (base / fn).relative_to(stage_dir).as_posix()
      if rel in _METADATA_FILES or is_protected_rel_path(rel):
        continue
      files.append(rel)
  files.sort()
  return files


def write_release_metadata_files(
  stage_dir: Path,
  *,
  version: str,
  tag: str,
  repo: str,
  commit: str,
  asset_names: dict[str, str],
  python_version: str | None = None,
  built_at: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
  """在暂存目录写入 `release.json` 与 `release_manifest.json`，返回 `(release_info, release_meta)`。"""
  clean_repo = str(repo or "").strip()
  if not is_valid_github_repo(clean_repo):
    raise ValueError(f"公开分发仓库格式无效（应为 owner/repo）: {clean_repo or '(空)'}")
  clean_ver = normalize_version(version)
  clean_tag = normalize_tag(tag or clean_ver)
  if not clean_ver or not clean_tag:
    raise ValueError("版本号不能为空。")
  py_ver = python_version or f"{sys.version_info.major}.{sys.version_info.minor}"
  ts = int(time.time()) if built_at is None else int(built_at)

  manifest_files = collect_app_manifest_files(stage_dir)
  release_info: dict[str, Any] = {
    "channel": RELEASE_CHANNEL,
    "version": clean_ver,
    "tag": clean_tag,
    "commit": str(commit or "").strip(),
    "repo": clean_repo,
    "python_version": py_ver,
    "built_at": ts,
    "assets": {
      "full": asset_names["full"],
      "patch": asset_names["patch"],
      "checksums": asset_names["checksums"],
      "meta": asset_names["meta"],
    },
  }
  manifest_data: dict[str, Any] = {
    "version": clean_ver,
    "tag": clean_tag,
    "files": manifest_files,
  }
  (stage_dir / RELEASE_INFO_FILE).write_text(
    json.dumps(release_info, ensure_ascii=False, indent=2) + "\n",
    encoding="utf-8",
    newline="\n",
  )
  (stage_dir / RELEASE_MANIFEST_FILE).write_text(
    json.dumps(manifest_data, ensure_ascii=False, indent=2) + "\n",
    encoding="utf-8",
    newline="\n",
  )
  asset_meta: dict[str, Any] = {
    "version": clean_ver,
    "tag": clean_tag,
    "repo": clean_repo,
    "python_version": py_ver,
    "built_at": ts,
    "assets": dict(release_info["assets"]),
    "file_count": len(manifest_files),
  }
  return release_info, asset_meta


def write_checksums_and_meta(
  output_dir: Path,
  *,
  full_zip: Path,
  patch_zip: Path,
  asset_meta: dict[str, Any],
) -> tuple[Path, Path, dict[str, str]]:
  """原子写入 `SHA256SUMS.txt` 与 `release-meta.json`。"""
  full_hash = sha256_file(full_zip)
  patch_hash = sha256_file(patch_zip)
  sums_path = output_dir / CHECKSUMS_FILE
  sums_tmp = sums_path.with_name(sums_path.name + ".tmp")
  sums_text = format_sha256sums([(full_zip.name, full_hash), (patch_zip.name, patch_hash)])
  sums_tmp.write_text(sums_text, encoding="utf-8", newline="\n")
  os.replace(sums_tmp, sums_path)

  meta_payload = {
    **asset_meta,
    "sha256": {
      full_zip.name: full_hash,
      patch_zip.name: patch_hash,
    },
    "sizes": {
      full_zip.name: full_zip.stat().st_size,
      patch_zip.name: patch_zip.stat().st_size,
    },
  }
  meta_path = output_dir / RELEASE_ASSET_META_FILE
  meta_tmp = meta_path.with_name(meta_path.name + ".tmp")
  meta_tmp.write_text(json.dumps(meta_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
  os.replace(meta_tmp, meta_path)
  return sums_path, meta_path, {full_zip.name: full_hash, patch_zip.name: patch_hash}
