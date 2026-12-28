"""PhanesDB 独立测试环境一键生成脚本（克隆代码 + 复用构建产物 + 隔离迁移正式数据）。

用法示例 (Windows PowerShell):
  python tools/create_test_env.py --target D:\\PhanesTest --data-from D:\\PhanesDB
  python tools/create_test_env.py --target D:\\PhanesTest --data-from D:\\PhanesDB --name aitagging-test
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from typing import Any, Callable

DEFAULT_DATA_FILES: tuple[str, ...] = (
    "app_settings.json",
    "migration_state.json",
    "thumbs_cache.db",
    "tag_translations.json",
)
DEFAULT_DATA_DIRS: tuple[str, ...] = (
    "config",
    "ai_tagger",
    "thumbs",
    "avatars",
)
SKIP_FILE_SUFFIXES: tuple[str, ...] = (
    "-wal",
    "-shm",
    "-journal",
    ".tmp",
    ".part",
    ".lock",
)
SQLITE_ACTIVE_SUFFIXES: tuple[str, ...] = ("-wal", "-shm", "-journal")
STORAGE_PATH_KEYS: tuple[str, ...] = (
    "db_path",
    "thumbs_db_path",
    "thumbs_dir",
    "avatars_dir",
)
REUSABLE_HOST_DLLS: tuple[str, ...] = (
    "Microsoft.Web.WebView2.Core.dll",
    "WebView2Loader.dll",
)


def _default_log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _rmtree_force(path: str) -> None:
    """跨平台递归删除目录，兼容 Windows 下 .git 只读对象文件清理。"""

    def _on_error(func: Callable[..., Any], target_path: str, _exc: Any) -> None:
        try:
            os.chmod(target_path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        func(target_path)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_error)
    else:
        shutil.rmtree(path, onerror=_on_error)


def _norm_abs(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _is_same_or_subpath(child: str, parent: str) -> bool:
    c = _norm_abs(child)
    p = _norm_abs(parent)
    try:
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def _sanitize_dir_segment(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name.strip()).strip(".-")
    return cleaned or "branch"


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        synchronize = 0x00100000
        handle = ctypes.windll.kernel32.OpenProcess(synchronize, False, pid)
        if not handle:
            return False
        try:
            res = ctypes.windll.kernel32.WaitForSingleObject(handle, 0)
            return res == 0x00000102
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _find_git() -> str:
    found = shutil.which("git")
    if found:
        return found
    if os.name == "nt":
        for cand in (
            r"C:\Program Files\Git\cmd\git.exe",
            r"C:\Program Files\Git\bin\git.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Git\cmd\git.exe"),
        ):
            if cand and os.path.isfile(cand):
                return cand
    raise RuntimeError("未找到 git 可执行文件，请先安装 Git 并加入 PATH。")


def _run_cmd(
    cmd: list[str],
    cwd: str,
    *,
    log_cb: Callable[[str], None] = _default_log,
    capture: bool = False,
) -> str:
    log_cb(f"执行: {' '.join(cmd)}")
    if capture:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"命令失败 (exit={proc.returncode}): {err}")
        return (proc.stdout or "").strip()

    proc = subprocess.run(cmd, cwd=cwd, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"命令失败 (exit={proc.returncode}): {' '.join(cmd)}")
    return ""


def _resolve_base_python() -> str:
    base_py = getattr(sys, "_base_executable", None) or sys.executable
    if not base_py or not os.path.isfile(base_py):
        base_py = sys.executable
    if base_py.lower().endswith("pythonw.exe"):
        cand = base_py[:-5] + ".exe"
        if os.path.isfile(cand):
            base_py = cand
    return base_py


def _get_venv_python(project_root: str, *, windowless: bool = False) -> str:
    root = os.path.abspath(project_root)
    if os.name == "nt":
        exe = "pythonw.exe" if windowless else "python.exe"
        return os.path.join(root, ".venv", "Scripts", exe)
    return os.path.join(root, ".venv", "bin", "python")


def get_current_git_branch(repo_root: str, *, git_bin: str | None = None) -> str:
    git_exe = git_bin or _find_git()
    proc = subprocess.run(
        [git_exe, "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=os.path.abspath(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"读取当前 Git 分支失败: {err}")
    branch = (proc.stdout or "").strip()
    if not branch or branch == "HEAD":
        raise RuntimeError("源码仓库当前处于游离 HEAD 状态，请显式传入 --branch <分支名>。")
    return branch


def _has_uncommitted_changes(repo_root: str, git_bin: str) -> bool:
    proc = subprocess.run(
        [git_bin, "status", "--porcelain"],
        cwd=os.path.abspath(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode == 0 and bool((proc.stdout or "").strip())


def validate_paths(
    source_repo: str,
    data_from: str,
    target_parent: str,
    dir_name: str,
) -> str:
    """校验源仓库、数据来源目录与输出测试目录的合法性与隔离性，返回测试目录绝对路径。"""
    src = os.path.abspath(source_repo)
    data_src = os.path.abspath(data_from)
    parent = os.path.abspath(target_parent)

    if not os.path.isdir(src) or not os.path.exists(os.path.join(src, ".git")):
        raise ValueError(f"无效的源码 Git 仓库路径: {src}")
    if not os.path.isdir(data_src):
        raise ValueError(f"数据来源目录不存在: {data_src}")
    if not (
        os.path.isdir(os.path.join(data_src, "data"))
        or os.path.isdir(os.path.join(data_src, "plugins"))
    ):
        raise ValueError(
            f"数据来源目录缺少 data/ 与 plugins/ 子目录，请传入正式环境 PhanesDB 根目录: {data_src}"
        )

    safe_name = dir_name.strip()
    if (
        not safe_name
        or safe_name in (".", "..")
        or os.path.sep in safe_name
        or (os.path.altsep and os.path.altsep in safe_name)
    ):
        raise ValueError(f"测试子目录名非法（仅允许单级目录名）: {dir_name!r}")

    test_dir = os.path.abspath(os.path.join(parent, safe_name))

    for label, protected in (("源码仓库", src), ("正式数据来源目录", data_src)):
        if _is_same_or_subpath(test_dir, protected) or _is_same_or_subpath(protected, test_dir):
            raise ValueError(
                f"目标测试目录不能与{label}相同或互为父子目录: test_dir={test_dir}, {label}={protected}"
            )
    return test_dir


def find_active_data_locks(data_from: str) -> list[str]:
    """检测数据来源目录是否仍有运行中的实例或未落盘的 SQLite WAL/SHM/Journal 文件。"""
    root = os.path.abspath(data_from)
    issues: list[str] = []

    runtime_path = os.path.join(root, "data", "runtime.json")
    if os.path.isfile(runtime_path):
        try:
            with open(runtime_path, "r", encoding="utf-8") as f:
                info = json.load(f)
            pid = int(info.get("pid") or 0) if isinstance(info, dict) else 0
            if pid > 0 and _is_pid_running(pid):
                issues.append(f"检测到正式环境进程仍在运行 (PID={pid}, {runtime_path})")
        except Exception:
            pass

    scan_dirs: list[str] = []
    data_dir = os.path.join(root, "data")
    if os.path.isdir(data_dir):
        scan_dirs.append(data_dir)
    plugins_dir = os.path.join(root, "plugins")
    if os.path.isdir(plugins_dir):
        for entry in sorted(os.listdir(plugins_dir)):
            pdata = os.path.join(plugins_dir, entry, "data")
            if os.path.isdir(pdata):
                scan_dirs.append(pdata)

    for folder in scan_dirs:
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            continue
        for fn in names:
            low = fn.lower()
            if any(low.endswith(sfx) for sfx in SQLITE_ACTIVE_SUFFIXES):
                rel = os.path.relpath(os.path.join(folder, fn), root).replace("\\", "/")
                issues.append(f"存在未关闭的 SQLite 活动文件: {rel}")

    return issues


def _should_skip_file(filename: str) -> bool:
    low = filename.lower()
    return any(low.endswith(sfx) for sfx in SKIP_FILE_SUFFIXES)


def _copy_tree_filtered(src_dir: str, dst_dir: str) -> int:
    copied = 0
    os.makedirs(dst_dir, exist_ok=True)
    for cur_root, dirs, files in os.walk(src_dir):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        rel = os.path.relpath(cur_root, src_dir)
        out_root = dst_dir if rel == "." else os.path.join(dst_dir, rel)
        os.makedirs(out_root, exist_ok=True)
        for fn in files:
            if _should_skip_file(fn):
                continue
            src_file = os.path.join(cur_root, fn)
            dst_file = os.path.join(out_root, fn)
            shutil.copy2(src_file, dst_file)
            copied += 1
    return copied


def sanitize_test_app_settings(
    settings_path: str,
    *,
    data_from: str,
    log_cb: Callable[[str], None] = _default_log,
) -> dict[str, Any]:
    """脱敏测试目录的 data/app_settings.json：关闭开机自启/静默启动并规避正式库绝对路径。"""
    if not os.path.isfile(settings_path):
        return {"updated": False, "library_root": ""}

    with open(settings_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        return {"updated": False, "library_root": ""}

    prefs = data.get("preferences")
    if not isinstance(prefs, dict):
        prefs = {}
        data["preferences"] = prefs
    prefs["auto_start"] = False
    prefs["silent_start"] = False

    rewritten_storage: list[str] = []
    storage = data.get("storage")
    if isinstance(storage, dict):
        for key in STORAGE_PATH_KEYS:
            raw_val = storage.get(key)
            if not isinstance(raw_val, str) or not raw_val.strip():
                continue
            if os.path.isabs(raw_val) and _is_same_or_subpath(raw_val, data_from):
                rel = os.path.relpath(os.path.abspath(raw_val), os.path.abspath(data_from))
                storage[key] = rel.replace("\\", "/")
                rewritten_storage.append(f"{key} -> {storage[key]}")

    tmp_path = f"{settings_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, settings_path)

    if rewritten_storage:
        log_cb("已将测试目录 storage 绝对路径重定向为相对路径: " + ", ".join(rewritten_storage))

    lib_root = ""
    plugins_global = data.get("plugins_global")
    if isinstance(plugins_global, dict):
        paths = plugins_global.get("paths")
        if isinstance(paths, dict):
            lib_root = str(paths.get("library_root") or "").strip()

    return {
        "updated": True,
        "rewritten_storage": rewritten_storage,
        "library_root": lib_root,
    }


def copy_production_data(
    data_from: str,
    test_dir: str,
    *,
    log_cb: Callable[[str], None] = _default_log,
) -> dict[str, Any]:
    """从正式环境仅拷贝必要的全局数据、插件配置与数据库到测试目录。"""
    src_root = os.path.abspath(data_from)
    dst_root = os.path.abspath(test_dir)
    src_data = os.path.join(src_root, "data")
    dst_data = os.path.join(dst_root, "data")
    os.makedirs(dst_data, exist_ok=True)

    copied_files: list[str] = []
    copied_plugins: list[str] = []
    copied_db_count = 0

    for fn in DEFAULT_DATA_FILES:
        src_file = os.path.join(src_data, fn)
        if os.path.isfile(src_file):
            shutil.copy2(src_file, os.path.join(dst_data, fn))
            copied_files.append(f"data/{fn}")
            if fn.lower().endswith(".db"):
                copied_db_count += 1

    for sub in DEFAULT_DATA_DIRS:
        src_sub = os.path.join(src_data, sub)
        if os.path.isdir(src_sub):
            count = _copy_tree_filtered(src_sub, os.path.join(dst_data, sub))
            if count > 0:
                copied_files.append(f"data/{sub}/ ({count} files)")

    src_plugins = os.path.join(src_root, "plugins")
    dst_plugins = os.path.join(dst_root, "plugins")
    if os.path.isdir(src_plugins):
        for plugin_id in sorted(os.listdir(src_plugins)):
            if plugin_id == "__pycache__" or plugin_id.startswith("."):
                continue
            src_plugin_dir = os.path.join(src_plugins, plugin_id)
            if not os.path.isdir(src_plugin_dir):
                continue

            dst_plugin_dir = os.path.join(dst_plugins, plugin_id)
            plugin_touched = False

            src_cfg = os.path.join(src_plugin_dir, "config.json")
            if os.path.isfile(src_cfg):
                os.makedirs(dst_plugin_dir, exist_ok=True)
                shutil.copy2(src_cfg, os.path.join(dst_plugin_dir, "config.json"))
                plugin_touched = True

            src_pdata = os.path.join(src_plugin_dir, "data")
            if os.path.isdir(src_pdata):
                dst_pdata = os.path.join(dst_plugin_dir, "data")
                count = _copy_tree_filtered(src_pdata, dst_pdata)
                if count > 0:
                    plugin_touched = True
                    for cur_root, _, files in os.walk(dst_pdata):
                        for fn in files:
                            if fn.lower().endswith(".db"):
                                copied_db_count += 1
                        break

            if plugin_touched:
                copied_plugins.append(plugin_id)

    sanitize_info = sanitize_test_app_settings(
        os.path.join(dst_data, "app_settings.json"),
        data_from=src_root,
        log_cb=log_cb,
    )
    log_cb(
        f"数据拷贝完成：全局项 {len(copied_files)} 个，插件数据 {len(copied_plugins)} 个，"
        f"数据库文件 {copied_db_count} 个。"
    )
    return {
        "copied_files": copied_files,
        "copied_plugins": copied_plugins,
        "copied_db_count": copied_db_count,
        "library_root": sanitize_info.get("library_root", ""),
        "rewritten_storage": sanitize_info.get("rewritten_storage", []),
    }


def _copy_artifact_touch(src: str, dst: str, mtime: float | None = None) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, dst)
    if mtime is not None:
        os.utime(dst, (mtime, mtime))
    else:
        os.utime(dst, None)


def reuse_local_build_artifacts(
    source_repo: str,
    test_dir: str,
    *,
    log_cb: Callable[[str], None] = _default_log,
) -> list[str]:
    """从源仓库复用已构建的前端产物 (ui/dist) 与 C# 宿主可执行文件以加速初始化。"""
    src_root = os.path.abspath(source_repo)
    dst_root = os.path.abspath(test_dir)
    reused: list[str] = []

    src_dist = os.path.join(src_root, "ui", "dist")
    if os.path.isfile(os.path.join(src_dist, "index.html")):
        dst_dist = os.path.join(dst_root, "ui", "dist")
        if os.path.isdir(dst_dist):
            shutil.rmtree(dst_dist)
        shutil.copytree(src_dist, dst_dist)
        reused.append("ui/dist")

    now = time.time()
    src_host = os.path.join(src_root, "host")
    dst_host = os.path.join(dst_root, "host")

    for dll_name in REUSABLE_HOST_DLLS:
        src_dll = os.path.join(src_host, dll_name)
        dst_dll = os.path.join(dst_host, dll_name)
        if os.path.isfile(src_dll) and not os.path.isfile(dst_dll):
            _copy_artifact_touch(src_dll, dst_dll, mtime=now)
            reused.append(f"host/{dll_name}")

    for dep_name in ("ThemeDefaults.cs", "phanesdb.ico"):
        src_dep = os.path.join(src_host, dep_name)
        if os.path.isfile(src_dep):
            _copy_artifact_touch(src_dep, os.path.join(dst_host, dep_name), mtime=now)
            reused.append(f"host/{dep_name}")

    src_host_exe = os.path.join(src_host, "PhanesDBHost.exe")
    if os.path.isfile(src_host_exe):
        _copy_artifact_touch(
            src_host_exe,
            os.path.join(dst_host, "PhanesDBHost.exe"),
            mtime=now + 1.0,
        )
        reused.append("host/PhanesDBHost.exe")

    src_launcher_exe = os.path.join(src_root, "PhanesDB.exe")
    if os.path.isfile(src_launcher_exe):
        _copy_artifact_touch(
            src_launcher_exe,
            os.path.join(dst_root, "PhanesDB.exe"),
            mtime=now + 1.0,
        )
        reused.append("PhanesDB.exe")

    if reused:
        log_cb("已复用本地构建产物: " + ", ".join(reused))
    else:
        log_cb("未检测到可复用的本地构建产物，将在初始化阶段自动构建。")
    return reused


def _pip_install_with_fallback(
    venv_py: str,
    req_path: str,
    cwd: str,
    *,
    log_cb: Callable[[str], None] = _default_log,
) -> None:
    base_cmd = [venv_py, "-m", "pip", "install", "--disable-pip-version-check", "-r", req_path]
    try:
        _run_cmd(base_cmd, cwd=cwd, log_cb=log_cb)
    except RuntimeError:
        log_cb("默认 pip 源安装失败，回退官方 PyPI 重试 ...")
        _run_cmd([*base_cmd, "-i", "https://pypi.org/simple"], cwd=cwd, log_cb=log_cb)


def setup_test_environment(
    test_dir: str,
    *,
    run_migrations: bool = True,
    log_cb: Callable[[str], None] = _default_log,
) -> str:
    """在测试目录内创建独立 .venv、补全缺失构建产物并执行增量迁移（不触碰系统开机自启）。"""
    root = os.path.abspath(test_dir)
    venv_dir = os.path.join(root, ".venv")
    venv_py = _get_venv_python(root, windowless=False)

    if not os.path.isfile(venv_py):
        base_py = _resolve_base_python()
        log_cb(f"正在创建测试目录独立虚拟环境: {venv_dir} ...")
        _run_cmd([base_py, "-m", "venv", venv_dir], cwd=root, log_cb=log_cb)

    req_path = os.path.join(root, "requirements.txt")
    if os.path.isfile(req_path):
        log_cb("正在安装运行依赖 (requirements.txt) ...")
        _pip_install_with_fallback(venv_py, req_path, root, log_cb=log_cb)

    # 仅补齐未复用的前端/宿主产物并写入 bootstrap 印记，刻意跳过 refresh_autostart_if_enabled 避免改写正式环境开机自启
    finalize_code = (
        "import os, sys; "
        "root = os.path.abspath(sys.argv[1]); "
        "sys.path.insert(0, root); "
        "from tools.bootstrap import ensure_frontend_built, compile_host_executable, save_bootstrap_stamp; "
        "ensure_frontend_built(root); "
        "compile_host_executable(root); "
        "save_bootstrap_stamp(root)"
    )
    log_cb("校验测试目录前端产物与 C# 宿主并写入环境印记 ...")
    _run_cmd([venv_py, "-c", finalize_code, root], cwd=root, log_cb=log_cb)

    if run_migrations:
        runner_path = os.path.join(root, "tools", "migrations", "runner.py")
        if os.path.isfile(runner_path):
            log_cb("正在对测试库执行增量数据迁移 ...")
            _run_cmd([venv_py, "-m", "tools.migrations.runner", root], cwd=root, log_cb=log_cb)

    return venv_py


def create_test_env(
    *,
    source_repo: str,
    target_parent: str,
    data_from: str,
    branch: str | None = None,
    name: str | None = None,
    reuse_build: bool = True,
    skip_bootstrap: bool = False,
    run_migrations: bool = True,
    overwrite: bool = False,
    allow_running: bool = False,
    log_cb: Callable[[str], None] = _default_log,
) -> dict[str, Any]:
    """端到端生成独立 PhanesDB 测试目录。"""
    src_repo = os.path.abspath(source_repo)
    data_src = os.path.abspath(data_from)
    git_bin = _find_git()

    current_branch = get_current_git_branch(src_repo, git_bin=git_bin)
    target_branch = (branch or current_branch).strip()
    dir_name = (name or f"PhanesDB-Test-{_sanitize_dir_segment(target_branch)}").strip()

    test_dir = validate_paths(src_repo, data_src, target_parent, dir_name)

    if not allow_running:
        lock_issues = find_active_data_locks(data_src)
        if lock_issues:
            detail = "\n  - ".join(lock_issues)
            raise RuntimeError(
                "安全拦截：正式环境似乎尚未彻底退出，直接复制 SQLite 可能导致测试库损坏：\n"
                f"  - {detail}\n"
                "请先从系统托盘完全退出正式环境 PhanesDB 后重试（若确认已退出可加 --allow-running）。"
            )

    if os.path.exists(test_dir):
        if not overwrite:
            raise FileExistsError(
                f"目标测试目录已存在: {test_dir}（如需重建请传入 --overwrite 或使用 --name 指定新目录名）"
            )
        log_cb(f"检测到已存在的测试目录，正在清理重建: {test_dir} ...")
        _rmtree_force(test_dir)

    os.makedirs(os.path.dirname(test_dir), exist_ok=True)

    if _has_uncommitted_changes(src_repo, git_bin):
        log_cb("提示：源仓库存在未提交改动，git clone 仅包含该分支的已提交内容。")

    log_cb(f"正在从本地仓库克隆分支 [{target_branch}] 到 {test_dir} ...")
    _run_cmd(
        [git_bin, "clone", "--branch", target_branch, "--single-branch", src_repo, test_dir],
        cwd=os.path.dirname(test_dir),
        log_cb=log_cb,
    )

    reused_artifacts: list[str] = []
    if reuse_build:
        if target_branch == current_branch:
            reused_artifacts = reuse_local_build_artifacts(src_repo, test_dir, log_cb=log_cb)
        else:
            log_cb(
                f"提示：目标分支 ({target_branch}) 与源仓库当前检出分支 ({current_branch}) 不同，"
                "已自动跳过本地构建产物复用，将按目标分支源码重编。"
            )

    copy_info = copy_production_data(data_src, test_dir, log_cb=log_cb)

    if not skip_bootstrap:
        setup_test_environment(
            test_dir,
            run_migrations=run_migrations,
            log_cb=log_cb,
        )
    elif run_migrations:
        log_cb("提示：已指定 --skip-bootstrap，跳过数据迁移（请稍后在测试目录手动执行 tools/migrations/runner.py）。")

    return {
        "test_dir": test_dir,
        "branch": target_branch,
        "reused_artifacts": reused_artifacts,
        "copy_info": copy_info,
    }


def main(argv: list[str] | None = None) -> int:
    default_repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parser = argparse.ArgumentParser(
        description="在指定目录中生成隔离的 PhanesDB 测试环境并安全拷入正式数据"
    )
    parser.add_argument(
        "--target",
        required=True,
        help="目标父目录路径（将在该目录下生成测试子目录）",
    )
    parser.add_argument(
        "--data-from",
        required=True,
        help="正式环境 PhanesDB 根目录路径（仅拷贝其 data/ 与 plugins/*/data、config.json）",
    )
    parser.add_argument(
        "--name",
        default=None,
        help="测试子目录名称（默认: PhanesDB-Test-<branch>）",
    )
    parser.add_argument(
        "--source-repo",
        default=default_repo,
        help=f"源码 Git 仓库路径（默认: {default_repo}）",
    )
    parser.add_argument(
        "--branch",
        default=None,
        help="要测试的 Git 分支名（默认使用源仓库当前分支）",
    )
    parser.add_argument(
        "--no-reuse-build",
        action="store_true",
        help="不复用本地 ui/dist 与 host/PhanesDBHost.exe，改为在测试目录全量构建",
    )
    parser.add_argument(
        "--skip-bootstrap",
        action="store_true",
        help="跳过创建 .venv、依赖安装与迁移（仅完成代码克隆与数据拷贝）",
    )
    parser.add_argument(
        "--skip-migrate",
        action="store_true",
        help="跳过执行 tools/migrations/runner.py 增量数据迁移",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="若目标测试目录已存在则删除后重新生成",
    )
    parser.add_argument(
        "--allow-running",
        action="store_true",
        help="跳过正式环境进程/WAL 锁安全检查（不推荐，可能导致复制出损坏数据库）",
    )
    args = parser.parse_args(argv)

    try:
        result = create_test_env(
            source_repo=args.source_repo,
            target_parent=args.target,
            data_from=args.data_from,
            branch=args.branch,
            name=args.name,
            reuse_build=not args.no_reuse_build,
            skip_bootstrap=args.skip_bootstrap,
            run_migrations=not args.skip_migrate,
            overwrite=args.overwrite,
            allow_running=args.allow_running,
        )
    except Exception as ex:
        _default_log(f"[失败] {ex}")
        return 1

    test_dir = result["test_dir"]
    lib_root = result["copy_info"].get("library_root") or ""
    _default_log("=== 测试环境已准备就绪 ===")
    _default_log(f"测试目录: {test_dir}")
    _default_log(f"测试分支: {result['branch']}")
    if lib_root:
        _default_log(
            f"[安全提醒] 当前副本的 library_root 仍指向真实媒体目录: {lib_root}\n"
            "          浏览/AI打标/检索安全；请勿在测试实例中删除作品、移动画师或运行爬虫！"
        )
    _default_log(
        "推荐启动命令 (PowerShell):\n"
        f'  Set-Location "{test_dir}"; .\\.venv\\Scripts\\pythonw.exe app_host.py --no-auto-scan'
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
