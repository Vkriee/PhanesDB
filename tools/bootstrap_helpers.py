"""
PhanesDB 启动构建辅助工具 (tools/bootstrap_helpers.py)。

仅使用 Python 标准库：提供启动构建日志读写、构建必要性探测、友好错误提示映射
与 GUI 回退命令行解释器定位/错误弹窗辅助，供 tools/bootstrap.py 复用。
"""

from __future__ import annotations

import os
import shutil
import sys
from typing import Mapping
import urllib.request

BOOTSTRAP_LOG_REL = os.path.join("data", "last_bootstrap.log")
OFFICIAL_PYPI_INDEX = "https://pypi.org/simple"
CN_MIRROR_INDEXES: tuple[tuple[str, str], ...] = (
  ("清华大学镜像", "https://pypi.tuna.tsinghua.edu.cn/simple"),
  ("阿里云镜像", "https://mirrors.aliyun.com/pypi/simple/"),
)
_ACTIVE_PROXY_ENV_KEYS: tuple[str, ...] = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
  "all_proxy")


def reset_log_file(log_file: str) -> None:
  try:
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
    with open(log_file, "w", encoding="utf-8"):
      pass
  except OSError:
    pass


def append_file_log(log_file: str | None, line: str) -> None:
  if not log_file:
    return
  try:
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
    with open(log_file, "a", encoding="utf-8") as f:
      f.write(line + "\n")
  except OSError:
    pass


def needs_frontend_build(project_root: str, *, force_build: bool = False) -> tuple[bool, str]:
  ui_dir = os.path.join(os.path.abspath(project_root), "ui")
  if not os.path.isdir(ui_dir):
    return False, "无前端目录"
  if force_build or not os.path.isfile(os.path.join(ui_dir, "dist", "index.html")):
    return True, ""
  return False, "无需更新"


def needs_host_build(project_root: str, *, force_host: bool = False) -> tuple[bool, str]:
  if force_host:
    return True, ""
  root = os.path.abspath(project_root)
  host_dir = os.path.join(root, "host")
  exe_path = os.path.join(host_dir, "PhanesDBHost.exe")
  if not os.path.isfile(exe_path):
    return True, ""
  try:
    exe_mtime = os.path.getmtime(exe_path)
  except OSError:
    return True, ""
  deps = (
    os.path.join(host_dir, "PhanesDBHost.cs"),
    os.path.join(host_dir, "ThemeDefaults.cs"),
    os.path.join(host_dir, "phanesdb.ico"),
    os.path.join(host_dir, "phanesdb.svg"),
    os.path.join(host_dir, "build_icon.py"),
    os.path.join(root, "ui", "src", "theme", "presets", "dark.json"),
    os.path.join(root, "ui", "src", "theme", "tokenRegistry.ts"),
    os.path.join(root, "tools", "gen_host_theme_defaults.py"),
  )
  for dep in deps:
    if os.path.isfile(dep):
      try:
        if os.path.getmtime(dep) > exe_mtime:
          return True, ""
      except OSError:
        return True, ""
  return False, "无需更新"


def friendly_error_hint(raw_error: str) -> str:
  text = " ".join(str(raw_error or "").strip().split())
  low = text.lower()
  if "未检测到 node.js" in low or "node.js / npm" in low:
    return "未检测到 Node.js / npm，请安装 Node.js LTS 后重试。"
  if "csc.exe" in low or "c# 编译器" in low:
    return "未找到 C# 编译器 (csc.exe)，无法编译桌面外壳，请查看详细日志。"
  if any(k in low for k in ("timed out", "timeout", "proxy", "connection", "network", "ssl")):
    return "网络连接异常或超时，请检查网络或代理设置后重试。"
  if "npm " in low:
    return "前端界面依赖或构建失败，请展开日志查看原因后重试。"
  if "pip" in low or "requirements" in low:
    return "Python 依赖安装失败，请展开日志查看原因并检查网络后重试。"
  if "虚拟环境创建失败" in text or "-m venv" in low:
    return "虚拟环境创建失败，请检查 Python 安装与目录权限后重试。"
  if not text:
    return "环境构建过程中遇到未知错误，请查看详细日志。"
  return text if len(text) <= 120 else text[:119].rstrip() + "…"


def show_error_box(message: str) -> None:
  if os.name == "nt":
    try:
      import ctypes

      ctypes.windll.user32.MessageBoxW(None, message, "PhanesDB 初始化失败", 0x10)
      return
    except Exception:
      pass
  print(message, file=sys.stderr)


def has_active_proxy_env(env: Mapping[str, str] | None) -> bool:
  if not env:
    return False
  return any(str(env.get(k) or "").strip() for k in _ACTIVE_PROXY_ENV_KEYS)


def build_fallback_proxy_env() -> dict[str, str]:
  """当无法导入 core.proxy_env 时，仅用标准库探测环境变量与 Windows 注册表系统代理。"""
  env: dict[str, str] = dict(os.environ)
  try:
    proxies = {str(k).lower(): str(v).strip() for k, v in (urllib.request.getproxies() or {}).items() if str(v).strip()}
  except Exception:
    proxies = {}
  if not any(k in proxies for k in ("http", "https", "all", "socks")) and hasattr(urllib.request, "getproxies_registry"):
    try:
      reg = {str(k).lower(): str(v).strip() for k, v in (urllib.request.getproxies_registry() or {}).items() if str(v).strip()}
      proxies = {**reg, **proxies}
    except Exception:
      pass
  http_p = proxies.get("http") or proxies.get("all") or ""
  https_p = proxies.get("https") or http_p
  if http_p and "://" not in http_p:
    http_p = f"http://{http_p}"
  if https_p and "://" not in https_p:
    https_p = f"http://{https_p}"
  if http_p:
    env["HTTP_PROXY"] = http_p
    env["http_proxy"] = http_p
  if https_p:
    env["HTTPS_PROXY"] = https_p
    env["https_proxy"] = https_p
  return env


def resolve_pip_index_candidates(env: Mapping[str, str] | None) -> list[tuple[str, str | None]]:
  """返回 (源说明, index_url) 有序候选列表：有代理走代理官方源，无代理依次走清华→阿里→官方源。"""
  if env is None:
    return [("默认源", None), ("官方 PyPI", OFFICIAL_PYPI_INDEX)]
  if has_active_proxy_env(env):
    return [("官方 PyPI（代理）", OFFICIAL_PYPI_INDEX), *CN_MIRROR_INDEXES]
  return [*CN_MIRROR_INDEXES, ("官方 PyPI", OFFICIAL_PYPI_INDEX)]


def resolve_console_python(executable: str | None = None) -> str | None:
  py_exe = sys.executable if executable is None else executable
  if not py_exe.lower().endswith("pythonw.exe"):
    return py_exe
  cand = py_exe[:-5] + ".exe"
  if os.path.isfile(cand):
    return cand
  found = shutil.which("python.exe")
  if found and os.path.isfile(found) and "\\windowsapps\\" not in found.lower():
    return found
  return None
