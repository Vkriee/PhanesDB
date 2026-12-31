"""
Windows C# 宿主与一键启动器编译模块 (tools/host_compiler.py)。

仅使用 Python 标准库，支持无 Visual Studio 环境下自动回退系统内置 .NET Framework 4 csc.exe。
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
import os
import shutil
import subprocess
import sys
import time
from typing import Callable, Iterator

_SUBPROCESS_CAPTURE_MODE: ContextVar[tuple[bool, bool]] = ContextVar(
  "phanesdb_subprocess_capture_mode", default=(False, False))

@contextmanager
def capture_subprocess_output(enabled: bool = True, *, hide_window: bool = True) -> Iterator[None]:
  """在当前线程/上下文内将子进程输出改为无窗口实时逐行转发至 log_cb。"""
  token = _SUBPROCESS_CAPTURE_MODE.set((bool(enabled), bool(hide_window)))
  try:
    yield
  finally:
    _SUBPROCESS_CAPTURE_MODE.reset(token)

def _default_log(msg: str) -> None:
  print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

def _format_cmd_error(returncode: int, cmd: list[str], tail: list[str]) -> str:
  detail = "\n".join(tail).strip()
  if detail:
    return f"命令执行失败 (exit={returncode}): {detail}"
  return f"命令执行失败 (exit={returncode}): {' '.join(cmd)}"

def run_cmd_streaming(cmd: list[str], cwd: str, *, log_cb: Callable[[str], None] = _default_log,
  hide_window: bool = True, env: dict[str, str] | None = None, tail_lines: int = 40) -> str:
  """以无控制台窗口方式执行命令并实时逐行回传输出（stdout+stderr 合并）。"""
  creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if (hide_window and os.name == "nt") else 0
  run_env = dict(env) if env is not None else os.environ.copy()
  run_env.setdefault("PYTHONUNBUFFERED", "1")
  proc = subprocess.Popen(
    cmd,
    cwd=cwd,
    stdin=subprocess.DEVNULL,
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    encoding="utf-8",
    errors="replace",
    bufsize=1,
    creationflags=creationflags,
    env=run_env,
  )
  tail: deque[str] = deque(maxlen=max(1, tail_lines))
  try:
    if proc.stdout is not None:
      for raw in proc.stdout:
        line = raw.rstrip("\r\n").strip()
        if not line:
          continue
        tail.append(line)
        log_cb(f"  {line}")
  finally:
    if proc.stdout is not None:
      proc.stdout.close()
    returncode = proc.wait()
  if returncode != 0:
    raise RuntimeError(_format_cmd_error(returncode, cmd, list(tail)))
  return "\n".join(tail)

def find_csc_executable() -> str | None:
  """定位本机 C# 编译器：优先 PATH / VS Roslyn，兜底 Windows 内置 .NET Framework 4 csc.exe。"""
  found = shutil.which("csc")
  if found and os.path.isfile(found):
    return found
  candidates = [r"C:\Program Files\Microsoft Visual Studio\2022\Community\MSBuild\Current\Bin\Roslyn\csc.exe",
    r"C:\Program Files\Microsoft Visual Studio\2022\Professional\MSBuild\Current\Bin\Roslyn\csc.exe",
    r"C:\Program Files\Microsoft Visual Studio\2022\Enterprise\MSBuild\Current\Bin\Roslyn\csc.exe",
    r"C:\Program Files\Microsoft Visual Studio\2022\BuildTools\MSBuild\Current\Bin\Roslyn\csc.exe",
    r"C:\Program Files (x86)\Microsoft Visual Studio\2019\Community\MSBuild\Current\Bin\Roslyn\csc.exe",
    r"C:\Program Files (x86)\Microsoft Visual Studio\2019\BuildTools\MSBuild\Current\Bin\Roslyn\csc.exe",
    r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe",
    r"C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe"]
  for cand in candidates:
    if os.path.isfile(cand):
      return cand
  return None

def _run_cmd(cmd: list[str], cwd: str, *, log_cb: Callable[[str], None] = _default_log, stream_output: bool = True,
  hide_window: bool = False, env: dict[str, str] | None = None) -> None:
  log_cb(f"执行: {' '.join(cmd)}")
  ctx_capture, ctx_hide = _SUBPROCESS_CAPTURE_MODE.get()
  effective_hide = hide_window or ctx_hide
  creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if (effective_hide and os.name == "nt") else 0
  if stream_output and (ctx_capture or sys.stdout is None):
    run_cmd_streaming(cmd, cwd, log_cb=log_cb, hide_window=True, env=env)
    return
  if stream_output:
    proc = subprocess.run(cmd, cwd=cwd, check=False, creationflags=creationflags, env=env)
    if proc.returncode != 0:
      raise RuntimeError(f"命令执行失败 (exit={proc.returncode}): {' '.join(cmd)}")
    return
  proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    creationflags=creationflags, env=env)
  if proc.returncode != 0:
    err = (proc.stderr or proc.stdout or "").strip()
    raise RuntimeError(f"命令执行失败 (exit={proc.returncode}): {err}")

def ensure_app_icon(project_root: str, *, force: bool = False, log_cb: Callable[[str], None] | None = None,
  hide_window: bool = True) -> str | None:
  """确保 host/phanesdb.ico 存在且不旧于源 SVG 与生成脚本，缺失或过期时自动生成。"""
  root = os.path.abspath(project_root)
  host_dir = os.path.join(root, "host")
  ico_path = os.path.join(host_dir, "phanesdb.ico")
  svg_path = os.path.join(host_dir, "phanesdb.svg")
  script_path = os.path.join(host_dir, "build_icon.py")

  if not force and os.path.isfile(ico_path):
    ico_mtime = os.path.getmtime(ico_path)
    src_mtimes = [os.path.getmtime(p) for p in (svg_path, script_path) if os.path.isfile(p)]
    if not src_mtimes or ico_mtime >= max(src_mtimes):
      return ico_path

  if not os.path.isfile(script_path):
    return ico_path if os.path.isfile(ico_path) else None

  if log_cb:
    log_cb("正在从 host/phanesdb.svg 生成应用图标 host/phanesdb.ico ...")

  # 优先尝试当前解释器内直接生成；若当前环境无 Pillow（例如系统 Python 引导阶段），回退调用 .venv Python
  try:
    if root not in sys.path:
      sys.path.insert(0, root)
    from host.build_icon import generate_app_ico

    generate_app_ico(ico_path, svg_path=svg_path)
    if os.path.isfile(ico_path):
      return ico_path
  except Exception:
    pass

  venv_py = os.path.join(root, ".venv", "Scripts", "python.exe")
  py_candidates = [p for p in (venv_py, sys.executable) if p and os.path.isfile(p)]
  seen: set[str] = set()
  for py_exe in py_candidates:
    norm = os.path.normcase(os.path.abspath(py_exe))
    if norm in seen:
      continue
    seen.add(norm)
    try:
      _run_cmd([py_exe, script_path], cwd=host_dir, log_cb=log_cb or (lambda _m: None), stream_output=False,
        hide_window=hide_window)
      if os.path.isfile(ico_path):
        return ico_path
    except Exception as ex:
      if log_cb:
        log_cb(f"警告：使用 {py_exe} 生成应用图标失败: {ex}")

  return ico_path if os.path.isfile(ico_path) else None

def ensure_theme_defaults(project_root: str, *, force: bool = False,
  log_cb: Callable[[str], None] | None = None) -> str:
  """确保 host/ThemeDefaults.cs 存在且与默认预设及 tokenRegistry.ts 同步。"""
  from pathlib import Path

  root = os.path.abspath(project_root)
  host_dir = os.path.join(root, "host")
  defaults_cs = os.path.join(host_dir, "ThemeDefaults.cs")
  preset_path = os.path.join(root, "ui", "src", "theme", "presets", "dark.json")
  registry_path = os.path.join(root, "ui", "src", "theme", "tokenRegistry.ts")
  gen_script = os.path.join(root, "tools", "gen_host_theme_defaults.py")

  if not force and os.path.isfile(defaults_cs):
    cs_mtime = os.path.getmtime(defaults_cs)
    src_mtimes = [os.path.getmtime(p) for p in (preset_path, registry_path, gen_script) if os.path.isfile(p)]
    if not src_mtimes or cs_mtime >= max(src_mtimes):
      return defaults_cs

  if os.path.isfile(preset_path) and os.path.isfile(registry_path):
    if root not in sys.path:
      sys.path.insert(0, root)
    from tools.gen_host_theme_defaults import generate_host_theme_defaults

    if log_cb:
      log_cb("正在从默认主题预设生成宿主出厂常量 host/ThemeDefaults.cs ...")
    generate_host_theme_defaults(Path(root), check=False)

  if not os.path.isfile(defaults_cs):
    raise FileNotFoundError(f"未找到宿主出厂默认常量源码: {defaults_cs}")
  return defaults_cs

def compile_host_executable(project_root: str, *, force: bool = False, log_cb: Callable[[str], None] | None = None,
  hide_window: bool = True) -> str:
  """确保 host/PhanesDBHost.exe 存在；缺失或 force=True 时自动调用本机 csc.exe 编译。"""
  root = os.path.abspath(project_root)
  host_dir = os.path.join(root, "host")
  exe_path = os.path.join(host_dir, "PhanesDBHost.exe")
  new_exe_path = os.path.join(host_dir, "PhanesDBHost.new.exe")
  if os.path.isfile(new_exe_path):
    try:
      os.replace(new_exe_path, exe_path)
    except OSError:
      pass
  cs_path = os.path.join(host_dir, "PhanesDBHost.cs")
  defaults_cs_path = ensure_theme_defaults(root, force=force, log_cb=log_cb)
  ico_path = ensure_app_icon(root, log_cb=log_cb, hide_window=hide_window) or os.path.join(host_dir, "phanesdb.ico")
  if not force and os.path.isfile(exe_path):
    exe_mtime = os.path.getmtime(exe_path)
    dep_mtimes = [os.path.getmtime(p) for p in (cs_path, defaults_cs_path, ico_path) if os.path.isfile(p)]
    if not dep_mtimes or exe_mtime >= max(dep_mtimes):
      return exe_path
  if not os.path.isfile(cs_path):
    raise FileNotFoundError(f"未找到桌面宿主源码: {cs_path}")

  csc = find_csc_executable()
  if not csc:
    raise FileNotFoundError("未找到 C# 编译器 (csc.exe)，无法编译 host/PhanesDBHost.exe。")

  net_ref = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319"
  cmd = [csc, "/nologo", "/codepage:65001", "/target:winexe", "/platform:x64", "/optimize+"]
  if os.path.isfile(ico_path):
    cmd.append(f"/win32icon:{ico_path}")
  cmd.extend(
    [f"/r:{net_ref}\\System.dll", f"/r:{net_ref}\\System.Core.dll", f"/r:{net_ref}\\System.Drawing.dll",
      f"/r:{net_ref}\\System.Windows.Forms.dll", f"/r:{os.path.join(host_dir, 'Microsoft.Web.WebView2.Core.dll')}",
      f"/out:{exe_path}", cs_path, defaults_cs_path]
  )
  if log_cb:
    log_cb(f"正在编译桌面宿主 host/PhanesDBHost.exe (编译器: {os.path.basename(csc)}) ...")
  _run_cmd(cmd, cwd=host_dir, log_cb=log_cb or (lambda _m: None), stream_output=False, hide_window=hide_window)
  return exe_path

def compile_launcher_executable(project_root: str, *, log_cb: Callable[[str], None] = _default_log) -> str:
  """将 host/PhanesDBLauncher.cs 编译为根目录 PhanesDB.exe（嵌入应用图标）。"""
  root = os.path.abspath(project_root)
  host_dir = os.path.join(root, "host")
  cs_path = os.path.join(host_dir, "PhanesDBLauncher.cs")
  ico_path = ensure_app_icon(root, log_cb=log_cb, hide_window=True) or os.path.join(host_dir, "phanesdb.ico")
  out_exe = os.path.join(root, "PhanesDB.exe")
  if not os.path.isfile(cs_path):
    raise FileNotFoundError(f"未找到启动器源码: {cs_path}")

  csc = find_csc_executable()
  if not csc:
    raise FileNotFoundError("未找到 C# 编译器 (csc.exe)，无法编译 PhanesDB.exe。")

  net_ref = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319"
  cmd = [csc, "/nologo", "/codepage:65001", "/target:winexe", "/platform:x64", "/optimize+"]
  if os.path.isfile(ico_path):
    cmd.append(f"/win32icon:{ico_path}")
  cmd.extend(
    [f"/r:{net_ref}\\System.dll", f"/r:{net_ref}\\System.Core.dll", f"/r:{net_ref}\\System.Windows.Forms.dll",
      f"/out:{out_exe}", cs_path]
  )
  log_cb(f"正在编译根目录启动器 PhanesDB.exe (编译器: {csc}) ...")
  _run_cmd(cmd, cwd=root, log_cb=log_cb, stream_output=False, hide_window=True)
  return out_exe
