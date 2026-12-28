"""离线回归与故障注入测试：Core 前置连接调试浏览器后再启动爬虫 (tests/test_core_browser_preconnect.py)。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from typing import Any

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core.cdp_hub import CDPHub
from core.db import MultiSourceDatabaseHub
from core.plugin_manager import DEFAULT_INSTANCE_ID, PluginManager
from core.thumbs import ThumbnailService
from tests.test_cdp_hub import _MockChromeCDPServer

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

_BROWSER_HOOK_CODE = """
def inspect_crawl_readiness(config, *, cdp_connected=False, chrome_probed=False, target_kind=""):
    mode = str(((config or {}).get("crawler") or {}).get("crawl_mode") or "browser").strip().lower()
    if mode == "api":
        return {"ready": True, "auth_kind": "cookies", "reason": "接口模式就绪"}
    if cdp_connected:
        return {"ready": True, "auth_kind": "browser", "reason": "已连接浏览器"}
    if chrome_probed:
        return {"ready": True, "auth_kind": "browser", "reason": "检测到浏览器端口"}
    return {"ready": False, "auth_kind": "none", "reason": "请先启动调试浏览器"}
"""

_HUB_CHECK_RUNNER_CODE = f"""
import asyncio, json, os, sys
sys.path.insert(0, {_PROJECT_ROOT!r})
from core.cdp_hub import open_cdp_connection

def emit(etype, data):
    sys.stdout.write("@@EVENT@@" + json.dumps({{"type": etype, "data": data}}, ensure_ascii=False) + "\\n")
    sys.stdout.flush()

async def main():
    emit("runner_started", {{"pid": os.getpid()}})
    if os.environ.get("PHANES_CDP_HUB_URL") and os.environ.get("PHANES_CDP_HUB_TOKEN"):
        ws, ws_url, reused = await open_cdp_connection("127.0.0.1:9222", open_timeout=10.0)
        emit("hub_attached", {{"ws_url": ws_url, "reused": reused}})
        await ws.close()
    loop = asyncio.get_running_loop()
    def _wait_stop():
        for raw in sys.stdin:
            if raw.strip() == "STOP":
                break
    await loop.run_in_executor(None, _wait_stop)

asyncio.run(main())
"""


def _write_json(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


class TestCoreBrowserPreconnect(unittest.IsolatedAsyncioTestCase):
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
        self.pms: list[PluginManager] = []

    async def asyncTearDown(self) -> None:
        for pm in self.pms:
            await pm.shutdown_all()
        self.thumbs.close()
        self.db.close_all()
        self._tmp.cleanup()

    def _create_plugin(
        self,
        pid: str = "mockbrowser",
        *,
        crawl_mode: str = "browser",
        runner_code: str = _HUB_CHECK_RUNNER_CODE,
    ) -> None:
        pdir = os.path.join(self.plugins_root, pid)
        os.makedirs(pdir, exist_ok=True)
        _write_json(
            os.path.join(pdir, "manifest.json"),
            {
                "id": pid,
                "source": pid,
                "name": pid.capitalize(),
                "entry": "plugin_runner.py",
                "db_file": f"data/{pid}.db",
                "supports_browser_probe": True,
                "supports_single_creator_crawl": True,
                "modes": [{"id": "update", "title": "增量模式"}],
            },
        )
        _write_json(
            os.path.join(pdir, "default_config.json"),
            {
                "run_mode": "update",
                "crawler": {"crawl_mode": crawl_mode},
                "browser": {"chrome_debug_addr": "127.0.0.1:9222"},
                "paths": {"chrome_user_path": ""},
            },
        )
        _write_json(
            os.path.join(pdir, "config.json"),
            {
                "run_mode": "update",
                "crawler": {"crawl_mode": crawl_mode},
                "browser": {"chrome_debug_addr": "127.0.0.1:9222"},
                "paths": {"chrome_user_path": ""},
            },
        )
        with open(os.path.join(pdir, "core_hooks.py"), "w", encoding="utf-8") as f:
            f.write(_BROWSER_HOOK_CODE)
        with open(os.path.join(pdir, "plugin_runner.py"), "w", encoding="utf-8") as f:
            f.write(runner_code)

    async def test_core_connects_cdphub_before_spawning_and_spider_reuses(self) -> None:
        """端到端：未连接时由 Core 经 CDPHub 先建连，建连成功后再拉起子进程且子进程复用连接。"""
        self._create_plugin("douyin_mock", crawl_mode="browser")
        mock_chrome = _MockChromeCDPServer()
        await mock_chrome.start()
        allow_connect = asyncio.Event()
        connect_entered = asyncio.Event()

        async def gated_connector(ws_url: str, open_timeout: float):
            connect_entered.set()
            await allow_connect.wait()
            from websockets.asyncio.client import connect as ws_connect

            return await ws_connect(ws_url, max_size=None, open_timeout=open_timeout, ping_interval=None, proxy=None)

        hub = CDPHub(
            ws_url_resolver=lambda addr, udir: mock_chrome.ws_url,
            upstream_connector=gated_connector,
        )
        await hub.start()
        try:
            events: list[tuple[str, dict[str, Any]]] = []
            attached_ev = asyncio.Event()

            pm = PluginManager(
                self.plugins_root,
                self.db,
                self.thumbs,
                extra_env_provider=lambda: {
                    "PHANES_CDP_HUB_URL": hub.ws_url,
                    "PHANES_CDP_HUB_TOKEN": hub.token,
                },
                cdp_status_provider=hub.has_connected_upstream,
                cdp_connector=hub.acquire_upstream,
            )
            pm._browser_connect_retry_sec = 0.05
            self.pms.append(pm)

            def on_started(_p, _i, data):
                events.append(("runner_started", data))

            def on_attached(_p, _i, data):
                events.append(("hub_attached", data))
                attached_ev.set()

            pm.register_event_handler("runner_started", on_started)
            pm.register_event_handler("hub_attached", on_attached)

            # 1) 启动插件立即返回（不阻塞 UI），此时 Core 正在连接浏览器，子进程尚未拉起
            st = await pm.start_plugin("douyin_mock", mode="update", persist_mode=False)
            self.assertEqual(st["state"], "running")
            await asyncio.wait_for(connect_entered.wait(), timeout=3.0)

            inst = pm.get_plugin("douyin_mock").get_instance(DEFAULT_INSTANCE_ID)
            self.assertTrue(inst.is_running())
            self.assertIsNone(inst.process)
            self.assertEqual(events, [])

            # 2) 放行浏览器授权 -> Core 连接成功 -> 拉起子进程 -> 子进程直接复用 Core 连接
            allow_connect.set()
            await asyncio.wait_for(attached_ev.wait(), timeout=8.0)

            self.assertIsNotNone(inst.process)
            self.assertTrue(hub.has_connected_upstream("127.0.0.1:9222"))
            self.assertEqual(mock_chrome.connect_count, 1)
            attached = [d for et, d in events if et == "hub_attached"]
            self.assertEqual(len(attached), 1)
            self.assertTrue(attached[0]["reused"])
        finally:
            await hub.stop()
            await mock_chrome.stop()

    async def test_retry_on_offline_and_handshake_timeout_without_crashing_spider(self) -> None:
        """故障注入：浏览器未开与握手超时时，Core 持续重试而不拉起报错退出的爬虫子进程。"""
        self._create_plugin("douyin_retry", crawl_mode="browser")
        attempts = 0
        connected = [False]
        started_ev = asyncio.Event()

        async def flaky_connector(addr: str, user_dir: str = "", *, open_timeout: float = 60.0):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ConnectionError("无法连接 Chrome 调试端口 (127.0.0.1:9222)")
            if attempts == 2:
                raise TimeoutError("timed out during opening handshake")
            connected[0] = True
            return object(), False

        pm = PluginManager(
            self.plugins_root,
            self.db,
            self.thumbs,
            cdp_status_provider=lambda addr="", udir="": connected[0],
            cdp_connector=flaky_connector,
        )
        pm._browser_connect_retry_sec = 0.05
        self.pms.append(pm)
        pm.register_event_handler("runner_started", lambda _p, _i, _d: started_ev.set())

        await pm.start_plugin("douyin_retry", mode="update", persist_mode=False)
        await asyncio.wait_for(started_ev.wait(), timeout=8.0)

        self.assertEqual(attempts, 3)
        inst = pm.get_plugin("douyin_retry").get_instance(DEFAULT_INSTANCE_ID)
        self.assertIsNotNone(inst.process)
        self.assertTrue(inst.is_running())
        msgs = [l["message"] for l in pm.get_plugin("douyin_retry").logs]
        self.assertTrue(any("暂未连上调试浏览器" in m for m in msgs))
        self.assertTrue(any("远程调试授权超时" in m for m in msgs))
        self.assertTrue(any("核心已成功连接调试浏览器" in m for m in msgs))

    async def test_stop_plugin_cancels_browser_connect_without_spawning_spider(self) -> None:
        """故障注入：等待浏览器连接期间点击停止，立即取消连接且绝不启动子进程。"""
        self._create_plugin("douyin_cancel", crawl_mode="browser")
        in_connect = asyncio.Event()
        cancelled_ev = asyncio.Event()
        spawned = [False]

        async def hanging_connector(addr: str, user_dir: str = "", *, open_timeout: float = 60.0):
            in_connect.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled_ev.set()
                raise

        pm = PluginManager(
            self.plugins_root,
            self.db,
            self.thumbs,
            cdp_status_provider=lambda addr="", udir="": False,
            cdp_connector=hanging_connector,
        )
        self.pms.append(pm)
        pm.register_event_handler("runner_started", lambda _p, _i, _d: spawned.__setitem__(0, True))

        await pm.start_plugin("douyin_cancel", mode="update", persist_mode=False)
        await asyncio.wait_for(in_connect.wait(), timeout=3.0)

        st = await pm.stop_plugin("douyin_cancel")
        await asyncio.wait_for(cancelled_ev.wait(), timeout=2.0)

        inst = pm.get_plugin("douyin_cancel").get_instance(DEFAULT_INSTANCE_ID)
        self.assertEqual(st["state"], "stopped")
        self.assertFalse(inst.is_running())
        self.assertIsNone(inst.process)
        self.assertIsNone(inst.connect_task)
        self.assertFalse(spawned[0])

    async def test_already_connected_and_api_mode_bypass_preconnect_wait(self) -> None:
        """已连接浏览器或切换为接口模式时，无需等待建连直接拉起子进程。"""
        self._create_plugin("p_connected", crawl_mode="browser")
        self._create_plugin("p_api", crawl_mode="api")
        connector_calls = 0

        async def counting_connector(addr: str, user_dir: str = "", *, open_timeout: float = 60.0):
            nonlocal connector_calls
            connector_calls += 1
            return object(), True

        pm = PluginManager(
            self.plugins_root,
            self.db,
            self.thumbs,
            cdp_status_provider=lambda addr="", udir="": True,
            cdp_connector=counting_connector,
        )
        self.pms.append(pm)

        await pm.start_plugin("p_connected", mode="update", persist_mode=False)
        await pm.start_plugin("p_api", mode="update", persist_mode=False)

        self.assertEqual(connector_calls, 0)
        self.assertIsNotNone(pm.get_plugin("p_connected").get_instance(DEFAULT_INSTANCE_ID).process)
        self.assertIsNotNone(pm.get_plugin("p_api").get_instance(DEFAULT_INSTANCE_ID).process)

    async def test_hub_shutdown_error_aborts_connect_cleanly(self) -> None:
        """故障注入：CDP Hub 关闭时，等待连接优雅终止并回落 stopped 态。"""
        self._create_plugin("douyin_hub_stop", crawl_mode="browser")

        async def closing_connector(addr: str, user_dir: str = "", *, open_timeout: float = 60.0):
            raise ConnectionError("CDP Hub 正在关闭")

        pm = PluginManager(
            self.plugins_root,
            self.db,
            self.thumbs,
            cdp_status_provider=lambda addr="", udir="": False,
            cdp_connector=closing_connector,
        )
        self.pms.append(pm)

        await pm.start_plugin("douyin_hub_stop", mode="update", persist_mode=False)
        inst = pm.get_plugin("douyin_hub_stop").get_instance(DEFAULT_INSTANCE_ID)
        if inst.connect_task is not None:
            await asyncio.wait_for(inst.connect_task, timeout=3.0)

        self.assertEqual(inst.status["state"], "stopped")
        self.assertFalse(inst.is_running())
        self.assertIsNone(inst.process)


if __name__ == "__main__":
    unittest.main()
