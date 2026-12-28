"""
PhanesDB 独立更新交接脚本 (tools/apply_update.py)。

在旧版应用平滑退出后接管执行：
1. 等待旧主进程 PID 完全退出（释放 PhanesDBHost.exe 与 SQLite 文件锁）
2. 执行 git pull --ff-only origin <branch>
3. 若 ui/package*.json 有变更则执行 npm install；若 ui/ 有变更则执行 npm run build
4. 若 host/PhanesDBHost.cs 有变更则删除旧版 host/PhanesDBHost.exe（下次启动自动重编）
5. 调用 tools/migrations/runner.py 增量执行未运行的数据迁移脚本
6. 自动重新拉起 启动器.pyw
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time


def _log(msg: str, log_file: str | None = None) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    if log_file:
        try:
            os.makedirs(os.path.dirname(log_file), exist_ok=True)
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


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


def _wait_for_exit(pid: int, timeout: float = 20.0, log_file: str | None = None) -> None:
    if pid <= 0:
        return
    _log(f"等待旧版 PhanesDB (PID={pid}) 释放文件锁...", log_file)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _is_pid_running(pid):
            time.sleep(0.4)
            return
        time.sleep(0.25)
    _log("等待旧进程退出超时，继续尝试更新...", log_file)


def _find_git() -> str:
    found = shutil.which("git")
    if found:
        return found
    for cand in (
        r"C:\Program Files\Git\cmd\git.exe",
        r"C:\Program Files\Git\bin\git.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Git\cmd\git.exe"),
    ):
        if cand and os.path.isfile(cand):
            return cand
    raise RuntimeError("未找到 git 可执行文件")


def _run_cmd(cmd: list[str], cwd: str, log_file: str | None = None) -> str:
    _log(f"执行: {' '.join(cmd)}", log_file)
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.stdout:
        for ln in proc.stdout.strip().splitlines()[-12:]:
            _log(f"  {ln}", log_file)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"命令失败 (exit={proc.returncode}): {err}")
    return (proc.stdout or "").strip()


def _relaunch_app(project_root: str, log_file: str | None = None) -> None:
    creationflags = 0
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )

    launcher_exe = os.path.join(project_root, "PhanesDB.exe")
    if os.name == "nt" and os.path.isfile(launcher_exe):
        _log("正在重新启动新版 PhanesDB (PhanesDB.exe) ...", log_file)
        subprocess.Popen(
            [launcher_exe],
            cwd=project_root,
            creationflags=creationflags,
            close_fds=True,
        )
        return

    venv_pyw = os.path.join(project_root, ".venv", "Scripts", "pythonw.exe")
    app_host = os.path.join(project_root, "app_host.py")
    if os.path.isfile(venv_pyw) and os.path.isfile(app_host):
        _log("正在通过 .venv 重新启动新版 PhanesDB ...", log_file)
        subprocess.Popen(
            [venv_pyw, app_host],
            cwd=project_root,
            creationflags=creationflags,
            close_fds=True,
        )
        return

    launcher = os.path.join(project_root, "启动器.pyw")
    entry = launcher if os.path.isfile(launcher) else app_host
    py_exe = sys.executable
    if entry.endswith(".pyw") and py_exe.lower().endswith("python.exe"):
        cand = py_exe[:-4] + "w.exe"
        if os.path.isfile(cand):
            py_exe = cand

    _log(f"正在重新启动新版 PhanesDB ({os.path.basename(entry)}) ...", log_file)
    subprocess.Popen(
        [py_exe, entry],
        cwd=project_root,
        creationflags=creationflags,
        close_fds=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="PhanesDB 独立更新与数据迁移交接器")
    parser.add_argument("--root", required=True, help="项目根目录路径")
    parser.add_argument("--wait-pid", type=int, default=0, help="待退出的旧主进程 PID")
    parser.add_argument("--branch", default="main", help="Git 分支名")
    parser.add_argument("--no-relaunch", action="store_true", help="更新后不自动重启（仅用于测试）")
    args = parser.parse_args()

    root = os.path.abspath(args.root)
    log_file = os.path.join(root, "data", "last_update.log")
    try:
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        with open(log_file, "w", encoding="utf-8") as f:
            f.write("")
    except OSError:
        pass

    try:
        _log("=== PhanesDB 一键更新开始 ===", log_file)
        _wait_for_exit(args.wait_pid, log_file=log_file)

        git_bin = _find_git()
        old_head = _run_cmd([git_bin, "rev-parse", "HEAD"], cwd=root, log_file=log_file)
        # 拉取远端分支并强制对齐跟踪文件（不触碰 .gitignore 中的 data/、plugins/*/data/ 与个人 config.json）
        _run_cmd([git_bin, "fetch", "--no-tags", "origin", args.branch], cwd=root, log_file=log_file)
        _run_cmd([git_bin, "reset", "--hard", f"origin/{args.branch}"], cwd=root, log_file=log_file)
        new_head = _run_cmd([git_bin, "rev-parse", "HEAD"], cwd=root, log_file=log_file)
        try:
            update_version = _run_cmd(
                [git_bin, "rev-parse", "--short", "HEAD"], cwd=root, log_file=log_file
            ).strip()
        except Exception:
            update_version = (new_head or "").strip()[:7]
        if not update_version:
            update_version = (new_head or "").strip()[:7]
        ts_stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
        update_id = f"{ts_stamp}_{update_version}" if update_version else ts_stamp

        changed_files: list[str] = []
        if old_head != new_head:
            diff_out = _run_cmd(
                [git_bin, "diff", "--name-only", old_head, new_head],
                cwd=root,
                log_file=log_file,
            )
            changed_files = [ln.strip().replace("\\", "/") for ln in diff_out.splitlines() if ln.strip()]

        if root not in sys.path:
            sys.path.insert(0, root)
        from tools.bootstrap import (
            compile_host_executable,
            ensure_frontend_built,
            refresh_autostart_if_enabled,
            save_bootstrap_stamp,
            sync_python_requirements,
        )

        # 同步 .venv 虚拟环境与 Python 依赖
        need_pip_sync = any(f == "requirements.txt" for f in changed_files)
        sync_python_requirements(
            root,
            force=need_pip_sync,
            log_cb=lambda m: _log(m, log_file),
        )

        # 按需安装前端依赖与构建 ui/dist（优先使用 npm ci 避免改脏 package-lock.json）
        need_npm_install = any(f.startswith("ui/package") for f in changed_files)
        need_ui_build = any(f.startswith("ui/") for f in changed_files)
        ensure_frontend_built(
            root,
            force_install=need_npm_install,
            force_build=need_ui_build,
            log_cb=lambda m: _log(m, log_file),
        )

        # 若 C# 宿主源码或应用图标源变更，清理并立即重编 host/PhanesDBHost.exe
        host_changed = any(
            f in ("host/PhanesDBHost.cs", "host/phanesdb.svg", "host/build_icon.py")
            for f in changed_files
        )
        if host_changed:
            exe_path = os.path.join(root, "host", "PhanesDBHost.exe")
            if os.path.isfile(exe_path):
                _log("检测到 C# 宿主源码变更，清理旧版 PhanesDBHost.exe ...", log_file)
                try:
                    os.remove(exe_path)
                except OSError as ex:
                    _log(f"警告：未能删除旧版 PhanesDBHost.exe: {ex}", log_file)
        compile_host_executable(
            root,
            force=host_changed,
            log_cb=lambda m: _log(m, log_file),
        )

        # 顺手清理更名前遗留的旧宿主二进制
        legacy_exe = os.path.join(root, "host", "PhanesHubHost.exe")
        if os.path.isfile(legacy_exe):
            try:
                os.remove(legacy_exe)
            except OSError:
                pass

        # 执行增量数据迁移脚本
        from tools.migrations.runner import run_pending_migrations

        _log("检查并执行待运行的数据迁移脚本...", log_file)
        run_pending_migrations(
            root,
            progress_cb=lambda m: _log(f"[迁移] {m}", log_file),
            update_version=update_version,
            update_id=update_id,
        )

        refresh_autostart_if_enabled(root, log_cb=lambda m: _log(m, log_file))
        save_bootstrap_stamp(root)

        _log("=== 更新与数据迁移全部完成 ===", log_file)
        if not args.no_relaunch:
            _relaunch_app(root, log_file=log_file)
            time.sleep(1.5)
        return 0
    except Exception as ex:
        _log(f"[更新失败] {ex}", log_file)
        _log(f"完整日志已保存至: {log_file}", log_file)
        if not args.no_relaunch:
            try:
                input("\n更新过程中发生错误，请查看上方提示后按回车键关闭窗口...")
            except Exception:
                time.sleep(5)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
