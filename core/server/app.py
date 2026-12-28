"""PhanesDBCoreServer 核心装配类 (core/server/app.py)。"""

from __future__ import annotations

import asyncio
import os
import threading
from typing import Any, Awaitable, Callable

from websockets.asyncio.server import ServerConnection

from ..app_config import DATA_DIR, PROJECT_ROOT, ensure_data_dirs, load_app_settings, update_app_settings
from ..cdp_hub import CDPHub
from ..db import MultiSourceDatabaseHub, migrate_legacy_shared_db
from ..db.capabilities import SourceCapabilities
from ..db.rating_filter import resolve_effective_allowed_ratings
from ..db.scanner_local import (
    LOCAL_GROUP_NAME,
    LOCAL_SOURCE_ID,
    discover_local_folders,
    get_plugin_occupied_dirs,
    is_plugin_occupied_dir,
    normalize_local_library_config,
    remove_local_folder_from_db,
    resolve_effective_media_library_root,
    scan_local_folders_into_db,
)
from ..llm.batch_title_job import TitleTranslateJobManager
from ..nl_search import NlTagSearchService
from ..nl_search.vocab_snapshot_store import DEFAULT_VOCAB_SNAPSHOT_FILENAME
from ..plugin_manager import PluginManager
from ..ratelimit import HostRateLimitCoordinator
from ..series import SeriesAutoLinkJobManager
from ..tagger.job_manager import AiTaggingJobManager
from ..tagger.threshold_refresh import ThresholdFtsRefresher
from ..tagger.worker_client import TaggerWorkerClient
from ..thumbs import ThumbnailService
from ..updater import AppUpdater
from .http_protocol import _HttpProtocolMixin
from .lifecycle import _LifecycleMixin
from .prewarm import BOOTSTRAP_SNAPSHOT_PATH, _PrewarmAndScanMixin


class PhanesDBCoreServer(_LifecycleMixin, _PrewarmAndScanMixin, _HttpProtocolMixin):
    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        http_port: int = 0,
        ws_port: int = 0,
        ui_dist_dir: str | None = None,
        auto_scan_on_start: bool = True,
        on_new_window: Callable[..., Awaitable[bool] | bool] | None = None,
        on_request_shutdown: Callable[[], Awaitable[None] | None] | None = None,
        snapshot_path: str | None = None,
    ):
        self.host = host
        self.http_port = http_port
        self.ws_port = ws_port
        self.ui_dist_dir = os.path.abspath(ui_dist_dir or os.path.join(PROJECT_ROOT, "ui", "dist"))
        self.auto_scan_on_start = auto_scan_on_start
        self._on_new_window = on_new_window
        self._on_request_shutdown = on_request_shutdown
        self._snapshot_path = snapshot_path or BOOTSTRAP_SNAPSHOT_PATH

        self.settings = ensure_data_dirs(load_app_settings())
        storage = self.settings["storage"]

        # 将旧版全局 data/mediahub.db 自动无损搬运至 Twitter 爬虫专属目录 plugins/twitter/data/twitter.db
        legacy_db = os.path.join(DATA_DIR, "mediahub.db")
        twitter_plugin_db = os.path.join(PROJECT_ROOT, "plugins", "twitter", "data", "twitter.db")
        migrate_legacy_shared_db(legacy_db, twitter_plugin_db)

        self.db = MultiSourceDatabaseHub()
        prefs = self.settings.get("preferences") or {}
        self.db.set_allowed_ratings(
            resolve_effective_allowed_ratings(
                prefs.get("teen_mode", False),
                prefs.get("content_filter_ratings"),
            )
        )
        self.thumbs = ThumbnailService(
            storage["thumbs_dir"],
            storage["avatars_dir"],
            cache_db_path=storage.get("thumbs_db_path"),
            max_cache_mb=int(prefs.get("thumbs_cache_max_mb", 1536) or 0),
        )
        self.updater = AppUpdater(PROJECT_ROOT)

        self._ws_clients: set[ServerConnection] = set()
        self._http_writers: set[asyncio.StreamWriter] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._http_server: asyncio.Server | None = None
        self._ws_server: Any = None
        self._scan_lock = asyncio.Lock()
        self.scan_state: dict[str, Any] = {"scanning": False, "stage": "idle", "last_result": None}
        self._cached_cache_stats: dict[str, Any] = {
            "thumbs_dir": self.thumbs.thumbs_dir,
            "avatars_dir": self.thumbs.avatars_dir,
            "file_count": 0,
            "size_bytes": 0,
            "size_mb": 0.0,
        }

        self.ratelimit_coordinator = HostRateLimitCoordinator()
        self.cdp_hub = CDPHub(on_status_changed=self._on_cdp_hub_status_changed)
        plugins_dir = os.path.join(PROJECT_ROOT, "plugins")
        self.plugin_manager = PluginManager(
            plugins_dir,
            self.db,
            self.thumbs,
            broadcast_cb=self.broadcast_sync,
            extra_env_provider=self._plugin_extra_env,
            on_library_changed=self.schedule_bootstrap_snapshot_refresh,
            cdp_status_provider=self.cdp_hub.has_connected_upstream,
            cdp_connector=self.cdp_hub.acquire_upstream,
        )
        # 若测试环境下无任何插件目录，兜底注册 storage.db_path
        if not self.db.all_dbs():
            self.db.register_db("default", storage["db_path"])
        # 注册本地文件夹图库独立数据库（与各插件库彻底解耦）
        self.db.register_db(
            LOCAL_SOURCE_ID,
            os.path.join(DATA_DIR, "local.db"),
            capabilities=SourceCapabilities(sort_order=999, work_noun="作品", scan_mode="local"),
        )

        self.series_job_manager = SeriesAutoLinkJobManager(
            db_provider=self.db.get_db,
            broadcast_cb=self.broadcast_sync,
            settings_provider=load_app_settings,
            on_library_changed=self.schedule_bootstrap_snapshot_refresh,
        )
        self.title_translate_job_manager = TitleTranslateJobManager(
            db_provider=self.db.get_db,
            broadcast_cb=self.broadcast_sync,
            settings_provider=load_app_settings,
            on_library_changed=self.schedule_bootstrap_snapshot_refresh,
        )
        vocab_snapshot_path = os.path.join(
            os.path.dirname(os.path.abspath(self._snapshot_path)),
            DEFAULT_VOCAB_SNAPSHOT_FILENAME,
        )
        self.nl_tag_search = NlTagSearchService(
            self.db,
            settings_provider=load_app_settings,
            vocab_snapshot_path=vocab_snapshot_path,
        )

        ai_cfg = self.settings.get("ai_tagging") or {}
        self.ai_threshold_refresher = ThresholdFtsRefresher()
        self.ai_worker_client = TaggerWorkerClient(
            ai_venv_path=str(ai_cfg.get("ai_venv_path") or ".venv"),
            project_root=PROJECT_ROOT,
            pacing_mode=str(ai_cfg.get("pacing_mode") or "balanced"),
            fp16_enabled=bool(ai_cfg.get("fp16_enabled", False)),
        )
        self.ai_job_manager = AiTaggingJobManager(
            db_provider=self.db.get_db,
            worker_client=self.ai_worker_client,
            broadcast_cb=self.broadcast_sync,
            settings_provider=load_app_settings,
            on_library_changed=self.schedule_bootstrap_snapshot_refresh,
        )
        self.ai_rating_recomputer: Any = None
        self._ai_model_downloads: dict[str, dict[str, Any]] = {}

        self._bootstrap_snapshot: dict[str, Any] | None = self._load_bootstrap_snapshot_sync()
        self._bootstrap_live_ready = False
        self._bootstrap_snapshot_dirty = False
        self._stop_event = threading.Event()
        self._auto_sync_task: asyncio.Task | None = None
        self._snapshot_refresh_task: asyncio.Task | None = None
        self._snapshot_persist_task: asyncio.Task | None = None
        self._prewarm_task: asyncio.Task | None = None
        self._update_check_task: asyncio.Task | None = None
        self._search_warmup_task: asyncio.Task | None = None
        self._nl_vocab_hydrate_task: asyncio.Task | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.http_port}"

    def invalidate_bootstrap_snapshot(self) -> None:
        self._bootstrap_snapshot = None
        self._bootstrap_live_ready = False
        self._bootstrap_snapshot_dirty = True

    def _on_cdp_hub_status_changed(self, status: dict[str, Any]) -> None:
        self.broadcast_sync({"type": "cdp_hub_status", "data": status})
        pm = getattr(self, "plugin_manager", None)
        if pm is not None and hasattr(pm, "on_cdp_status_changed"):
            pm.on_cdp_status_changed(status)

    def _plugin_extra_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        if self.http_port > 0:
            env["PHANES_RATELIMIT_URL"] = f"{self.base_url}/api/internal/ratelimit"
            env["PHANES_RATELIMIT_TOKEN"] = self.ratelimit_coordinator.token
        if self.cdp_hub.ws_url:
            env["PHANES_CDP_HUB_URL"] = self.cdp_hub.ws_url
            env["PHANES_CDP_HUB_TOKEN"] = self.cdp_hub.token
        return env

    @property
    def ws_url(self) -> str:
        return f"ws://{self.host}:{self.ws_port}"

    def get_source_meta(self) -> dict[str, dict[str, Any]]:
        """返回核心内置数据源展示元数据（前端无站点硬编码渲染徽标与分组）。"""
        return {
            LOCAL_SOURCE_ID: {
                "label": LOCAL_GROUP_NAME,
                "short_name": LOCAL_GROUP_NAME,
                "badge": "svg:folder",
                "badge_tone": "info",
                "sort_order": 999,
                "is_local_folder": True,
            }
        }

    def list_local_folders(self) -> dict[str, Any]:
        """返回当前生效媒体库根目录、手动与自动发现的本地文件夹及排除列表。"""
        cfg = load_app_settings()
        return discover_local_folders(cfg, self.plugin_manager, PROJECT_ROOT)

    async def add_local_folder(self, path: str) -> dict[str, Any]:
        """校验并挂载一个本地文件夹，增量扫描入库并通知前端刷新。"""
        raw = str(path or "").strip()
        if not raw:
            raise ValueError("文件夹路径不能为空")
        abs_path = os.path.normpath(os.path.abspath(raw))
        if not os.path.isdir(abs_path):
            raise ValueError(f"文件夹不存在或无法访问: {abs_path}")
        if is_plugin_occupied_dir(abs_path, get_plugin_occupied_dirs(self.plugin_manager)):
            raise ValueError("该目录已被插件媒体库占用或与之存在包含关系，无法重复添加")

        cur_cfg = await asyncio.to_thread(load_app_settings)
        loc_cfg = normalize_local_library_config(cur_cfg.get("local_library"))
        target_key = os.path.normcase(abs_path)

        folders = [p for p in loc_cfg["folders"] if os.path.normcase(os.path.abspath(p)) != target_key]
        folders.append(abs_path)
        excluded = [
            p for p in loc_cfg["excluded_auto_folders"]
            if os.path.normcase(os.path.abspath(p)) != target_key
        ]
        self.settings = await asyncio.to_thread(
            update_app_settings,
            {"local_library": {"folders": folders, "excluded_auto_folders": excluded}},
        )
        listing = await asyncio.to_thread(
            discover_local_folders, self.settings, self.plugin_manager, PROJECT_ROOT
        )
        local_db = self.db.get_db(LOCAL_SOURCE_ID)
        scan_res = await asyncio.to_thread(
            scan_local_folders_into_db,
            local_db,
            listing["folders"],
            stop_event=self._stop_event,
        )
        self._bootstrap_snapshot_dirty = True
        self.schedule_bootstrap_snapshot_refresh(delay_sec=0.2)
        self.broadcast_sync(
            {
                "type": "library_updated",
                "plugin_id": LOCAL_SOURCE_ID,
                "data": {"action": "local_folder_added", "path": abs_path},
            }
        )
        return {"ok": True, "path": abs_path, "scan": scan_res, **listing}

    async def remove_local_folder(self, path: str) -> dict[str, Any]:
        """从本地图库配置与 local.db 中移除文件夹记录（严禁删除磁盘文件）。"""
        raw = str(path or "").strip()
        if not raw:
            raise ValueError("文件夹路径不能为空")
        abs_path = os.path.normpath(os.path.abspath(raw))
        target_key = os.path.normcase(abs_path)

        cur_cfg = await asyncio.to_thread(load_app_settings)
        loc_cfg = normalize_local_library_config(cur_cfg.get("local_library"))
        media_root = resolve_effective_media_library_root(cur_cfg, PROJECT_ROOT)

        folders = [p for p in loc_cfg["folders"] if os.path.normcase(os.path.abspath(p)) != target_key]
        excluded = list(loc_cfg["excluded_auto_folders"])
        excluded_keys = {os.path.normcase(os.path.abspath(p)) for p in excluded}

        parent_key = os.path.normcase(os.path.dirname(abs_path))
        root_key = os.path.normcase(media_root)
        if parent_key == root_key and target_key != root_key and target_key not in excluded_keys:
            excluded.append(abs_path)

        self.settings = await asyncio.to_thread(
            update_app_settings,
            {"local_library": {"folders": folders, "excluded_auto_folders": excluded}},
        )
        local_db = self.db.get_db(LOCAL_SOURCE_ID)
        removed = await asyncio.to_thread(remove_local_folder_from_db, local_db, abs_path)
        listing = await asyncio.to_thread(
            discover_local_folders, self.settings, self.plugin_manager, PROJECT_ROOT
        )
        self._bootstrap_snapshot_dirty = True
        self.schedule_bootstrap_snapshot_refresh(delay_sec=0.2)
        self.broadcast_sync(
            {
                "type": "library_updated",
                "plugin_id": LOCAL_SOURCE_ID,
                "data": {"action": "local_folder_removed", "path": abs_path},
            }
        )
        return {"ok": True, "path": abs_path, "removed": removed, **listing}

    async def restore_auto_local_folders(self, path: str = "") -> dict[str, Any]:
        """恢复全部或指定被排除的自动发现本地文件夹，并重新增量扫描入库。"""
        cur_cfg = await asyncio.to_thread(load_app_settings)
        loc_cfg = normalize_local_library_config(cur_cfg.get("local_library"))
        raw = str(path or "").strip()
        if raw:
            target_key = os.path.normcase(os.path.abspath(raw))
            excluded = [
                p for p in loc_cfg["excluded_auto_folders"]
                if os.path.normcase(os.path.abspath(p)) != target_key
            ]
        else:
            excluded = []

        self.settings = await asyncio.to_thread(
            update_app_settings,
            {"local_library": {"folders": loc_cfg["folders"], "excluded_auto_folders": excluded}},
        )
        listing = await asyncio.to_thread(
            discover_local_folders, self.settings, self.plugin_manager, PROJECT_ROOT
        )
        local_db = self.db.get_db(LOCAL_SOURCE_ID)
        scan_res = await asyncio.to_thread(
            scan_local_folders_into_db,
            local_db,
            listing["folders"],
            stop_event=self._stop_event,
        )
        self._bootstrap_snapshot_dirty = True
        self.schedule_bootstrap_snapshot_refresh(delay_sec=0.2)
        self.broadcast_sync(
            {
                "type": "library_updated",
                "plugin_id": LOCAL_SOURCE_ID,
                "data": {"action": "local_folders_restored", "path": raw},
            }
        )
        return {"ok": True, "scan": scan_res, **listing}
