"""Core CDP Hub 离线多路复用与故障注入回归测试 (tests/test_cdp_hub.py)。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
import urllib.request
from typing import Any

from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.server import Server, ServerConnection, serve as ws_serve
from websockets.exceptions import InvalidStatus

from core.cdp_hub import CDPHub, open_cdp_connection, set_active_cdp_hub
from core.cookie_sync.cdp import extract_cookies_from_cdp
from core.plugin_manager.hook_loader import MoveFavoriteContext, OnlineActionError, UnfavoriteContext


class _MockChromeCDPServer:
    """纯本地回环 Mock Chrome Browser CDP WebSocket Server（零真实 Chrome 依赖）。"""

    def __init__(self) -> None:
        self._server: Server | None = None
        self.port: int = 0
        self.connect_count: int = 0
        self.clients: list[ServerConnection] = []
        self.commands: list[tuple[str, dict[str, Any], str | None]] = []
        self._target_seq = 0
        self._session_seq = 0
        self.fail_version_on_conn_index: set[int] = set()
        self.hang_methods: set[str] = set()
        self.page_targets: list[dict[str, Any]] = []
        self.eval_handler: Any = None
        self.cookies_payload: list[dict[str, Any]] = [
            {"name": "auth_token", "value": "tok123", "domain": ".x.com", "path": "/"}
        ]

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/devtools/browser/mock-guid"

    async def start(self) -> None:
        self._server = await ws_serve(self._handler, "127.0.0.1", 0, max_size=None, ping_interval=None)
        for sock in self._server.sockets:
            self.port = sock.getsockname()[1]
            break

    async def stop(self) -> None:
        await self.force_drop_all()
        if self._server is not None:
            srv = self._server
            self._server = None
            srv.close()
            await srv.wait_closed()

    async def force_drop_all(self) -> None:
        for ws in list(self.clients):
            try:
                await ws.close(1011, "chrome_crashed")
            except Exception:
                pass
        self.clients.clear()

    async def push_event(self, session_id: str, method: str, params: dict[str, Any]) -> None:
        payload = json.dumps({"sessionId": session_id, "method": method, "params": params})
        for ws in list(self.clients):
            await ws.send(payload)

    async def _handler(self, ws: ServerConnection) -> None:
        self.connect_count += 1
        conn_idx = self.connect_count
        self.clients.append(ws)
        try:
            async for raw in ws:
                msg = json.loads(raw)
                cid = msg.get("id")
                method = str(msg.get("method") or "")
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                sid = msg.get("sessionId")
                self.commands.append((method, params, sid))

                if method in self.hang_methods:
                    continue

                if method == "Browser.getVersion":
                    if conn_idx in self.fail_version_on_conn_index:
                        await ws.send(json.dumps({"id": cid, "error": {"code": -32000, "message": "stale"}}))
                    else:
                        await ws.send(json.dumps({"id": cid, "result": {"product": "Chrome/Mock"}}))
                elif method == "Target.createTarget":
                    self._target_seq += 1
                    await ws.send(json.dumps({"id": cid, "result": {"targetId": f"T-{self._target_seq}"}}))
                elif method == "Target.attachToTarget":
                    self._session_seq += 1
                    await ws.send(json.dumps({"id": cid, "result": {"sessionId": f"S-{self._session_seq}"}}))
                elif method in ("Target.detachFromTarget", "Target.closeTarget"):
                    await ws.send(json.dumps({"id": cid, "result": {"success": True}}))
                elif method == "Target.getTargets":
                    await ws.send(json.dumps({"id": cid, "result": {"targetInfos": list(self.page_targets)}}))
                elif method == "Runtime.evaluate" and self.eval_handler is not None:
                    val = self.eval_handler(params.get("expression", ""), sid)
                    await ws.send(json.dumps({"id": cid, "result": {"result": {"value": val}}}))
                elif method == "Storage.getCookies":
                    await ws.send(json.dumps({"id": cid, "result": {"cookies": list(self.cookies_payload)}}))
                else:
                    await ws.send(json.dumps({"id": cid, "result": {"echo": method, "sid": sid}}))
        except Exception:
            pass
        finally:
            if ws in self.clients:
                self.clients.remove(ws)


class TestCDPHub(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.mock_chrome = _MockChromeCDPServer()
        await self.mock_chrome.start()
        self.status_events: list[dict[str, Any]] = []
        self.hub = CDPHub(
            on_status_changed=lambda st: self.status_events.append(st),
            ws_url_resolver=lambda addr, udir: self.mock_chrome.ws_url,
            idle_probe_sec=15.0,
        )
        await self.hub.start()

    async def asyncTearDown(self) -> None:
        await self.hub.stop()
        await self.mock_chrome.stop()

    async def test_lazy_zero_disturbance_on_start_and_status(self) -> None:
        snap = self.hub.get_status_snapshot()
        self.assertFalse(snap["connected"])
        self.assertEqual(snap["connection_count"], 0)
        self.assertEqual(snap["active_clients_count"], 0)
        self.assertEqual(self.mock_chrome.connect_count, 0)

    async def test_single_flight_multiplex_and_session_event_isolation(self) -> None:
        async def _open_ws(label: str):
            return await open_cdp_connection(
                "127.0.0.1:9222",
                open_timeout=10.0,
                client_label=label,
                hub_url=self.hub.ws_url,
                hub_token=self.hub.token,
            )

        (ws_a, url_a, reused_a), (ws_b, url_b, reused_b) = await asyncio.gather(
            _open_ws("plugin:twitter:default"),
            _open_ws("plugin:douyin:default"),
        )
        try:
            self.assertEqual(self.mock_chrome.connect_count, 1)
            self.assertEqual(url_a, self.mock_chrome.ws_url)
            self.assertEqual(url_b, self.mock_chrome.ws_url)
            self.assertEqual(sum(1 for r in (reused_a, reused_b) if r), 1)

            # 两个客户端分别建页并 attach（用相同本地 id=1 测试 id 重写隔离）
            await ws_a.send(json.dumps({"id": 1, "method": "Target.createTarget", "params": {"url": "about:blank"}}))
            await ws_b.send(json.dumps({"id": 1, "method": "Target.createTarget", "params": {"url": "about:blank"}}))
            res_a = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=5.0))
            res_b = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=5.0))
            self.assertEqual(res_a["id"], 1)
            self.assertEqual(res_b["id"], 1)
            tid_a = res_a["result"]["targetId"]
            tid_b = res_b["result"]["targetId"]
            self.assertNotEqual(tid_a, tid_b)

            await ws_a.send(
                json.dumps({"id": 2, "method": "Target.attachToTarget", "params": {"targetId": tid_a, "flatten": True}})
            )
            await ws_b.send(
                json.dumps({"id": 2, "method": "Target.attachToTarget", "params": {"targetId": tid_b, "flatten": True}})
            )
            sid_a = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=5.0))["result"]["sessionId"]
            sid_b = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=5.0))["result"]["sessionId"]

            # 上游推送两条不同 sessionId 的事件，验证精准路由零串台
            await self.mock_chrome.push_event(sid_a, "Network.responseReceived", {"tag": "only_a"})
            await self.mock_chrome.push_event(sid_b, "Network.responseReceived", {"tag": "only_b"})
            ev_a = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=5.0))
            ev_b = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=5.0))
            self.assertEqual(ev_a["sessionId"], sid_a)
            self.assertEqual(ev_a["params"]["tag"], "only_a")
            self.assertEqual(ev_b["sessionId"], sid_b)
            self.assertEqual(ev_b["params"]["tag"], "only_b")
        finally:
            await ws_a.close()
            await ws_b.close()

        await asyncio.sleep(0.1)
        # 客户端都断开后，上游保持保活不自动断开
        snap = self.hub.get_status_snapshot()
        self.assertTrue(snap["connected"])
        self.assertEqual(snap["active_clients_count"], 0)
        self.assertEqual(self.mock_chrome.connect_count, 1)

        # 再次复用进程内 Lease，免重连
        async with self.hub.open_lease("127.0.0.1:9222", client_label="cookie_sync") as lease:
            self.assertTrue(lease.reused)
            ver = await lease.send("Browser.getVersion")
            self.assertEqual(ver["product"], "Chrome/Mock")
        self.assertEqual(self.mock_chrome.connect_count, 1)

    async def test_fault_injection_client_crash_recycles_owned_targets_only(self) -> None:
        ws_a, _, _ = await open_cdp_connection(
            "127.0.0.1:9222",
            client_label="plugin:twitter:default",
            hub_url=self.hub.ws_url,
            hub_token=self.hub.token,
        )
        ws_b, _, _ = await open_cdp_connection(
            "127.0.0.1:9222",
            client_label="plugin:douyin:default",
            hub_url=self.hub.ws_url,
            hub_token=self.hub.token,
        )
        try:
            # A 创建 T-1 并 attach S-1，同时 attach 用户既有页签 T-USER（非 A 创建）
            await ws_a.send(json.dumps({"id": 1, "method": "Target.createTarget", "params": {"url": "about:blank"}}))
            tid_a = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=5.0))["result"]["targetId"]
            await ws_a.send(
                json.dumps({"id": 2, "method": "Target.attachToTarget", "params": {"targetId": tid_a, "flatten": True}})
            )
            sid_a = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=5.0))["result"]["sessionId"]
            await ws_a.send(
                json.dumps(
                    {"id": 3, "method": "Target.attachToTarget", "params": {"targetId": "T-USER", "flatten": True}}
                )
            )
            sid_user = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=5.0))["result"]["sessionId"]

            # B 创建 T-2
            await ws_b.send(json.dumps({"id": 1, "method": "Target.createTarget", "params": {"url": "about:blank"}}))
            tid_b = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=5.0))["result"]["targetId"]

            # 模拟 A 崩溃直接断开 WS
            await ws_a.close()
            await asyncio.sleep(0.15)

            detached = {p.get("sessionId") for m, p, _ in self.mock_chrome.commands if m == "Target.detachFromTarget"}
            closed = {p.get("targetId") for m, p, _ in self.mock_chrome.commands if m == "Target.closeTarget"}
            self.assertIn(sid_a, detached)
            self.assertIn(sid_user, detached)
            self.assertIn(tid_a, closed)
            self.assertNotIn("T-USER", closed)
            self.assertNotIn(tid_b, closed)

            # B 依然正常工作，且上游连接持续保活
            await ws_b.send(json.dumps({"id": 9, "method": "Browser.getVersion"}))
            res_b = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=5.0))
            self.assertEqual(res_b["result"]["product"], "Chrome/Mock")
            self.assertEqual(self.mock_chrome.connect_count, 1)
        finally:
            await ws_b.close()

    async def test_fault_injection_unauthenticated_ws_rejected_403(self) -> None:
        with self.assertRaises(InvalidStatus) as ctx:
            await ws_connect(self.hub.ws_url, proxy=None, open_timeout=5.0)
        self.assertEqual(ctx.exception.response.status_code, 403)

        with self.assertRaises(InvalidStatus) as ctx2:
            await ws_connect(
                self.hub.ws_url,
                additional_headers={"X-Phanes-Token": "wrong-token"},
                proxy=None,
                open_timeout=5.0,
            )
        self.assertEqual(ctx2.exception.response.status_code, 403)

    async def test_fault_injection_upstream_drop_and_manual_disconnect_recovery(self) -> None:
        self.mock_chrome.hang_methods.add("Slow.hang")
        async with self.hub.open_lease("127.0.0.1:9222", client_label="test_drop") as lease:
            task = asyncio.create_task(lease.send("Slow.hang", timeout=10.0))
            await asyncio.sleep(0.05)
            await self.mock_chrome.force_drop_all()
            with self.assertRaises(ConnectionError):
                await asyncio.wait_for(task, timeout=3.0)

        await asyncio.sleep(0.05)
        self.assertFalse(self.hub.get_status_snapshot()["connected"])

        # 断连后下次业务请求可透明重新懒建连
        ws_c, _, reused = await open_cdp_connection(
            "127.0.0.1:9222",
            client_label="plugin:douyin:default",
            hub_url=self.hub.ws_url,
            hub_token=self.hub.token,
        )
        self.assertFalse(reused)
        self.assertEqual(self.mock_chrome.connect_count, 2)
        await ws_c.send(json.dumps({"id": 1, "method": "Target.createTarget", "params": {"url": "about:blank"}}))
        tid_c = json.loads(await asyncio.wait_for(ws_c.recv(), timeout=5.0))["result"]["targetId"]

        # 用户手动断开连接：自动清理临时页签、关闭上游并切回未连接状态
        disconnected = await self.hub.disconnect()
        self.assertEqual(disconnected, 1)
        self.assertFalse(self.hub.get_status_snapshot()["connected"])
        closed = {p.get("targetId") for m, p, _ in self.mock_chrome.commands if m == "Target.closeTarget"}
        self.assertIn(tid_c, closed)
        await ws_c.close()

        # 手动断开后再次请求，重新建立第 3 条上游连接
        async with self.hub.open_lease("127.0.0.1:9222", client_label="after_manual") as lease2:
            self.assertFalse(lease2.reused)
        self.assertEqual(self.mock_chrome.connect_count, 3)

    async def test_cookie_sync_reuses_hub_and_stale_probe_recovers(self) -> None:
        cookies1 = await extract_cookies_from_cdp(
            ["x.com"],
            addr="127.0.0.1:9222",
            cdp_hub=self.hub,
        )
        cookies2 = await extract_cookies_from_cdp(
            ["x.com"],
            addr="127.0.0.1:9222",
            cdp_hub=self.hub,
        )
        self.assertEqual(len(cookies1), 1)
        self.assertEqual(len(cookies2), 1)
        self.assertEqual(self.mock_chrome.connect_count, 1)

        # 测试闲置超时后探活失败自动重建
        self.hub._idle_probe_sec = 0.02
        self.mock_chrome.fail_version_on_conn_index.add(1)
        await asyncio.sleep(0.04)
        async with self.hub.open_lease("127.0.0.1:9222", client_label="reprobe") as lease:
            self.assertFalse(lease.reused)
        self.assertEqual(self.mock_chrome.connect_count, 2)

    async def test_douyin_online_actions_use_connected_hub_and_never_connect_when_idle(self) -> None:
        from pathlib import Path
        from plugins.douyin.online_actions import (
            load_douyin_pending_moves,
            load_douyin_pending_unfavorites,
            move_favorite_work,
            unfavorite_work,
        )

        set_active_cdp_hub(self.hub)
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                pdir = Path(tmpdir)
                cfg = {"browser": {"chrome_debug_addr": "127.0.0.1:9222"}, "paths": {}}
                unfav_ctx = UnfavoriteContext(
                    plugin_id="douyin",
                    source="douyin",
                    plugin_dir=pdir,
                    has_running_instance=lambda: False,
                )
                move_ctx = MoveFavoriteContext(
                    plugin_id="douyin",
                    source="douyin",
                    plugin_dir=pdir,
                    has_running_instance=lambda: False,
                )

                # 1. 浏览器未连接时：绝不建连，静默回退写入待办队列
                r1 = await unfavorite_work({"work_id": "7400000000000001001"}, cfg, unfav_ctx)
                r2 = await move_favorite_work(
                    {"work_id": "7400000000000001002", "creator_handle": "favorites_100"},
                    {"folder_id": "200", "name": "精选"},
                    cfg,
                    move_ctx,
                )
                self.assertEqual(self.mock_chrome.connect_count, 0)
                self.assertEqual(r1["mode"], "queued")
                self.assertEqual(r2["mode"], "queued")
                self.assertEqual(len(load_douyin_pending_unfavorites(str(pdir / "data" / "pending_unfavorite.json"))), 1)
                self.assertEqual(len(load_douyin_pending_moves(str(pdir / "data" / "pending_move_favorite.json"))), 1)

                # 2. 浏览器已通过其他操作建连并保活（抖音爬虫仍未运行）：应直接即时执行
                self.mock_chrome.page_targets = [
                    {"targetId": "T-DY-EXISTING", "type": "page", "url": "https://www.douyin.com/user/self"}
                ]
                seen_exprs: list[str] = []
                eval_status = {"http": 200, "sc": 0}

                def _eval(expr: str, _sid: str | None) -> Any:
                    seen_exprs.append(expr)
                    return {
                        "status": eval_status["http"],
                        "text": json.dumps({"status_code": eval_status["sc"]}),
                        "error": "",
                    }

                self.mock_chrome.eval_handler = _eval
                async with self.hub.open_lease("127.0.0.1:9222", client_label="plugin:twitter:default"):
                    pass
                self.assertEqual(self.mock_chrome.connect_count, 1)

                r3 = await unfavorite_work({"work_id": "7400000000000001003"}, cfg, unfav_ctx)
                r4 = await move_favorite_work(
                    {"work_id": "7400000000000001004", "creator_handle": "favorites_100"},
                    {"folder_id": "200", "name": "精选"},
                    cfg,
                    move_ctx,
                )
                self.assertEqual(self.mock_chrome.connect_count, 1)
                self.assertEqual(r3["mode"], "instant")
                self.assertFalse(r3["queued"])
                self.assertEqual(r4["mode"], "instant")
                self.assertFalse(r4["queued"])
                self.assertTrue(any("/aweme/v1/web/aweme/collect/" in e for e in seen_exprs))
                self.assertTrue(any("/aweme/v1/web/collects/video/move/" in e for e in seen_exprs))
                # 复用的既有页签绝不被误关
                closed = {p.get("targetId") for m, p, _ in self.mock_chrome.commands if m == "Target.closeTarget"}
                self.assertNotIn("T-DY-EXISTING", closed)

                # 3. 故障注入：命中 429 触发 OnlineActionError 中止批量
                eval_status["http"] = 429
                eval_status["sc"] = 429
                with self.assertRaises(OnlineActionError):
                    await unfavorite_work({"work_id": "7400000000000001005"}, cfg, unfav_ctx)
                with self.assertRaises(OnlineActionError):
                    await move_favorite_work(
                        {"work_id": "7400000000000001006"},
                        {"folder_id": "200", "name": "精选"},
                        cfg,
                        move_ctx,
                    )
        finally:
            set_active_cdp_hub(None)


class TestCDPHubServerIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_core_server_exposes_cdp_status_disconnect_and_child_env(self) -> None:
        from core.server import PhanesDBCoreServer

        with tempfile.TemporaryDirectory() as tmpdir:
            srv = PhanesDBCoreServer(
                host="127.0.0.1",
                http_port=0,
                ws_port=0,
                auto_scan_on_start=False,
                snapshot_path=f"{tmpdir}/snapshot.json",
            )
            await srv.start()
            try:
                env = srv._plugin_extra_env()
                self.assertIn("PHANES_CDP_HUB_URL", env)
                self.assertIn("PHANES_CDP_HUB_TOKEN", env)
                self.assertTrue(env["PHANES_CDP_HUB_URL"].startswith("ws://127.0.0.1:"))

                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

                def _get_status() -> dict[str, Any]:
                    with opener.open(f"{srv.base_url}/api/plugins/cdp-status", timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                def _post_disconnect() -> dict[str, Any]:
                    req = urllib.request.Request(
                        f"{srv.base_url}/api/plugins/cdp-disconnect",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with opener.open(req, timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                st = await asyncio.to_thread(_get_status)
                self.assertTrue(st["ok"])
                self.assertFalse(st["status"]["connected"])
                self.assertEqual(st["status"]["connection_count"], 0)

                dc = await asyncio.to_thread(_post_disconnect)
                self.assertTrue(dc["ok"])
                self.assertEqual(dc["disconnected"], 0)
                self.assertFalse(dc["status"]["connected"])
            finally:
                await srv.stop()


if __name__ == "__main__":
    unittest.main()
