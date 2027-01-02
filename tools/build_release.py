"""PhanesDB 正式版双包打包工具 (tools/build_release.py)。

仅使用 Python 标准库：从当前已正常运行的项目环境构建脱离 Git、无需 Node.js
即可安装与在线更新的双包发布资产：
- PhanesDB-<tag>-full.zip（完整包：含纯净便携 Python 运行环境，供首次安装）
- PhanesDB-<tag>-patch.zip（轻量更新包：不含 Python 环境，供老版本在线升级）
- SHA256SUMS.txt（两包完整性校验清单）
- release-meta.json（发布资产与运行环境兼容元数据）
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable
import zipfile

try:
  from core.release_meta import (
    extract_github_repo_from_url,
    is_valid_github_repo,
    normalize_tag,
    normalize_version,
  )
except ImportError:
  sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
  from core.release_meta import (  # type: ignore[no-redef]
    extract_github_repo_from_url,
    is_valid_github_repo,
    normalize_tag,
    normalize_version,
  )

try:
  from .build_release_verify import check_forbidden_arcnames as _check_forbidden_arcnames, verify_release_bundle
  from .release_bundle import (
    export_clean_snapshot,
    resolve_release_asset_names,
    write_checksums_and_meta,
    write_release_metadata_files,
  )
except ImportError:
  from build_release_verify import (  # type: ignore[no-redef]
    check_forbidden_arcnames as _check_forbidden_arcnames,
    verify_release_bundle,
  )
  from release_bundle import (  # type: ignore[no-redef]
    export_clean_snapshot,
    resolve_release_asset_names,
    write_checksums_and_meta,
    write_release_metadata_files,
  )

_WIN_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DEFAULT_FOLDER_NAME = "PhanesDB"
_HOST_DEP_RELS: tuple[str, ...] = (
  "host/PhanesDBHost.cs",
  "host/ThemeDefaults.cs",
  "host/phanesdb.ico",
  "host/phanesdb.svg",
  "host/build_icon.py",
  "ui/src/theme/presets/dark.json",
  "ui/src/theme/tokenRegistry.ts",
  "tools/gen_host_theme_defaults.py",
)
_ICON_DEP_RELS: tuple[str, ...] = ("host/phanesdb.svg", "host/build_icon.py")
_REQUIRED_PREBUILT_RELS: tuple[str, ...] = (
  "PhanesDB.exe",
  "app_host.py",
  "requirements.txt",
  "ui/dist/index.html",
  "host/PhanesDBHost.exe",
  "host/phanesdb.ico",
)
_SKIP_STDLIB_DIRS: frozenset[str] = frozenset(
  {"__pycache__", "site-packages", "test", "tests", "idlelib", "turtledemo", "ensurepip", "pydoc_data"}
)
_SKIP_TCL_DIRS: frozenset[str] = frozenset({"nmake", "demos"})
_SKIP_DLL_PREFIXES: tuple[str, ...] = ("_test",)
_SKIP_DLL_SUFFIXES: tuple[str, ...] = ("_test.pyd", ".ico", ".cat", ".pdb", ".lib")


def _default_log(msg: str) -> None:
  print(msg, flush=True)


def _on_rm_readonly(func: Callable[[str], Any], path: str, _exc: Any) -> None:
  try:
    os.chmod(path, stat.S_IWRITE)
    func(path)
  except OSError:
    pass


def _rmtree_force(path: Path) -> None:
  if path.exists():
    shutil.rmtree(path, onerror=_on_rm_readonly)


def _find_git() -> str:
  env_bin = os.environ.get("GEMINI_GIT_BIN") or os.environ.get("GIT_BIN")
  if env_bin and os.path.isfile(env_bin):
    return env_bin
  found = shutil.which("git")
  if found:
    return found
  if os.name == "nt":
    for cand in (
      r"C:\Program Files\Git\cmd\git.exe",
      r"C:\Program Files\Git\bin\git.exe",
      r"C:\Program Files (x86)\Git\cmd\git.exe",
      os.path.expandvars(r"%LOCALAPPDATA%\Programs\Git\cmd\git.exe"),
    ):
      if cand and os.path.isfile(cand):
        return cand
  raise RuntimeError("未找到 Git 可执行文件，请先安装 Git for Windows。")


def _run_git(
  git_bin: str,
  args: list[str],
  *,
  cwd: Path,
  check: bool = True,
) -> subprocess.CompletedProcess[str]:
  proc = subprocess.run(
    [git_bin, *args],
    cwd=str(cwd),
    capture_output=True,
    text=True,
    encoding="utf-8",
    errors="replace",
    check=False,
    creationflags=_WIN_CREATE_NO_WINDOW,
  )
  if check and proc.returncode != 0:
    detail = (proc.stderr or proc.stdout or "").strip()
    raise RuntimeError(f"Git 命令失败: git {' '.join(args)}\n{detail}")
  return proc


def parse_export_ignore_patterns(root: Path) -> list[str]:
  """解析项目根目录 .gitattributes 中的 export-ignore 条目（保持声明顺序并去重）。"""
  attr_path = root / ".gitattributes"
  if not attr_path.is_file():
    return []
  patterns: list[str] = []
  seen: set[str] = set()
  for raw in attr_path.read_text(encoding="utf-8-sig").splitlines():
    line = raw.strip()
    if not line or line.startswith("#"):
      continue
    parts = line.split()
    if len(parts) < 2 or "export-ignore" not in parts[1:]:
      continue
    cleaned = parts[0].removeprefix("./")
    if cleaned and cleaned not in seen:
      seen.add(cleaned)
      patterns.append(cleaned)
  return patterns


def check_source_repo(
  root: Path,
  git_bin: str,
  *,
  version: str | None = None,
  repo: str | None = None,
  allow_dirty: bool = False,
) -> dict[str, Any]:
  """校验源仓库状态、公开分发仓标识、版本号与必备预构建产物。"""
  if not (root / ".git").exists():
    raise RuntimeError(f"目录不是 Git 仓库: {root}")
  head_full = _run_git(git_bin, ["rev-parse", "HEAD"], cwd=root).stdout.strip()
  head_short = _run_git(git_bin, ["rev-parse", "--short", "HEAD"], cwd=root).stdout.strip()

  status_out = _run_git(git_bin, ["status", "--porcelain", "--untracked-files=no"], cwd=root).stdout.strip()
  if status_out and not allow_dirty:
    raise RuntimeError(
      "检测到已跟踪文件存在未提交改动，请先提交或清理后再打包（或显式传入 --allow-dirty 仅打包最新提交）：\n"
      + status_out[:400]
    )

  origin_proc = _run_git(git_bin, ["remote", "get-url", "origin"], cwd=root, check=False)
  origin_url = origin_proc.stdout.strip() if origin_proc.returncode == 0 else ""
  origin_repo = extract_github_repo_from_url(origin_url) or ""

  raw_repo = (repo or os.environ.get("GITHUB_REPOSITORY") or origin_repo).strip()
  if not is_valid_github_repo(raw_repo):
    raise RuntimeError(
      "未能确定有效的公开分发仓库（格式应为 owner/repo），请显式传入 --repo <owner/repo>。"
    )

  raw_ver = (version or "").strip()
  if not raw_ver:
    tag_proc = _run_git(git_bin, ["describe", "--tags", "--exact-match", "HEAD"], cwd=root, check=False)
    if tag_proc.returncode == 0 and tag_proc.stdout.strip():
      raw_ver = tag_proc.stdout.strip()
    else:
      raw_ver = f"0.0.0-dev.{head_short}"
  clean_ver = normalize_version(raw_ver)
  clean_tag = normalize_tag(raw_ver)

  missing = [rel for rel in _REQUIRED_PREBUILT_RELS if not (root / rel).is_file()]
  if missing:
    raise RuntimeError(f"缺少必备运行文件或预构建产物，请先构建后再打包: {', '.join(missing)}")

  return {
    "head_full": head_full,
    "head_short": head_short,
    "version": clean_ver,
    "tag": clean_tag,
    "repo": raw_repo,
    "origin_repo": origin_repo,
    "export_ignore": parse_export_ignore_patterns(root),
  }


def _ceil_dos_even_second(ts: float) -> float:
  sec = int(ts) + 2
  return float(sec + 1 if sec % 2 else sec)


def copy_prebuilt_artifacts(root: Path, stage_repo: Path, *, log_cb: Callable[[str], None] = _default_log) -> None:
  """复制已构建的前端成品界面、根目录启动器与桌面外壳（含图标），并对齐 DOS 精度时间戳。"""
  log_cb("正在复制已构建的前端界面、启动器与桌面外壳...")
  dst_ui_dist = stage_repo / "ui" / "dist"
  if dst_ui_dist.exists():
    _rmtree_force(dst_ui_dist)
  shutil.copytree(root / "ui" / "dist", dst_ui_dist)

  launcher_dst = stage_repo / "PhanesDB.exe"
  shutil.copy2(root / "PhanesDB.exe", launcher_dst)

  ico_dst = stage_repo / "host" / "phanesdb.ico"
  exe_dst = stage_repo / "host" / "PhanesDBHost.exe"
  ico_dst.parent.mkdir(parents=True, exist_ok=True)
  shutil.copy2(root / "host" / "phanesdb.ico", ico_dst)
  shutil.copy2(root / "host" / "PhanesDBHost.exe", exe_dst)

  icon_dep_mtimes = [(stage_repo / rel).stat().st_mtime for rel in _ICON_DEP_RELS if (stage_repo / rel).is_file()]
  if icon_dep_mtimes:
    ico_ts = _ceil_dos_even_second(max(icon_dep_mtimes))
    os.utime(ico_dst, (ico_ts, ico_ts))

  host_dep_mtimes = [(stage_repo / rel).stat().st_mtime for rel in _HOST_DEP_RELS if (stage_repo / rel).is_file()]
  if host_dep_mtimes:
    exe_ts = _ceil_dos_even_second(max(host_dep_mtimes))
    os.utime(exe_dst, (exe_ts, exe_ts))


def _find_bundled_pip_wheel(base_prefix: Path) -> Path:
  bundled_dir = base_prefix / "Lib" / "ensurepip" / "_bundled"
  if not bundled_dir.is_dir():
    raise RuntimeError(f"未在基础 Python 中找到 ensurepip/_bundled: {bundled_dir}")
  wheels = sorted(bundled_dir.glob("pip-*.whl"))
  if not wheels:
    raise RuntimeError(f"未在 {bundled_dir} 中找到 pip wheel。")
  return wheels[-1]


def build_portable_python(
  stage_repo: Path,
  *,
  base_prefix: Path | None = None,
  log_cb: Callable[[str], None] = _default_log,
) -> None:
  """从基础 Python 提取无第三方包、无本机路径的便携独立运行环境至 .venv/。"""
  src_base = Path(sys.base_prefix if base_prefix is None else base_prefix).resolve()
  for req in (src_base / "python.exe", src_base / "pythonw.exe", src_base / "Lib" / "os.py", src_base / "DLLs"):
    if not req.exists():
      raise RuntimeError(f"基础 Python 目录不完整，缺少: {req}")

  log_cb(f"正在构建便携独立 Python 运行环境（源: Python {sys.version_info.major}.{sys.version_info.minor}）...")
  venv_dir = stage_repo / ".venv"
  scripts_dir = venv_dir / "Scripts"
  dlls_dst = venv_dir / "DLLs"
  lib_dst = venv_dir / "Lib"
  site_dst = lib_dst / "site-packages"
  scripts_dir.mkdir(parents=True, exist_ok=True)
  dlls_dst.mkdir(parents=True, exist_ok=True)
  site_dst.mkdir(parents=True, exist_ok=True)

  py_dll = f"python{sys.version_info.major}{sys.version_info.minor}.dll"
  for name in ("python.exe", "pythonw.exe", "python3.dll", py_dll):
    src = src_base / name
    if not src.is_file():
      raise RuntimeError(f"基础 Python 缺少核心文件: {src}")
    shutil.copy2(src, scripts_dir / name)
  for vc_dll in src_base.glob("vcruntime*.dll"):
    shutil.copy2(vc_dll, scripts_dir / vc_dll.name)
  license_src = src_base / "LICENSE.txt"
  if license_src.is_file():
    shutil.copy2(license_src, venv_dir / "LICENSE.txt")

  for item in (src_base / "DLLs").iterdir():
    if not item.is_file():
      continue
    low = item.name.lower()
    if low.startswith(_SKIP_DLL_PREFIXES) or low.endswith(_SKIP_DLL_SUFFIXES):
      continue
    if low.endswith((".pyd", ".dll")):
      shutil.copy2(item, dlls_dst / item.name)

  src_lib = src_base / "Lib"
  for dirpath, dirnames, filenames in os.walk(src_lib):
    rel_dir = Path(dirpath).relative_to(src_lib)
    if rel_dir == Path("."):
      dirnames[:] = [d for d in dirnames if d not in _SKIP_STDLIB_DIRS]
    else:
      dirnames[:] = [d for d in dirnames if d != "__pycache__"]
    target_dir = lib_dst if rel_dir == Path(".") else lib_dst / rel_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    for fn in filenames:
      if fn.lower().endswith((".pyc", ".pyo")):
        continue
      shutil.copy2(Path(dirpath) / fn, target_dir / fn)

  src_tcl = src_base / "tcl"
  if src_tcl.is_dir():
    tcl_dst = venv_dir / "tcl"
    for dirpath, dirnames, filenames in os.walk(src_tcl):
      rel_dir = Path(dirpath).relative_to(src_tcl)
      if rel_dir == Path("."):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_TCL_DIRS]
      target_dir = tcl_dst if rel_dir == Path(".") else tcl_dst / rel_dir
      target_dir.mkdir(parents=True, exist_ok=True)
      for fn in filenames:
        if fn.lower().endswith((".lib", ".h")):
          continue
        shutil.copy2(Path(dirpath) / fn, target_dir / fn)

  pip_whl = _find_bundled_pip_wheel(src_base)
  with zipfile.ZipFile(pip_whl, "r") as zf:
    zf.extractall(site_dst)


def write_release_zip(stage_repo: Path, output_zip: Path, *, folder_name: str = _DEFAULT_FOLDER_NAME) -> dict[str, int]:
  """原子写入高压缩率 ZIP，并将外壳与图标置于归档末尾以保障时间戳安全。"""
  output_zip.parent.mkdir(parents=True, exist_ok=True)
  tmp_zip = output_zip.with_name(output_zip.name + ".tmp")
  if tmp_zip.exists():
    tmp_zip.unlink()

  entries: list[tuple[Path, str]] = []
  deferred: dict[str, tuple[Path, str]] = {}
  deferred_order = ("host/phanesdb.ico", "host/PhanesDBHost.exe")
  for dirpath, dirnames, filenames in os.walk(stage_repo):
    dirnames.sort()
    filenames.sort()
    base = Path(dirpath)
    for fn in filenames:
      fp = base / fn
      rel = fp.relative_to(stage_repo).as_posix()
      if rel in deferred_order:
        deferred[rel] = (fp, rel)
      else:
        entries.append((fp, rel))
  for rel in deferred_order:
    if rel in deferred:
      entries.append(deferred[rel])

  part_bytes: dict[str, int] = {}
  with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
    for fp, rel in entries:
      arcname = f"{folder_name}/{rel}"
      st = fp.stat()
      top = "ui/dist" if rel.startswith("ui/dist/") else rel.split("/", 1)[0]
      part_bytes[top] = part_bytes.get(top, 0) + st.st_size
      zinfo = zipfile.ZipInfo.from_file(fp, arcname=arcname)
      zinfo.compress_type = zipfile.ZIP_DEFLATED
      with fp.open("rb") as src, zf.open(zinfo, "w") as dst:
        shutil.copyfileobj(src, dst, length=1024 * 1024)
  os.replace(tmp_zip, output_zip)
  return part_bytes


def build_release(
  *,
  root: Path | None = None,
  output_dir: Path | None = None,
  version: str | None = None,
  repo: str | None = None,
  folder_name: str = _DEFAULT_FOLDER_NAME,
  allow_dirty: bool = False,
  log_cb: Callable[[str], None] = _default_log,
) -> dict[str, Any]:
  """端到端构建并自检 PhanesDB 双包正式发布资产（full + patch + SHA256SUMS + meta）。"""
  t0 = time.monotonic()
  src_root = (Path(__file__).resolve().parent.parent if root is None else Path(root)).resolve()
  git_bin = _find_git()
  info = check_source_repo(src_root, git_bin, version=version, repo=repo, allow_dirty=allow_dirty)
  out_dir = (src_root.parent / f"{folder_name}-release-{info['tag']}" if output_dir is None else Path(output_dir).resolve())
  out_dir.mkdir(parents=True, exist_ok=True)
  asset_names = resolve_release_asset_names(info["tag"], folder_name=folder_name)
  patch_zip = out_dir / asset_names["patch"]
  full_zip = out_dir / asset_names["full"]

  with tempfile.TemporaryDirectory(prefix="phanes_rel_stage_") as td:
    stage_repo = Path(td) / folder_name
    export_clean_snapshot(src_root, stage_repo, git_bin, log_cb=log_cb)
    copy_prebuilt_artifacts(src_root, stage_repo, log_cb=log_cb)
    _, asset_meta = write_release_metadata_files(
      stage_repo,
      version=info["version"],
      tag=info["tag"],
      repo=info["repo"],
      commit=info["head_full"],
      asset_names=asset_names,
    )
    log_cb(f"正在生成轻量更新包: {patch_zip.name} ...")
    patch_parts = write_release_zip(stage_repo, patch_zip, folder_name=folder_name)

    build_portable_python(stage_repo, log_cb=log_cb)
    log_cb(f"正在生成完整安装包: {full_zip.name} ...")
    full_parts = write_release_zip(stage_repo, full_zip, folder_name=folder_name)

  checksums_path, meta_path, hashes = write_checksums_and_meta(
    out_dir, full_zip=full_zip, patch_zip=patch_zip, asset_meta=asset_meta
  )
  log_cb("正在解压自检双包安全性、零 Git 残留、校验清单与便携运行能力...")
  verify_info = verify_release_bundle(
    full_zip=full_zip,
    patch_zip=patch_zip,
    checksums_path=checksums_path,
    expected_hashes=hashes,
    source_root=src_root,
    info=info,
    folder_name=folder_name,
  )
  elapsed = time.monotonic() - t0
  full_sz = full_zip.stat().st_size
  patch_sz = patch_zip.stat().st_size
  log_cb(
    f"打包完成（耗时 {elapsed:.1f}s）：\n"
    f"  - 完整包: {full_zip.name}（{full_sz / 1024 / 1024:.2f} MiB，{verify_info['full']['file_count']} 个文件）\n"
    f"  - 更新包: {patch_zip.name}（{patch_sz / 1024 / 1024:.2f} MiB，{verify_info['patch']['file_count']} 个文件）\n"
    f"  - 校验清单: {checksums_path.name} / {meta_path.name}"
  )
  return {
    "output_dir": str(out_dir),
    "full_zip": str(full_zip),
    "patch_zip": str(patch_zip),
    "checksums": str(checksums_path),
    "meta": str(meta_path),
    "full_bytes": full_sz,
    "patch_bytes": patch_sz,
    "version": info["version"],
    "tag": info["tag"],
    "repo": info["repo"],
    "head": info["head_full"],
    "hashes": hashes,
    "part_bytes": full_parts,
    "patch_part_bytes": patch_parts,
    "verify": verify_info,
  }


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description="构建 PhanesDB 脱离 Git 的正式版双包发布资产（full + patch）。")
  parser.add_argument("--root", default=None, help="项目根目录（默认为脚本所在仓库根目录）")
  parser.add_argument("--output-dir", default=None, help="输出目录（默认输出至父目录）")
  parser.add_argument("--version", default=None, help="发布版本号或标签（如 v1.2.2；默认读取当前提交标签）")
  parser.add_argument("--repo", default=None, help="公开分发仓库 owner/repo（默认读 GITHUB_REPOSITORY 或 origin）")
  parser.add_argument("--folder-name", default=_DEFAULT_FOLDER_NAME, help="压缩包内顶层目录名（默认 PhanesDB）")
  parser.add_argument("--allow-dirty", action="store_true", help="允许工作区存在未提交改动（仅打包最新提交）")
  args = parser.parse_args(argv)
  try:
    build_release(
      root=Path(args.root) if args.root else None,
      output_dir=Path(args.output_dir) if args.output_dir else None,
      version=args.version,
      repo=args.repo,
      folder_name=args.folder_name,
      allow_dirty=args.allow_dirty,
    )
    return 0
  except Exception as ex:
    print(f"[打包失败] {ex}", file=sys.stderr)
    return 1


if __name__ == "__main__":
  raise SystemExit(main())
