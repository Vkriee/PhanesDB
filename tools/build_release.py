"""PhanesDB 发布包打包工具 (tools/build_release.py)。

仅使用 Python 标准库：从当前已正常运行的项目环境构建最小化、可直接解压运行且支持
Git 在线更新的 ZIP 发布包：
- 严格以运行时目录的 origin 远程仓库为准，生成单提交、单分支的纯净浅克隆 + 稀疏检出
  （动态遵循 .gitattributes 中的 export-ignore 目录，工作区与仓库对象库均不留存）
- 从当前基础 Python 提取纯净便携运行环境放入 .venv/（含解释器、动态库、精简标准库、
  tkinter/tcl 进度窗口组件与 pip，不含任何第三方包与本机路径），第三方依赖仍在首次启动时安装
- 保留已构建的前端产物 (ui/dist) 与桌面外壳 (host/PhanesDBHost.exe、host/phanesdb.ico)
  并校验时间戳，严格排除个人数据、插件配置与数据库、缓存、日志与开发历史
- 原子落盘生成 ZIP，并自动解压自检泄露、纯净 Git 状态与脱离系统 Python 的独立运行能力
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
  from .build_release_verify import check_forbidden_arcnames as _check_forbidden_arcnames, verify_release_zip
except ImportError:
  from build_release_verify import (  # type: ignore[no-redef]
    check_forbidden_arcnames as _check_forbidden_arcnames,
    verify_release_zip,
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
  env: dict[str, str] | None = None,
  check: bool = True,
) -> subprocess.CompletedProcess[str]:
  proc = subprocess.run(
    [git_bin, *args],
    cwd=str(cwd),
    env=env,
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


def _is_valid_remote_url(url: str, *, allow_local_remote: bool) -> bool:
  low = url.strip().lower()
  if not low:
    return False
  if low.startswith(("https://", "http://", "ssh://", "git://", "git@")):
    return True
  if allow_local_remote and (low.startswith("file://") or os.path.isdir(url)):
    return True
  return False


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
    if len(parts) < 2:
      continue
    pattern = parts[0]
    attrs = parts[1:]
    if "export-ignore" not in attrs:
      continue
    cleaned = pattern.removeprefix("./")
    if cleaned and cleaned not in seen:
      seen.add(cleaned)
      patterns.append(cleaned)
  return patterns


def check_source_repo(
  root: Path,
  git_bin: str,
  *,
  allow_dirty: bool = False,
  allow_unpushed: bool = False,
  allow_local_remote: bool = False,
) -> dict[str, Any]:
  """校验源仓库状态、分支、远端地址与必备预构建产物。"""
  if not (root / ".git").exists():
    raise RuntimeError(f"目录不是 Git 仓库: {root}")
  branch = _run_git(git_bin, ["rev-parse", "--abbrev-ref", "HEAD"], cwd=root).stdout.strip()
  if not branch or branch == "HEAD":
    raise RuntimeError("当前处于游离 HEAD 状态，请先切换到正式发布分支后再打包。")
  origin_url = _run_git(git_bin, ["remote", "get-url", "origin"], cwd=root).stdout.strip()
  if not _is_valid_remote_url(origin_url, allow_local_remote=allow_local_remote):
    raise RuntimeError(f"origin 远程仓库地址无效或为本地路径: {origin_url or '(空)'}")
  head_full = _run_git(git_bin, ["rev-parse", "HEAD"], cwd=root).stdout.strip()
  head_short = _run_git(git_bin, ["rev-parse", "--short", "HEAD"], cwd=root).stdout.strip()

  status_out = _run_git(git_bin, ["status", "--porcelain", "--untracked-files=no"], cwd=root).stdout.strip()
  if status_out and not allow_dirty:
    raise RuntimeError(
      "检测到已跟踪文件存在未提交改动，请先提交或清理后再打包（或显式传入 --allow-dirty 仅打包最新提交）：\n"
      + status_out[:400]
    )

  remote_ref = _run_git(git_bin, ["rev-parse", "--verify", f"refs/remotes/origin/{branch}"], cwd=root, check=False)
  if remote_ref.returncode == 0:
    remote_sha = remote_ref.stdout.strip()
    if remote_sha and remote_sha != head_full and not allow_unpushed:
      raise RuntimeError(
        f"本地 HEAD ({head_short}) 与 origin/{branch} ({remote_sha[:7]}) 不一致，请先推送或同步后再打包"
        "（或显式传入 --allow-unpushed）。"
      )

  missing = [rel for rel in _REQUIRED_PREBUILT_RELS if not (root / rel).is_file()]
  if missing:
    raise RuntimeError(f"缺少必备运行文件或预构建产物，请先在当前环境成功启动一次: {', '.join(missing)}")

  return {
    "branch": branch,
    "origin_url": origin_url,
    "head_full": head_full,
    "head_short": head_short,
    "export_ignore": parse_export_ignore_patterns(root),
  }


_LOCAL_FILTER_UPLOAD_PACK = (
  "git -c uploadpack.allowFilter=true -c uploadpack.allowAnySHA1InWant=true upload-pack"
)


def _build_sparse_rules(export_ignore: list[str]) -> str:
  lines = ["/*"]
  for pat in export_ignore:
    lines.append(f"!{pat}")
  return "\n".join(lines) + "\n"


def _cleanup_git_metadata(stage_repo: Path) -> None:
  git_dir = stage_repo / ".git"
  for name in ("logs", "worktrees"):
    target = git_dir / name
    if target.exists():
      _rmtree_force(target)
  for name in ("COMMIT_EDITMSG", "ORIG_HEAD", "FETCH_HEAD", "description"):
    target = git_dir / name
    if target.is_file():
      target.unlink()
  hooks_dir = git_dir / "hooks"
  if hooks_dir.is_dir():
    for sample in hooks_dir.glob("*.sample"):
      sample.unlink()
  alternates = git_dir / "objects" / "info" / "alternates"
  if alternates.exists():
    raise RuntimeError("检测到异常的 Git alternates 本地引用，已中止打包。")


def build_minimal_repo(
  root: Path,
  stage_repo: Path,
  git_bin: str,
  info: dict[str, Any],
  *,
  log_cb: Callable[[str], None] = _default_log,
) -> None:
  """构建单提交、单分支、按 .gitattributes 稀疏裁减且保留 blob:none 更新能力的纯净仓库。"""
  branch = info["branch"]
  origin_url = info["origin_url"]
  export_ignore: list[str] = info["export_ignore"]
  log_cb(f"正在生成单提交纯净仓库（分支 {branch}，忽略导出: {', '.join(export_ignore) or '无'}）...")

  file_uri = root.resolve().as_uri()
  _run_git(
    git_bin,
    [
      "-c",
      "core.longpaths=true",
      "-c",
      "core.logAllRefUpdates=false",
      "clone",
      "--no-local",
      "--depth",
      "1",
      "--single-branch",
      "--no-tags",
      "--branch",
      branch,
      "--filter=blob:none",
      "--no-checkout",
      "--upload-pack",
      _LOCAL_FILTER_UPLOAD_PACK,
      file_uri,
      str(stage_repo),
    ],
    cwd=root,
  )

  _run_git(git_bin, ["config", "core.sparseCheckout", "true"], cwd=stage_repo)
  _run_git(git_bin, ["config", "core.sparseCheckoutCone", "false"], cwd=stage_repo)
  _run_git(git_bin, ["config", "core.quotepath", "false"], cwd=stage_repo)
  sparse_path = stage_repo / ".git" / "info" / "sparse-checkout"
  sparse_path.parent.mkdir(parents=True, exist_ok=True)
  sparse_path.write_text(_build_sparse_rules(export_ignore), encoding="utf-8", newline="\n")

  # 先从本地 file:// 源仅拉取非忽略目录的 blob，确保 export-ignore 目录的对象不进入打包仓库
  _run_git(git_bin, ["checkout", branch], cwd=stage_repo)

  # 切换回运行时目录的真实 origin 远端地址，清除所有本地路径与临时 uploadpack 配置
  _run_git(git_bin, ["config", "--unset-all", "remote.origin.uploadpack"], cwd=stage_repo, check=False)
  _run_git(git_bin, ["config", "remote.origin.url", origin_url], cwd=stage_repo)
  _run_git(git_bin, ["config", "remote.origin.fetch", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"], cwd=stage_repo)
  _run_git(git_bin, ["config", "remote.origin.promisor", "true"], cwd=stage_repo)
  _run_git(git_bin, ["config", "remote.origin.partialclonefilter", "blob:none"], cwd=stage_repo)
  _run_git(git_bin, ["config", f"branch.{branch}.remote", "origin"], cwd=stage_repo)
  _run_git(git_bin, ["config", f"branch.{branch}.merge", f"refs/heads/{branch}"], cwd=stage_repo)

  _cleanup_git_metadata(stage_repo)


def _ceil_dos_even_second(ts: float) -> float:
  sec = int(ts) + 2
  return float(sec + 1 if sec % 2 else sec)


def copy_prebuilt_artifacts(root: Path, stage_repo: Path, *, log_cb: Callable[[str], None] = _default_log) -> None:
  """仅按白名单复制已构建的前端成品界面与桌面外壳（含图标），并对齐 DOS 精度时间戳。"""
  log_cb("正在复制已构建的前端界面与桌面外壳...")
  dst_ui_dist = stage_repo / "ui" / "dist"
  if dst_ui_dist.exists():
    _rmtree_force(dst_ui_dist)
  shutil.copytree(root / "ui" / "dist", dst_ui_dist)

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

  # 1. 解释器本体与运行时 DLL（置于 Scripts/ 下，脱离系统 Python 与 VC++ 运行库亦可启动）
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

  # 2. DLLs 扩展模块（保留 _tkinter 与 ssl/sqlite3 等必备模块，剔除测试与调试符号）
  for item in (src_base / "DLLs").iterdir():
    if not item.is_file():
      continue
    low = item.name.lower()
    if low.startswith(_SKIP_DLL_PREFIXES) or low.endswith(_SKIP_DLL_SUFFIXES):
      continue
    if low.endswith((".pyd", ".dll")):
      shutil.copy2(item, dlls_dst / item.name)

  # 3. 精简标准库（跳过测试、IDLE、ensurepip、site-packages 与 .pyc）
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

  # 4. Tcl/Tk 运行库（供启动/更新图形进度窗口使用）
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

  # 5. 从官方 ensurepip 内置 wheel 解压纯净版 pip（不从开发机 site-packages 复制任何包）
  pip_whl = _find_bundled_pip_wheel(src_base)
  with zipfile.ZipFile(pip_whl, "r") as zf:
    zf.extractall(site_dst)


def write_release_zip(stage_repo: Path, output_zip: Path, *, folder_name: str = _DEFAULT_FOLDER_NAME) -> dict[str, int]:
  """原子写入高压缩率 ZIP，并返回按顶层目录聚合的未压缩字节统计。

  将 host/phanesdb.ico 与 host/PhanesDBHost.exe 置于归档末尾写入，
  确保即使是不保留 ZIP 时间戳的解压器（如 Python zipfile.extractall），
  解压后外壳与图标的时间戳也不旧于其源码依赖，避免首启误触重编。
  """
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
      top = rel.split("/", 1)[0]
      if rel.startswith("ui/dist/"):
        top = "ui/dist"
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
  output_zip: Path | None = None,
  folder_name: str = _DEFAULT_FOLDER_NAME,
  allow_dirty: bool = False,
  allow_unpushed: bool = False,
  allow_local_remote: bool = False,
  log_cb: Callable[[str], None] = _default_log,
) -> dict[str, Any]:
  """端到端构建并自检 PhanesDB 发布 ZIP 包。"""
  t0 = time.monotonic()
  src_root = (Path(__file__).resolve().parent.parent if root is None else Path(root)).resolve()
  git_bin = _find_git()
  info = check_source_repo(
    src_root,
    git_bin,
    allow_dirty=allow_dirty,
    allow_unpushed=allow_unpushed,
    allow_local_remote=allow_local_remote,
  )
  out_path = (
    src_root.parent / f"{folder_name}-release-{info['head_short']}.zip"
    if output_zip is None
    else Path(output_zip).resolve()
  )

  with tempfile.TemporaryDirectory(prefix="phanes_rel_stage_") as td:
    stage_repo = Path(td) / folder_name
    build_minimal_repo(src_root, stage_repo, git_bin, info, log_cb=log_cb)
    copy_prebuilt_artifacts(src_root, stage_repo, log_cb=log_cb)
    build_portable_python(stage_repo, log_cb=log_cb)
    log_cb(f"正在生成高压缩率 ZIP: {out_path} ...")
    part_bytes = write_release_zip(stage_repo, out_path, folder_name=folder_name)

  log_cb("正在解压自检发布包安全性、Git 纯净度与独立运行能力...")
  verify_info = verify_release_zip(out_path, src_root, info, git_bin, folder_name=folder_name)
  zip_bytes = out_path.stat().st_size
  raw_bytes = sum(part_bytes.values())
  elapsed = time.monotonic() - t0
  log_cb(
    f"打包完成：{out_path}（压缩后 {zip_bytes / 1024 / 1024:.2f} MiB，未压缩 {raw_bytes / 1024 / 1024:.2f} MiB，"
    f"共 {verify_info['file_count']} 个文件，耗时 {elapsed:.1f}s）"
  )
  for name, sz in sorted(part_bytes.items(), key=lambda kv: kv[1], reverse=True)[:10]:
    log_cb(f"  - {name}: {sz / 1024 / 1024:.2f} MiB（未压缩）")
  return {
    "output_zip": str(out_path),
    "zip_bytes": zip_bytes,
    "raw_bytes": raw_bytes,
    "file_count": verify_info["file_count"],
    "head": info["head_full"],
    "branch": info["branch"],
    "origin_url": info["origin_url"],
    "part_bytes": part_bytes,
  }


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description="将 PhanesDB 基础运行环境打包为可 Git 更新的最小化 ZIP 发布包。")
  parser.add_argument("--root", default=None, help="项目根目录（默认为脚本所在仓库根目录）")
  parser.add_argument("--output", default=None, help="输出 ZIP 文件路径（默认输出至父目录）")
  parser.add_argument("--folder-name", default=_DEFAULT_FOLDER_NAME, help="压缩包内顶层目录名（默认 PhanesDB）")
  parser.add_argument("--allow-dirty", action="store_true", help="允许工作区存在未提交改动（仅打包最新提交）")
  parser.add_argument("--allow-unpushed", action="store_true", help="允许本地 HEAD 与 origin/<branch> 不一致")
  args = parser.parse_args(argv)
  try:
    build_release(
      root=Path(args.root) if args.root else None,
      output_zip=Path(args.output) if args.output else None,
      folder_name=args.folder_name,
      allow_dirty=args.allow_dirty,
      allow_unpushed=args.allow_unpushed,
    )
    return 0
  except Exception as ex:
    print(f"[打包失败] {ex}", file=sys.stderr)
    return 1


if __name__ == "__main__":
  raise SystemExit(main())
