"""
PhanesDB Git 自动检查更新与独立交接更新器调度模块 (core/updater.py)。

特性：
- 纯标准库实现，所有 Git 子进程均带超时与无弹窗标志 (CREATE_NO_WINDOW)，绝不阻塞冷启动与主事件循环
- 非 Git 仓库、未安装 Git 或离线环境下静默返回不可用状态，不弹错误打扰
- 触发一键更新前先执行只读工作区检查，通过后以独立进程拉起 tools/apply_update.py 接管退出、拉取、构建、数据迁移与自动重启
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlparse
import urllib.request


_AUTO_GENERATED_TRACKED_FILES = {"ui/package-lock.json", "host/PhanesHubHost.exe"}


def find_git_executable() -> str | None:
    """定位本机 Git 可执行文件（兼容 PATH 未刷新的 Windows 常见安装路径）。"""
    env_bin = os.environ.get("GEMINI_GIT_BIN") or os.environ.get("GIT_BIN")
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    found = shutil.which("git")
    if found:
        return found
    if os.name == "nt":
        candidates = [
            r"C:\Program Files\Git\cmd\git.exe",
            r"C:\Program Files\Git\bin\git.exe",
            r"C:\Program Files (x86)\Git\cmd\git.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Git\cmd\git.exe"),
        ]
        for cand in candidates:
            if cand and os.path.isfile(cand):
                return cand
    return None


def _run_git(
    git_bin: str,
    project_root: str,
    args: list[str],
    *,
    timeout: float = 10.0,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    kwargs: dict[str, Any] = {
        "cwd": project_root,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "check": False,
        "creationflags": creationflags,
        "env": env,
    }
    if input_text is not None:
        kwargs["input"] = input_text
    else:
        kwargs["stdin"] = subprocess.DEVNULL
    return subprocess.run([git_bin, *args], **kwargs)


def get_local_repo_info(project_root: str, *, check_dirty: bool = True) -> dict[str, Any]:
    """快速读取本地 Git 仓库信息（不访问网络）。"""
    root = os.path.abspath(project_root)
    git_dir = os.path.join(root, ".git")
    git_bin = find_git_executable()
    if not os.path.exists(git_dir) or not git_bin:
        return {
            "is_git_repo": os.path.exists(git_dir),
            "git_available": bool(git_bin),
            "branch": "",
            "local_full_commit": "",
            "local_commit": "",
            "local_subject": "",
            "dirty": False,
            "dirty_files": [],
        }
    try:
        br = _run_git(git_bin, root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=5.0)
        branch = (br.stdout or "").strip() if br.returncode == 0 else "main"
        if not branch or branch == "HEAD":
            branch = "main"

        head = _run_git(git_bin, root, ["log", "-1", "--pretty=format:%H|%h|%s"], timeout=5.0)
        local_full_commit = ""
        local_commit = ""
        local_subject = ""
        if head.returncode == 0 and (head.stdout or "").count("|") >= 2:
            local_full_commit, local_commit, local_subject = (head.stdout or "").strip().split("|", 2)

        dirty_files: list[str] = []
        if check_dirty:
            st = _run_git(git_bin, root, ["status", "--porcelain", "--untracked-files=no"], timeout=5.0)
            if st.returncode == 0 and st.stdout:
                for ln in st.stdout.splitlines():
                    if not ln.strip():
                        continue
                    rel = ln[3:].strip().strip('"').replace("\\", "/")
                    if " -> " in rel:
                        rel = rel.split(" -> ", 1)[-1].strip().strip('"')
                    if rel and rel not in _AUTO_GENERATED_TRACKED_FILES:
                        dirty_files.append(rel)
        return {
            "is_git_repo": True,
            "git_available": True,
            "branch": branch,
            "local_full_commit": local_full_commit,
            "local_commit": local_commit,
            "local_subject": local_subject,
            "dirty": bool(dirty_files),
            "dirty_files": dirty_files,
        }
    except Exception:
        return {
            "is_git_repo": True,
            "git_available": bool(git_bin),
            "branch": "main",
            "local_full_commit": "",
            "local_commit": "",
            "local_subject": "",
            "dirty": False,
            "dirty_files": [],
        }


def _read_commit_diff_local(
    git_bin: str,
    root: str,
    target_ref: str,
) -> tuple[int, list[dict[str, str]]]:
    """纯本地读取 HEAD..target_ref 的提交摘要与落后数（耗时 < 50ms，零网络开销）。"""
    log_proc = _run_git(
        git_bin,
        root,
        ["log", f"HEAD..{target_ref}", "--pretty=format:%h|%s", "-n", "10"],
        timeout=5.0,
    )
    commits: list[dict[str, str]] = []
    if log_proc.returncode == 0 and log_proc.stdout:
        for ln in log_proc.stdout.splitlines():
            ln = ln.strip()
            if "|" in ln:
                h, s = ln.split("|", 1)
                commits.append({"hash": h, "subject": s})

    cnt_proc = _run_git(git_bin, root, ["rev-list", "--count", f"HEAD..{target_ref}"], timeout=5.0)
    behind = int((cnt_proc.stdout or "0").strip()) if cnt_proc.returncode == 0 else len(commits)
    return max(behind, len(commits)), commits


_RE_GIT_SHA = re.compile(r"([0-9a-f]{40})\s+refs/heads/([^\s\x00]+)")


def _probe_remote_sha_smart_http(
    git_bin: str,
    root: str,
    branch: str,
    *,
    timeout: float = 8.0,
) -> str | None:
    """
    通过 Git Smart HTTP 协议直连探测远端分支最新 SHA（~0.8-1.5s）。
    绕开 Windows 上 git-remote-https 进程收尾偶发卡顿 ~9s 的问题；
    非 HTTP(S) 仓库或任意异常均静默返回 None，无缝回退到 git ls-remote。
    """
    url_proc = _run_git(git_bin, root, ["remote", "get-url", "origin"], timeout=3.0)
    if url_proc.returncode != 0:
        return None
    remote_url = (url_proc.stdout or "").strip()
    parsed = urlparse(remote_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None

    headers: dict[str, str] = {"User-Agent": "git/2.45.0"}

    # 读取本机 Git Credential Manager 已缓存的凭据（零弹窗）
    cred_req = f"protocol={parsed.scheme}\nhost={parsed.netloc}\n"
    if parsed.path and parsed.path != "/":
        cred_req += f"path={parsed.path.lstrip('/')}\n"
    cred_req += "\n"
    cred_proc = _run_git(git_bin, root, ["credential", "fill"], timeout=4.0, input_text=cred_req)
    if cred_proc.returncode == 0 and cred_proc.stdout:
        creds: dict[str, str] = {}
        for ln in cred_proc.stdout.splitlines():
            if "=" in ln:
                k, v = ln.split("=", 1)
                creds[k.strip()] = v.strip()
        user = creds.get("username", "")
        pw = creds.get("password", "")
        if user or pw:
            token = base64.b64encode(f"{user}:{pw}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {token}"

    info_url = f"{remote_url.rstrip('/')}/info/refs?service=git-upload-pack"
    req = urllib.request.Request(info_url, headers=headers, method="GET")
    from .plugin_sdk import resolve_plugin_proxy_settings

    proxy_url, use_system_proxy = resolve_plugin_proxy_settings(None, project_root=root)
    req_timeout = min(max(3.0, timeout), 8.0)
    try:
        if proxy_url:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
            )
            resp_ctx = opener.open(req, timeout=req_timeout)
        elif not use_system_proxy:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            resp_ctx = opener.open(req, timeout=req_timeout)
        else:
            resp_ctx = urllib.request.urlopen(req, timeout=req_timeout)
        with resp_ctx as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            raw = resp.read(262144).decode("utf-8", errors="replace")
    except Exception:
        return None

    for m in _RE_GIT_SHA.finditer(raw):
        if m.group(2) == branch:
            return m.group(1).lower()
    return None


def check_for_updates_sync(project_root: str, *, timeout: float = 10.0) -> dict[str, Any]:
    """
    极速检查远端更新（供线程池调用）：
    1. 优先通过 Git Smart HTTP 直连探测远端分支最新 SHA（~1s，绕开 git-remote-https 收尾卡顿）；
       非 HTTPS 仓库或异常时自动回退 git ls-remote。
    2. 通过纯本地 git merge-base --is-ancestor 跳过“本地领先远端”的误判，绝不白跑耗时的 git fetch。
    3. 发现远端有新版本时：若本地已有对象则直接读出提交摘要；若尚未拉取则立即返回 has_update=True
       并标记 _needs_bg_fetch=True，由后台静默 fetch 补齐提交日志与预热对象，彻底消除检查更新卡顿。
    """
    root = os.path.abspath(project_root)
    now_ts = int(time.time())
    info = get_local_repo_info(root, check_dirty=False)
    base: dict[str, Any] = {
        **info,
        "has_update": False,
        "behind_count": 0,
        "remote_commit": info.get("local_commit", ""),
        "latest_subject": "",
        "commits": [],
        "checked_at": now_ts,
        "error": "",
    }
    if not info["is_git_repo"] or not info["git_available"]:
        return base

    git_bin = find_git_executable()
    if not git_bin:
        return base

    branch = info["branch"] or "main"
    local_full = info.get("local_full_commit") or ""
    try:
        # 快速路径：优先 Smart HTTP 直连获取远端最新 SHA，失败再回退 git ls-remote
        remote_full = _probe_remote_sha_smart_http(git_bin, root, branch, timeout=timeout) or ""
        if not remote_full:
            ls_proc = _run_git(
                git_bin,
                root,
                ["ls-remote", "origin", f"refs/heads/{branch}"],
                timeout=max(timeout, 18.0),
            )
            if ls_proc.returncode != 0:
                err = (ls_proc.stderr or ls_proc.stdout or "").strip()
                base["error"] = err[:240] if err else "无法连接远程仓库"
                return base

            for ln in (ls_proc.stdout or "").splitlines():
                parts = ln.strip().split()
                if parts:
                    remote_full = parts[0].strip()
                    break

        if not remote_full:
            return base

        base["remote_commit"] = remote_full[:7]
        if local_full and remote_full == local_full:
            return base

        # 纯本地检查：若远端提交已是当前 HEAD 的祖先（例如开发机有未推送提交），则无需更新
        anc_proc = _run_git(
            git_bin,
            root,
            ["merge-base", "--is-ancestor", remote_full, "HEAD"],
            timeout=3.0,
        )
        if anc_proc.returncode == 0:
            return base

        # 若本地对象库已有该远端提交（例如后台已预热过），直接毫秒级读出提交日志
        has_obj = _run_git(git_bin, root, ["cat-file", "-e", f"{remote_full}^{{commit}}"], timeout=3.0)
        if has_obj.returncode == 0:
            behind, commits = _read_commit_diff_local(git_bin, root, remote_full)
            if behind > 0:
                base["behind_count"] = behind
                base["has_update"] = True
                base["commits"] = commits
                if commits:
                    base["remote_commit"] = commits[0]["hash"]
                    base["latest_subject"] = commits[0]["subject"]
            return base

        # 远端确有新提交且本地尚未拉取对象：立刻返回可更新状态，不阻塞等待 10s+ 的 git fetch
        base["has_update"] = True
        base["behind_count"] = 1
        base["latest_subject"] = f"发现远端新版本 ({remote_full[:7]})"
        base["_needs_bg_fetch"] = True
        return base
    except subprocess.TimeoutExpired:
        base["error"] = "检查更新超时（网络较慢或离线）"
        return base
    except Exception as ex:
        base["error"] = str(ex)[:200]
        return base


def _bg_fetch_and_enrich_sync(project_root: str, branch: str) -> dict[str, Any] | None:
    """后台静默执行 git fetch 预热对象并补齐详细提交列表与落后提交数。"""
    root = os.path.abspath(project_root)
    git_bin = find_git_executable()
    if not git_bin:
        return None
    fetch_proc = _run_git(
        git_bin,
        root,
        ["fetch", "--quiet", "--no-tags", "origin", branch],
        timeout=30.0,
    )
    if fetch_proc.returncode != 0:
        return None
    remote_ref = f"origin/{branch}"
    behind, commits = _read_commit_diff_local(git_bin, root, remote_ref)
    if behind <= 0:
        return None
    return {
        "has_update": True,
        "behind_count": behind,
        "commits": commits,
        "remote_commit": commits[0]["hash"] if commits else "",
        "latest_subject": commits[0]["subject"] if commits else "",
    }


def launch_apply_update_helper(project_root: str, *, wait_pid: int) -> dict[str, Any]:
    """
    以独立进程拉起 tools/apply_update.py。
    由该脚本等待当前程序退出、强制同步远端代码 + 前端构建 + 数据迁移并自动重启（不触碰个人数据与配置）。
    """
    root = os.path.abspath(project_root)
    info = get_local_repo_info(root, check_dirty=False)
    if not info["is_git_repo"]:
        return {"ok": False, "error": "当前目录不是 Git 仓库，无法执行一键更新。"}
    if not info["git_available"]:
        return {"ok": False, "error": "未找到 Git 可执行文件，请先安装 Git for Windows。"}

    script_path = os.path.join(root, "tools", "apply_update.py")
    if not os.path.isfile(script_path):
        return {"ok": False, "error": f"缺少更新交接脚本: {script_path}"}

    # 优先使用 python.exe 展示独立的简洁更新进度控制台，便于观察构建与数据迁移进度
    py_exe = sys.executable
    if py_exe.lower().endswith("pythonw.exe"):
        cand = py_exe[:-5] + ".exe"
        if os.path.isfile(cand):
            py_exe = cand

    cmd = [
        py_exe,
        script_path,
        "--root",
        root,
        "--wait-pid",
        str(int(wait_pid)),
        "--branch",
        info["branch"] or "main",
    ]
    creationflags = 0
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )

    subprocess.Popen(
        cmd,
        cwd=root,
        creationflags=creationflags,
        close_fds=True,
    )
    return {"ok": True, "branch": info["branch"] or "main"}


class AppUpdater:
    """线程/协程安全的应用更新状态管理器。"""

    def __init__(self, project_root: str):
        self.project_root = os.path.abspath(project_root)
        self._lock = threading.RLock()
        self._checking = False
        self._bg_fetching = False
        self._repo_info_loading = False
        is_git_repo = os.path.exists(os.path.join(self.project_root, ".git"))
        self._repo_info_loaded = not is_git_repo
        self._status: dict[str, Any] = {
            "is_git_repo": is_git_repo,
            "git_available": is_git_repo,
            "branch": "",
            "local_full_commit": "",
            "local_commit": "",
            "local_subject": "",
            "dirty": False,
            "dirty_files": [],
            "has_update": False,
            "behind_count": 0,
            "remote_commit": "",
            "latest_subject": "",
            "commits": [],
            "checked_at": 0,
            "checking": False,
            "error": "",
        }
        if is_git_repo:
            self._spawn_repo_info_loader()

    def _spawn_repo_info_loader(self) -> None:
        with self._lock:
            if self._repo_info_loaded or self._repo_info_loading:
                return
            self._repo_info_loading = True

        def _worker() -> None:
            try:
                info = get_local_repo_info(self.project_root, check_dirty=True)
                with self._lock:
                    if not self._status.get("checked_at"):
                        self._status = {**self._status, **info}
                    else:
                        self._status = {
                            **self._status,
                            "dirty": bool(info.get("dirty", False)),
                            "dirty_files": list(info.get("dirty_files") or []),
                        }
                    self._repo_info_loaded = True
            except Exception:
                pass
            finally:
                with self._lock:
                    self._repo_info_loading = False

        threading.Thread(
            target=_worker,
            name="PhanesDB-UpdateRepoInfo",
            daemon=True,
        ).start()

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {**self._status, "checking": self._checking}

    def _spawn_bg_fetch(self, branch: str, on_enriched: Any = None) -> None:
        with self._lock:
            if self._bg_fetching:
                return
            self._bg_fetching = True

        def _worker() -> None:
            try:
                patch = _bg_fetch_and_enrich_sync(self.project_root, branch)
                if patch:
                    with self._lock:
                        self._status = {**self._status, **patch}
                        snapshot = {**self._status, "checking": self._checking}
                    if callable(on_enriched):
                        try:
                            on_enriched(snapshot)
                        except Exception:
                            pass
            finally:
                with self._lock:
                    self._bg_fetching = False

        threading.Thread(target=_worker, name="PhanesDB-UpdateBgFetch", daemon=True).start()

    async def check_async(self, *, timeout: float = 10.0, on_enriched: Any = None) -> dict[str, Any]:
        with self._lock:
            if self._checking:
                return self.get_status()
            self._checking = True
        try:
            res = await asyncio.to_thread(check_for_updates_sync, self.project_root, timeout=timeout)
            needs_bg_fetch = bool(res.pop("_needs_bg_fetch", False))
            with self._lock:
                self._status = res
                self._repo_info_loaded = True
                snapshot = {**self._status, "checking": False}
            if needs_bg_fetch:
                self._spawn_bg_fetch(str(res.get("branch") or "main"), on_enriched=on_enriched)
            return snapshot
        finally:
            with self._lock:
                self._checking = False
