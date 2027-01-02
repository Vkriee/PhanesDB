"""
PhanesDB 一键环境初始化与虚拟环境引导器 (tools/bootstrap.py)。

设计约束：
- 仅使用 Python 标准库，确保在全新克隆、尚未安装任何第三方包的系统 Python 上可直接运行。
- 统一管理项目级虚拟环境 (.venv)、Python 依赖 (requirements.txt)、前端构建 (ui/dist)
  与 Windows 原生宿主编译 (host/PhanesDBHost.exe，委托 tools/host_compiler.py 实现)。
- 兼容旧版本在设置中执行「一键更新」后的首次重启自动迁移至 .venv。
"""

from __future__ import annotations

import argparse
from contextlib import nullcontext
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable

try:
  from .bootstrap_helpers import (
    BOOTSTRAP_LOG_REL,
    append_file_log as _append_file_log,
    build_fallback_proxy_env,
    friendly_error_hint as _friendly_error_hint,
    needs_frontend_build as _needs_frontend_build,
    needs_host_build as _needs_host_build,
    reset_log_file as _reset_log_file,
    resolve_console_python,
    resolve_pip_index_candidates,
    show_error_box as _show_error_box,
  )
  from .host_compiler import (_default_log, _run_cmd, capture_subprocess_output, compile_host_executable,
    compile_launcher_executable, find_csc_executable)
except ImportError:
  from bootstrap_helpers import (  # type: ignore[no-redef]
    BOOTSTRAP_LOG_REL,
    append_file_log as _append_file_log,
    build_fallback_proxy_env,
    friendly_error_hint as _friendly_error_hint,
    needs_frontend_build as _needs_frontend_build,
    needs_host_build as _needs_host_build,
    reset_log_file as _reset_log_file,
    resolve_console_python,
    resolve_pip_index_candidates,
    show_error_box as _show_error_box,
  )
  from host_compiler import (  # type: ignore[no-redef]
    _default_log,
    _run_cmd,
    capture_subprocess_output,
    compile_host_executable,
    compile_launcher_executable,
    find_csc_executable,
  )

REQUIRED_MODULES: tuple[str, ...] = ("websockets", "PIL", "httpx")
# 仅清理确认已退役且不会被设置页按需安装的 onnxruntime-gpu[cuda,cudnn] 依赖的包，避免一键更新破坏本地 AI 环境
RETIRED_PACKAGES: tuple[str, ...] = ("aiofiles", "lxml")
BOOTSTRAP_STAMP_REL = os.path.join("data", ".bootstrap_state.json")

def get_venv_dir(project_root: str) -> str:
  return os.path.join(os.path.abspath(project_root), ".venv")

def get_venv_python(project_root: str, *, windowless: bool = False) -> str:
  venv_dir = get_venv_dir(project_root)
  if os.name == "nt":
    exe = "pythonw.exe" if windowless else "python.exe"
    return os.path.join(venv_dir, "Scripts", exe)
  return os.path.join(venv_dir, "bin", "python")

def is_running_in_project_venv(project_root: str) -> bool:
  venv_dir = os.path.normcase(os.path.realpath(get_venv_dir(project_root)))
  cur_prefix = os.path.normcase(os.path.realpath(sys.prefix))
  return cur_prefix == venv_dir

def requirements_sha256(project_root: str) -> str:
  req_path = os.path.join(os.path.abspath(project_root), "requirements.txt")
  if not os.path.isfile(req_path):
    return ""
  h = hashlib.sha256()
  with open(req_path, "rb") as f:
    for chunk in iter(lambda: f.read(65536), b""):
      h.update(chunk)
  return h.hexdigest()

def _stamp_path(project_root: str) -> str:
  return os.path.join(os.path.abspath(project_root), BOOTSTRAP_STAMP_REL)

def load_bootstrap_stamp(project_root: str) -> dict[str, Any]:
  path = _stamp_path(project_root)
  if not os.path.isfile(path):
    return {}
  try:
    with open(path, "r", encoding="utf-8") as f:
      data = json.load(f)
    return data if isinstance(data, dict) else {}
  except Exception:
    return {}

def save_bootstrap_stamp(project_root: str, *, req_hash: str | None = None) -> None:
  root = os.path.abspath(project_root)
  path = _stamp_path(root)
  os.makedirs(os.path.dirname(path), exist_ok=True)
  payload = {"requirements_sha256": requirements_sha256(root) if req_hash is None else req_hash,
    "venv_python": get_venv_python(root, windowless=False), "updated_at": int(time.time())}
  tmp = f"{path}.tmp"
  with open(tmp, "w", encoding="utf-8") as f:
    json.dump(payload, f, ensure_ascii=False, indent=2)
    f.write("\n")
  os.replace(tmp, path)

def find_npm_executable() -> str | None:
  for name in ("npm.cmd", "npm"):
    found = shutil.which(name)
    if found and os.path.isfile(found):
      return found
  if os.name == "nt":
    candidates = [r"C:\Program Files\nodejs\npm.cmd", r"C:\Program Files (x86)\nodejs\npm.cmd",
      os.path.expandvars(r"%LOCALAPPDATA%\Programs\nodejs\npm.cmd"), os.path.expandvars(r"%APPDATA%\npm\npm.cmd")]
    for cand in candidates:
      if cand and os.path.isfile(cand):
        return cand
  return None

def check_environment_ready(project_root: str) -> dict[str, Any]:
  """毫秒级只读检查项目运行环境（.venv、依赖哈希、前端产物、C# 宿主）是否全部就绪。"""
  root = os.path.abspath(project_root)
  missing: list[str] = []

  venv_py = get_venv_python(root, windowless=False)
  venv_pyw = get_venv_python(root, windowless=True)
  if not os.path.isfile(venv_py) or not os.path.isfile(venv_pyw):
    missing.append("venv")

  cur_req_hash = requirements_sha256(root)
  stamp = load_bootstrap_stamp(root)
  if cur_req_hash and stamp.get("requirements_sha256") != cur_req_hash:
    missing.append("python_deps")

  if not os.path.isfile(os.path.join(root, "ui", "dist", "index.html")):
    missing.append("ui_dist")

  if not os.path.isfile(os.path.join(root, "host", "PhanesDBHost.exe")):
    missing.append("host_exe")

  return {"ready": not missing, "missing": missing, "venv_python": venv_py if os.path.isfile(venv_py) else "",
    "venv_pythonw": venv_pyw if os.path.isfile(venv_pyw) else "", "requirements_sha256": cur_req_hash}

def _venv_has_required_modules(venv_py: str) -> bool:
  code = (
    "import importlib.util, sys; "
    f"mods = {list(REQUIRED_MODULES)!r}; "
    "sys.exit(0 if all(importlib.util.find_spec(m) is not None for m in mods) else 1)"
  )
  proc = subprocess.run([venv_py, "-c", code], capture_output=True, check=False,
    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
  return proc.returncode == 0

def ensure_venv(project_root: str, *, log_cb: Callable[[str], None] = _default_log) -> str:
  root = os.path.abspath(project_root)
  venv_dir = get_venv_dir(root)
  venv_py = get_venv_python(root, windowless=False)
  if not os.path.isfile(venv_py):
    log_cb(f"正在创建项目专属 Python 虚拟环境: {venv_dir} ...")
    base_py = sys.executable
    if base_py.lower().endswith("pythonw.exe"):
      cand = base_py[:-5] + ".exe"
      if os.path.isfile(cand):
        base_py = cand
    _run_cmd([base_py, "-m", "venv", venv_dir], cwd=root, log_cb=log_cb)
    if not os.path.isfile(venv_py):
      raise RuntimeError(f"虚拟环境创建失败，未生成 {venv_py}")
  return venv_py

def _build_proxy_env(project_root: str) -> dict[str, str] | None:
  root = os.path.abspath(project_root)
  if root not in sys.path:
    sys.path.insert(0, root)
  try:
    from core.proxy_env import build_subprocess_proxy_env_for_project

    return build_subprocess_proxy_env_for_project(root)
  except Exception:
    return None

def parse_requirements_file(req_path: str) -> tuple[list[str], list[str]]:
  """解析 requirements.txt，返回 (常规安装项, 需 --no-deps 安装项)。"""
  normal_specs: list[str] = []
  no_deps_specs: list[str] = []
  with open(req_path, "r", encoding="utf-8-sig") as f:
    for raw_line in f:
      stripped = raw_line.strip()
      if not stripped or stripped.startswith("#"):
        continue
      parts = re.split(r"\s+#", stripped, maxsplit=1)
      spec = parts[0].strip()
      comment = parts[1] if len(parts) > 1 else ""
      if not spec:
        continue
      if re.search(r"\bno-deps\b", comment, re.IGNORECASE):
        no_deps_specs.append(spec)
      else:
        normal_specs.append(spec)
  return normal_specs, no_deps_specs

def _pip_install_args_with_fallback(venv_py: str, pip_args: list[str], cwd: str, *, env: dict[str, str] | None = None,
  log_cb: Callable[[str], None] = _default_log,
  index_candidates: list[tuple[str, str | None]] | None = None) -> None:
  base_cmd = [venv_py, "-m", "pip", "install", "--disable-pip-version-check", *pip_args]
  candidates = resolve_pip_index_candidates(env) if index_candidates is None else index_candidates
  last_err: RuntimeError | None = None
  for idx, (label, index_url) in enumerate(candidates):
    cmd = base_cmd if not index_url else [*base_cmd, "-i", index_url]
    if idx == 0 and index_url:
      log_cb(f"使用 pip 源: {label} ({index_url}) ...")
    elif idx > 0:
      desc = f"{label} ({index_url})" if index_url else label
      log_cb(f"当前 pip 源安装失败，自动切换至 {desc} 重试 ...")
    try:
      _run_cmd(cmd, cwd=cwd, log_cb=log_cb, env=env)
      return
    except RuntimeError as ex:
      last_err = ex
  if last_err is not None:
    raise last_err

def _normalize_dist_name(name: str) -> str:
  return re.sub(r"[-_.]+", "-", name).lower()

def _find_installed_packages(venv_py: str, candidates: tuple[str, ...]) -> list[str]:
  if not candidates:
    return []
  code = (
    "import importlib.metadata as im, json, re; "
    "norm = lambda s: re.sub(r'[-_.]+', '-', s).lower(); "
    "installed = {norm(d.metadata['Name']) for d in im.distributions() if d.metadata.get('Name')}; "
    "print(json.dumps(sorted(installed)))"
  )
  try:
    proc = subprocess.run([venv_py, "-c", code], capture_output=True, text=True, encoding="utf-8", errors="replace",
      check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0:
      return []
    installed = set(json.loads((proc.stdout or "[]").strip() or "[]"))
  except Exception:
    return []
  return [pkg for pkg in candidates if _normalize_dist_name(pkg) in installed]

def prune_retired_packages(venv_py: str, *, cwd: str, packages: tuple[str, ...] = RETIRED_PACKAGES,
  log_cb: Callable[[str], None] = _default_log) -> list[str]:
  """清理 .venv 中已退役的无用依赖包；卸载失败仅记录警告，不阻断启动或更新。"""
  present = _find_installed_packages(venv_py, packages)
  if not present:
    return []
  log_cb(f"正在清理已退役的冗余 Python 依赖: {', '.join(present)} ...")
  cmd = [venv_py, "-m", "pip", "uninstall", "-y", *present]
  try:
    _run_cmd(cmd, cwd=cwd, log_cb=log_cb)
    return present
  except RuntimeError as ex:
    log_cb(f"警告：清理已退役依赖时出错（不影响运行）: {ex}")
    return []

def install_requirements_file(venv_py: str, req_path: str, cwd: str, *, env: dict[str, str] | None = None,
  log_cb: Callable[[str], None] = _default_log, prune_retired: bool = True) -> dict[str, list[str]]:
  """按 requirements.txt（含 `# no-deps` 精简标记）安装依赖，并按需清理已退役包。"""
  normal_specs, no_deps_specs = parse_requirements_file(req_path)
  if not no_deps_specs:
    _pip_install_args_with_fallback(venv_py, ["-r", req_path], cwd, env=env, log_cb=log_cb)
  else:
    if normal_specs:
      _pip_install_args_with_fallback(venv_py, normal_specs, cwd, env=env, log_cb=log_cb)
    _pip_install_args_with_fallback(venv_py, ["--no-deps", *no_deps_specs], cwd, env=env, log_cb=log_cb)
  pruned = prune_retired_packages(venv_py, cwd=cwd, log_cb=log_cb) if prune_retired else []
  return {"normal": normal_specs, "no_deps": no_deps_specs, "pruned": pruned}

def sync_python_requirements(project_root: str, *, force: bool = False,
  log_cb: Callable[[str], None] = _default_log) -> str:
  root = os.path.abspath(project_root)
  venv_py = ensure_venv(root, log_cb=log_cb)
  req_path = os.path.join(root, "requirements.txt")
  if not os.path.isfile(req_path):
    return venv_py

  cur_hash = requirements_sha256(root)
  stamp = load_bootstrap_stamp(root)
  need_install = force or (stamp.get("requirements_sha256") != cur_hash) or not _venv_has_required_modules(venv_py)
  if need_install:
    log_cb("正在向 .venv 虚拟环境安装/同步 Python 依赖 (requirements.txt) ...")
    proxy_env = _build_proxy_env(root)
    if proxy_env is None:
      proxy_env = build_fallback_proxy_env()
    install_requirements_file(venv_py, req_path, root, env=proxy_env, log_cb=log_cb, prune_retired=True)
  return venv_py

def ensure_frontend_built(project_root: str, *, force_install: bool = False, force_build: bool = False,
  log_cb: Callable[[str], None] = _default_log) -> None:
  root = os.path.abspath(project_root)
  ui_dir = os.path.join(root, "ui")
  if not os.path.isdir(ui_dir):
    return
  dist_index = os.path.join(ui_dir, "dist", "index.html")
  node_modules = os.path.join(ui_dir, "node_modules")

  need_build = force_build or not os.path.isfile(dist_index)
  need_install = force_install or (need_build and not os.path.isdir(node_modules))
  if not need_install and not need_build:
    return

  npm_bin = find_npm_executable()
  if not npm_bin:
    raise RuntimeError(
      "未检测到 Node.js / npm，无法构建前端界面 (ui/dist)。\n" "请先安装 Node.js LTS (https://nodejs.org/) 后重新双击 PhanesDB.exe。")

  if need_install:
    has_lock = os.path.isfile(os.path.join(ui_dir, "package-lock.json"))
    cmd = [npm_bin, "ci"] if has_lock else [npm_bin, "install"]
    log_cb(f"正在安装前端依赖 ({' '.join(cmd[1:])}) ...")
    _run_cmd(cmd, cwd=ui_dir, log_cb=log_cb, env=_build_proxy_env(root))

  if need_build:
    log_cb("正在构建前端静态资源 (ui/dist) ...")
    _run_cmd([npm_bin, "run", "build"], cwd=ui_dir, log_cb=log_cb)

def refresh_autostart_if_enabled(project_root: str, *, log_cb: Callable[[str], None] = _default_log) -> None:
  """若当前用户已启用开机自启，自动将注册表命令同步至新版启动器/虚拟环境。"""
  root = os.path.abspath(project_root)
  if root not in sys.path:
    sys.path.insert(0, root)
  try:
    from core.autostart import is_autostart_enabled, set_autostart_enabled

    if is_autostart_enabled():
      set_autostart_enabled(True)
      log_cb("已同步更新 Windows 开机自启动入口。")
  except Exception:
    pass

def _run_bootstrap_pipeline(
  project_root: str,
  *,
  force_pip: bool = False,
  force_ui: bool = False,
  force_host: bool = False,
  log_file: str | None = None,
  reset_log: bool = True,
  reporter: Any | None = None,
  hide_windows: bool = False,
  echo_stdout: bool = True,
  log_cb: Callable[[str], None] | None = None,
) -> str:
  """执行完整 5 步启动环境构建流程，返回就绪的 .venv Python 解释器路径。"""
  root = os.path.abspath(project_root)
  if log_file and reset_log:
    _reset_log_file(log_file)
  current_stage = "prepare_venv"

  def emit_log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    if echo_stdout:
      if log_cb is not None:
        log_cb(msg)
      else:
        _default_log(msg)
    _append_file_log(log_file, line)
    if reporter is not None:
      reporter.log(line)

  def stage(key: str, status: str, detail: str = "") -> None:
    nonlocal current_stage
    if status == "running":
      current_stage = key
    if reporter is not None:
      reporter.stage(key, status, detail)

  def check_cancel() -> None:
    if reporter is not None and reporter.is_cancelled():
      raise InterruptedError("用户取消环境构建")

  try:
    emit_log("=== PhanesDB 运行环境初始化检查 ===")
    ctx = capture_subprocess_output(True, hide_window=True) if hide_windows else nullcontext()
    with ctx:
      # 1. 准备虚拟环境
      stage("prepare_venv", "running")
      venv_py = get_venv_python(root, windowless=False)
      if not os.path.isfile(venv_py):
        venv_py = ensure_venv(root, log_cb=emit_log)
        stage("prepare_venv", "done")
      else:
        emit_log("虚拟环境已就绪，跳过创建。")
        stage("prepare_venv", "skipped", "已就绪")
      check_cancel()

      # 2. 安装运行依赖
      stage("sync_deps", "running")
      req_path = os.path.join(root, "requirements.txt")
      if not os.path.isfile(req_path):
        emit_log("未检测到 requirements.txt，跳过依赖安装。")
        stage("sync_deps", "skipped", "无需更新")
      else:
        cur_hash = requirements_sha256(root)
        stamp = load_bootstrap_stamp(root)
        need_pip = force_pip or (stamp.get("requirements_sha256") != cur_hash) or not _venv_has_required_modules(venv_py)
        if need_pip:
          venv_py = sync_python_requirements(root, force=force_pip, log_cb=emit_log)
          stage("sync_deps", "done")
        else:
          emit_log("Python 运行依赖无变更，跳过安装。")
          stage("sync_deps", "skipped", "无需更新")
      check_cancel()

      # 3. 构建前端界面
      stage("build_ui", "running")
      need_ui, ui_skip_reason = _needs_frontend_build(root, force_build=force_ui)
      if need_ui:
        ensure_frontend_built(root, force_build=force_ui, log_cb=emit_log)
        stage("build_ui", "done")
      else:
        emit_log("前端界面已就绪，跳过构建。")
        stage("build_ui", "skipped", ui_skip_reason)
      check_cancel()

      # 4. 编译桌面外壳
      stage("build_host", "running")
      need_host, host_skip_reason = _needs_host_build(root, force_host=force_host)
      if need_host:
        compile_host_executable(root, force=force_host, log_cb=emit_log, hide_window=hide_windows)
        stage("build_host", "done")
      else:
        emit_log("桌面外壳已就绪，跳过编译。")
        stage("build_host", "skipped", host_skip_reason)
      check_cancel()

    # 5. 初始化运行配置（迁移基线、自启入口同步、状态戳）
    stage("init_config", "running")
    if root not in sys.path:
      sys.path.insert(0, root)
    try:
      from tools.migrations.runner import ensure_fresh_install_state

      ensure_fresh_install_state(root)
    except Exception as ex:
      emit_log(f"提示：初始化迁移基线跳过 ({ex})")
    refresh_autostart_if_enabled(root, log_cb=emit_log)
    save_bootstrap_stamp(root)
    stage("init_config", "done")

    emit_log("=== 环境已全部就绪 ===")
    if reporter is not None:
      reporter.status("环境构建已完成")
      reporter.done("")
    return venv_py
  except InterruptedError:
    emit_log("[构建已取消] 用户主动关闭了构建窗口。")
    raise
  except Exception as ex:
    hint = _friendly_error_hint(str(ex))
    emit_log(f"[初始化失败] {ex}")
    if log_file:
      emit_log(f"完整日志已保存至: {log_file}")
    if reporter is not None:
      reporter.failed(hint, current_stage)
    raise

def bootstrap_project(project_root: str, *, force_pip: bool = False, force_ui: bool = False, force_host: bool = False,
  log_cb: Callable[[str], None] = _default_log) -> str:
  """执行完整的一键初始化流程，返回就绪的 .venv Python 解释器路径。"""
  return _run_bootstrap_pipeline(
    project_root,
    force_pip=force_pip,
    force_ui=force_ui,
    force_host=force_host,
    log_file=None,
    reporter=None,
    hide_windows=False,
    echo_stdout=True,
    log_cb=log_cb,
  )

def launch_app_detached(project_root: str, extra_args: list[str] | None = None) -> None:
  """使用项目 .venv 无黑框拉起 app_host.py。"""
  root = os.path.abspath(project_root)
  pyw = get_venv_python(root, windowless=True)
  if not os.path.isfile(pyw):
    pyw = get_venv_python(root, windowless=False)
  entry = os.path.join(root, "app_host.py")
  cmd = [pyw, entry, *(extra_args or [])]
  creationflags = 0
  if os.name == "nt":
    creationflags = (getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
  subprocess.Popen(cmd, cwd=root, creationflags=creationflags, close_fds=True)

def _spawn_cli_console(project_root: str, cli_args: list[str]) -> int:
  py_exe = resolve_console_python(sys.executable)
  if not py_exe:
    _show_error_box("图形构建窗口不可用，且未找到可用的 python.exe 命令行解释器，请重新安装 Python 3 或查看 data/last_bootstrap.log。")
    return 1
  extra = [tok for tok in cli_args if tok not in ("--cli", "--keep-log")]
  cmd = [py_exe, os.path.abspath(__file__), "--cli", "--keep-log", *extra]
  creationflags = 0
  if os.name == "nt":
    creationflags = (getattr(subprocess, "CREATE_NEW_CONSOLE", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
  subprocess.Popen(cmd, cwd=os.path.abspath(project_root), creationflags=creationflags, close_fds=True)
  return 0

def _run_cli_mode(
  root: str,
  *,
  force_pip: bool,
  force_ui: bool,
  force_host: bool,
  launch_after: bool,
  pause_on_error: bool,
  extra_args: list[str],
  log_file: str,
  reset_log: bool = True,
) -> int:
  try:
    _run_bootstrap_pipeline(
      root,
      force_pip=force_pip,
      force_ui=force_ui,
      force_host=force_host,
      log_file=log_file,
      reset_log=reset_log,
      reporter=None,
      hide_windows=False,
      echo_stdout=True,
    )
    if launch_after:
      _default_log("正在启动 PhanesDB ...")
      launch_app_detached(root, extra_args=extra_args)
      time.sleep(0.8)
    return 0
  except Exception:
    if pause_on_error:
      try:
        input("\n请根据上方提示处理后按回车键关闭窗口...")
      except Exception:
        time.sleep(5)
    return 1

def main(argv: list[str] | None = None) -> int:
  raw_argv = list(sys.argv[1:] if argv is None else argv)
  parser = argparse.ArgumentParser(description="PhanesDB 环境初始化与虚拟环境引导器")
  parser.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))), help="项目根目录路径")
  parser.add_argument("--force-pip", action="store_true", help="强制重新同步 Python 依赖")
  parser.add_argument("--force-ui", action="store_true", help="强制重新构建前端 ui/dist")
  parser.add_argument("--force-host", action="store_true", help="强制重新编译 PhanesDBHost.exe")
  parser.add_argument("--compile-launcher", action="store_true", help="编译根目录 PhanesDB.exe 启动器")
  parser.add_argument("--launch-after", action="store_true", help="初始化完成后自动拉起 PhanesDB")
  parser.add_argument("--pause-on-error", action="store_true", help="发生错误时暂停等待回车")
  parser.add_argument("--cli", action="store_true", help="强制使用命令行模式（跳过图形窗口）")
  parser.add_argument("--keep-log", action="store_true", help="保留已有构建日志并追加输出（用于 GUI 回退）")
  args, extra = parser.parse_known_args(raw_argv)

  root = os.path.abspath(args.root)
  if root not in sys.path:
    sys.path.insert(0, root)
  log_file = os.path.join(root, BOOTSTRAP_LOG_REL)

  if args.compile_launcher:
    try:
      out = compile_launcher_executable(root)
      _default_log(f"已生成启动器: {out}")
      return 0
    except Exception as ex:
      _default_log(f"[初始化失败] {ex}")
      if args.pause_on_error:
        try:
          input("\n请根据上方提示处理后按回车键关闭窗口...")
        except Exception:
          time.sleep(5)
      return 1

  if args.cli:
    return _run_cli_mode(
      root,
      force_pip=args.force_pip,
      force_ui=args.force_ui,
      force_host=args.force_host,
      launch_after=args.launch_after,
      pause_on_error=args.pause_on_error,
      extra_args=extra,
      log_file=log_file,
      reset_log=not args.keep_log,
    )

  try:
    from tools.update_window import BOOTSTRAP_STAGE_DEFS, BOOTSTRAP_WINDOW_COPY, run_updater_gui

    def _worker(reporter: Any) -> None:
      try:
        _run_bootstrap_pipeline(
          root,
          force_pip=args.force_pip,
          force_ui=args.force_ui,
          force_host=args.force_host,
          log_file=log_file,
          reporter=reporter,
          hide_windows=True,
          echo_stdout=False,
        )
      except Exception:
        pass

    return run_updater_gui(
      root,
      log_file,
      _worker,
      relaunch_fn=(lambda: launch_app_detached(root, extra_args=extra)) if args.launch_after else None,
      auto_relaunch=args.launch_after,
      stage_defs=BOOTSTRAP_STAGE_DEFS,
      window_copy=BOOTSTRAP_WINDOW_COPY,
    )
  except Exception as ex:
    _reset_log_file(log_file)
    _append_file_log(log_file, f"[{time.strftime('%H:%M:%S')}] 图形构建窗口不可用，自动回退命令行模式：{ex}")
    cli_args = [tok for tok in raw_argv if tok != "--cli"]
    if sys.stdout is None and os.name == "nt":
      return _spawn_cli_console(root, cli_args)
    return _run_cli_mode(
      root,
      force_pip=args.force_pip,
      force_ui=args.force_ui,
      force_host=args.force_host,
      launch_after=args.launch_after,
      pause_on_error=args.pause_on_error,
      extra_args=extra,
      log_file=log_file,
      reset_log=False,
    )

if __name__ == "__main__":
  raise SystemExit(main())
