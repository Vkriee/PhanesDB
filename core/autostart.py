"""
Windows 当前用户开机自启动注册表管理工具 (core/autostart.py)。

使用 HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run 写入 PhanesDB 启动项，
并同步维护 Windows 10/11 的 Explorer\\StartupApproved\\Run 放行状态：
无需管理员权限、不弹出 UAC 提示，并在启动命令中附带 --autostart 标志。
"""

from __future__ import annotations

import os
import shlex
import sys
from typing import Any

try:
    import winreg
except ImportError:  # 非 Windows 环境兼容
    winreg = None  # type: ignore[assignment]

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_APPROVED_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
RUN_VALUE_NAME = "PhanesDB"
_STARTUP_APPROVED_ENABLED_BYTES = b"\x02" + b"\x00" * 11


def _same_path(a: str, b: str) -> bool:
    try:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))
    except OSError:
        return False


def _split_windows_command(command: str) -> list[str]:
    text = str(command or "").strip()
    if not text:
        return []
    try:
        raw_tokens = shlex.split(text, posix=False)
    except ValueError:
        return []
    tokens: list[str] = []
    for tok in raw_tokens:
        if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"':
            tokens.append(tok[1:-1])
        else:
            tokens.append(tok)
    return tokens


def _is_command_valid_for_project(command: str, project_root: str | None = None) -> bool:
    """核验注册表命令行指向当前项目真实存在的可执行入口且携带 --autostart。"""
    tokens = _split_windows_command(command)
    if not tokens:
        return False
    arg_flags = [t.lower() for t in tokens[1:]]
    if "--autostart" not in arg_flags:
        return False

    root = os.path.abspath(project_root or PROJECT_ROOT)
    exe = tokens[0]
    expected_launcher = os.path.join(root, "PhanesDB.exe")
    if _same_path(exe, expected_launcher) and os.path.isfile(expected_launcher):
        return True

    expected_host = os.path.join(root, "app_host.py")
    if (
        len(tokens) >= 2
        and os.path.isfile(exe)
        and _same_path(tokens[1], expected_host)
        and os.path.isfile(expected_host)
    ):
        return True

    return False


def _is_startup_approved_enabled() -> bool:
    """检查 Windows 10/11 任务管理器 StartupApproved\\Run 是否放行 PhanesDB（未记录视为默认启用）。"""
    if winreg is None or os.name != "nt":
        return False
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, STARTUP_APPROVED_REG_PATH, 0, winreg.KEY_READ
        ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_VALUE_NAME)
        if isinstance(val, (bytes, bytearray)) and len(val) >= 1:
            # Windows 规范：首字节偶数 (0x02/0x06) 表示启用，奇数 (0x03/0x07) 表示已被禁用
            return (val[0] & 1) == 0
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return True


def _set_startup_approved_enabled(enabled: bool) -> None:
    """同步 Windows 10/11 StartupApproved\\Run：启用时写入放行字节，关闭时清理残留键值。"""
    if winreg is None or os.name != "nt":
        return
    if enabled:
        try:
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER, STARTUP_APPROVED_REG_PATH, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.SetValueEx(
                    key, RUN_VALUE_NAME, 0, winreg.REG_BINARY, _STARTUP_APPROVED_ENABLED_BYTES
                )
        except OSError:
            pass
        return

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, STARTUP_APPROVED_REG_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.DeleteValue(key, RUN_VALUE_NAME)
    except (FileNotFoundError, OSError):
        pass


def get_autostart_command(project_root: str | None = None) -> str:
    """生成开机自启动命令：优先使用根目录 PhanesDB.exe，否则回退至 .venv/当前 pythonw.exe。"""
    root = os.path.abspath(project_root or PROJECT_ROOT)
    launcher_exe = os.path.join(root, "PhanesDB.exe")
    if os.path.isfile(launcher_exe):
        return f'"{launcher_exe}" --autostart'

    venv_pyw = os.path.join(root, ".venv", "Scripts", "pythonw.exe")
    if os.path.isfile(venv_pyw):
        pyw = venv_pyw
    else:
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        pyw = os.path.join(exe_dir, "pythonw.exe")
        if not os.path.isfile(pyw):
            pyw = sys.executable
    host_script = os.path.join(root, "app_host.py")
    return f'"{pyw}" "{host_script}" --autostart'


def is_autostart_enabled(project_root: str | None = None) -> bool:
    """检查当前用户 HKCU Run 与 StartupApproved 状态是否均已有效启用当前目录的 PhanesDB 自启动。"""
    if winreg is None or os.name != "nt":
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_VALUE_NAME)
    except (FileNotFoundError, OSError):
        return False

    if not _is_command_valid_for_project(str(val or ""), project_root=project_root):
        return False
    return _is_startup_approved_enabled()


def set_autostart_enabled(enabled: bool, project_root: str | None = None) -> bool:
    """开启或关闭 Windows 当前用户开机自启动，写入后读回校验并返回实际生效状态。"""
    if winreg is None or os.name != "nt":
        return False
    if enabled:
        cmd = get_autostart_command(project_root=project_root)
        try:
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.SetValueEx(key, RUN_VALUE_NAME, 0, winreg.REG_SZ, cmd)
        except OSError:
            return False
        _set_startup_approved_enabled(True)
        return is_autostart_enabled(project_root=project_root)

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, RUN_VALUE_NAME)
    except (FileNotFoundError, OSError):
        pass
    _set_startup_approved_enabled(False)
    return is_autostart_enabled(project_root=project_root)


def reconcile_autostart_setting(
    settings: dict[str, Any],
    project_root: str | None = None,
) -> dict[str, Any]:
    """将 Windows 注册表真实自启状态对账同步到设置对象的 preferences.auto_start。"""
    if winreg is None or os.name != "nt" or not isinstance(settings, dict):
        return settings
    prefs = settings.get("preferences")
    if isinstance(prefs, dict):
        prefs["auto_start"] = is_autostart_enabled(project_root=project_root)
    return settings
