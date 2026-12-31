"""
PhanesDB 兼容启动入口 (启动器.pyw)。

保留供旧版一键更新交接脚本与历史快捷方式调用：
- 若 .venv 虚拟环境、前端产物与桌面宿主已全部就绪：
  - 当前已在 .venv 中 → 直接进入 app_host.amain()
  - 当前在系统 Python 中 → 无黑框转交 .venv\\Scripts\\pythonw.exe 启动并退出
- 若任一环境尚未就绪（如从旧版首次更新至此版本）→ 优先无黑框拉起 tools/bootstrap.py 的图形进度窗口
  （tools/update_window.py），缺少图形脚本或 pythonw.exe 时自动回退进度控制台 (--cli)。
"""

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _show_error_box(message: str) -> None:
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, message, "PhanesDB 启动失败", 0x10)
            return
        except Exception:
            pass
    print(message, file=sys.stderr)


def _launch_bootstrap_ui() -> None:
    bootstrap_py = os.path.join(ROOT, "tools", "bootstrap.py")
    gui_script = os.path.join(ROOT, "tools", "update_window.py")
    py_exe = sys.executable
    use_gui = False
    if os.path.isfile(gui_script):
        if py_exe.lower().endswith("pythonw.exe"):
            use_gui = True
        elif py_exe.lower().endswith("python.exe"):
            cand_pyw = py_exe[:-4] + "w.exe"
            if os.path.isfile(cand_pyw):
                py_exe = cand_pyw
                use_gui = True
    elif py_exe.lower().endswith("pythonw.exe"):
        cand = py_exe[:-5] + ".exe"
        if os.path.isfile(cand):
            py_exe = cand

    is_autostart = any(arg.lower() == "--autostart" for arg in sys.argv[1:])
    cmd = [
        py_exe,
        bootstrap_py,
        "--root",
        ROOT,
        "--launch-after",
        *([] if is_autostart else ["--pause-on-error"]),
        *([] if use_gui else ["--cli"]),
        *sys.argv[1:],
    ]
    creationflags = 0
    if os.name == "nt":
        if use_gui:
            creationflags = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        else:
            creationflags = (
                getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
    subprocess.Popen(cmd, cwd=ROOT, creationflags=creationflags, close_fds=True)


def main() -> None:
    from tools.bootstrap import (
        check_environment_ready,
        is_running_in_project_venv,
        launch_app_detached,
    )

    status = check_environment_ready(ROOT)
    if not status["ready"]:
        _launch_bootstrap_ui()
        return

    if not is_running_in_project_venv(ROOT):
        launch_app_detached(ROOT, extra_args=sys.argv[1:])
        return

    import asyncio
    from app_host import amain

    asyncio.run(amain())


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:
        _show_error_box(f"启动 PhanesDB 时发生错误：\n\n{ex}")
        raise

