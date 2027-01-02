"""
PhanesDB 独立更新交接脚本 (tools/apply_update.py)。

在旧版应用平滑退出后接管执行：
1. 等待旧主进程 PID 完全退出（释放 PhanesDBHost.exe 与 SQLite 文件锁）
2. 执行 git fetch / reset --hard origin/<branch>（不触碰个人 data/ 与 config.json）
3. 若 requirements.txt 变更则同步 .venv Python 依赖
4. 若 ui/ 变更则按需安装前端依赖并构建 ui/dist
5. 若宿主源码或图标源变更则清理并立即重编 host/PhanesDBHost.exe
6. 调用 tools/migrations/runner.py 增量执行未运行的数据迁移脚本并自动重启

默认拉起无边框原生更新进度窗口 (tools/update_window.py)；若传 --cli 或桌面窗口初始化失败，
自动退回简洁命令行模式完成更新，不阻断主流程。
"""

from __future__ import annotations

import argparse
from collections import deque
from contextlib import nullcontext
import os
import shutil
import subprocess
import sys
import time
from typing import Any, Callable

def _append_file_log(log_file: str | None, line: str) -> None:
  if not log_file:
    return
  try:
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
    with open(log_file, "a", encoding="utf-8") as f:
      f.write(line + "\n")
  except OSError:
    pass

def _log(msg: str, log_file: str | None = None, *, emit_cb: Callable[[str], None] | None = None,
  echo_stdout: bool = True) -> None:
  line = f"[{time.strftime('%H:%M:%S')}] {msg}"
  if emit_cb is not None:
    emit_cb(line)
  if echo_stdout and sys.stdout is not None:
    try:
      print(line, flush=True)
    except Exception:
      pass
  _append_file_log(log_file, line)

def _is_pid_running(pid: int) -> bool:
  if pid <= 0:
    return False
  if os.name == "nt":
    import ctypes

    SYNCHRONIZE = 0x00100000
    handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    if not handle:
      return False
    try:
      res = ctypes.windll.kernel32.WaitForSingleObject(handle, 0)
      return res == 0x00000102  # WAIT_TIMEOUT -> 仍在运行
    finally:
      ctypes.windll.kernel32.CloseHandle(handle)
  try:
    os.kill(pid, 0)
    return True
  except OSError:
    return False

def _wait_for_exit(pid: int, timeout: float = 20.0, log_file: str | None = None, *,
  log_cb: Callable[[str], None] | None = None, is_cancelled: Callable[[], bool] | None = None) -> None:
  if pid <= 0:
    return
  emit = log_cb or (lambda m: _log(m, log_file))
  emit(f"等待旧版 PhanesDB (PID={pid}) 释放文件锁...")
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    if is_cancelled is not None and is_cancelled():
      raise InterruptedError("用户取消更新")
    if not _is_pid_running(pid):
      time.sleep(0.35)
      return
    time.sleep(0.2)
  emit("等待旧进程退出超时，继续尝试更新...")

def _find_git() -> str:
  found = shutil.which("git")
  if found:
    return found
  for cand in (r"C:\Program Files\Git\cmd\git.exe", r"C:\Program Files\Git\bin\git.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Git\cmd\git.exe")):
    if cand and os.path.isfile(cand):
      return cand
  raise RuntimeError("未找到 Git 可执行文件，请先安装 Git for Windows")

def _run_cmd(cmd: list[str], cwd: str, log_file: str | None = None, *, env: dict[str, str] | None = None,
  log_cb: Callable[[str], None] | None = None, hide_window: bool = False, stream: bool = True,
  tail_lines: int = 40) -> str:
  """执行子命令并支持实时逐行转发输出；返回全部输出行拼接（上限保留末尾 200 行）。"""
  emit = log_cb or (lambda m: _log(m, log_file))
  emit(f"执行: {' '.join(cmd)}")
  creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if (hide_window and os.name == "nt") else 0
  run_env = env

  if not stream:
    proc = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
      errors="replace", check=False, creationflags=creationflags, env=run_env)
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    for ln in lines[-12:]:
      emit(f"  {ln}")
    if proc.returncode != 0:
      err = (proc.stderr or proc.stdout or "").strip()
      raise RuntimeError(f"命令失败 (exit={proc.returncode}): {err}")
    return "\n".join(lines)

  proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    text=True, encoding="utf-8", errors="replace", bufsize=1, creationflags=creationflags, env=run_env)
  collected: deque[str] = deque(maxlen=200)
  tail: deque[str] = deque(maxlen=max(1, tail_lines))
  try:
    if proc.stdout is not None:
      for raw in proc.stdout:
        ln = raw.rstrip("\r\n").strip()
        if not ln:
          continue
        collected.append(ln)
        tail.append(ln)
        emit(f"  {ln}")
  finally:
    if proc.stdout is not None:
      proc.stdout.close()
    returncode = proc.wait()
  if returncode != 0:
    err_detail = "\n".join(tail).strip()
    if err_detail:
      raise RuntimeError(f"命令失败 (exit={returncode}): {err_detail}")
    raise RuntimeError(f"命令失败 (exit={returncode}): {' '.join(cmd)}")
  return "\n".join(collected)

def _relaunch_app(project_root: str, log_file: str | None = None, *,
  log_cb: Callable[[str], None] | None = None) -> None:
  emit = log_cb or (lambda m: _log(m, log_file))
  creationflags = 0
  if os.name == "nt":
    creationflags = (getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))

  launcher_exe = os.path.join(project_root, "PhanesDB.exe")
  if os.name == "nt" and os.path.isfile(launcher_exe):
    emit("正在重新启动新版 PhanesDB...")
    subprocess.Popen([launcher_exe], cwd=project_root, creationflags=creationflags, close_fds=True)
    return

  venv_pyw = os.path.join(project_root, ".venv", "Scripts", "pythonw.exe")
  app_host = os.path.join(project_root, "app_host.py")
  if os.path.isfile(venv_pyw) and os.path.isfile(app_host):
    emit("正在通过项目环境重新启动新版 PhanesDB...")
    subprocess.Popen([venv_pyw, app_host], cwd=project_root, creationflags=creationflags, close_fds=True)
    return

  launcher = os.path.join(project_root, "启动器.pyw")
  entry = launcher if os.path.isfile(launcher) else app_host
  py_exe = sys.executable
  if entry.endswith(".pyw") and py_exe.lower().endswith("python.exe"):
    cand = py_exe[:-4] + "w.exe"
    if os.path.isfile(cand):
      py_exe = cand

  emit(f"正在重新启动新版 PhanesDB ({os.path.basename(entry)}) ...")
  subprocess.Popen([py_exe, entry], cwd=project_root, creationflags=creationflags, close_fds=True)

def _friendly_error_hint(raw_error: str) -> str:
  text = str(raw_error or "").strip()
  low = text.lower()
  if "could not resolve host" in low or "failed to connect" in low or "timed out" in low or "timeout" in low:
    return f"网络连接失败或超时，请检查网络或代理设置后重试。{text}"
  if "permission denied" in low or "used by another process" in low or "being used" in low:
    return f"部分文件仍被占用，请确认主程序已完全退出后重试。{text}"
  if "node.js" in low or "npm" in low and "not found" in low:
    return f"未检测到 Node.js / npm，无法打包前端界面。{text}"
  if "git" in low and ("未找到" in text or "not recognized" in low or "no such file" in low):
    return f"未检测到 Git，请安装 Git for Windows 后重试。{text}"
  return text or "更新过程中发生未知错误"

def _reset_log_file(log_file: str) -> None:
  try:
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
    with open(log_file, "w", encoding="utf-8") as f:
      f.write("")
  except OSError:
    pass

def _run_update_pipeline(
  root: str,
  wait_pid: int,
  branch: str,
  log_file: str,
  *,
  reporter: Any | None = None,
  hide_windows: bool = False,
  echo_stdout: bool = True,
) -> str:
  """执行完整 6 步更新流程（自动识别正式发布版或 Git 开发版），返回更新后的版本号。"""
  _reset_log_file(log_file)
  if root not in sys.path:
    sys.path.insert(0, root)
  try:
    from core.release_meta import is_release_install

    if is_release_install(root):
      from tools.apply_release_update import run_release_update_pipeline

      return run_release_update_pipeline(
        root,
        wait_pid,
        log_file,
        reporter=reporter,
        hide_windows=hide_windows,
        echo_stdout=echo_stdout,
        wait_for_exit_fn=_wait_for_exit,
        emit_log_fn=lambda msg: _log(
          msg,
          log_file,
          emit_cb=(reporter.log if reporter is not None else None),
          echo_stdout=echo_stdout,
        ),
      )
  except ImportError:
    pass
  current_stage = "wait_exit"

  def emit_log(msg: str) -> None:
    _log(msg, log_file, emit_cb=(reporter.log if reporter is not None else None), echo_stdout=echo_stdout)

  def stage(key: str, status: str, detail: str = "") -> None:
    nonlocal current_stage
    if status == "running":
      current_stage = key
    if reporter is not None:
      reporter.stage(key, status, detail)

  def check_cancel() -> None:
    if reporter is not None and reporter.is_cancelled():
      raise InterruptedError("用户取消更新")

  def status_text(msg: str) -> None:
    if reporter is not None:
      reporter.status(msg)

  try:
    emit_log("=== PhanesDB 一键更新开始 ===")

    # 1. 等待旧主进程退出
    stage("wait_exit", "running")
    if wait_pid > 0:
      _wait_for_exit(wait_pid, log_file=log_file, log_cb=emit_log,
        is_cancelled=(reporter.is_cancelled if reporter is not None else None))
      stage("wait_exit", "done")
    else:
      emit_log("无需等待旧进程，直接开始更新。")
      stage("wait_exit", "skipped", "无需等待")

    check_cancel()
    if root not in sys.path:
      sys.path.insert(0, root)

    # 2. 拉取最新代码并强制对齐跟踪文件（不触碰 .gitignore 中的个人数据与 config.json）
    stage("pull_code", "running")
    git_proxy_env: dict[str, str] | None = None
    try:
      from core.proxy_env import build_subprocess_proxy_env_for_project

      git_proxy_env = build_subprocess_proxy_env_for_project(root)
    except Exception:
      git_proxy_env = None

    git_bin = _find_git()
    old_head = _run_cmd([git_bin, "rev-parse", "HEAD"], cwd=root, log_cb=emit_log, hide_window=hide_windows)
    _run_cmd([git_bin, "fetch", "--no-tags", "--progress", "origin", branch], cwd=root, log_cb=emit_log,
      env=git_proxy_env, hide_window=hide_windows)
    _run_cmd([git_bin, "reset", "--hard", f"origin/{branch}"], cwd=root, log_cb=emit_log,
      env=git_proxy_env, hide_window=hide_windows)
    new_head = _run_cmd([git_bin, "rev-parse", "HEAD"], cwd=root, log_cb=emit_log, hide_window=hide_windows)
    try:
      update_version = _run_cmd([git_bin, "rev-parse", "--short", "HEAD"], cwd=root, log_cb=emit_log,
        hide_window=hide_windows).strip()
    except Exception:
      update_version = (new_head or "").strip()[:7]
    if not update_version:
      update_version = (new_head or "").strip()[:7]
    ts_stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    update_id = f"{ts_stamp}_{update_version}" if update_version else ts_stamp

    changed_files: list[str] = []
    if old_head != new_head:
      diff_out = _run_cmd([git_bin, "diff", "--name-only", old_head, new_head], cwd=root, log_cb=emit_log,
        hide_window=hide_windows)
      changed_files = [ln.strip().replace("\\", "/") for ln in diff_out.splitlines() if ln.strip()]
      stage("pull_code", "done", f"已同步 {update_version}" if update_version else "已完成")
    else:
      emit_log(f"代码已是最新版本 {update_version}。")
      stage("pull_code", "done", f"已是 {update_version}" if update_version else "已是最新")

    check_cancel()

    from tools.bootstrap import (check_environment_ready, compile_host_executable, ensure_frontend_built,
      refresh_autostart_if_enabled, save_bootstrap_stamp, sync_python_requirements)

    capture_ctx_factory = nullcontext
    if hide_windows:
      try:
        from tools.host_compiler import capture_subprocess_output

        capture_ctx_factory = lambda: capture_subprocess_output(True, hide_window=True)
      except ImportError:
        capture_ctx_factory = nullcontext

    env_status = check_environment_ready(root) if callable(check_environment_ready) else {}
    missing_items = set(env_status.get("missing") or [])
    with capture_ctx_factory():
      # 3. 同步 .venv 虚拟环境与 Python 依赖
      req_changed = any(f == "requirements.txt" for f in changed_files)
      need_pip_sync = req_changed or bool({"venv", "python_deps"} & missing_items)
      stage("sync_deps", "running")
      if need_pip_sync:
        sync_python_requirements(root, force=req_changed, log_cb=emit_log)
        stage("sync_deps", "done")
      else:
        emit_log("Python 运行依赖无变更，跳过同步。")
        stage("sync_deps", "skipped", "无需更新")

      check_cancel()

      # 4. 按需安装前端依赖与构建 ui/dist
      need_npm_install = any(f.startswith("ui/package") for f in changed_files)
      need_ui_build = any(f.startswith("ui/") for f in changed_files) or ("ui_dist" in missing_items)
      stage("build_ui", "running")
      if need_npm_install or need_ui_build:
        ensure_frontend_built(root, force_install=need_npm_install, force_build=need_ui_build, log_cb=emit_log)
        stage("build_ui", "done")
      else:
        emit_log("前端界面无变更，跳过重新打包。")
        stage("build_ui", "skipped", "无需更新")

      check_cancel()

      # 5. 若 C# 宿主源码或应用图标源变更，清理并立即重编 host/PhanesDBHost.exe
      host_changed = any(f in ("host/PhanesDBHost.cs", "host/phanesdb.svg", "host/build_icon.py") for f in changed_files)
      need_host = host_changed or ("host_exe" in missing_items)
      stage("build_host", "running")
      if need_host:
        if host_changed:
          exe_path = os.path.join(root, "host", "PhanesDBHost.exe")
          if os.path.isfile(exe_path):
            emit_log("检测到桌面外壳源码变更，清理旧版 PhanesDBHost.exe ...")
            try:
              os.remove(exe_path)
            except OSError as ex:
              emit_log(f"警告：未能删除旧版 PhanesDBHost.exe: {ex}")
        compile_host_executable(root, force=host_changed, log_cb=emit_log)
        stage("build_host", "done")
      else:
        emit_log("桌面外壳无变更，跳过重新编译。")
        stage("build_host", "skipped", "无需更新")

    # 顺手清理更名前遗留的旧宿主二进制
    legacy_exe = os.path.join(root, "host", "PhanesHubHost.exe")
    if os.path.isfile(legacy_exe):
      try:
        os.remove(legacy_exe)
      except OSError:
        pass

    check_cancel()

    # 6. 执行增量数据迁移脚本
    stage("migrate", "running")
    from tools.migrations.runner import run_pending_migrations

    emit_log("检查并执行待运行的数据迁移脚本...")
    mig_res = run_pending_migrations(root, progress_cb=lambda m: emit_log(f"[迁移] {m}"),
      update_version=update_version, update_id=update_id)
    applied_list = mig_res.get("applied") if isinstance(mig_res, dict) else []

    refresh_autostart_if_enabled(root, log_cb=emit_log)
    save_bootstrap_stamp(root)

    if applied_list:
      stage("migrate", "done", f"已迁移 {len(applied_list)} 项")
    else:
      stage("migrate", "skipped", "无需迁移")

    emit_log("=== 更新与数据迁移全部完成 ===")
    status_text("更新完成")
    if reporter is not None:
      reporter.done(update_version)
    return update_version
  except InterruptedError:
    emit_log("[更新已取消] 用户主动关闭了更新窗口。")
    raise
  except Exception as ex:
    hint = _friendly_error_hint(str(ex))
    emit_log(f"[更新失败] {ex}")
    emit_log(f"完整日志已保存至: {log_file}")
    if reporter is not None:
      reporter.failed(hint, current_stage)
    raise

def _run_cli_mode(root: str, wait_pid: int, branch: str, log_file: str, *, no_relaunch: bool) -> int:
  try:
    _run_update_pipeline(root, wait_pid, branch, log_file, reporter=None, hide_windows=False, echo_stdout=True)
    if not no_relaunch:
      _relaunch_app(root, log_file=log_file)
      time.sleep(1.5)
    return 0
  except Exception:
    if not no_relaunch:
      try:
        input("\n更新过程中发生错误，请查看上方提示后按回车键关闭窗口...")
      except Exception:
        time.sleep(5)
    return 1

def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description="PhanesDB 独立更新与数据迁移交接器")
  parser.add_argument("--root", required=True, help="项目根目录路径")
  parser.add_argument("--wait-pid", type=int, default=0, help="待退出的旧主进程 PID")
  parser.add_argument("--branch", default="main", help="Git 分支名")
  parser.add_argument("--no-relaunch", action="store_true", help="更新后不自动重启（仅用于测试）")
  parser.add_argument("--cli", action="store_true", help="强制使用命令行模式（跳过图形窗口）")
  args = parser.parse_args(argv)

  root = os.path.abspath(args.root)
  if root not in sys.path:
    sys.path.insert(0, root)
  log_file = os.path.join(root, "data", "last_update.log")

  if args.cli:
    return _run_cli_mode(root, args.wait_pid, args.branch, log_file, no_relaunch=args.no_relaunch)

  try:
    from core.release_meta import is_release_install
    from tools.update_window import run_updater_gui
    from tools.update_window_model import DEFAULT_STAGE_DEFS, RELEASE_STAGE_DEFS

    stage_defs = RELEASE_STAGE_DEFS if is_release_install(root) else DEFAULT_STAGE_DEFS

    def _worker(reporter: Any) -> None:
      try:
        _run_update_pipeline(root, args.wait_pid, args.branch, log_file, reporter=reporter, hide_windows=True,
          echo_stdout=False)
      except Exception:
        pass

    return run_updater_gui(
      root,
      log_file,
      _worker,
      relaunch_fn=(None if args.no_relaunch else (
        lambda: _relaunch_app(root, log_file=log_file, log_cb=lambda m: _log(m, log_file, echo_stdout=False)))),
      auto_relaunch=not args.no_relaunch,
      stage_defs=stage_defs,
    )
  except Exception as ex:
    _log(f"图形更新窗口不可用，自动回退命令行模式：{ex}", log_file)
    return _run_cli_mode(root, args.wait_pid, args.branch, log_file, no_relaunch=args.no_relaunch)

if __name__ == "__main__":
  raise SystemExit(main())
