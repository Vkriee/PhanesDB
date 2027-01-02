"""PhanesDB 双包发布自检校验模块 (tools/build_release_verify.py)。

仅使用 Python 标准库：供 tools/build_release.py 复用，在解压后的临时目录中执行
禁止文件/敏感配置扫描、零 Git 残留与零私有仓库泄露校验、双包元数据与清单校验、
脱离系统 Python 的便携解释器与 Tcl/Tk/pip 自检，以及桌面外壳时间戳校验。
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

try:
  from core.release_meta import (
    CHECKSUMS_FILE,
    RELEASE_CHANNEL,
    RELEASE_INFO_FILE,
    RELEASE_MANIFEST_FILE,
    is_protected_rel_path,
    is_safe_rel_path,
    is_valid_github_repo,
    normalize_rel_path,
    parse_sha256sums,
  )
except ImportError:
  sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
  from core.release_meta import (  # type: ignore[no-redef]
    CHECKSUMS_FILE,
    RELEASE_CHANNEL,
    RELEASE_INFO_FILE,
    RELEASE_MANIFEST_FILE,
    is_protected_rel_path,
    is_safe_rel_path,
    is_valid_github_repo,
    normalize_rel_path,
    parse_sha256sums,
  )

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
  ".git/",
)
_FORBIDDEN_EXACT_RELS: frozenset[str] = frozenset({".git", ".venv/pyvenv.cfg"})
_FORBIDDEN_FILE_SUFFIXES: tuple[str, ...] = (".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".log", ".pyc", ".pyo")
_UNINSTALLED_CHECK_MODULES: tuple[str, ...] = ("websockets", "PIL", "httpx", "jmcomic", "numpy", "onnxruntime")
_PLUGIN_DATA_RE = re.compile(r"^plugins/[^/]+/data(?:/|$)")
_PLUGIN_CFG_RE = re.compile(r"^plugins/[^/]+/config\.json$")
_TEMP_HOST_RE = re.compile(r"^host/.+_PhanesDBHost\.exe$", re.IGNORECASE)


def check_forbidden_arcnames(
  names: list[str],
  folder_name: str,
  export_ignore: list[str],
  *,
  forbid_venv: bool = False,
) -> list[str]:
  """扫描 ZIP 条目名，返回命中的禁止文件、敏感配置、Git 残留或未排除 export-ignore 条目。"""
  prefix = f"{folder_name}/"
  bad: list[str] = []
  ignored_items = tuple(p.strip("/") for p in export_ignore if p.strip("/"))
  for full_name in names:
    if not full_name.startswith(prefix):
      bad.append(f"异常顶层条目: {full_name}")
      continue
    rel = normalize_rel_path(full_name[len(prefix) :])
    if not is_safe_rel_path(rel):
      bad.append(f"不安全路径: {rel}")
      continue
    low = rel.lower()
    if forbid_venv and (rel == ".venv" or rel.startswith(".venv/")):
      bad.append(f"更新包不应包含 .venv: {rel}")
    elif rel in _FORBIDDEN_EXACT_RELS or any(rel.startswith(p) for p in _FORBIDDEN_REL_PREFIXES):
      bad.append(rel)
    elif _PLUGIN_DATA_RE.match(rel) or _PLUGIN_CFG_RE.match(rel) or _TEMP_HOST_RE.match(rel):
      bad.append(rel)
    elif low.endswith(_FORBIDDEN_FILE_SUFFIXES):
      bad.append(rel)
    elif any(rel == ig or rel.startswith(f"{ig}/") for ig in ignored_items):
      bad.append(f"未排除 export-ignore: {rel}")
  return bad


def _verify_release_metadata(
  unpacked: Path,
  info: dict[str, Any],
  *,
  forbidden_substrings: tuple[str, ...] = (),
) -> dict[str, Any]:
  info_path = unpacked / RELEASE_INFO_FILE
  manifest_path = unpacked / RELEASE_MANIFEST_FILE
  if not info_path.is_file():
    raise RuntimeError(f"发布包缺少 {RELEASE_INFO_FILE}。")
  if not manifest_path.is_file():
    raise RuntimeError(f"发布包缺少 {RELEASE_MANIFEST_FILE}。")

  raw_info = info_path.read_text(encoding="utf-8")
  raw_lower = raw_info.lower()
  for marker in forbidden_substrings:
    if len(marker) >= 4 and marker.lower() in raw_lower:
      raise RuntimeError(f"发布包 {RELEASE_INFO_FILE} 泄露了敏感或私有信息: {marker}")

  rel_info = json.loads(raw_info)
  if rel_info.get("channel") != RELEASE_CHANNEL:
    raise RuntimeError(f"发布包 channel 异常: {rel_info.get('channel')}")
  if rel_info.get("version") != info["version"]:
    raise RuntimeError(f"发布包版本号不一致: {rel_info.get('version')} != {info['version']}")
  if not is_valid_github_repo(str(rel_info.get("repo") or "")) or rel_info.get("repo") != info["repo"]:
    raise RuntimeError(f"发布包公开仓库字段异常: {rel_info.get('repo')}")

  manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
  files = manifest.get("files")
  if not isinstance(files, list) or not files:
    raise RuntimeError(f"发布包 {RELEASE_MANIFEST_FILE} 缺少有效文件清单。")
  for item in files:
    if not isinstance(item, str) or not is_safe_rel_path(item) or is_protected_rel_path(item):
      raise RuntimeError(f"发布包 {RELEASE_MANIFEST_FILE} 含有非法或受保护路径: {item!r}")
    if not (unpacked / item).is_file():
      raise RuntimeError(f"发布包清单中的文件缺失: {item}")

  if not (unpacked / "ui" / "dist" / "index.html").is_file():
    raise RuntimeError("发布包缺少预构建前端产物 ui/dist/index.html。")
  return {"manifest_count": len(files), "release_info": rel_info}


def _verify_host_timestamps(unpacked: Path) -> None:
  bh_path = unpacked / "tools" / "bootstrap_helpers.py"
  if not bh_path.is_file():
    return
  spec = importlib.util.spec_from_file_location("phanes_rel_bootstrap_helpers", str(bh_path))
  if spec is not None and spec.loader is not None:
    bh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bh)
    need_host, _ = bh.needs_host_build(str(unpacked))
    if need_host:
      raise RuntimeError("发布包桌面外壳时间戳校验失败：首次启动会误触发重编。")


def _is_portable_tcl_library(tcl_lib: str, tkinter_file: str, expected_venv: str) -> bool:
  """兼容 Tcl 8.6 磁盘目录与 Tcl 9.0 内嵌 `//zipfs:/` 库路径的便携性校验。"""
  norm_tk = os.path.normcase(os.path.realpath(tkinter_file)) if tkinter_file else ""
  if not norm_tk.startswith(expected_venv):
    return False
  clean_tcl = str(tcl_lib or "").replace("\\", "/")
  if clean_tcl.lower().startswith("//zipfs:/"):
    return True
  return os.path.normcase(os.path.realpath(tcl_lib)).startswith(expected_venv)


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
    "import _tkinter, asyncio, ctypes, importlib.util, json, os, sqlite3, ssl, sys, tkinter, urllib.request; "
    "tcl_lib = tkinter.Tcl().eval('info library'); "
    f"mods = {list(_UNINSTALLED_CHECK_MODULES)!r}; "
    "present = [m for m in mods if importlib.util.find_spec(m) is not None]; "
    "print(json.dumps({'prefix': sys.prefix, 'base_prefix': sys.base_prefix, 'tcl_lib': tcl_lib, "
    "'tkinter_file': getattr(_tkinter, '__file__', ''), 'present': present}))"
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
  if not _is_portable_tcl_library(probe["tcl_lib"], probe.get("tkinter_file", ""), expected_venv):
    raise RuntimeError(f"Tcl 运行库未指向便携目录: {probe['tcl_lib']} (_tkinter={probe.get('tkinter_file', '')})")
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


def _verify_single_zip(
  zip_path: Path,
  source_root: Path,
  info: dict[str, Any],
  *,
  folder_name: str,
  is_patch: bool,
  base_prefix: Path,
) -> dict[str, Any]:
  with zipfile.ZipFile(zip_path, "r") as zf:
    names = zf.namelist()
  bad = check_forbidden_arcnames(names, folder_name, info["export_ignore"], forbid_venv=is_patch)
  if bad:
    kind = "更新包" if is_patch else "完整包"
    raise RuntimeError(f"{kind}自检发现禁止或未排除文件（前 10 项）: {bad[:10]}")

  private_markers: list[str] = [str(source_root.resolve()), str(base_prefix), os.path.expanduser("~")]
  origin_repo = str(info.get("origin_repo") or "").strip()
  if origin_repo and origin_repo.lower() != str(info.get("repo") or "").lower():
    private_markers.append(origin_repo)

  with tempfile.TemporaryDirectory(prefix="phanes_rel_verify_") as td:
    tmp_dir = Path(td)
    with zipfile.ZipFile(zip_path, "r") as zf:
      zf.extractall(tmp_dir)
    unpacked = tmp_dir / folder_name
    if (unpacked / ".git").exists():
      raise RuntimeError("发布包不应包含 .git 目录。")
    meta = _verify_release_metadata(unpacked, info, forbidden_substrings=tuple(private_markers))
    _verify_host_timestamps(unpacked)
    pip_ver = "" if is_patch else _verify_portable_python(unpacked, tmp_dir)
    return {"file_count": len(names), "manifest_count": meta["manifest_count"], "pip": pip_ver}


def verify_release_bundle(
  *,
  full_zip: Path,
  patch_zip: Path,
  checksums_path: Path,
  expected_hashes: dict[str, str],
  source_root: Path,
  info: dict[str, Any],
  folder_name: str = _DEFAULT_FOLDER_NAME,
  base_prefix: Path | None = None,
) -> dict[str, Any]:
  """端到端自检双包 ZIP、SHA256SUMS.txt、元数据、零 Git/隐私泄露与便携 Python 运行能力。"""
  if not checksums_path.is_file():
    raise RuntimeError(f"缺少校验清单文件: {checksums_path}")
  parsed_sums = parse_sha256sums(checksums_path.read_text(encoding="utf-8"))
  for zp in (full_zip, patch_zip):
    exp = expected_hashes.get(zp.name, "")
    if not exp or parsed_sums.get(zp.name) != exp:
      raise RuntimeError(f"{CHECKSUMS_FILE} 中 {zp.name} 校验值不一致。")

  src_base = Path(sys.base_prefix if base_prefix is None else base_prefix).resolve()
  patch_info = _verify_single_zip(
    patch_zip, source_root, info, folder_name=folder_name, is_patch=True, base_prefix=src_base
  )
  full_info = _verify_single_zip(
    full_zip, source_root, info, folder_name=folder_name, is_patch=False, base_prefix=src_base
  )
  return {"full": full_info, "patch": patch_info}
