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
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from typing import Any, Callable

try:
    from .host_compiler import (
        _default_log,
        _run_cmd,
        compile_host_executable,
        compile_launcher_executable,
        find_csc_executable,
    )
except ImportError:
    from host_compiler import (  # type: ignore[no-redef]
        _default_log,
        _run_cmd,
        compile_host_executable,
        compile_launcher_executable,
        find_csc_executable,
    )

REQUIRED_MODULES: tuple[str, ...] = ("websockets", "PIL", "httpx", "aiofiles", "lxml")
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
    payload = {
        "requirements_sha256": requirements_sha256(root) if req_hash is None else req_hash,
        "venv_python": get_venv_python(root, windowless=False),
        "updated_at": int(time.time()),
    }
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
        candidates = [
            r"C:\Program Files\nodejs\npm.cmd",
            r"C:\Program Files (x86)\nodejs\npm.cmd",
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\nodejs\npm.cmd"),
            os.path.expandvars(r"%APPDATA%\npm\npm.cmd"),
        ]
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

    return {
        "ready": not missing,
        "missing": missing,
        "venv_python": venv_py if os.path.isfile(venv_py) else "",
        "venv_pythonw": venv_pyw if os.path.isfile(venv_pyw) else "",
        "requirements_sha256": cur_req_hash,
    }


def _venv_has_required_modules(venv_py: str) -> bool:
    code = (
        "import importlib.util, sys; "
        f"mods = {list(REQUIRED_MODULES)!r}; "
        "sys.exit(0 if all(importlib.util.find_spec(m) is not None for m in mods) else 1)"
    )
    proc = subprocess.run(
        [venv_py, "-c", code],
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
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


def sync_python_requirements(
    project_root: str,
    *,
    force: bool = False,
    log_cb: Callable[[str], None] = _default_log,
) -> str:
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
        base_cmd = [venv_py, "-m", "pip", "install", "--disable-pip-version-check", "-r", req_path]
        try:
            _run_cmd(base_cmd, cwd=root, log_cb=log_cb)
        except RuntimeError:
            log_cb("默认 pip 镜像源安装失败，自动回退官方 PyPI (https://pypi.org/simple) 重试 ...")
            _run_cmd([*base_cmd, "-i", "https://pypi.org/simple"], cwd=root, log_cb=log_cb)
    return venv_py


def ensure_frontend_built(
    project_root: str,
    *,
    force_install: bool = False,
    force_build: bool = False,
    log_cb: Callable[[str], None] = _default_log,
) -> None:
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
            "未检测到 Node.js / npm，无法构建前端界面 (ui/dist)。\n"
            "请先安装 Node.js LTS (https://nodejs.org/) 后重新双击 PhanesDB.exe。"
        )

    if need_install:
        has_lock = os.path.isfile(os.path.join(ui_dir, "package-lock.json"))
        cmd = [npm_bin, "ci"] if has_lock else [npm_bin, "install"]
        log_cb(f"正在安装前端依赖 ({' '.join(cmd[1:])}) ...")
        _run_cmd(cmd, cwd=ui_dir, log_cb=log_cb)

    if need_build:
        log_cb("正在构建前端静态资源 (ui/dist) ...")
        _run_cmd([npm_bin, "run", "build"], cwd=ui_dir, log_cb=log_cb)


def refresh_autostart_if_enabled(
    project_root: str,
    *,
    log_cb: Callable[[str], None] = _default_log,
) -> None:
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


def bootstrap_project(
    project_root: str,
    *,
    force_pip: bool = False,
    force_ui: bool = False,
    force_host: bool = False,
    log_cb: Callable[[str], None] = _default_log,
) -> str:
    """执行完整的一键初始化流程，返回就绪的 .venv Python 解释器路径。"""
    root = os.path.abspath(project_root)
    log_cb("=== PhanesDB 运行环境初始化检查 ===")
    venv_py = sync_python_requirements(root, force=force_pip, log_cb=log_cb)
    ensure_frontend_built(root, force_build=force_ui, log_cb=log_cb)
    compile_host_executable(root, force=force_host, log_cb=log_cb)

    # 全新空项目自动写入迁移基线，跳过历史迁移
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        from tools.migrations.runner import ensure_fresh_install_state

        ensure_fresh_install_state(root)
    except Exception as ex:
        log_cb(f"提示：初始化迁移基线跳过 ({ex})")

    refresh_autostart_if_enabled(root, log_cb=log_cb)
    save_bootstrap_stamp(root)
    log_cb("=== 环境已全部就绪 ===")
    return venv_py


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
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    subprocess.Popen(cmd, cwd=root, creationflags=creationflags, close_fds=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PhanesDB 环境初始化与虚拟环境引导器")
    parser.add_argument(
        "--root",
        default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        help="项目根目录路径",
    )
    parser.add_argument("--force-pip", action="store_true", help="强制重新同步 Python 依赖")
    parser.add_argument("--force-ui", action="store_true", help="强制重新构建前端 ui/dist")
    parser.add_argument("--force-host", action="store_true", help="强制重新编译 PhanesDBHost.exe")
    parser.add_argument("--compile-launcher", action="store_true", help="编译根目录 PhanesDB.exe 启动器")
    parser.add_argument("--launch-after", action="store_true", help="初始化完成后自动拉起 PhanesDB")
    parser.add_argument("--pause-on-error", action="store_true", help="发生错误时暂停等待回车")
    args, extra = parser.parse_known_args(argv)

    root = os.path.abspath(args.root)
    try:
        if args.compile_launcher:
            out = compile_launcher_executable(root)
            _default_log(f"已生成启动器: {out}")
            return 0

        bootstrap_project(
            root,
            force_pip=args.force_pip,
            force_ui=args.force_ui,
            force_host=args.force_host,
        )
        if args.launch_after:
            _default_log("正在启动 PhanesDB ...")
            launch_app_detached(root, extra_args=extra)
            time.sleep(0.8)
        return 0
    except Exception as ex:
        _default_log(f"[初始化失败] {ex}")
        if args.pause_on_error:
            try:
                input("\n请根据上方提示处理后按回车键关闭窗口...")
            except Exception:
                time.sleep(5)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
