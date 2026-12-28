"""插件协议 Hook 惰性加载器与标准上下文契约 (core/plugin_manager/hook_loader.py)。

设计约束：
- 按 manifest.hooks_module（默认 "core_hooks.py"）惰性加载并按 (plugin_id, hook_path) 缓存；
- 真实插件强制走 PEP 420 命名空间包路径 `plugins.<plugin_id>.<module_stem>` 导入，
  严禁将 `plugins/<id>/` 加入全局 `sys.path`，彻底杜绝多插件同名模块污染 `sys.modules`；
- 单元测试临时目录中的 mock 插件通过 `spec_from_file_location` 隔离加载，同样不修改 `sys.path`；
- 单插件 Hook 语法错误或导入异常时记录 ERROR 日志并降级为空 Hook 容器，绝不阻断主后端或其他插件。
"""

from __future__ import annotations

from contextlib import AsyncExitStack
from dataclasses import dataclass, field
import hashlib
import importlib
import importlib.util
import logging
import os
from pathlib import Path
import sys
from types import ModuleType
from typing import Any, Awaitable, Callable

from ..app_config import PROJECT_ROOT

logger = logging.getLogger("phanes.plugin_hooks")


class OnlineActionError(RuntimeError):
    """在线操作（如取消收藏）失败时抛出的脱敏业务异常。"""


@dataclass
class UnfavoriteContext:
    """传入插件 `unfavorite_work(work_detail, config, ctx)` Hook 的运行时上下文。"""

    plugin_id: str
    source: str
    plugin_dir: Path
    actions: list[str] = field(default_factory=list)
    payload: dict[str, Any] = field(default_factory=dict)
    has_running_instance: Callable[[], bool] | None = None
    request_rpc: Callable[[str, dict[str, Any], str, float], Awaitable[dict[str, Any]]] | None = None
    batch_stack: AsyncExitStack | None = None
    batch_state: dict[str, Any] = field(default_factory=dict)


@dataclass
class MoveFavoriteContext:
    """传入插件 `move_favorite_work(work_detail, target_folder, config, ctx)` Hook 的运行时上下文。"""

    plugin_id: str
    source: str
    plugin_dir: Path
    payload: dict[str, Any] = field(default_factory=dict)
    has_running_instance: Callable[[], bool] | None = None
    request_rpc: Callable[[str, dict[str, Any], str, float], Awaitable[dict[str, Any]]] | None = None
    batch_stack: AsyncExitStack | None = None
    batch_state: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PluginHooks:
    """已加载插件 Hook 模块的只读安全包装器。"""

    plugin_id: str
    module: ModuleType | None = None
    load_error: str | None = None

    def get(self, name: str) -> Callable[..., Any] | None:
        if self.module is None:
            return None
        fn = getattr(self.module, name, None)
        return fn if callable(fn) else None

    def has(self, name: str) -> bool:
        return self.get(name) is not None


_HOOK_CACHE: dict[tuple[str, str], PluginHooks] = {}
_PROJECT_PLUGINS_ROOT = os.path.normcase(os.path.realpath(os.path.join(PROJECT_ROOT, "plugins")))


def clear_hook_cache() -> None:
    """清空 Hook 加载缓存（供单元测试或插件热重载使用）。"""
    _HOOK_CACHE.clear()


def _is_under_project_plugins(hook_path: Path, plugin_id: str) -> bool:
    try:
        real_hook = os.path.normcase(os.path.realpath(str(hook_path)))
        expected_dir = os.path.normcase(
            os.path.realpath(os.path.join(PROJECT_ROOT, "plugins", plugin_id))
        )
        return os.path.commonpath([real_hook, expected_dir]) == expected_dir
    except Exception:
        return False


def _load_module_isolated(plugin_id: str, hook_path: Path) -> ModuleType:
    """在绝不修改 sys.path 的前提下加载插件 Hook 模块。"""
    stem = hook_path.stem
    if _is_under_project_plugins(hook_path, plugin_id) and hook_path.parent.name == plugin_id:
        mod_name = f"plugins.{plugin_id}.{stem}"
        return importlib.import_module(mod_name)

    # 非仓库 plugins/ 目录下的临时插件（如单测临时目录）：使用独立合成模块名隔离加载
    real_str = os.path.realpath(str(hook_path))
    digest = hashlib.sha1(real_str.encode("utf-8")).hexdigest()[:12]
    safe_pid = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in plugin_id) or "plugin"
    mod_name = f"_phanes_ext_hooks.{safe_pid}_{stem}_{digest}"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(mod_name, real_str)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法为插件 Hook 创建模块规范: {real_str}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    return module


def load_plugin_hooks(
    plugin_id: str,
    plugin_dir: str | Path,
    manifest: dict[str, Any] | None = None,
    *,
    use_cache: bool = True,
) -> PluginHooks:
    """惰性加载并缓存指定插件的 `core_hooks.py`（异常隔离，永不向上抛出）。"""
    pid = str(plugin_id or "").strip()
    if not pid or not plugin_dir:
        return PluginHooks(pid, None, None)

    hooks_rel = str((manifest or {}).get("hooks_module") or "core_hooks.py").strip() or "core_hooks.py"
    hook_path = Path(plugin_dir) / hooks_rel
    cache_key = (pid, os.path.normcase(os.path.abspath(str(hook_path))))
    if use_cache and cache_key in _HOOK_CACHE:
        return _HOOK_CACHE[cache_key]

    if not hook_path.is_file():
        empty = PluginHooks(pid, None, None)
        if use_cache:
            _HOOK_CACHE[cache_key] = empty
        return empty

    try:
        mod = _load_module_isolated(pid, hook_path)
        result = PluginHooks(pid, mod, None)
    except Exception as ex:
        err_msg = f"{type(ex).__name__}: {ex}"
        logger.error("加载插件 %s Hook (%s) 失败，已降级忽略: %s", pid, hook_path, err_msg)
        result = PluginHooks(pid, None, err_msg)

    if use_cache:
        _HOOK_CACHE[cache_key] = result
    return result


def load_plugin_hooks_by_id(
    plugin_id: str,
    *,
    plugins_root: str | Path | None = None,
    use_cache: bool = True,
) -> PluginHooks:
    """按插件 ID 从默认 `plugins/<id>` 目录惰性加载 Hook（供无 ManagedPlugin 上下文的调用点使用）。"""
    pid = str(plugin_id or "").strip().lower()
    if not pid:
        return PluginHooks("", None, None)
    root = Path(plugins_root) if plugins_root else Path(PROJECT_ROOT) / "plugins"
    pdir = root / pid
    if not pdir.is_dir():
        return PluginHooks(pid, None, None)
    manifest: dict[str, Any] | None = None
    mpath = pdir / "manifest.json"
    if mpath.is_file():
        try:
            import json

            with open(mpath, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                manifest = raw
        except Exception:
            manifest = None
    return load_plugin_hooks(pid, pdir, manifest, use_cache=use_cache)


__all__ = [
    "MoveFavoriteContext",
    "OnlineActionError",
    "PluginHooks",
    "UnfavoriteContext",
    "clear_hook_cache",
    "load_plugin_hooks",
    "load_plugin_hooks_by_id",
]
