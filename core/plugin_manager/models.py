"""Cats 插件元数据模型 (`ManagedPlugin`) 与多子进程运行槽位 (`PluginInstance`)。"""

from __future__ import annotations

import asyncio
from collections import deque
import json
import os
from typing import Any

from ..db.capabilities import SourceCapabilities
from ..plugin_sdk import apply_global_plugin_fallback, resolve_plugin_library_path
from .helpers import (
    DEFAULT_INSTANCE_ID,
    _deep_merge,
    _get_nested,
    mask_config_for_display,
    probe_chrome_port_passive,
    restore_masked_secrets,
)
from .hook_loader import PluginHooks, load_plugin_hooks


def make_default_status(mode: str = "update") -> dict[str, Any]:
    return {
        "state": "stopped",  # "stopped" | "running" | "paused"
        "mode": mode,
        "round": 0,
        "users": 0,
        "completed_users": 0,
        "active_target": "",
        "active_page": 0,
        "tweets": 0,
        "tags": 0,
        "db_works_saved": 0,
        "db_tags_saved": 0,
        "downloaded": 0,
        "copied": 0,
        "skipped": 0,
        "failed": 0,
        "bytes": 0,
        "speed_mb_s": 0.0,
        "stubbed_images": 0,
        "elapsed": 0.0,
        "single_creator": None,
        "active_task": None,
        "queue": [],
        "queue_size": 0,
        "readiness": None,
        "verification": None,
    }


class PluginInstance:
    """单个插件子进程槽位（默认槽位为 'default'，多会话插件按 session_id 或 '__model__' 隔离）。"""

    def __init__(self, instance_id: str, default_mode: str = "update"):
        self.instance_id: str = instance_id
        self.process: asyncio.subprocess.Process | None = None
        self.connect_task: asyncio.Task | None = None
        self.reader_task: asyncio.Task | None = None
        self.stderr_task: asyncio.Task | None = None
        self.logs: deque[dict[str, Any]] = deque(maxlen=1000)
        self.status: dict[str, Any] = make_default_status(default_mode)
        self.meta: dict[str, Any] = {}
        self.active_task: Any = None
        self.task_queue: list[Any] = []

    def is_running(self) -> bool:
        proc_alive = self.process is not None and self.process.returncode is None
        connect_alive = self.connect_task is not None and not self.connect_task.done()
        return proc_alive or connect_alive

    def serialize_summary(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "running": self.is_running(),
            "pid": self.process.pid if self.is_running() and self.process is not None else None,
            "status": dict(self.status),
        }


class ManagedPlugin:
    def __init__(self, plugin_dir: str, manifest: dict[str, Any], *, project_root: str | None = None):
        self.plugin_dir = os.path.abspath(plugin_dir)
        self.project_root = os.path.abspath(project_root) if project_root else None
        self.manifest = manifest
        self.capabilities: SourceCapabilities = SourceCapabilities.from_manifest(manifest)
        self.id: str = str(manifest["id"])
        self.source: str = str(manifest.get("source") or self.id)
        self.name: str = str(manifest.get("name") or self.id)
        self.entry_path = os.path.join(self.plugin_dir, manifest.get("entry", "plugin_runner.py"))
        self.config_path = os.path.join(self.plugin_dir, manifest.get("config_file", "config.json"))
        self.default_config_path = os.path.join(
            self.plugin_dir, manifest.get("default_config_file", "default_config.json")
        )
        self.schema_path = os.path.join(self.plugin_dir, manifest.get("schema_file", "config_schema.json"))
        rel_db = str(manifest.get("db_file") or os.path.join("data", f"{self.source}.db"))
        self.db_path = os.path.abspath(os.path.join(self.plugin_dir, rel_db))

        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)

        cfg_init = self.load_config()
        default_mode = str(cfg_init.get("run_mode") or "update")
        self.instances: dict[str, PluginInstance] = {
            DEFAULT_INSTANCE_ID: PluginInstance(DEFAULT_INSTANCE_ID, default_mode=default_mode)
        }
        self._last_env: dict[str, Any] = {
            "ready": False if self.manifest.get("supports_browser_probe") else True,
            "addr": str(_get_nested(cfg_init, "browser.chrome_debug_addr", "127.0.0.1:9222")),
            "mode": "pending" if self.manifest.get("supports_browser_probe") else "not_required",
            "browser": "",
        }

    def refresh_manifest(self, manifest: dict[str, Any]) -> None:
        self.manifest = manifest
        self.capabilities = SourceCapabilities.from_manifest(manifest)

    def supports_mode(self, mode_id: str) -> bool:
        """判断插件 manifest.modes 是否声明了指定运行模式（如 'update' 增量模式）。"""
        target = str(mode_id or "").strip().lower()
        if not target:
            return False
        modes = self.manifest.get("modes") or []
        return any(
            isinstance(m, dict) and str(m.get("id") or "").strip().lower() == target
            for m in modes
        )

    # ---------------- 向后兼容属性（代理至 default 槽位） ----------------
    def get_instance(
        self,
        instance_id: str | None = None,
        *,
        create: bool = True,
    ) -> PluginInstance:
        iid = str(instance_id or DEFAULT_INSTANCE_ID).strip() or DEFAULT_INSTANCE_ID
        inst = self.instances.get(iid)
        if inst is None:
            if not create:
                raise KeyError(f"插件 {self.id} 不存在实例槽位: {iid}")
            default_mode = str(self.load_config().get("run_mode") or "update")
            inst = PluginInstance(iid, default_mode=default_mode)
            self.instances[iid] = inst
        return inst

    def list_running_instances(self, *, exclude_system: bool = False) -> list[PluginInstance]:
        out: list[PluginInstance] = []
        for iid, inst in self.instances.items():
            if exclude_system and iid.startswith("__"):
                continue
            if inst.is_running():
                out.append(inst)
        return out

    @property
    def process(self) -> asyncio.subprocess.Process | None:
        return self.get_instance(DEFAULT_INSTANCE_ID).process

    @process.setter
    def process(self, value: asyncio.subprocess.Process | None) -> None:
        self.get_instance(DEFAULT_INSTANCE_ID).process = value

    @property
    def reader_task(self) -> asyncio.Task | None:
        return self.get_instance(DEFAULT_INSTANCE_ID).reader_task

    @reader_task.setter
    def reader_task(self, value: asyncio.Task | None) -> None:
        self.get_instance(DEFAULT_INSTANCE_ID).reader_task = value

    @property
    def stderr_task(self) -> asyncio.Task | None:
        return self.get_instance(DEFAULT_INSTANCE_ID).stderr_task

    @stderr_task.setter
    def stderr_task(self, value: asyncio.Task | None) -> None:
        self.get_instance(DEFAULT_INSTANCE_ID).stderr_task = value

    @property
    def logs(self) -> deque[dict[str, Any]]:
        return self.get_instance(DEFAULT_INSTANCE_ID).logs

    @property
    def status(self) -> dict[str, Any]:
        return self.get_instance(DEFAULT_INSTANCE_ID).status

    @status.setter
    def status(self, value: dict[str, Any]) -> None:
        self.get_instance(DEFAULT_INSTANCE_ID).status = value

    # ---------------- Hook 与配置管理 ----------------
    def get_hooks(self) -> PluginHooks:
        return load_plugin_hooks(self.id, self.plugin_dir, self.manifest)

    def load_schema(self) -> dict[str, Any]:
        if not os.path.isfile(self.schema_path):
            return {"plugin_id": self.id, "pages": []}
        try:
            with open(self.schema_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {"plugin_id": self.id, "pages": []}

    def _load_default_config_template(self) -> dict[str, Any]:
        if not os.path.isfile(self.default_config_path):
            return {}
        try:
            with open(self.default_config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def ensure_default_config(self) -> dict[str, Any]:
        """确保插件 data/ 目录存在并返回当前有效配置（不自动写盘生成用户 config.json）。"""
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        return self.load_config()

    def load_raw_config(self) -> dict[str, Any]:
        """读取插件原始配置（以 default_config.json 为底合并 config.json，保留 null/"" 以标识跟随全局）。"""
        default_cfg = self._load_default_config_template()
        if not os.path.isfile(self.config_path):
            return default_cfg
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                user_cfg = json.load(f)
            if not isinstance(user_cfg, dict):
                return default_cfg
            return self._deep_merge(default_cfg, user_cfg) if default_cfg else user_cfg
        except Exception:
            return default_cfg

    def load_config(self, *, resolve_global: bool = True) -> dict[str, Any]:
        """读取插件配置；默认对未覆盖项回退全局插件配置（resolve_global=False 时返回原始覆盖值）。"""
        raw = self.load_raw_config()
        if resolve_global:
            return apply_global_plugin_fallback(raw, project_root=self.project_root)
        return raw

    def save_config(self, new_cfg: dict[str, Any]) -> dict[str, Any]:
        current = self.load_raw_config()
        default_cfg = self._load_default_config_template()
        schema = self.load_schema()
        sanitized_new = restore_masked_secrets(new_cfg, current, schema)
        merged = self._deep_merge(current, sanitized_new)

        normalize_fn = self.get_hooks().get("normalize_config")
        if normalize_fn is not None:
            normalized = normalize_fn(merged, default_cfg)
            if isinstance(normalized, dict):
                merged = normalized

        tmp = f"{self.config_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, self.config_path)
        if self.status["state"] == "stopped" and "run_mode" in merged:
            self.status["mode"] = merged["run_mode"]
        return merged

    @staticmethod
    def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
        return _deep_merge(base, override)

    def get_library_path(self) -> str:
        return resolve_plugin_library_path(
            self.plugin_dir,
            self.load_config(),
            manifest=self.manifest,
            project_root=self.project_root,
        )

    def probe_environment(self) -> dict[str, Any]:
        if not self.manifest.get("supports_browser_probe"):
            self._last_env = {"ready": True, "addr": "", "mode": "not_required"}
            return self._last_env
        cfg = self.load_config()
        addr = str(_get_nested(cfg, "browser.chrome_debug_addr", "127.0.0.1:9222"))
        user_dir = str(_get_nested(cfg, "paths.chrome_user_path", ""))
        self._last_env = probe_chrome_port_passive(addr, user_dir)
        return self._last_env

    def serialize(self, *, probe_env: bool = True) -> dict[str, Any]:
        env_info = self.probe_environment() if probe_env else dict(self._last_env)
        schema = self.load_schema()
        cfg_display = mask_config_for_display(self.load_raw_config(), schema)
        payload: dict[str, Any] = {
            "id": self.id,
            "source": self.source,
            "db_path": self.db_path,
            "effective_library_path": self.get_library_path(),
            "manifest": self.manifest,
            "schema": schema,
            "config": cfg_display,
            "status": self.status,
            "env": env_info,
            "logs": list(self.logs)[-1000:],
        }
        if len(self.instances) > 1 or any(k != DEFAULT_INSTANCE_ID for k in self.instances):
            payload["instances"] = {
                iid: inst.serialize_summary()
                for iid, inst in self.instances.items()
            }
        return payload
