"""PhanesDB 发布包自检校验模块 (tools/build_release_verify.py)。

仅使用 Python 标准库：供 tools/build_release.py 复用，在解压后的临时目录中执行
禁止文件/敏感配置扫描、本机路径泄露检测、Git 单提交纯净度与 export-ignore 对象库
零残留校验、脱离系统 Python 的便携解释器与 Tcl/Tk/pip 自检，以及桌面外壳时间戳校验。
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any
import zipfile

_WIN_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DEFAULT_FOLDER_NAME = "PhanesDB"
_FORBIDDEN_REL_PREFIXES: tuple[str, ...] = (
  "data/",
  "PhanesDBDB/",
  "ui/node_modules/",
  "host/webview2_data/",
  ".修改记录/",
  ".superpowers/",
  "bak/",
  ".git/worktrees/",
  ".git/logs/",
)
_FORBIDDEN_EXACT_RELS: frozenset[str] = frozenset(
  {
    ".venv/pyvenv.cfg",
    ".git/objects/info/alternates",
    ".git/COMMIT_EDITMSG",
    ".git/ORIG_HEAD",
    ".git/FETCH_HEAD",
  }
)
_FORBIDDEN_FILE_SUFFIXES: tuple[str, ...] = (".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".log", ".pyc", ".pyo")
_UNINSTALLED_CHECK_MODULES: tuple[str, ...] = ("websockets", "PIL", "httpx", "jmcomic", "numpy", "onnxruntime")
_PLUGIN_DATA_RE = re.compile(r"^plugins/[^/]+/data(?:/|$)")
_PLUGIN_CFG_RE = re.compile(r"^plugins/[^/]+/config\.json$")
_TEMP_HOST_RE = re.compile(r"^host/.+_PhanesDBHost\.exe$", re.IGNORECASE)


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


def check_forbidden_arcnames(names: list[str], folder_name: str, export_ignore: list[str]) -> list[str]:
  """扫描 ZIP 条目名，返回命中的禁止文件、敏感配置或未排除 export-ignore 条目。"""
  prefix = f"{folder_name}/"
  bad: list[str] = []
  ignored_items = tuple(p.strip("/") for p in export_ignore if p.strip("/"))
  for full_name in names:
    if not full_name.startswith(prefix):
      bad.append(f"异常顶层条目: {full_name}")
      continue
    rel = full_name[len(prefix) :]
    low = rel.lower()
    if rel in _FORBIDDEN_EXACT_RELS or any(rel.startswith(p) for p in _FORBIDDEN_REL_PREFIXES):
      bad.append(rel)
    elif _PLUGIN_DATA_RE.match(rel) or _PLUGIN_CFG_RE.match(rel) or _TEMP_HOST_RE.match(rel):
      bad.append(rel)
    elif low.endswith(_FORBIDDEN_FILE_SUFFIXES):
      bad.append(rel)
    elif any(rel == ig or rel.startswith(f"{ig}/") for ig in ignored_items):
      bad.append(f"未排除 export-ignore: {rel}")
  return bad


def _verify_git_state(
  git_bin: str,
  unpacked: Path,
  source_root: Path,
  src_base: Path,
  info: dict[str, Any],
) -> None:
  forbidden_markers = {str(source_root.resolve()), str(src_base), os.path.expanduser("~")}
  markers = [m.lower() for m in forbidden_markers if len(m) >= 4]
  git_cfg_lines = (unpacked / ".git" / "config").read_text(encoding="utf-8", errors="replace").splitlines()
  for line in git_cfg_lines:
    low_line = line.lower()
    if low_line.strip().startswith("url =") and info["origin_url"].lower().startswith("file://"):
      continue
    for m in markers:
      if m in low_line:
        raise RuntimeError(f"发布包 .git/config 泄露了本机路径: {m}")
  if "uploadpack" in "\n".join(git_cfg_lines).lower():
    raise RuntimeError("发布包 .git/config 残留了临时 uploadpack 配置。")

  head_sha = _run_git(git_bin, ["rev-parse", "HEAD"], cwd=unpacked).stdout.strip()
  if head_sha != info["head_full"]:
    raise RuntimeError(f"发布包 HEAD 不一致: {head_sha} != {info['head_full']}")
  commit_count = _run_git(git_bin, ["rev-list", "--count", "HEAD"], cwd=unpacked).stdout.strip()
  if commit_count != "1":
    raise RuntimeError(f"发布包应仅含 1 次提交，实际: {commit_count}")
  branches = [ln.strip("* ").strip() for ln in _run_git(git_bin, ["branch", "--list"], cwd=unpacked).stdout.splitlines() if ln.strip()]
  if branches != [info["branch"]]:
    raise RuntimeError(f"发布包分支列表异常: {branches}")
  if _run_git(git_bin, ["tag", "--list"], cwd=unpacked).stdout.strip():
    raise RuntimeError("发布包不应包含任何 Git 标签。")
  remote_url = _run_git(git_bin, ["remote", "get-url", "origin"], cwd=unpacked).stdout.strip()
  if remote_url != info["origin_url"]:
    raise RuntimeError(f"发布包 origin 地址不一致: {remote_url} != {info['origin_url']}")
  dirty_out = _run_git(git_bin, ["status", "--porcelain", "--untracked-files=no"], cwd=unpacked).stdout.strip()
  if dirty_out:
    raise RuntimeError(f"发布包 Git 工作区不干净:\n{dirty_out}")

  if info["export_ignore"]:
    ign_paths = [p.rstrip("/") for p in info["export_ignore"] if p.strip("/")]
    tree_out = _run_git(git_bin, ["ls-tree", "-r", "HEAD", "--", *ign_paths], cwd=unpacked, check=False).stdout
    ignored_oids = {
      parts[2]
      for ln in tree_out.splitlines()
      if ln.strip() and (parts := ln.split()) and len(parts) >= 3 and parts[1] == "blob"
    }
    if ignored_oids:
      present_oids = set(
        _run_git(git_bin, ["cat-file", "--batch-all-objects", "--batch-check=%(objectname)"], cwd=unpacked).stdout.splitlines()
      )
      leaked_oids = ignored_oids & present_oids
      if leaked_oids:
        raise RuntimeError(f"发布包 .git 对象库残留了 {len(leaked_oids)} 个 export-ignore blob，未真正瘦身。")


def _verify_portable_python(unpacked: Path, tmp_dir: Path) -> str:
  sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
  isolated_env = {
    "SystemRoot": sys_root,
    "WINDIR": sys_root,
    "PATH": os.path.join(sys_root, "System32"),
    "TEMP": str(tmp_dir),
    "TMP": str(tmp_dir),
  }
  py_exe = unpacked / ".venv" / "Scripts" / "python.exe"
  probe_code = (
    "import asyncio, ctypes, importlib.util, json, os, sqlite3, ssl, sys, tkinter, urllib.request; "
    "tcl_lib = tkinter.Tcl().eval('info library'); "
    f"mods = {list(_UNINSTALLED_CHECK_MODULES)!r}; "
    "present = [m for m in mods if importlib.util.find_spec(m) is not None]; "
    "print(json.dumps({'prefix': sys.prefix, 'base_prefix': sys.base_prefix, 'tcl_lib': tcl_lib, 'present': present}))"
  )
  proc = subprocess.run(
    [str(py_exe), "-c", probe_code],
    cwd=str(unpacked),
    env=isolated_env,
    capture_output=True,
    text=True,
    encoding="utf-8",
    errors="replace",
    check=False,
    creationflags=_WIN_CREATE_NO_WINDOW,
  )
  if proc.returncode != 0:
    raise RuntimeError(f"便携 Python 独立运行自检失败:\n{proc.stderr or proc.stdout}")
  probe = json.loads(proc.stdout.strip())
  expected_venv = os.path.normcase(os.path.realpath(str(unpacked / ".venv")))
  if os.path.normcase(os.path.realpath(probe["prefix"])) != expected_venv:
    raise RuntimeError(f"便携 Python sys.prefix 异常: {probe['prefix']}")
  if os.path.normcase(os.path.realpath(probe["base_prefix"])) != expected_venv:
    raise RuntimeError(f"便携 Python sys.base_prefix 异常: {probe['base_prefix']}")
  if not os.path.normcase(os.path.realpath(probe["tcl_lib"])).startswith(expected_venv):
    raise RuntimeError(f"Tcl 运行库未指向便携目录: {probe['tcl_lib']}")
  if probe["present"]:
    raise RuntimeError(f"便携 Python 不应预装第三方依赖: {probe['present']}")

  pip_proc = subprocess.run(
    [str(py_exe), "-m", "pip", "--version"],
    cwd=str(unpacked),
    env=isolated_env,
    capture_output=True,
    text=True,
    encoding="utf-8",
    errors="replace",
    check=False,
    creationflags=_WIN_CREATE_NO_WINDOW,
  )
  if pip_proc.returncode != 0:
    raise RuntimeError(f"便携 Python pip 自检失败:\n{pip_proc.stderr or pip_proc.stdout}")
  return pip_proc.stdout.strip()


def verify_release_zip(
  output_zip: Path,
  source_root: Path,
  info: dict[str, Any],
  git_bin: str,
  *,
  folder_name: str = _DEFAULT_FOLDER_NAME,
  base_prefix: Path | None = None,
) -> dict[str, Any]:
  """解压 ZIP 至临时目录，端到端自检泄露、纯净 Git 状态与脱离系统 Python 的独立运行能力。"""
  with zipfile.ZipFile(output_zip, "r") as zf:
    names = zf.namelist()
    bad = check_forbidden_arcnames(names, folder_name, info["export_ignore"])
    if bad:
      raise RuntimeError(f"发布包自检发现禁止或未排除文件（前 10 项）: {bad[:10]}")

  src_base = Path(sys.base_prefix if base_prefix is None else base_prefix).resolve()
  with tempfile.TemporaryDirectory(prefix="phanes_rel_verify_") as td:
    tmp_dir = Path(td)
    with zipfile.ZipFile(output_zip, "r") as zf:
      zf.extractall(tmp_dir)
    unpacked = tmp_dir / folder_name

    _verify_git_state(git_bin, unpacked, source_root, src_base, info)
    pip_ver = _verify_portable_python(unpacked, tmp_dir)

    bh_path = unpacked / "tools" / "bootstrap_helpers.py"
    if bh_path.is_file():
      spec = importlib.util.spec_from_file_location("phanes_rel_bootstrap_helpers", str(bh_path))
      if spec is not None and spec.loader is not None:
        bh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bh)
        need_host, _ = bh.needs_host_build(str(unpacked))
        if need_host:
          raise RuntimeError("发布包桌面外壳时间戳校验失败：首次启动会误触发重编。")

    return {"file_count": len(names), "head": info["head_full"], "pip": pip_ver}
