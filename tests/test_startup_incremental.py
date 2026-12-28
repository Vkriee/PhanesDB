"""离线测试：启动应用时自动运行增量模式配置与调度 (Task D / #7)。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core.db import MultiSourceDatabaseHub
from core.plugin_manager import DEFAULT_INSTANCE_ID, PluginManager
from core.plugin_manager.helpers import call_cdp_status_provider, probe_chrome_port_passive
from core.plugin_manager.queue_ops import plugin_requires_debug_browser
from core.server import PhanesDBCoreServer
from core.thumbs import ThumbnailService

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

_MOCK_RUNNER_CODE = """
import json, sys

def emit(etype, data):
    sys.stdout.write("@@EVENT@@" + json.dumps({"type": etype, "data": data}, ensure_ascii=False) + "\\n")
    sys.stdout.flush()

emit("startup_seen", {"argv": sys.argv[1:]})
for raw in sys.stdin:
    if raw.strip() == "STOP":
        break
"""


def _write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


class TestPluginStartupIncrementalConfigSchema(unittest.TestCase):
    """验证真实插件的 default_config.json 与 config_schema.json 仅对支持增量模式的插件提供该开关。"""

    def test_incremental_plugins_expose_default_false_and_schema_switch(self) -> None:
        plugins_dir = os.path.join(PROJECT_ROOT, "plugins")
        checked_inc = []
        checked_non_inc = []
        for name in sorted(os.listdir(plugins_dir)):
            pdir = os.path.join(plugins_dir, name)
            mpath = os.path.join(pdir, "manifest.json")
            if not os.path.isfile(mpath):
                continue
            with open(mpath, "r", encoding="utf-8") as f:
                manifest = json.load(f)
            modes = manifest.get("modes") or []
            has_update = any(isinstance(m, dict) and m.get("id") == "update" for m in modes)

            with open(os.path.join(pdir, "default_config.json"), "r", encoding="utf-8") as f:
                dcfg = json.load(f)
            with open(os.path.join(pdir, "config_schema.json"), "r", encoding="utf-8") as f:
                schema = json.load(f)

            pages = schema.get("pages") or []
            matching_fields = [
                fld
                for pg in pages
                if isinstance(pg, dict)
                for sec in (pg.get("sections") or [])
                if isinstance(sec, dict)
                for fld in (sec.get("fields") or [])
                if isinstance(fld, dict)
                and fld.get("type") == "boolean"
                and fld.get("key") == "crawler.auto_run_update_on_startup"
            ]

            if has_update:
                checked_inc.append(name)
                self.assertIn("crawler", dcfg, f"{name} 缺少 crawler 默认配置节")
                self.assertIs(
                    dcfg["crawler"].get("auto_run_update_on_startup"),
                    False,
                    f"{name} 的 crawler.auto_run_update_on_startup 默认值必须为 False",
                )
                self.assertEqual(
                    len(matching_fields),
                    1,
                    f"{name} 应在 config_schema.json 中声明恰好 1 项启动增量开关",
                )
                self.assertEqual(
                    matching_fields[0].get("label"),
                    "每天第一次打开时运行增量模式",
                    f"{name} 启动增量开关文案应更新为「每天第一次打开时运行增量模式」",
                )
            else:
                checked_non_inc.append(name)
                self.assertEqual(
                    len(matching_fields),
                    0,
                    f"无增量模式的插件 {name} 不应暴露启动增量开关",
                )

        self.assertEqual(set(checked_inc), {"douyin", "ehentai", "jmcomic", "pixiv", "twitter"})
        self.assertIn("hunter", checked_non_inc)


class TestStartupIncrementalScheduling(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.plugins_root = os.path.join(self.root, "plugins")
        os.makedirs(self.plugins_root, exist_ok=True)

        # 1) 支持增量、开启启动运行，且用户上次手动保存的模式为 traverse
        self._create_mock_plugin(
            "twitter",
            sort_order=0,
            modes=[{"id": "update", "title": "增量模式"}, {"id": "traverse", "title": "遍历模式"}],
            default_cfg={"run_mode": "update", "crawler": {"auto_run_update_on_startup": False}},
            user_cfg={"run_mode": "traverse", "crawler": {"auto_run_update_on_startup": True}},
        )
        # 2) 支持增量、未开启启动运行
        self._create_mock_plugin(
            "pixiv",
            sort_order=1,
            modes=[{"id": "update", "title": "增量模式"}, {"id": "traverse", "title": "遍历模式"}],
            default_cfg={"run_mode": "update", "crawler": {"auto_run_update_on_startup": False}},
            user_cfg={"run_mode": "update", "crawler": {"auto_run_update_on_startup": False}},
        )
        # 3) 支持增量、开启启动运行
        self._create_mock_plugin(
            "ehentai",
            sort_order=2,
            modes=[{"id": "update", "title": "增量模式"}, {"id": "traverse", "title": "遍历模式"}],
            default_cfg={"run_mode": "update", "crawler": {"auto_run_update_on_startup": False}},
            user_cfg={"run_mode": "update", "crawler": {"auto_run_update_on_startup": True}},
        )
        # 4) 不支持增量（仅 once），即便手动写入 true 也不得启动
        self._create_mock_plugin(
            "hunter",
            sort_order=3,
            modes=[{"id": "once", "title": "单轮捕猎"}],
            default_cfg={"run_mode": "once", "crawler": {"auto_run_update_on_startup": True}},
            user_cfg={"run_mode": "once", "crawler": {"auto_run_update_on_startup": True}},
        )

        self.db = MultiSourceDatabaseHub()
        self.thumbs = ThumbnailService(
            os.path.join(self.root, "thumbs"),
            os.path.join(self.root, "avatars"),
            cache_db_path=os.path.join(self.root, "thumbs_cache.db"),
        )
        self.pm = PluginManager(self.plugins_root, self.db, self.thumbs)

    async def asyncTearDown(self) -> None:
        await self.pm.shutdown_all()
        self.thumbs.close()
        self.db.close_all()
        self._tmp.cleanup()

    def _create_mock_plugin(
        self,
        pid: str,
        *,
        sort_order: int = 100,
        modes: list[dict],
        default_cfg: dict,
        user_cfg: dict | None = None,
    ) -> None:
        pdir = os.path.join(self.plugins_root, pid)
        os.makedirs(pdir, exist_ok=True)
        _write_json(
            os.path.join(pdir, "manifest.json"),
            {
                "id": pid,
                "source": pid,
                "name": pid.upper(),
                "short_name": pid.upper(),
                "badge": pid[:2].upper(),
                "version": "1.0.0",
                "description": "mock",
                "sort_order": sort_order,
                "modes": modes,
            },
        )
        _write_json(os.path.join(pdir, "default_config.json"), default_cfg)
        if user_cfg is not None:
            _write_json(os.path.join(pdir, "config.json"), user_cfg)
        with open(os.path.join(pdir, "plugin_runner.py"), "w", encoding="utf-8") as f:
            f.write(_MOCK_RUNNER_CODE)

    async def test_startup_runs_only_enabled_incremental_plugins_without_mutating_run_mode(self) -> None:
        seen_argv: dict[str, list[str]] = {}
        ready_ev = asyncio.Event()

        def on_seen(plugin, _inst, data):
            seen_argv[plugin.id] = list(data.get("argv") or [])
            if len(seen_argv) >= 2:
                ready_ev.set()

        self.pm.register_event_handler("startup_seen", on_seen)

        started = await self.pm.start_startup_incremental_plugins(stagger_sec=0.0)
        self.assertEqual(started, ["twitter", "ehentai"])

        await asyncio.wait_for(ready_ev.wait(), timeout=5.0)
        self.assertEqual(seen_argv["twitter"], ["--mode", "update"])
        self.assertEqual(seen_argv["ehentai"], ["--mode", "update"])
        self.assertNotIn("pixiv", seen_argv)
        self.assertNotIn("hunter", seen_argv)

        # twitter 原先保存的 run_mode="traverse" 不应被启动自动增量覆写
        twitter_cfg = self.pm.get_plugin("twitter").load_config()
        self.assertEqual(twitter_cfg.get("run_mode"), "traverse")

        # 再次调用时，已在运行的插件应跳过而非重复拉起
        started_again = await self.pm.start_startup_incremental_plugins(stagger_sec=0.0)
        self.assertEqual(started_again, [])

    async def test_daily_first_open_skips_same_day_and_runs_next_day(self) -> None:
        day = ["2026-12-21"]
        started_day1 = await self.pm.start_startup_incremental_plugins(
            stagger_sec=0.0,
            today_provider=lambda: day[0],
        )
        self.assertEqual(started_day1, ["twitter", "ehentai"])

        # 模拟关闭应用并重新打开（同一天）：已停止但今日已触发过，应全部跳过
        await self.pm.shutdown_all()
        started_same_day = await self.pm.start_startup_incremental_plugins(
            stagger_sec=0.0,
            today_provider=lambda: day[0],
        )
        self.assertEqual(started_same_day, [])
        tw_logs = list(self.pm.get_plugin("twitter").get_instance(DEFAULT_INSTANCE_ID).logs)
        self.assertTrue(any("2026-12-21" in l["message"] and "跳过" in l["message"] for l in tw_logs))

        # 模拟次日首次打开：应重新自动触发
        day[0] = "2026-12-22"
        started_day2 = await self.pm.start_startup_incremental_plugins(
            stagger_sec=0.0,
            today_provider=lambda: day[0],
        )
        self.assertEqual(started_day2, ["twitter", "ehentai"])

    async def test_failed_start_does_not_mark_today_and_corrupt_state_recovers(self) -> None:
        # 1) 损坏状态文件应静默降级为今日未触发并记录 WARN
        tw_state = os.path.join(os.path.dirname(self.pm.get_plugin("twitter").db_path), "startup_incremental_state.json")
        with open(tw_state, "w", encoding="utf-8") as f:
            f.write("{corrupt-json")

        # 2) 首次启动 twitter 抛异常，不得落盘今日日期；ehentai 正常启动并落盘
        orig_start = self.pm.start_plugin
        should_fail = [True]

        async def flaky_start(plugin_id: str, **kwargs):
            if plugin_id == "twitter" and should_fail[0]:
                raise RuntimeError("simulated transient failure")
            return await orig_start(plugin_id, **kwargs)

        self.pm.start_plugin = flaky_start  # type: ignore[method-assign]
        started_first = await self.pm.start_startup_incremental_plugins(
            stagger_sec=0.0,
            today_provider=lambda: "2026-12-21",
        )
        self.assertEqual(started_first, ["ehentai"])
        tw_logs = list(self.pm.get_plugin("twitter").get_instance(DEFAULT_INSTANCE_ID).logs)
        self.assertTrue(any(l["level"] == "WARN" and "读取每日增量启动状态失败" in l["message"] for l in tw_logs))

        # 3) 同一天再次打开，故障恢复后仅 twitter 重试成功，ehentai 保持跳过
        await self.pm.shutdown_all()
        should_fail[0] = False
        started_retry = await self.pm.start_startup_incremental_plugins(
            stagger_sec=0.0,
            today_provider=lambda: "2026-12-21",
        )
        self.assertEqual(started_retry, ["twitter"])

    async def test_stop_event_and_single_plugin_error_isolation(self) -> None:
        stop_ev = threading.Event()
        stop_ev.set()
        started_stopped = await self.pm.start_startup_incremental_plugins(
            stagger_sec=0.0,
            stop_event=stop_ev,
        )
        self.assertEqual(started_stopped, [])

        # 模拟首个启用插件启动报错时，其余启用插件仍能正常拉起
        orig_start = self.pm.start_plugin

        async def flaky_start(plugin_id: str, **kwargs):
            if plugin_id == "twitter":
                raise RuntimeError("simulated chrome failure")
            return await orig_start(plugin_id, **kwargs)

        self.pm.start_plugin = flaky_start  # type: ignore[method-assign]
        started = await self.pm.start_startup_incremental_plugins(stagger_sec=0.0)
        self.assertEqual(started, ["ehentai"])
        tw_logs = list(self.pm.get_plugin("twitter").get_instance(DEFAULT_INSTANCE_ID).logs)
        self.assertTrue(any(l["level"] == "WARN" and "simulated chrome failure" in l["message"] for l in tw_logs))

    async def test_server_startup_maintenance_pipeline_invokes_incremental_hook_in_order(self) -> None:
        snap_path = os.path.join(self.root, "bootstrap_snapshot.json")
        srv = PhanesDBCoreServer(
            host="127.0.0.1",
            http_port=0,
            ws_port=0,
            auto_scan_on_start=False,
            snapshot_path=snap_path,
        )
        try:
            call_order: list[str] = []

            async def fake_auto_sync(*, delay_sec: float = 0.0):
                call_order.append("auto_sync")

            async def fake_start_inc(*, stagger_sec: float = 0.0, stop_event=None):
                call_order.append("startup_incremental")
                return []

            async def fake_warmup(*, delay_sec: float = 0.0):
                call_order.append("warmup_fts")
                return {}

            srv._startup_auto_sync = AsyncMock(side_effect=fake_auto_sync)  # type: ignore[method-assign]
            srv.plugin_manager.start_startup_incremental_plugins = AsyncMock(side_effect=fake_start_inc)  # type: ignore[method-assign]
            srv._background_warmup_search_indexes = AsyncMock(side_effect=fake_warmup)  # type: ignore[method-assign]

            await srv._startup_maintenance_pipeline(
                sync_delay_sec=0.0,
                warmup_gap_sec=0.0,
                plugin_stagger_sec=0.0,
            )
            self.assertEqual(call_order, ["auto_sync", "startup_incremental", "warmup_fts"])
        finally:
            await srv.stop()


_BROWSER_HOOK_CODE = """
def inspect_crawl_readiness(config, *, cdp_connected=False, chrome_probed=False, target_kind=""):
    mode = str(((config or {}).get("crawler") or {}).get("crawl_mode") or "browser").strip().lower()
    if mode == "api":
        return {"ready": True, "auth_kind": "cookies", "reason": "api ok"}
    if cdp_connected or chrome_probed:
        return {"ready": True, "auth_kind": "browser", "reason": "browser ok"}
    return {"ready": False, "auth_kind": "browser", "reason": "browser offline"}
"""

_DOUYIN_ASYMMETRIC_HOOK_CODE = """
def inspect_crawl_readiness(config, *, cdp_connected=False, chrome_probed=False, target_kind=""):
    mode = str(((config or {}).get("crawler") or {}).get("crawl_mode") or "browser").strip().lower()
    if mode == "api":
        return {"ready": False, "auth_kind": "none", "reason": "need cookies"}
    if cdp_connected or chrome_probed:
        return {"ready": True, "auth_kind": "browser", "reason": "browser ok"}
    return {"ready": False, "auth_kind": "none", "reason": "browser offline"}
"""


class TestStartupIncrementalBrowserWait(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.plugins_root = os.path.join(self.root, "plugins")
        os.makedirs(self.plugins_root, exist_ok=True)
        self.db = MultiSourceDatabaseHub()
        self.thumbs = ThumbnailService(
            os.path.join(self.root, "thumbs"),
            os.path.join(self.root, "avatars"),
            cache_db_path=os.path.join(self.root, "thumbs_cache.db"),
        )

    def _build_pm(self, **kwargs) -> PluginManager:
        self.pm = PluginManager(self.plugins_root, self.db, self.thumbs, **kwargs)
        return self.pm

    async def asyncTearDown(self) -> None:
        if hasattr(self, "pm") and self.pm is not None:
            await self.pm.shutdown_all()
        self.thumbs.close()
        self.db.close_all()
        self._tmp.cleanup()

    def _create_plugin(
        self,
        pid: str,
        *,
        sort_order: int = 10,
        supports_browser_probe: bool = False,
        hook_code: str | None = None,
        default_cfg: dict | None = None,
        user_cfg: dict | None = None,
    ) -> None:
        pdir = os.path.join(self.plugins_root, pid)
        os.makedirs(pdir, exist_ok=True)
        _write_json(
            os.path.join(pdir, "manifest.json"),
            {
                "id": pid,
                "source": pid,
                "name": pid.upper(),
                "short_name": pid.upper(),
                "badge": pid[:2].upper(),
                "version": "1.0.0",
                "description": "mock",
                "sort_order": sort_order,
                "supports_browser_probe": supports_browser_probe,
                "modes": [{"id": "update", "title": "增量模式"}],
            },
        )
        _write_json(
            os.path.join(pdir, "default_config.json"),
            default_cfg or {"run_mode": "update", "crawler": {"auto_run_update_on_startup": False, "crawl_mode": "browser"}},
        )
        if user_cfg is not None:
            _write_json(os.path.join(pdir, "config.json"), user_cfg)
        with open(os.path.join(pdir, "plugin_runner.py"), "w", encoding="utf-8") as f:
            f.write(_MOCK_RUNNER_CODE)
        if hook_code is not None:
            with open(os.path.join(pdir, "core_hooks.py"), "w", encoding="utf-8") as f:
                f.write(hook_code)

    def _state_path(self, pid: str) -> str:
        return os.path.join(os.path.dirname(self.pm.get_plugin(pid).db_path), "startup_incremental_state.json")

    def _read_state_date(self, pid: str) -> str | None:
        path = self._state_path(pid)
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f).get("last_triggered_date")

    async def test_plugin_requires_debug_browser_sensitivity_and_fallback(self) -> None:
        self._create_plugin("p_nobrowser", supports_browser_probe=False, hook_code=_BROWSER_HOOK_CODE)
        self._create_plugin("p_browser", supports_browser_probe=True, hook_code=_BROWSER_HOOK_CODE)
        self._create_plugin("p_asym", supports_browser_probe=True, hook_code=_DOUYIN_ASYMMETRIC_HOOK_CODE)
        self._create_plugin("p_nohook", supports_browser_probe=True, hook_code=None)
        pm = self._build_pm()

        self.assertFalse(plugin_requires_debug_browser(pm.get_plugin("p_nobrowser"), {"crawler": {"crawl_mode": "browser"}}))
        self.assertTrue(plugin_requires_debug_browser(pm.get_plugin("p_browser"), {"crawler": {"crawl_mode": "browser"}}))
        self.assertFalse(plugin_requires_debug_browser(pm.get_plugin("p_browser"), {"crawler": {"crawl_mode": "api"}}))
        # 不对称离线返回（auth_kind="none"）也能通过探活敏感度识别依赖调试浏览器
        self.assertTrue(plugin_requires_debug_browser(pm.get_plugin("p_asym"), {"crawler": {"crawl_mode": "browser"}}))
        self.assertFalse(plugin_requires_debug_browser(pm.get_plugin("p_asym"), {"crawler": {"crawl_mode": "api"}}))
        # 无 hook 时兜底判断 crawl_mode != "api"
        self.assertTrue(plugin_requires_debug_browser(pm.get_plugin("p_nohook"), {"crawler": {"crawl_mode": "browser"}}))
        self.assertFalse(plugin_requires_debug_browser(pm.get_plugin("p_nohook"), {"crawler": {"crawl_mode": "api"}}))

    def test_real_twitter_and_douyin_offline_readiness_and_browser_detection(self) -> None:
        from plugins.douyin.core_hooks import inspect_crawl_readiness as douyin_readiness
        from plugins.twitter.core_hooks import inspect_crawl_readiness as twitter_readiness

        cfg = {"crawler": {"crawl_mode": "browser"}}
        tw_res = twitter_readiness(cfg, cdp_connected=False, chrome_probed=False)
        dy_res = douyin_readiness(cfg, cdp_connected=False, chrome_probed=False)
        self.assertFalse(tw_res["ready"])
        self.assertEqual(tw_res["auth_kind"], "browser")
        self.assertFalse(dy_res["ready"])
        self.assertEqual(dy_res["auth_kind"], "none")

        class _StubPlugin:
            def __init__(self, hook_fn) -> None:
                self.manifest = {"supports_browser_probe": True}
                self._hook_fn = hook_fn

            def get_hooks(self) -> dict:
                return {"inspect_crawl_readiness": self._hook_fn}

        self.assertTrue(plugin_requires_debug_browser(_StubPlugin(twitter_readiness), cfg))
        self.assertTrue(plugin_requires_debug_browser(_StubPlugin(douyin_readiness), cfg))

    async def test_offline_browser_defers_without_writing_state_and_auto_starts_on_wake(self) -> None:
        self._create_plugin(
            "twitter",
            sort_order=0,
            supports_browser_probe=True,
            hook_code=_BROWSER_HOOK_CODE,
            user_cfg={"crawler": {"auto_run_update_on_startup": True, "crawl_mode": "browser"}},
        )
        self._create_plugin(
            "ehentai",
            sort_order=1,
            supports_browser_probe=False,
            user_cfg={"crawler": {"auto_run_update_on_startup": True}},
        )
        pm = self._build_pm()
        pm._startup_inc_poll_interval_sec = 30.0
        probe_online = [False]

        def fake_probe(addr: str, user_data_dir: str = "") -> dict:
            return {"ready": probe_online[0], "addr": addr, "mode": "http_json_version" if probe_online[0] else "offline", "browser": "Chrome" if probe_online[0] else ""}

        with patch("core.plugin_manager.manager.probe_chrome_port_passive", side_effect=fake_probe):
            started = await pm.start_startup_incremental_plugins(stagger_sec=0.0, today_provider=lambda: "2026-12-28")
            self.assertEqual(started, ["ehentai"])
            self.assertEqual(self._read_state_date("ehentai"), "2026-12-28")
            self.assertFalse(os.path.exists(self._state_path("twitter")))
            self.assertIn("twitter", pm._startup_inc_pending)
            self.assertFalse(pm.get_plugin("twitter").get_instance(DEFAULT_INSTANCE_ID).is_running())

            # 重复调用不会刷出第二条等待 INFO 日志
            await pm.start_startup_incremental_plugins(stagger_sec=0.0, today_provider=lambda: "2026-12-28")
            tw_logs = list(pm.get_plugin("twitter").get_instance(DEFAULT_INSTANCE_ID).logs)
            wait_logs = [l for l in tw_logs if "正在后台安静等待浏览器就绪" in l["message"]]
            self.assertEqual(len(wait_logs), 1)
            self.assertTrue(all(l["level"] == "INFO" for l in tw_logs))

            # 模拟调试浏览器启动 + CDP 状态变化零延迟唤醒
            watcher = pm._startup_inc_watcher_task
            self.assertIsNotNone(watcher)
            probe_online[0] = True
            pm.on_cdp_status_changed()
            await asyncio.wait_for(watcher, timeout=5.0)

        self.assertTrue(pm.get_plugin("twitter").get_instance(DEFAULT_INSTANCE_ID).is_running())
        self.assertEqual(self._read_state_date("twitter"), "2026-12-28")
        self.assertEqual(pm._startup_inc_pending, {})
        self.assertIsNone(pm._startup_inc_watcher_task)

    async def test_api_mode_starts_immediately_without_waiting(self) -> None:
        self._create_plugin(
            "twitter",
            supports_browser_probe=True,
            hook_code=_BROWSER_HOOK_CODE,
            user_cfg={"crawler": {"auto_run_update_on_startup": True, "crawl_mode": "api"}},
        )
        pm = self._build_pm()

        with patch("core.plugin_manager.manager.probe_chrome_port_passive") as mock_probe:
            started = await pm.start_startup_incremental_plugins(stagger_sec=0.0, today_provider=lambda: "2026-12-28")
            mock_probe.assert_not_called()

        self.assertEqual(started, ["twitter"])
        self.assertEqual(self._read_state_date("twitter"), "2026-12-28")
        self.assertEqual(pm._startup_inc_pending, {})
        self.assertIsNone(pm._startup_inc_watcher_task)

    async def test_multi_plugin_same_addr_deduplicates_passive_probe_and_staggers(self) -> None:
        self._create_plugin(
            "twitter",
            sort_order=0,
            supports_browser_probe=True,
            hook_code=_BROWSER_HOOK_CODE,
            user_cfg={"crawler": {"auto_run_update_on_startup": True, "crawl_mode": "browser"}, "browser": {"chrome_debug_addr": "127.0.0.1:9222"}},
        )
        self._create_plugin(
            "douyin",
            sort_order=1,
            supports_browser_probe=True,
            hook_code=_DOUYIN_ASYMMETRIC_HOOK_CODE,
            user_cfg={"crawler": {"auto_run_update_on_startup": True, "crawl_mode": "browser"}, "browser": {"chrome_debug_addr": "http://localhost:9222/"}},
        )
        pm = self._build_pm()
        pm._startup_inc_poll_interval_sec = 30.0
        probe_calls: list[tuple[str, str]] = []
        probe_online = [False]
        start_order: list[str] = []
        orig_start = pm.start_plugin

        async def recording_start(pid: str, **kwargs):
            start_order.append(pid)
            return await orig_start(pid, **kwargs)

        def fake_probe(addr: str, user_data_dir: str = "") -> dict:
            probe_calls.append((addr, user_data_dir))
            return {"ready": probe_online[0], "addr": addr, "mode": "http_json_version" if probe_online[0] else "offline", "browser": ""}

        pm.start_plugin = recording_start  # type: ignore[method-assign]
        with patch("core.plugin_manager.manager.probe_chrome_port_passive", side_effect=fake_probe):
            started = await pm.start_startup_incremental_plugins(stagger_sec=0.05, today_provider=lambda: "2026-12-28")
            self.assertEqual(started, [])
            # 初始阶段两插件同地址仅被动探测 1 次
            self.assertEqual(len(probe_calls), 1)
            self.assertEqual(set(pm._startup_inc_pending.keys()), {"twitter", "douyin"})

            probe_online[0] = True
            watcher = pm._startup_inc_watcher_task
            self.assertIsNotNone(watcher)
            pm.on_cdp_status_changed()
            await asyncio.wait_for(watcher, timeout=5.0)

        # watcher 唤醒轮次也仅被动探测 1 次（总计 2 次）
        self.assertEqual(len(probe_calls), 2)
        self.assertEqual(start_order, ["twitter", "douyin"])
        self.assertEqual(self._read_state_date("twitter"), "2026-12-28")
        self.assertEqual(self._read_state_date("douyin"), "2026-12-28")

    async def test_manual_stop_and_manual_start_cancel_wait(self) -> None:
        self._create_plugin(
            "twitter",
            sort_order=0,
            supports_browser_probe=True,
            hook_code=_BROWSER_HOOK_CODE,
            user_cfg={"crawler": {"auto_run_update_on_startup": True, "crawl_mode": "browser"}},
        )
        self._create_plugin(
            "douyin",
            sort_order=1,
            supports_browser_probe=True,
            hook_code=_BROWSER_HOOK_CODE,
            user_cfg={"crawler": {"auto_run_update_on_startup": True, "crawl_mode": "browser"}},
        )
        pm = self._build_pm()
        pm._startup_inc_poll_interval_sec = 30.0
        probe_online = [False]

        def fake_probe(addr: str, user_data_dir: str = "") -> dict:
            return {"ready": probe_online[0], "addr": addr, "mode": "offline", "browser": ""}

        with patch("core.plugin_manager.manager.probe_chrome_port_passive", side_effect=fake_probe):
            await pm.start_startup_incremental_plugins(stagger_sec=0.0, today_provider=lambda: "2026-12-28")
            self.assertEqual(set(pm._startup_inc_pending.keys()), {"twitter", "douyin"})

            # 用户显式停止 twitter -> 从待等集合移出
            await pm.stop_plugin("twitter")
            self.assertNotIn("twitter", pm._startup_inc_pending)
            # 用户手动启动 douyin -> 从待等集合移出
            await pm.start_plugin("douyin", mode="update", persist_mode=False)
            self.assertNotIn("douyin", pm._startup_inc_pending)

            watcher = pm._startup_inc_watcher_task
            probe_online[0] = True
            pm.on_cdp_status_changed()
            if watcher is not None:
                await asyncio.wait_for(watcher, timeout=5.0)

        self.assertFalse(pm.get_plugin("twitter").get_instance(DEFAULT_INSTANCE_ID).is_running())
        self.assertFalse(os.path.exists(self._state_path("twitter")))

    async def test_config_change_while_waiting_updates_behavior(self) -> None:
        self._create_plugin(
            "p_disable",
            sort_order=0,
            supports_browser_probe=True,
            hook_code=_BROWSER_HOOK_CODE,
            user_cfg={"crawler": {"auto_run_update_on_startup": True, "crawl_mode": "browser"}},
        )
        self._create_plugin(
            "p_to_api",
            sort_order=1,
            supports_browser_probe=True,
            hook_code=_BROWSER_HOOK_CODE,
            user_cfg={"crawler": {"auto_run_update_on_startup": True, "crawl_mode": "browser"}},
        )
        self._create_plugin(
            "p_readdr",
            sort_order=2,
            supports_browser_probe=True,
            hook_code=_BROWSER_HOOK_CODE,
            user_cfg={"crawler": {"auto_run_update_on_startup": True, "crawl_mode": "browser"}, "browser": {"chrome_debug_addr": "127.0.0.1:9222"}},
        )
        pm = self._build_pm()
        pm._startup_inc_poll_interval_sec = 30.0
        probed_addrs: list[str] = []

        def fake_probe(addr: str, user_data_dir: str = "") -> dict:
            probed_addrs.append(addr)
            return {"ready": addr == "127.0.0.1:9333", "addr": addr, "mode": "http_json_version", "browser": "Chrome"}

        with patch("core.plugin_manager.manager.probe_chrome_port_passive", side_effect=fake_probe):
            await pm.start_startup_incremental_plugins(stagger_sec=0.0, today_provider=lambda: "2026-12-28")
            self.assertEqual(set(pm._startup_inc_pending.keys()), {"p_disable", "p_to_api", "p_readdr"})

            # 1) 关闭自启 2) 切到 api 模式 3) 改探新地址 127.0.0.1:9333
            pm.get_plugin("p_disable").save_config({"crawler": {"auto_run_update_on_startup": False}})
            pm.get_plugin("p_to_api").save_config({"crawler": {"crawl_mode": "api"}})
            pm.get_plugin("p_readdr").save_config({"browser": {"chrome_debug_addr": "127.0.0.1:9333"}})

            watcher = pm._startup_inc_watcher_task
            self.assertIsNotNone(watcher)
            pm.on_cdp_status_changed()
            await asyncio.wait_for(watcher, timeout=5.0)

        self.assertIn("127.0.0.1:9333", probed_addrs)
        self.assertFalse(pm.get_plugin("p_disable").get_instance(DEFAULT_INSTANCE_ID).is_running())
        self.assertTrue(pm.get_plugin("p_to_api").get_instance(DEFAULT_INSTANCE_ID).is_running())
        self.assertTrue(pm.get_plugin("p_readdr").get_instance(DEFAULT_INSTANCE_ID).is_running())

    async def test_shutdown_all_and_stop_event_cancel_watcher_cleanly(self) -> None:
        self._create_plugin(
            "twitter",
            supports_browser_probe=True,
            hook_code=_BROWSER_HOOK_CODE,
            user_cfg={"crawler": {"auto_run_update_on_startup": True, "crawl_mode": "browser"}},
        )
        pm = self._build_pm()
        pm._startup_inc_poll_interval_sec = 30.0
        stop_ev = threading.Event()

        with patch(
            "core.plugin_manager.manager.probe_chrome_port_passive",
            return_value={"ready": False, "addr": "127.0.0.1:9222", "mode": "offline", "browser": ""},
        ):
            await pm.start_startup_incremental_plugins(stagger_sec=0.0, stop_event=stop_ev, today_provider=lambda: "2026-12-28")
            self.assertIsNotNone(pm._startup_inc_watcher_task)
            await asyncio.wait_for(pm.shutdown_all(), timeout=2.0)
            self.assertIsNone(pm._startup_inc_watcher_task)
            self.assertEqual(pm._startup_inc_pending, {})

        # 模拟 probe 返回期间 stop_event 置位：watcher 立即退出且不启动插件
        def probe_sets_stop(addr: str, user_data_dir: str = "") -> dict:
            stop_ev.set()
            return {"ready": True, "addr": addr, "mode": "http_json_version", "browser": "Chrome"}

        pm._startup_inc_stop_event = stop_ev
        pm._startup_inc_pending["twitter"] = {"enqueued_at": 0.0, "addr": "127.0.0.1:9222", "user_data_dir": ""}
        with patch("core.plugin_manager.manager.probe_chrome_port_passive", side_effect=probe_sets_stop):
            await asyncio.wait_for(pm._run_startup_incremental_watcher(initial_wait=False), timeout=2.0)
        self.assertFalse(pm.get_plugin("twitter").get_instance(DEFAULT_INSTANCE_ID).is_running())
        self.assertEqual(pm._startup_inc_pending, {})

    async def test_midnight_rollover_writes_new_date_and_respects_external_mark(self) -> None:
        self._create_plugin(
            "twitter",
            sort_order=0,
            supports_browser_probe=True,
            hook_code=_BROWSER_HOOK_CODE,
            user_cfg={"crawler": {"auto_run_update_on_startup": True, "crawl_mode": "browser"}},
        )
        self._create_plugin(
            "douyin",
            sort_order=1,
            supports_browser_probe=True,
            hook_code=_BROWSER_HOOK_CODE,
            user_cfg={"crawler": {"auto_run_update_on_startup": True, "crawl_mode": "browser"}},
        )
        pm = self._build_pm()
        pm._startup_inc_poll_interval_sec = 30.0
        day = ["2026-12-27"]
        probe_online = [False]

        def fake_probe(addr: str, user_data_dir: str = "") -> dict:
            return {"ready": probe_online[0], "addr": addr, "mode": "http_json_version" if probe_online[0] else "offline", "browser": ""}

        with patch("core.plugin_manager.manager.probe_chrome_port_passive", side_effect=fake_probe):
            await pm.start_startup_incremental_plugins(stagger_sec=0.0, today_provider=lambda: day[0])
            self.assertFalse(os.path.exists(self._state_path("twitter")))

            # 跨午夜：日期翻转为 2026-12-28；同时外部已为 douyin 写入 2026-12-28
            day[0] = "2026-12-28"
            _write_json(self._state_path("douyin"), {"last_triggered_date": "2026-12-28"})
            probe_online[0] = True
            watcher = pm._startup_inc_watcher_task
            self.assertIsNotNone(watcher)
            pm.on_cdp_status_changed()
            await asyncio.wait_for(watcher, timeout=5.0)

        self.assertTrue(pm.get_plugin("twitter").get_instance(DEFAULT_INSTANCE_ID).is_running())
        self.assertEqual(self._read_state_date("twitter"), "2026-12-28")
        self.assertFalse(pm.get_plugin("douyin").get_instance(DEFAULT_INSTANCE_ID).is_running())

    async def test_cdp_status_provider_passes_per_plugin_addr_and_keeps_connected_peer(self) -> None:
        self._create_plugin(
            "twitter",
            sort_order=0,
            supports_browser_probe=True,
            hook_code=_BROWSER_HOOK_CODE,
            user_cfg={
                "crawler": {"auto_run_update_on_startup": True, "crawl_mode": "browser"},
                "browser": {"chrome_debug_addr": "127.0.0.1:9222"},
                "paths": {"chrome_user_path": "C:/profiles/a"},
            },
        )
        self._create_plugin(
            "douyin",
            sort_order=1,
            supports_browser_probe=True,
            hook_code=_BROWSER_HOOK_CODE,
            user_cfg={
                "crawler": {"auto_run_update_on_startup": True, "crawl_mode": "browser"},
                "browser": {"chrome_debug_addr": "127.0.0.1:9333"},
                "paths": {"chrome_user_path": "C:/profiles/b"},
            },
        )
        seen_calls: list[tuple[str, str]] = []

        def provider(addr: str = "127.0.0.1:9222", user_data_dir: str = "") -> bool:
            seen_calls.append((addr, user_data_dir))
            return addr == "127.0.0.1:9333"

        pm = self._build_pm(cdp_status_provider=provider)
        pm.get_plugin("twitter")._last_env = {"ready": True, "mode": "cdp_hub", "addr": "127.0.0.1:9222"}
        pm.get_plugin("douyin")._last_env = {"ready": True, "mode": "cdp_hub", "addr": "127.0.0.1:9333"}
        pm.on_cdp_status_changed({"connected": False})

        self.assertIn(("127.0.0.1:9222", "C:/profiles/a"), seen_calls)
        self.assertIn(("127.0.0.1:9333", "C:/profiles/b"), seen_calls)
        self.assertFalse(pm.get_plugin("twitter")._last_env["ready"])
        self.assertTrue(pm.get_plugin("douyin")._last_env["ready"])
        # 验证零参 provider 兼容
        self.assertTrue(call_cdp_status_provider(lambda: {"connected": True}, "127.0.0.1:9333", "C:/profiles/b"))

    def test_probe_chrome_port_passive_checks_beta_dev_edge_paths(self) -> None:
        fake_local = os.path.join(self.root, "LocalAppData")
        edge_port_file = os.path.join(fake_local, "Microsoft", "Edge", "User Data", "DevToolsActivePort")
        os.makedirs(os.path.dirname(edge_port_file), exist_ok=True)
        with open(edge_port_file, "w", encoding="utf-8") as f:
            f.write("9555\n/devtools/browser/fake\n")

        with (
            patch.dict(os.environ, {"LOCALAPPDATA": fake_local}, clear=False),
            patch("core.plugin_manager.helpers.urllib.request.build_opener") as mock_opener,
            patch("core.plugin_manager.helpers.socket.create_connection") as mock_conn,
        ):
            mock_opener.return_value.open.side_effect = OSError("refused")
            mock_conn.return_value.__enter__.return_value = object()
            res = probe_chrome_port_passive("127.0.0.1:9222")

        self.assertTrue(res["ready"])
        self.assertEqual(res["mode"], "devtools_active_port")
        self.assertEqual(res["addr"], "127.0.0.1:9555")


if __name__ == "__main__":
    unittest.main()
