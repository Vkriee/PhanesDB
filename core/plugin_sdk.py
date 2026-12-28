"""
PhanesDB 爬虫插件公共 SDK (core/plugin_sdk.py)。

提供独立子进程插件共用的基础能力：
- UTF-8 stdio 配置与线程安全 `@@EVENT@@` JSON 事件上报
- `core.creeper.logger` 结构化彩色日志接管 (支持 SAVE / MOVE / PACE / WARN / ERROR / INFO)
- `stdin` 控制指令监听 (`STOP`)
- Windows 安全文件名清洗与原子硬链接/复制复用
"""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import threading
import time
from typing import Any, Callable
import uuid

from .creeper import logger, settings as creeper_settings
from .creeper._log import _LEVEL_TO_NAME, logLevel

EVENT_PREFIX = "@@EVENT@@"
DEFAULT_LIBRARY_ROOT_NAME = "PhanesDBDB"
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_STDOUT_LOCK = threading.Lock()
_ORIG_STDOUT: io.TextIOBase = sys.stdout

_INVALID_WIN_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_WIN_RESERVED_NAMES = frozenset(
    {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def configure_utf8_stdio() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def emit_event(event_type: str, data: dict[str, Any]) -> None:
    line = EVENT_PREFIX + json.dumps({"type": event_type, "data": data}, ensure_ascii=False) + "\n"
    with _STDOUT_LOCK:
        try:
            _ORIG_STDOUT.write(line)
            _ORIG_STDOUT.flush()
        except Exception:
            pass


def install_structured_logger(extra_timings: dict[str, str] | None = None) -> None:
    """接管 creeper.logger，将其转换为前端工作台彩色日志流。"""
    timing_map: dict[str, str] = {
        "save": "SAVE",
        "move": "MOVE",
        "pacing": "PACE",
        "rate_limit": "PACE",
        "schedule": "PACE",
    }
    if extra_timings:
        timing_map.update(extra_timings)

    def _custom_log(log_level: int, component: str, timing: str, message: Any) -> None:
        if logLevel(creeper_settings.log_level) > log_level:
            return
        raw_lvl = _LEVEL_TO_NAME.get(log_level, "INFO")
        if timing in timing_map:
            badge = timing_map[timing]
        elif raw_lvl == "WARNING":
            badge = "WARN"
        elif raw_lvl in ("ERROR", "FATAL"):
            badge = "ERROR"
        else:
            badge = "INFO"

        now_str = datetime.now().strftime("%H:%M:%S")
        emit_event(
            "log",
            {
                "time": now_str,
                "level": badge,
                "component": str(component),
                "timing": str(timing),
                "message": f"{component} -> {message}",
            },
        )

    logger._log = staticmethod(_custom_log)


def sanitize_filename(
    name: str,
    fallback: str = "unknown",
    replacement: str = "nya",
    max_len: int = 100,
) -> str:
    """清洗 Windows 路径非法字符、尾部空格/点以及保留设备名。"""
    cleaned = _INVALID_WIN_CHARS.sub(replacement, str(name or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    if not cleaned or cleaned.upper() in _WIN_RESERVED_NAMES:
        return fallback
    return cleaned


def start_stdin_control_loop(
    loop: asyncio.AbstractEventLoop,
    stop_event: asyncio.Event,
    active_task_holder: dict[str, asyncio.Task | None],
    *,
    command_handler: Callable[[str], None] | None = None,
) -> threading.Thread:
    """后台监听父进程 stdin 下发的 STOP 与自定义单行控制指令。"""

    def _stdin_loop() -> None:
        try:
            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                if line.upper() == "STOP":
                    def _do_stop() -> None:
                        stop_event.set()
                        t = active_task_holder.get("task")
                        if t is not None and not t.done():
                            t.cancel()

                    loop.call_soon_threadsafe(_do_stop)
                    break
                if command_handler is not None:
                    loop.call_soon_threadsafe(command_handler, line)
        except Exception:
            pass

    th = threading.Thread(target=_stdin_loop, daemon=True, name="plugin-stdin")
    th.start()
    return th


def atomic_link_or_copy(
    source: str,
    destination: str,
    *,
    overwrite: bool = False,
) -> None:
    """同盘优先硬链接，跨盘回退原子 .part 复制 + os.replace。"""
    if not os.path.isfile(source) or os.path.getsize(source) == 0:
        raise FileNotFoundError(f"源文件不存在或为空: {source}")
    parent = os.path.dirname(destination)
    if parent:
        os.makedirs(parent, exist_ok=True)
    if os.path.normcase(os.path.abspath(source)) == os.path.normcase(os.path.abspath(destination)):
        return

    dest_exists = os.path.exists(destination)
    if dest_exists:
        try:
            if os.path.samefile(source, destination):
                return
        except OSError:
            pass
        if not overwrite:
            try:
                if os.path.isfile(destination) and os.path.getsize(destination) > 0:
                    return
            except OSError:
                pass

    tmp_link = f"{destination}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.link.tmp"
    try:
        if not dest_exists:
            os.link(source, destination)
            return
        os.link(source, tmp_link)
        os.replace(tmp_link, destination)
        return
    except OSError as exc:
        try:
            if os.path.exists(tmp_link):
                os.remove(tmp_link)
        except OSError:
            pass
        if not dest_exists and isinstance(exc, FileExistsError):
            try:
                if os.path.samefile(source, destination):
                    return
                if not overwrite and os.path.isfile(destination) and os.path.getsize(destination) > 0:
                    return
            except OSError:
                pass

    tmp_dest = f"{destination}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.part"
    try:
        shutil.copyfile(source, tmp_dest)
        os.replace(tmp_dest, destination)
    except BaseException:
        try:
            if os.path.exists(tmp_dest):
                os.remove(tmp_dest)
        except OSError:
            pass
        raise


def _is_skippable_tree_file(filename: str, *, skip_temp: bool) -> bool:
    """判断目录硬链接复制时应跳过的隐藏、系统或下载临时文件。"""
    low = filename.lower()
    if filename.startswith(".") or low in ("thumbs.db", "desktop.ini"):
        return True
    if skip_temp and (
        low.endswith((".part", ".tmp", ".downloading"))
        or ".part." in low
        or ".tmp." in low
    ):
        return True
    return False


def atomic_link_or_copy_tree(
    src_dir: str,
    dst_dir: str,
    *,
    skip_temp: bool = True,
) -> dict[str, int]:
    """逐层惰性建目录 + 叶子文件原子硬链接/复制，严禁使用 Junction/Symlink。"""
    if not os.path.isdir(src_dir):
        raise FileNotFoundError(f"源目录不存在: {src_dir}")
    src_abs = os.path.normcase(os.path.abspath(src_dir))
    dst_abs = os.path.normcase(os.path.abspath(dst_dir))
    if src_abs == dst_abs:
        return {"linked_or_copied": 0, "skipped": 0, "dirs_created": 0}
    if os.path.splitdrive(src_abs)[0] == os.path.splitdrive(dst_abs)[0]:
        if os.path.commonpath([src_abs, dst_abs]) == src_abs:
            raise ValueError(f"目标目录不能嵌套在源目录内: {src_dir} -> {dst_dir}")

    linked_or_copied = 0
    skipped = 0
    dirs_created = 0

    for root, dirs, files in os.walk(src_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        valid_files: list[str] = []
        for fname in files:
            if _is_skippable_tree_file(fname, skip_temp=skip_temp):
                continue
            src_fp = os.path.join(root, fname)
            try:
                if not os.path.isfile(src_fp) or os.path.getsize(src_fp) == 0:
                    continue
            except OSError:
                continue
            valid_files.append(fname)

        if not valid_files:
            continue

        rel = os.path.relpath(root, src_dir)
        target_root = dst_dir if rel == "." else os.path.join(dst_dir, rel)
        if not os.path.isdir(target_root):
            os.makedirs(target_root, exist_ok=True)
            dirs_created += 1

        for fname in valid_files:
            src_fp = os.path.join(root, fname)
            dst_fp = os.path.join(target_root, fname)
            if os.path.exists(dst_fp):
                try:
                    if os.path.samefile(src_fp, dst_fp):
                        skipped += 1
                        continue
                except OSError:
                    pass
                try:
                    if os.path.isfile(dst_fp) and os.path.getsize(dst_fp) > 0:
                        skipped += 1
                        continue
                except OSError:
                    pass
            atomic_link_or_copy(src_fp, dst_fp)
            linked_or_copied += 1

    return {
        "linked_or_copied": linked_or_copied,
        "skipped": skipped,
        "dirs_created": dirs_created,
    }


def atomic_promote_file(source: str, destination: str) -> None:
    """同盘 O(1) 原子晋升文件；跨盘回退 .part 复制 + os.replace 成功后删除源文件。"""
    if not os.path.isfile(source):
        raise FileNotFoundError(f"源文件不存在: {source}")
    if os.path.normcase(os.path.abspath(source)) == os.path.normcase(os.path.abspath(destination)):
        return
    parent = os.path.dirname(destination)
    if parent:
        os.makedirs(parent, exist_ok=True)

    try:
        os.replace(source, destination)
        return
    except OSError:
        pass

    tmp_dest = f"{destination}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.part"
    try:
        shutil.copy2(source, tmp_dest)
        os.replace(tmp_dest, destination)
    except BaseException:
        try:
            if os.path.exists(tmp_dest):
                os.remove(tmp_dest)
        except OSError:
            pass
        raise

    try:
        os.remove(source)
    except OSError:
        pass


def _deep_merge_cfg(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_cfg(out[k], v)
        else:
            out[k] = v
    return out


DEFAULT_PLUGINS_GLOBAL: dict[str, Any] = {
    "hidden_plugins": [],
    "paths": {"library_root": ""},
    "chrome": {
        "chrome_debug_addr": "127.0.0.1:9222",
        "chrome_profile": "",
        "stub_browser_images": True,
        "block_browser_videos": True,
    },
    "network": {
        "concurrency_per_host": 6,
        "connect_timeout": 10.0,
        "read_timeout": 30.0,
        "retry_times": 3,
        "use_system_proxy": True,
        "proxy": None,
    },
    "llm": {
        "api_base": "https://api.openai.com/v1",
        "api_key": "",
        "model": "gpt-4o-mini",
        "timeout_sec": 45,
        "reasoning_effort": "low",
        "use_system_proxy": True,
        "proxy": None,
    },
}


def normalize_optional_bool(raw: Any) -> bool | None:
    """将可选布尔配置归一为 True / False / None（None 表示继承全局）。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
        return None
    if isinstance(raw, (int, float)):
        return bool(raw)
    return None


def normalize_bool(raw: Any, default: bool = True) -> bool:
    """将布尔配置归一为严格 bool，脏值或 None 回退 default。"""
    parsed = normalize_optional_bool(raw)
    return default if parsed is None else parsed


def resolve_plugin_proxy_settings(
    cfg: dict[str, Any] | None = None,
    global_cfg: dict[str, Any] | None = None,
    *,
    project_root: str | None = None,
) -> tuple[str | None, bool]:
    """解析插件最终生效的 `(proxy, use_system_proxy)`，兼容 `downloader.*` 与 `network.*` 分组。"""
    g = global_cfg if isinstance(global_cfg, dict) else load_plugins_global_config(project_root)
    g_net = g.get("network") if isinstance(g.get("network"), dict) else {}

    sec: dict[str, Any] = {}
    if isinstance(cfg, dict):
        if isinstance(cfg.get("downloader"), dict):
            sec = cfg["downloader"]
        elif isinstance(cfg.get("network"), dict):
            sec = cfg["network"]

    raw_proxy = sec.get("proxy")
    if raw_proxy is None or not str(raw_proxy).strip():
        raw_proxy = g_net.get("proxy")
    proxy = str(raw_proxy).strip() if (raw_proxy is not None and str(raw_proxy).strip()) else None

    plugin_use_sys = normalize_optional_bool(sec.get("use_system_proxy"))
    if plugin_use_sys is None:
        use_system_proxy = normalize_bool(g_net.get("use_system_proxy"), True)
    else:
        use_system_proxy = plugin_use_sys

    return proxy, use_system_proxy


def resolve_llm_proxy_settings(
    llm_cfg: dict[str, Any] | None = None,
    global_cfg: dict[str, Any] | None = None,
    *,
    project_root: str | None = None,
) -> tuple[str | None, bool]:
    """解析 LLM 独立代理配置 `(proxy, use_system_proxy)`，回退至 `plugins_global.llm`。"""
    g = global_cfg if isinstance(global_cfg, dict) else load_plugins_global_config(project_root)
    g_llm = g.get("llm") if isinstance(g.get("llm"), dict) else {}
    sec = llm_cfg if isinstance(llm_cfg, dict) else {}

    raw_proxy = sec.get("proxy")
    if raw_proxy is None or not str(raw_proxy).strip():
        raw_proxy = g_llm.get("proxy")
    proxy = str(raw_proxy).strip() if (raw_proxy is not None and str(raw_proxy).strip()) else None

    override_use_sys = normalize_optional_bool(sec.get("use_system_proxy"))
    if override_use_sys is None:
        use_system_proxy = normalize_bool(g_llm.get("use_system_proxy"), True)
    else:
        use_system_proxy = override_use_sys

    return proxy, use_system_proxy


def build_httpx_proxy_kwargs(
    proxy: str | None = None,
    use_system_proxy: bool = True,
    *,
    is_loopback: bool = False,
) -> dict[str, Any]:
    """构造 `httpx.AsyncClient` / `httpx.Client` 代理参数（回环强制直连，显式代理优先于系统代理）。"""
    if is_loopback:
        return {"trust_env": False}
    clean_proxy = str(proxy or "").strip()
    if clean_proxy:
        return {"proxy": clean_proxy, "trust_env": False}
    return {"trust_env": bool(use_system_proxy)}


def load_plugins_global_config(project_root: str | None = None) -> dict[str, Any]:
    """读取插件全局默认配置（优先 data/app_settings.json 的 plugins_global，缺失时回退默认模板，不写盘）。"""
    proj = os.path.abspath(project_root) if project_root else _PROJECT_ROOT
    base = _deep_merge_cfg({}, DEFAULT_PLUGINS_GLOBAL)
    default_settings_path = os.path.join(proj, "core", "default_app_settings.json")
    if os.path.isfile(default_settings_path):
        try:
            with open(default_settings_path, "r", encoding="utf-8") as f:
                raw_def = json.load(f)
            if isinstance(raw_def, dict) and isinstance(raw_def.get("plugins_global"), dict):
                base = _deep_merge_cfg(base, raw_def["plugins_global"])
        except Exception:
            pass

    app_settings_path = os.path.join(proj, "data", "app_settings.json")
    if os.path.isfile(app_settings_path):
        try:
            with open(app_settings_path, "r", encoding="utf-8") as f:
                raw_app = json.load(f)
            if isinstance(raw_app, dict) and isinstance(raw_app.get("plugins_global"), dict):
                base = _deep_merge_cfg(base, raw_app["plugins_global"])
        except Exception:
            pass
    return base


def apply_global_plugin_fallback(
    cfg: dict[str, Any],
    global_cfg: dict[str, Any] | None = None,
    *,
    project_root: str | None = None,
) -> dict[str, Any]:
    """将插件配置中留空（\"\" / None）的可继承项回退至全局插件配置（方案 A：单插件显式配置优先）。"""
    if not isinstance(cfg, dict):
        return cfg
    g = global_cfg if isinstance(global_cfg, dict) else load_plugins_global_config(project_root)
    g_chrome = g.get("chrome") if isinstance(g.get("chrome"), dict) else {}
    g_net = g.get("network") if isinstance(g.get("network"), dict) else {}
    g_llm = g.get("llm") if isinstance(g.get("llm"), dict) else {}
    out = _deep_merge_cfg({}, cfg)

    browser = out.get("browser")
    if isinstance(browser, dict):
        browser = dict(browser)
        if not str(browser.get("chrome_debug_addr") or "").strip():
            browser["chrome_debug_addr"] = str(g_chrome.get("chrome_debug_addr") or "127.0.0.1:9222").strip() or "127.0.0.1:9222"
        if not str(browser.get("chrome_profile") or "").strip():
            raw_prof = str(g_chrome.get("chrome_profile") or "").strip()
            browser["chrome_profile"] = "" if ("/" in raw_prof or "\\" in raw_prof or ".." in raw_prof) else raw_prof
        if "stub_browser_images" in browser and browser.get("stub_browser_images") is None:
            browser["stub_browser_images"] = bool(g_chrome.get("stub_browser_images", True))
        if "block_browser_videos" in browser and browser.get("block_browser_videos") is None:
            browser["block_browser_videos"] = bool(g_chrome.get("block_browser_videos", True))
        out["browser"] = browser

    dl = out.get("downloader")
    if isinstance(dl, dict):
        dl = dict(dl)
        if dl.get("concurrency_per_host") is None:
            dl["concurrency_per_host"] = int(g_net.get("concurrency_per_host") or 6)
        if dl.get("connect_timeout") is None:
            dl["connect_timeout"] = float(g_net.get("connect_timeout") or 10.0)
        if dl.get("read_timeout") is None:
            dl["read_timeout"] = float(g_net.get("read_timeout") or 30.0)
        if dl.get("retry_times") is None:
            dl["retry_times"] = int(3 if g_net.get("retry_times") is None else g_net.get("retry_times"))
        proxy_val = dl.get("proxy")
        if proxy_val is None or not str(proxy_val).strip():
            g_proxy = g_net.get("proxy")
            dl["proxy"] = str(g_proxy).strip() if (g_proxy is not None and str(g_proxy).strip()) else None
        dl_use_sys = normalize_optional_bool(dl.get("use_system_proxy"))
        if dl_use_sys is None:
            dl["use_system_proxy"] = normalize_bool(g_net.get("use_system_proxy"), True)
        else:
            dl["use_system_proxy"] = dl_use_sys
        out["downloader"] = dl

    net_sec = out.get("network")
    if isinstance(net_sec, dict):
        net_sec = dict(net_sec)
        if "proxy" in net_sec:
            n_proxy = net_sec.get("proxy")
            if n_proxy is None or not str(n_proxy).strip():
                g_proxy = g_net.get("proxy")
                net_sec["proxy"] = str(g_proxy).strip() if (g_proxy is not None and str(g_proxy).strip()) else None
        if "use_system_proxy" in net_sec:
            n_use_sys = normalize_optional_bool(net_sec.get("use_system_proxy"))
            if n_use_sys is None:
                net_sec["use_system_proxy"] = normalize_bool(g_net.get("use_system_proxy"), True)
            else:
                net_sec["use_system_proxy"] = n_use_sys
        out["network"] = net_sec

    for llm_section_key in ("llm", "vlm"):
        llm_sec = out.get(llm_section_key)
        if isinstance(llm_sec, dict):
            llm_sec = dict(llm_sec)
            if "api_base" in llm_sec and not str(llm_sec.get("api_base") or "").strip():
                llm_sec["api_base"] = (
                    str(g_llm.get("api_base") or "https://api.openai.com/v1").strip()
                    or "https://api.openai.com/v1"
                )
            if "api_key" in llm_sec and not str(llm_sec.get("api_key") or "").strip():
                llm_sec["api_key"] = str(g_llm.get("api_key") or "").strip()
            if "model" in llm_sec and not str(llm_sec.get("model") or "").strip():
                llm_sec["model"] = (
                    str(g_llm.get("model") or "gpt-4o-mini").strip()
                    or "gpt-4o-mini"
                )
            if "timeout_sec" in llm_sec and llm_sec.get("timeout_sec") is None:
                raw_timeout = g_llm.get("timeout_sec")
                try:
                    t_val = int(round(float(45 if raw_timeout is None else raw_timeout)))
                except (TypeError, ValueError):
                    t_val = 45
                llm_sec["timeout_sec"] = max(10, min(180, t_val))
            if "reasoning_effort" in llm_sec and not str(llm_sec.get("reasoning_effort") or "").strip():
                g_effort = str(g_llm.get("reasoning_effort") or "").strip().lower()
                llm_sec["reasoning_effort"] = (
                    g_effort if g_effort in ("off", "low", "medium", "high", "max") else "low"
                )
            if "proxy" in llm_sec:
                l_proxy = llm_sec.get("proxy")
                if l_proxy is None or not str(l_proxy).strip():
                    gl_proxy = g_llm.get("proxy")
                    llm_sec["proxy"] = (
                        str(gl_proxy).strip() if (gl_proxy is not None and str(gl_proxy).strip()) else None
                    )
            if "use_system_proxy" in llm_sec:
                l_use_sys = normalize_optional_bool(llm_sec.get("use_system_proxy"))
                if l_use_sys is None:
                    llm_sec["use_system_proxy"] = normalize_bool(g_llm.get("use_system_proxy"), True)
                else:
                    llm_sec["use_system_proxy"] = l_use_sys
            out[llm_section_key] = llm_sec

    return out


def load_plugin_config(
    plugin_dir: str,
    config_file: str = "config.json",
    default_config_file: str = "default_config.json",
    *,
    resolve_global: bool = True,
    project_root: str | None = None,
) -> dict[str, Any]:
    """读取插件配置：以 default_config.json 为底，合并用户 config.json，默认对未覆盖项回退全局配置。"""
    default_cfg: dict[str, Any] = {}
    default_path = os.path.join(plugin_dir, default_config_file)
    if os.path.isfile(default_path):
        try:
            with open(default_path, "r", encoding="utf-8") as f:
                raw_def = json.load(f)
            if isinstance(raw_def, dict):
                default_cfg = raw_def
        except Exception:
            pass

    merged = default_cfg
    user_path = os.path.join(plugin_dir, config_file)
    if os.path.isfile(user_path):
        try:
            with open(user_path, "r", encoding="utf-8") as f:
                raw_user = json.load(f)
            if isinstance(raw_user, dict):
                merged = _deep_merge_cfg(default_cfg, raw_user) if default_cfg else raw_user
        except Exception:
            merged = default_cfg

    if resolve_global:
        return apply_global_plugin_fallback(merged, project_root=project_root)
    return merged


def _get_nested_cfg(data: dict[str, Any], dotted_key: str, default: Any = "") -> Any:
    cur: Any = data
    for part in dotted_key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def resolve_plugin_library_path(
    plugin_dir: str,
    cfg: dict[str, Any] | None = None,
    *,
    manifest: dict[str, Any] | None = None,
    library_path_key: str | None = None,
    default_rel: str | None = None,
    project_root: str | None = None,
    global_library_root: str | None = None,
) -> str:
    """解析插件当前生效的本地媒体库绝对路径：
    1. 优先使用插件配置中的自定义路径（默认 `paths.library_path`）；
    2. 留空时若设置了全局默认媒体库根目录（`plugins_global.paths.library_root`），落盘至 `<library_root>/<plugin_id>`；
    3. 否则读取 `manifest.json` 的 `default_library_dir`（如 `PhanesDBDB/twitter`）；
    4. 仍未声明时兜底 `<project_root>/PhanesDBDB/<plugin_id>`。
    """
    mf: dict[str, Any] = manifest if isinstance(manifest, dict) else {}
    if not mf and plugin_dir:
        mf_path = os.path.join(plugin_dir, "manifest.json")
        if os.path.isfile(mf_path):
            try:
                with open(mf_path, "r", encoding="utf-8") as f:
                    raw_mf = json.load(f)
                if isinstance(raw_mf, dict):
                    mf = raw_mf
            except Exception:
                pass

    key = library_path_key or str(mf.get("library_path_key") or "paths.library_path")
    if isinstance(cfg, dict):
        raw_val = str(_get_nested_cfg(cfg, key, "") or "").strip()
        if raw_val:
            return os.path.abspath(raw_val)

    proj = os.path.abspath(project_root) if project_root else _PROJECT_ROOT
    pid = str(mf.get("id") or (os.path.basename(os.path.abspath(plugin_dir)) if plugin_dir else "")).strip()

    g_root = str(global_library_root).strip() if global_library_root is not None else ""
    if global_library_root is None:
        g_cfg = load_plugins_global_config(proj)
        g_paths = g_cfg.get("paths") if isinstance(g_cfg.get("paths"), dict) else {}
        g_root = str(g_paths.get("library_root") or "").strip()
    if g_root and pid:
        base_root = (
            os.path.abspath(g_root)
            if os.path.isabs(g_root)
            else os.path.abspath(os.path.join(proj, g_root.replace("/", os.sep)))
        )
        return os.path.abspath(os.path.join(base_root, pid))

    rel = str(default_rel if default_rel is not None else (mf.get("default_library_dir") or "")).strip()
    if rel:
        if os.path.isabs(rel):
            return os.path.abspath(rel)
        return os.path.abspath(os.path.join(proj, rel.replace("/", os.sep)))

    if pid:
        return os.path.abspath(os.path.join(proj, DEFAULT_LIBRARY_ROOT_NAME, pid))
    return ""


def load_blacklisted_work_ids(db_path: str, source: str = "") -> set[str]:
    """以只读方式从插件专属 SQLite 数据库读取 work_blacklist 中的已拉黑作品 ID 集合。"""
    if not db_path or not os.path.isfile(db_path):
        return set()
    src = str(source or "").strip().lower()
    conn: sqlite3.Connection | None = None
    try:
        uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        if src:
            rows = conn.execute(
                "SELECT work_id FROM work_blacklist WHERE source = ?",
                (src,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT work_id FROM work_blacklist").fetchall()
        return {str(r[0]).strip() for r in rows if r and str(r[0]).strip()}
    except (sqlite3.Error, OSError):
        return set()
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def load_trashed_work_ids(db_path: str, source: str = "") -> set[str]:
    """以只读方式从插件专属 SQLite 数据库读取回收站中（trashed_at > 0）的作品 work_id 集合。"""
    if not db_path or not os.path.isfile(db_path):
        return set()
    src = str(source or "").strip().lower()
    conn: sqlite3.Connection | None = None
    try:
        uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        if src:
            rows = conn.execute(
                "SELECT DISTINCT work_id FROM works WHERE source = ? AND trashed_at > 0",
                (src,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT DISTINCT work_id FROM works WHERE trashed_at > 0"
            ).fetchall()
        return {str(r[0]).strip() for r in rows if r and str(r[0]).strip()}
    except (sqlite3.Error, OSError):
        return set()
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def get_spider_blacklisted_ids(
    spider: Any,
    *,
    db_path: str,
    source: str,
    include_trashed: bool = True,
) -> set[str]:
    """获取并缓存当前爬虫实例需跳过的 work_id 集合（按 include_trashed 分键缓存并兼容预置 blacklisted_ids）。"""
    cache_key = bool(include_trashed)
    cache_map = getattr(spider, "_blacklisted_ids_cache", None)
    if isinstance(cache_map, dict) and cache_key in cache_map:
        return cache_map[cache_key]

    legacy = getattr(spider, "blacklisted_ids", None)
    if legacy is not None:
        return legacy if isinstance(legacy, set) else {str(x).strip() for x in legacy if str(x).strip()}

    eff_db = str(getattr(spider, "blacklist_db_path", "") or db_path)
    loaded = load_blacklisted_work_ids(eff_db, source)
    if cache_key:
        loaded |= load_trashed_work_ids(eff_db, source)
    try:
        if not isinstance(cache_map, dict):
            cache_map = {}
            setattr(spider, "_blacklisted_ids_cache", cache_map)
        cache_map[cache_key] = loaded
    except Exception:
        pass
    return loaded


class SlidingThroughputMeter:
    """基于滑动时间窗口的下载吞吐量计算器（默认统计最近 15 秒，单位 MB/s）。"""

    def __init__(self, window_sec: float = 15.0, *, started_at: float | None = None) -> None:
        self.window_sec: float = max(1.0, float(window_sec))
        t0 = time.monotonic() if started_at is None else float(started_at)
        self._samples: deque[tuple[float, int]] = deque([(t0, 0)])
        self._last_bytes: int = 0

    def reset(self, *, total_bytes: int = 0, now: float | None = None) -> None:
        t0 = time.monotonic() if now is None else float(now)
        b0 = max(0, int(total_bytes))
        self._samples = deque([(t0, b0)])
        self._last_bytes = b0

    def sample(self, total_bytes: int, *, now: float | None = None) -> float:
        t = time.monotonic() if now is None else float(now)
        b = max(0, int(total_bytes))
        if b < self._last_bytes:
            self.reset(total_bytes=b, now=t)
            return 0.0
        self._last_bytes = b

        if not self._samples or t > self._samples[-1][0]:
            self._samples.append((t, b))
        elif b > self._samples[-1][1]:
            self._samples[-1] = (self._samples[-1][0], b)

        cutoff = t - self.window_sec
        while len(self._samples) >= 2 and self._samples[1][0] <= cutoff:
            self._samples.popleft()

        base_t, base_b = self._samples[0]
        delta_bytes = b - base_b
        if delta_bytes <= 0:
            return 0.0

        elapsed = max(0.1, t - base_t)
        return round((delta_bytes / (1024 * 1024)) / elapsed, 2)
