"""阶段 1 离线测试：PluginManager 多子进程槽位、密钥脱敏防覆盖、跨子进程域名限速协调。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import httpx

from core.creeper._downloader import Slot
from core.db import MediaDatabase
from core.plugin_manager import (
    DEFAULT_INSTANCE_ID,
    ManagedPlugin,
    PluginManager,
    SECRET_MASK_SENTINEL,
)
from core.ratelimit import HostRateLimitCoordinator
from core.server import PhanesDBCoreServer
from core.thumbs import ThumbnailService


_MOCK_RUNNER_CODE = """
import json, os, sys, time

def emit(etype, data):
    sys.stdout.write("@@EVENT@@" + json.dumps({"type": etype, "data": data}, ensure_ascii=False) + "\\n")
    sys.stdout.flush()

iid = os.environ.get("PHANES_INSTANCE_ID", "default")
rl_url = os.environ.get("PHANES_RATELIMIT_URL", "")
emit("custom_ready", {"instance_id": iid, "argv": sys.argv[1:], "has_rl": bool(rl_url)})

for raw in sys.stdin:
    cmd = raw.strip()
    if cmd == "STOP":
        emit("custom_ack", {"instance_id": iid, "cmd": "STOP"})
        break
    emit("custom_ack", {"instance_id": iid, "cmd": cmd})
"""


class TestPluginManagerMultiInstance(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.plugins_root = os.path.join(self.root, "plugins")
        self.plugin_dir = os.path.join(self.plugins_root, "mock_hunter")
        os.makedirs(self.plugin_dir, exist_ok=True)

        with open(os.path.join(self.plugin_dir, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "id": "mock_hunter",
                    "source": "mock_hunter",
                    "name": "模拟捕猎插件",
                    "short_name": "捕猎",
                    "badge": "H",
                    "version": "1.0.0",
                    "description": "test multi-instance",
                    "modes": [{"id": "once", "title": "单轮", "description": "test"}],
                },
                f,
                ensure_ascii=False,
            )

        with open(os.path.join(self.plugin_dir, "default_config.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "run_mode": "once",
                    "vlm": {"api_key": "", "endpoint": "https://example.local"},
                    "runtime": {"write_session_tags": True},
                },
                f,
                ensure_ascii=False,
            )

        with open(os.path.join(self.plugin_dir, "config_schema.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "plugin_id": "mock_hunter",
                    "pages": [
                        {
                            "id": "core",
                            "title": "核心配置",
                            "sections": [
                                {
                                    "id": "vlm",
                                    "title": "VLM",
                                    "fields": [
                                        {"key": "vlm.api_key", "type": "secret_text", "label": "API Key"},
                                        {"key": "vlm.endpoint", "type": "text", "label": "Endpoint"},
                                    ],
                                }
                            ],
                        }
                    ],
                },
                f,
                ensure_ascii=False,
            )

        with open(os.path.join(self.plugin_dir, "plugin_runner.py"), "w", encoding="utf-8") as f:
            f.write(_MOCK_RUNNER_CODE)

        self.db = MediaDatabase(os.path.join(self.root, "test.db"))
        self.thumbs = ThumbnailService(
            os.path.join(self.root, "thumbs"),
            os.path.join(self.root, "avatars"),
            cache_db_path=os.path.join(self.root, "thumbs_cache.db"),
        )
        self.ws_events: list[dict] = []
        self.pm = PluginManager(
            self.plugins_root,
            self.db,
            self.thumbs,
            broadcast_cb=self.ws_events.append,
            extra_env_provider=lambda: {
                "PHANES_RATELIMIT_URL": "http://127.0.0.1:1/api/internal/ratelimit",
                "PHANES_RATELIMIT_TOKEN": "tok-test",
            },
        )

    async def asyncTearDown(self) -> None:
        await self.pm.shutdown_all()
        self.db.close_all()
        if hasattr(self.thumbs, "close"):
            self.thumbs.close()
        elif hasattr(self.thumbs, "_store") and hasattr(self.thumbs._store, "close"):
            self.thumbs._store.close()
        self._tmp.cleanup()

    async def test_secret_text_mask_and_preserve(self) -> None:
        plugin = self.pm.get_plugin("mock_hunter")
        plugin.save_config({"vlm": {"api_key": "sk-real-secret-123", "endpoint": "https://api.a"}})

        # 前端序列化必须返回掩码，而非明文
        serialized = plugin.serialize(probe_env=False)
        self.assertEqual(serialized["config"]["vlm"]["api_key"], SECRET_MASK_SENTINEL)

        # 前端保存其它字段时原样带回掩码，磁盘上的真实密钥不得被覆盖
        plugin.save_config({"vlm": {"api_key": SECRET_MASK_SENTINEL, "endpoint": "https://api.b"}})
        disk_cfg = plugin.load_config()
        self.assertEqual(disk_cfg["vlm"]["api_key"], "sk-real-secret-123")
        self.assertEqual(disk_cfg["vlm"]["endpoint"], "https://api.b")

        # 显式提交新密钥则更新
        plugin.save_config({"vlm": {"api_key": "sk-new-secret-456"}})
        self.assertEqual(plugin.load_config()["vlm"]["api_key"], "sk-new-secret-456")

    async def test_multi_instance_concurrency_commands_and_custom_events(self) -> None:
        ready_events: dict[str, dict] = {}
        ack_events: list[tuple[str, str]] = []
        ready_wait = asyncio.Event()
        ack_wait = asyncio.Event()

        def on_ready(plugin: ManagedPlugin, inst, data: dict) -> None:
            ready_events[inst.instance_id] = data
            if len(ready_events) >= 4:
                ready_wait.set()

        def on_ack(plugin: ManagedPlugin, inst, data: dict) -> None:
            ack_events.append((inst.instance_id, str(data.get("cmd") or "")))
            if ("sess_a", "PAUSE") in ack_events and ("sess_b", "RESUME") in ack_events:
                ack_wait.set()

        self.pm.register_event_handler("custom_ready", on_ready)
        self.pm.register_event_handler("custom_ack", on_ack)

        # 启动 3 个业务会话槽位（无并发上限限制）+ 系统保留槽位
        await self.pm.start_plugin("mock_hunter", mode="once", instance_id="sess_a", extra_args=["--session-id", "sess_a"])
        await self.pm.start_plugin("mock_hunter", mode="once", instance_id="sess_b", extra_args=["--session-id", "sess_b"])
        await self.pm.start_plugin("mock_hunter", mode="once", instance_id="sess_c", extra_args=["--session-id", "sess_c"])
        await self.pm.start_plugin("mock_hunter", mode="once", instance_id="__model__")

        await asyncio.wait_for(ready_wait.wait(), timeout=5.0)
        self.assertTrue(ready_events["sess_a"]["has_rl"])
        self.assertIn("--session-id", ready_events["sess_a"]["argv"])
        self.assertIn("sess_c", ready_events)
        self.assertIn("__model__", ready_events)

        # 向不同槽位发送独立控制指令
        self.assertTrue(await self.pm.send_command("mock_hunter", "PAUSE", instance_id="sess_a"))
        self.assertTrue(await self.pm.send_command("mock_hunter", "RESUME", instance_id="sess_b"))
        await asyncio.wait_for(ack_wait.wait(), timeout=5.0)

        # WS 事件带 instance_id 隔离
        status_ev_ids = {
            ev.get("instance_id")
            for ev in self.ws_events
            if ev.get("type") == "plugin_status" and ev.get("plugin_id") == "mock_hunter"
        }
        self.assertIn("sess_a", status_ev_ids)
        self.assertIn("sess_b", status_ev_ids)

        # shutdown_all 清理全部槽位
        await self.pm.shutdown_all()
        plugin = self.pm.get_plugin("mock_hunter")
        self.assertEqual(plugin.list_running_instances(), [])
        self.assertIsNone(plugin.process)
        self.assertEqual(plugin.get_instance(DEFAULT_INSTANCE_ID).status["state"], "stopped")

    async def test_no_auto_sync_on_start_for_pixiv_ehentai_and_cookies_synced_event(self) -> None:
        import core.plugin_manager as pm_pkg

        # 创建支持 supports_cookie_sync 的模拟 pixiv 与 ehentai 插件
        for pid, domains in (("pixiv", ["pixiv.net"]), ("ehentai", ["e-hentai.org"])):
            pdir = os.path.join(self.plugins_root, pid)
            os.makedirs(pdir, exist_ok=True)
            with open(os.path.join(pdir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "id": pid,
                        "source": pid,
                        "name": f"{pid}Mock",
                        "short_name": f"{pid}Mock",
                        "badge": pid[0].upper(),
                        "version": "1.0.0",
                        "entry": "plugin_runner.py",
                        "config_file": "config.json",
                        "default_config_file": "default_config.json",
                        "schema_file": "config_schema.json",
                        "db_file": f"data/{pid}.db",
                        "supports_cookie_sync": True,
                        "cookie_domains": domains,
                        "modes": [{"id": "update", "title": "增量模式", "description": "test"}],
                    },
                    f,
                )
            with open(os.path.join(pdir, "default_config.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "run_mode": "update",
                        "auth": {"cookies": "OLD_TOKEN=1", "account_status": "已登录", "cookie_updated_at": 1},
                        "browser": {"chrome_debug_addr": "127.0.0.1:9222"},
                    },
                    f,
                )
            with open(os.path.join(pdir, "config_schema.json"), "w", encoding="utf-8") as f:
                json.dump({"plugin_id": pid, "title": f"{pid}Mock", "pages": []}, f)
            with open(os.path.join(pdir, "plugin_runner.py"), "w", encoding="utf-8") as f:
                f.write(_MOCK_RUNNER_CODE)

        self.pm.discover_plugins()
        sync_calls: list[str] = []

        async def fail_if_called(site, domains, **kwargs):
            sync_calls.append(str(site))
            raise AssertionError(f"启动任务不应自动发起 Cookie 同步请求: {site}")

        orig_sync = pm_pkg.sync_site_cookies
        pm_pkg.sync_site_cookies = fail_if_called
        try:
            # 1) Pixiv / EHentai 启动任务时不发起任何 CDP Cookies 自动同步请求
            for pid in ("pixiv", "ehentai"):
                st = await self.pm.start_plugin(pid, mode="update")
                self.assertEqual(st["state"], "running")
                await self.pm.stop_plugin(pid)
            self.assertEqual(sync_calls, [])

            # 2) 子进程发射 cookies_synced 脱敏事件时记录日志并广播 plugin_updated
            px_plugin = self.pm.get_plugin("pixiv")
            px_inst = px_plugin.get_instance(DEFAULT_INSTANCE_ID)
            self.ws_events.clear()
            await self.pm._handle_plugin_event(
                px_plugin,
                px_inst,
                {
                    "type": "cookies_synced",
                    "data": {
                        "status_text": "已登录 Twitter / X (@demo_user)",
                        "cookie_count": 5,
                        "uid": "123456",
                        "account_name": "demo_user",
                    },
                },
            )
            self.assertTrue(
                any(ev.get("type") == "plugin_updated" and ev.get("plugin_id") == "pixiv" for ev in self.ws_events)
            )
            self.assertTrue(
                any("爬取任务顺便更新 Cookies" in str(lg.get("message") or "") for lg in px_plugin.logs)
            )
        finally:
            pm_pkg.sync_site_cookies = orig_sync
            await self.pm.shutdown_all()

    async def test_twitter_chrome_sync_cookies_once_reuses_cdp_without_extra_requests(self) -> None:
        tw_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "plugins", "twitter"))
        if tw_dir not in sys.path:
            sys.path.insert(0, tw_dir)
        import chrome as tw_chrome_mod
        import config as tw_cfg_mod

        class _FakeCDP:
            def __init__(self, cookies: list[dict[str, object]], fail_storage: bool = False):
                self.is_closed = False
                self.calls: list[str] = []
                self._cookies = cookies
                self._fail_storage = fail_storage

            async def send(self, method: str, params=None, *, session_id=None, timeout=30.0):
                self.calls.append(method)
                if method == "Storage.getCookies":
                    if self._fail_storage:
                        raise RuntimeError("Storage.getCookies unsupported")
                    return {"cookies": self._cookies}
                if method == "Network.getAllCookies":
                    return {"cookies": self._cookies}
                raise AssertionError(f"意外调用 CDP 方法: {method}")

        class _FakeTab:
            def __init__(self, handle: str = ""):
                self._handle = handle

            async def peek_logged_in_handle(self) -> str:
                return self._handle

        tmp_cfg_path = os.path.join(self.root, "tw_config.json")
        orig_cfg_path = tw_cfg_mod.CONFIG_PATH
        orig_auth_cookies = tw_cfg_mod.auth_cookies
        orig_auth_uid = tw_cfg_mod.auth_uid
        orig_auth_acct = tw_cfg_mod.auth_account_name
        tw_cfg_mod.CONFIG_PATH = tmp_cfg_path
        tw_cfg_mod.auth_cookies = "auth_token=old_tok; ct0=old_ct0"
        tw_cfg_mod.auth_uid = "111"
        tw_cfg_mod.auth_account_name = "old_user"

        try:
            # 1) 正常复用已有 CDP 提取 Cookies 并原子写盘，且不重复执行第二次
            emitted: list[tuple[str, dict[str, object]]] = []
            c = tw_chrome_mod._Chrome()
            c._cdp = _FakeCDP(
                [
                    {"name": "auth_token", "value": "fresh_secret_tok", "domain": ".x.com"},
                    {"name": "ct0", "value": "fresh_ct0_val", "domain": ".x.com"},
                    {"name": "twid", "value": "u%3D99887766", "domain": ".x.com"},
                    {"name": "unrelated", "value": "skipme", "domain": ".example.com"},
                ]
            )
            ok1 = await c.sync_cookies_once(
                _FakeTab("fresh_artist"),
                emit_fn=lambda et, payload: emitted.append((et, payload)),
            )
            ok2 = await c.sync_cookies_once(
                _FakeTab("fresh_artist"),
                emit_fn=lambda et, payload: emitted.append((et, payload)),
            )
            self.assertTrue(ok1)
            self.assertFalse(ok2)
            self.assertEqual(c._cdp.calls, ["Storage.getCookies"])
            self.assertEqual(len(emitted), 1)
            self.assertEqual(emitted[0][0], "cookies_synced")
            # 确保事件中绝不含明文 Cookie
            self.assertNotIn("fresh_secret_tok", json.dumps(emitted[0][1], ensure_ascii=False))
            self.assertEqual(emitted[0][1]["account_name"], "fresh_artist")
            with open(tmp_cfg_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertIn("auth_token=fresh_secret_tok", saved["auth"]["cookies"])
            self.assertIn("ct0=fresh_ct0_val", saved["auth"]["cookies"])
            self.assertNotIn("unrelated", saved["auth"]["cookies"])
            self.assertEqual(saved["auth"]["uid"], "99887766")
            self.assertEqual(saved["auth"]["account_name"], "fresh_artist")
            self.assertIn("@fresh_artist", saved["auth"]["account_status"])

            # 2) 未检测到有效登录态时，绝不覆盖本地已保存 Cookies（且验证 Network.getAllCookies 降级路径）
            c2 = tw_chrome_mod._Chrome()
            c2._cdp = _FakeCDP(
                [{"name": "guest_id", "value": "v1_guest", "domain": ".x.com"}],
                fail_storage=True,
            )
            emitted2: list[tuple[str, dict[str, object]]] = []
            ok3 = await c2.sync_cookies_once(
                _FakeTab(""),
                emit_fn=lambda et, payload: emitted2.append((et, payload)),
            )
            self.assertFalse(ok3)
            self.assertEqual(c2._cdp.calls, ["Storage.getCookies", "Network.getAllCookies"])
            self.assertEqual(emitted2, [])
            with open(tmp_cfg_path, "r", encoding="utf-8") as f:
                saved_after = json.load(f)
            self.assertIn("auth_token=fresh_secret_tok", saved_after["auth"]["cookies"])
        finally:
            tw_cfg_mod.CONFIG_PATH = orig_cfg_path
            tw_cfg_mod.auth_cookies = orig_auth_cookies
            tw_cfg_mod.auth_uid = orig_auth_uid
            tw_cfg_mod.auth_account_name = orig_auth_acct


class TestCrossProcessRateLimitCoordinator(unittest.IsolatedAsyncioTestCase):
    async def test_coordinator_core_logic(self) -> None:
        coord = HostRateLimitCoordinator(token="secret-tok")
        self.assertTrue(coord.verify_token("secret-tok"))
        self.assertFalse(coord.verify_token("wrong-tok"))

        # 并发上限 = 1
        r1 = coord.acquire("danbooru.donmai.us", delay=0.0, concurrency=1)
        self.assertTrue(r1["granted"])
        self.assertIsNotNone(r1["lease_id"])

        r2 = coord.acquire("danbooru.donmai.us", delay=0.0, concurrency=1)
        self.assertFalse(r2["granted"])

        coord.release("danbooru.donmai.us", r1["lease_id"])
        r3 = coord.acquire("danbooru.donmai.us", delay=0.0, concurrency=1)
        self.assertTrue(r3["granted"])
        coord.release("danbooru.donmai.us", r3["lease_id"])

        # 429 冷却联动
        coord.report_backoff("danbooru.donmai.us", 0.5)
        r4 = coord.acquire("danbooru.donmai.us", delay=0.0, concurrency=2)
        self.assertFalse(r4["granted"])
        self.assertGreater(r4["backoff_remaining"], 0.1)

    async def test_http_internal_ratelimit_and_slot_integration(self) -> None:
        srv = PhanesDBCoreServer(host="127.0.0.1", http_port=0, ws_port=0, auto_scan_on_start=False)
        await srv.start()
        prev_url = os.environ.get("PHANES_RATELIMIT_URL")
        prev_tok = os.environ.get("PHANES_RATELIMIT_TOKEN")
        try:
            rl_url = f"{srv.base_url}/api/internal/ratelimit"
            rl_tok = srv.ratelimit_coordinator.token

            async with httpx.AsyncClient(trust_env=False) as client:
                # 无 Token 必须返回 403
                bad = await client.post(f"{rl_url}/acquire", json={"hostname": "safebooru.org"})
                self.assertEqual(bad.status_code, 403)

            os.environ["PHANES_RATELIMIT_URL"] = rl_url
            os.environ["PHANES_RATELIMIT_TOKEN"] = rl_tok

            slot_a = Slot("safebooru.org", concurrency_override=2, delay_override=0.0)
            slot_b = Slot("safebooru.org", concurrency_override=2, delay_override=0.0)

            # slot_a 收到 429 并上报 0.35s 冷却 -> slot_b 下一次 wait_for_turn 必须同步等待
            slot_a.set_backoff(0.35)
            await asyncio.sleep(0.05)  # 等待异步上报落地

            t0 = time.monotonic()
            lease = await slot_b.wait_for_turn()
            elapsed = time.monotonic() - t0
            await slot_b.release_remote_lease(lease)

            self.assertGreaterEqual(elapsed, 0.22)
        finally:
            if prev_url is None:
                os.environ.pop("PHANES_RATELIMIT_URL", None)
            else:
                os.environ["PHANES_RATELIMIT_URL"] = prev_url
            if prev_tok is None:
                os.environ.pop("PHANES_RATELIMIT_TOKEN", None)
            else:
                os.environ["PHANES_RATELIMIT_TOKEN"] = prev_tok
            await srv.stop()


if __name__ == "__main__":
    unittest.main()
