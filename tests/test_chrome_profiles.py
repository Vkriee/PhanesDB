"""Chrome 多账号 / 多 Profile 被动枚举与 CDP 定向窗口定位离线单元测试。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.chrome_profiles import (
    clear_profile_cache,
    extract_cookies_from_context,
    list_chrome_profiles_passive,
    open_blank_tab_in_context,
    resolve_target_browser_context,
    sanitize_chrome_profile_dir,
)
from core.cookie_sync import cdp as cookie_cdp
from plugins.douyin import collects_sync as dy_sync


class _FakeMultiProfileCDP:
    """模拟 Chrome 136~159+ 多账号共享 9222 调试端口行为的离线 CDP 模拟器。

    模拟根因特性：
    - 浏览器级 Storage.getCookies 始终返回最近活动 Profile 的 Cookie（串号）
    - Target.createTarget 始终在默认活动 Profile 建页
    - 在某 bcId 页面执行 window.open('about:blank') 才会在该 bcId 下新建页签
    - 导航至 chrome://version 可读取 #profile_path
    - 附着页面 sessionId 调用 Network.getAllCookies 返回该 bcId 专属 Cookie
    """

    def __init__(self) -> None:
        self.profiles_by_bc: dict[str, str] = {
            "bc-default": r"C:\Users\Test\AppData\Local\Google\Chrome\User Data\Default",
            "bc-work": r"C:\Users\Test\AppData\Local\Google\Chrome\User Data\Profile 2",
        }
        self.active_bc: str = "bc-default"
        self.cookies_by_bc: dict[str, list[dict]] = {
            "bc-default": [
                {"name": "auth_token", "value": "tok_default", "domain": ".x.com"},
                {"name": "ct0", "value": "ct0_default", "domain": ".x.com"},
            ],
            "bc-work": [
                {"name": "auth_token", "value": "tok_profile2", "domain": ".x.com"},
                {"name": "ct0", "value": "ct0_profile2", "domain": ".x.com"},
            ],
        }
        self.targets: dict[str, dict] = {
            "t-def-1": {
                "targetId": "t-def-1",
                "type": "page",
                "url": "https://www.douyin.com/user/self",
                "browserContextId": "bc-default",
            },
            "t-work-1": {
                "targetId": "t-work-1",
                "type": "page",
                "url": "https://example.com/",
                "browserContextId": "bc-work",
            },
        }
        self.sessions: dict[str, str] = {}
        self._seq = 0
        self.closed_targets: list[str] = []
        self.probe_navigations: list[str] = []
        self.created_via_create_target: list[str] = []
        self.collects_by_bc: dict[str, list[dict]] = {
            "bc-default": [{"collects_id_str": "100", "collects_name": "Default默认夹", "total_number": 1}],
            "bc-work": [{"collects_id_str": "200", "collects_name": "Profile2收藏夹", "total_number": 5}],
        }

    async def send(
        self,
        method: str,
        params: dict | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict:
        params = params or {}
        if method == "Target.getTargets":
            return {"targetInfos": [dict(v) for v in self.targets.values()]}

        if method == "Target.createTarget":
            self._seq += 1
            tid = f"t-ct-{self._seq}"
            self.targets[tid] = {
                "targetId": tid,
                "type": "page",
                "url": params.get("url", "about:blank"),
                "browserContextId": self.active_bc,
            }
            self.created_via_create_target.append(tid)
            return {"targetId": tid}

        if method == "Target.attachToTarget":
            tid = str(params.get("targetId") or "")
            if tid not in self.targets:
                raise RuntimeError(f"target not found: {tid}")
            self._seq += 1
            sid = f"sid-{self._seq}"
            self.sessions[sid] = tid
            return {"sessionId": sid}

        if method == "Target.detachFromTarget":
            sid = str(params.get("sessionId") or "")
            self.sessions.pop(sid, None)
            return {}

        if method == "Target.closeTarget":
            tid = str(params.get("targetId") or "")
            self.targets.pop(tid, None)
            self.closed_targets.append(tid)
            return {"success": True}

        if method in ("Page.enable", "Runtime.enable", "Network.enable", "Emulation.setFocusEmulationEnabled"):
            return {}

        if method == "Page.navigate":
            tid = self.sessions[session_id or ""]
            url = str(params.get("url") or "")
            self.targets[tid]["url"] = url
            if url == "chrome://version":
                self.probe_navigations.append(self.targets[tid]["browserContextId"])
            return {"frameId": "f1"}

        if method == "Runtime.evaluate":
            tid = self.sessions[session_id or ""]
            info = self.targets[tid]
            expr = str(params.get("expression") or "")
            if "window.open('about:blank'" in expr:
                assert params.get("userGesture") is True
                self._seq += 1
                new_tid = f"t-open-{self._seq}"
                self.targets[new_tid] = {
                    "targetId": new_tid,
                    "type": "page",
                    "url": "about:blank",
                    "browserContextId": info["browserContextId"],
                }
                return {"result": {"value": True}}
            if "profile_path" in expr:
                if info["url"] == "chrome://version":
                    return {"result": {"value": self.profiles_by_bc[info["browserContextId"]]}}
                return {"result": {"value": ""}}
            if "document.readyState === 'complete'" in expr:
                return {"result": {"value": "douyin.com" in info["url"]}}
            if "/aweme/v1/web/collects/list/" in expr:
                bc = info["browserContextId"]
                body = {
                    "status_code": 0,
                    "collects_list": self.collects_by_bc.get(bc, []),
                    "has_more": 0,
                    "cursor": 0,
                }
                return {"result": {"value": {"status": 200, "text": json.dumps(body), "error": ""}}}
            return {"result": {"value": True}}

        if method == "Storage.getCookies":
            return {"cookies": list(self.cookies_by_bc[self.active_bc])}

        if method == "Network.getAllCookies":
            if session_id and session_id in self.sessions:
                bc = self.targets[self.sessions[session_id]]["browserContextId"]
                return {"cookies": list(self.cookies_by_bc[bc])}
            return {"cookies": list(self.cookies_by_bc[self.active_bc])}

        raise RuntimeError(f"Unsupported CDP method: {method}")


class _FakeWebSocket:
    """将 _FakeMultiProfileCDP 包装为异步 WebSocket 供 cookie_sync / douyin_collects_sync 测试。"""

    def __init__(self, fake_cdp: _FakeMultiProfileCDP) -> None:
        self._cdp = fake_cdp
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self.closed = False

    async def send(self, raw: str) -> None:
        msg = json.loads(raw)
        cid = msg["id"]
        try:
            res = await self._cdp.send(
                msg["method"],
                msg.get("params"),
                session_id=msg.get("sessionId"),
            )
            await self._queue.put(json.dumps({"id": cid, "result": res}))
        except Exception as ex:
            await self._queue.put(json.dumps({"id": cid, "error": {"message": str(ex)}}))

    async def recv(self) -> str:
        return await self._queue.get()

    async def close(self) -> None:
        self.closed = True


class TestChromeProfiles(unittest.TestCase):
    def setUp(self) -> None:
        clear_profile_cache()

    def tearDown(self) -> None:
        clear_profile_cache()

    def test_sanitize_chrome_profile_dir(self):
        self.assertEqual(sanitize_chrome_profile_dir(" Default "), "Default")
        self.assertEqual(sanitize_chrome_profile_dir("Profile 2"), "Profile 2")
        self.assertEqual(sanitize_chrome_profile_dir(""), "")
        self.assertEqual(sanitize_chrome_profile_dir("../Default"), "")
        self.assertEqual(sanitize_chrome_profile_dir("a/b"), "")
        self.assertEqual(sanitize_chrome_profile_dir(r"a\b"), "")

    def test_passive_local_state_enumeration_and_sorting(self):
        with tempfile.TemporaryDirectory() as td:
            user_data = Path(td) / "User Data"
            user_data.mkdir(parents=True)
            local_state = {
                "profile": {
                    "last_used": "Profile 2",
                    "info_cache": {
                        "Profile 10": {"name": "十号", "user_name": "ten@example.com"},
                        "Profile 2": {"name": "工作", "gaia_name": "Bob", "user_name": "bob@example.com"},
                        "Default": {"name": "个人", "user_name": "alice@example.com"},
                        "Guest Profile": {"name": "Guest"},
                        "Profile 99": {"name": "临时", "is_ephemeral": True},
                    },
                }
            }
            (user_data / "Local State").write_text(json.dumps(local_state), encoding="utf-8")

            res = list_chrome_profiles_passive(addr="127.0.0.1:9222", user_data_dir=str(user_data))
            self.assertEqual(os.path.normcase(res["user_data_dir"]), os.path.normcase(str(user_data)))
            dirs = [p["profile_dir"] for p in res["profiles"]]
            self.assertEqual(dirs, ["Default", "Profile 2", "Profile 10"])
            self.assertTrue(res["profiles"][1]["is_last_used"])
            self.assertIn("bob@example.com", res["profiles"][1]["display_label"])
            self.assertIn("Profile 2", res["profiles"][1]["display_label"])

    def test_resolve_profile_probe_cache_and_reusable_tab(self):
        async def _run():
            fake = _FakeMultiProfileCDP()
            ws_url = "ws://127.0.0.1:9222/devtools/browser/test-uuid-1"

            # 1. 首次探测 Profile 2：关闭非目标 Default 探测页，保留目标 Profile 2 探测页复用
            m1 = await resolve_target_browser_context(
                fake.send,
                ws_url=ws_url,
                target_profile="Profile 2",
                keep_probe_tab=True,
            )
            self.assertEqual(m1.browser_context_id, "bc-work")
            self.assertEqual(m1.profile_dir, "Profile 2")
            self.assertTrue(m1.reusable_target_id)
            self.assertEqual(fake.targets[m1.reusable_target_id]["browserContextId"], "bc-work")
            # 非目标 Default 的探测页必须已关闭
            self.assertEqual(len(fake.closed_targets), 1)
            self.assertEqual(len(fake.probe_navigations), 2)

            # 2. 第二次同 ws_url 命中进程内缓存：零额外 chrome://version 探测
            m2 = await resolve_target_browser_context(
                fake.send,
                ws_url=ws_url,
                target_profile="Profile 2",
                keep_probe_tab=True,
            )
            self.assertEqual(m2.browser_context_id, "bc-work")
            self.assertEqual(m2.reusable_target_id, "")
            self.assertEqual(len(fake.probe_navigations), 2)

            # 3. 在目标窗口新建页签必须落入 bc-work 而非 Target.createTarget
            new_tid = await open_blank_tab_in_context(fake.send, target_bc=m2.browser_context_id)
            self.assertEqual(fake.targets[new_tid]["browserContextId"], "bc-work")
            self.assertEqual(fake.created_via_create_target, [])

            # 4. 提取 Cookies 必须隔离串号，返回 Profile 2 专属 Cookie
            cks = await extract_cookies_from_context(fake.send, target_bc="bc-work")
            kv = {c["name"]: c["value"] for c in cks}
            self.assertEqual(kv["auth_token"], "tok_profile2")

            # 5. 目标窗口未打开时明确报错提示
            with self.assertRaises(RuntimeError) as ctx:
                await resolve_target_browser_context(
                    fake.send,
                    ws_url=ws_url,
                    target_profile="Profile 9",
                )
            self.assertIn("Profile 9", str(ctx.exception))
            self.assertIn("先在 Chrome 中打开该账号的窗口", str(ctx.exception))

        asyncio.run(_run())

    def test_cookie_sync_and_douyin_collects_respect_chrome_profile(self):
        async def _run():
            fake = _FakeMultiProfileCDP()
            ws_url = "ws://127.0.0.1:9222/devtools/browser/test-uuid-2"

            async def _fake_ws_connect(*args, **kwargs):
                return _FakeWebSocket(fake)

            with (
                patch.object(cookie_cdp, "resolve_browser_ws_url_sync", return_value=ws_url),
                patch.object(cookie_cdp, "ws_connect", side_effect=_fake_ws_connect),
            ):
                # 自动模式保持原 Storage.getCookies 行为（返回 active_bc=Default）
                auto_cks = await cookie_cdp.extract_cookies_from_cdp(["x.com"], chrome_profile="")
                self.assertEqual({c["name"]: c["value"] for c in auto_cks}["auth_token"], "tok_default")

                # 指定 Profile 2 时返回 Profile 2 的专属 Cookie（无串号）
                p2_cks = await cookie_cdp.extract_cookies_from_cdp(["x.com"], chrome_profile="Profile 2")
                self.assertEqual({c["name"]: c["value"] for c in p2_cks}["auth_token"], "tok_profile2")

            with (
                patch.object(dy_sync, "probe_chrome_port_passive", return_value={"ready": True}),
                patch.object(dy_sync, "resolve_browser_ws_url_sync", return_value=ws_url),
                patch.object(dy_sync, "ws_connect", side_effect=_fake_ws_connect),
            ):
                # Default 窗口虽已有 douyin.com 页签，但指定 Profile 2 必须落入 Profile 2 窗口并拉到 Profile 2 收藏夹
                cols = await dy_sync.fetch_douyin_collects_via_cdp(chrome_profile="Profile 2")
                self.assertEqual(len(cols), 1)
                self.assertEqual(cols[0]["id"], "200")
                self.assertEqual(cols[0]["name"], "Profile2收藏夹")
                self.assertEqual(fake.created_via_create_target, [])

        asyncio.run(_run())

    def test_douyin_and_twitter_chrome_pools_reuse_probe_tab_and_scope_tabs(self):
        import sys

        tw_dir = str(Path(__file__).resolve().parent.parent / "plugins" / "twitter")
        added_tw_path = tw_dir not in sys.path
        if added_tw_path:
            sys.path.insert(0, tw_dir)
        try:
            from plugins.douyin import chrome as dy_chrome_mod, config as dy_cfg
            import chrome as tw_chrome_mod
            import config as tw_cfg
        finally:
            if added_tw_path and tw_dir in sys.path:
                sys.path.remove(tw_dir)

        class _FakeClient:
            def __init__(self, fake_cdp: _FakeMultiProfileCDP, ws_url: str) -> None:
                self._fake = fake_cdp
                self._ws_url = ws_url
                self.is_closed = False

            @property
            def ws_url(self) -> str:
                return self._ws_url

            async def send(self, method: str, params=None, *, session_id=None, timeout=30.0):
                return await self._fake.send(method, params, session_id=session_id, timeout=timeout)

            def register_session(self, sid, handler):
                pass

            def unregister_session(self, sid):
                pass

            async def aclose(self):
                self.is_closed = True

        async def _run():
            fake = _FakeMultiProfileCDP()
            ws_url = "ws://127.0.0.1:9222/devtools/browser/test-uuid-pool"
            client = _FakeClient(fake, ws_url)

            # 1. 验证 DouyinChrome：首次建页复用命中探测页，第二页通过 window.open 落入 bc-work
            dy_pool = dy_chrome_mod._DouyinChrome()
            with (
                patch.object(dy_cfg, "chrome_profile", "Profile 2"),
                patch.object(dy_cfg, "chrome_max_tabs", 2),
                patch.object(dy_chrome_mod.CDPClient, "connect", return_value=client),
            ):
                await dy_pool.connect()
                self.assertEqual(dy_pool._target_bc, "bc-work")
                probe_tid = dy_pool._reusable_probe_target_id
                self.assertTrue(probe_tid)

                h1 = await dy_pool._create_tab_handle()
                self.assertEqual(h1.target_id, probe_tid)
                self.assertEqual(fake.targets[h1.target_id]["browserContextId"], "bc-work")

                h2 = await dy_pool._create_tab_handle()
                self.assertNotEqual(h2.target_id, probe_tid)
                self.assertEqual(fake.targets[h2.target_id]["browserContextId"], "bc-work")
                self.assertEqual(fake.created_via_create_target, [])
                await dy_pool.close_all()

            # 2. 验证 Twitter _Chrome：命中缓存后通过 window.open 落入 bc-work，且 sync_cookies_once 走 session 级防串号
            client2 = _FakeClient(fake, ws_url)
            tw_pool = tw_chrome_mod._Chrome()
            captured_cookies: list[str] = []
            with (
                patch.object(tw_cfg, "chrome_profile", "Profile 2"),
                patch.object(tw_cfg, "chrome_max_tabs", 1),
                patch.object(tw_cfg, "persist_auth_cookies", side_effect=lambda ck, **kw: captured_cookies.append(ck)),
                patch.object(tw_chrome_mod.CDPClient, "connect", return_value=client2),
            ):
                await tw_pool.connect()
                self.assertEqual(tw_pool._target_bc, "bc-work")
                th1 = await tw_pool._create_tab_handle()
                self.assertEqual(fake.targets[th1.target_id]["browserContextId"], "bc-work")
                self.assertEqual(fake.created_via_create_target, [])

                class _DummyTab:
                    def __init__(self, handle):
                        self._handle = handle

                    async def peek_logged_in_handle(self):
                        return "work_handle"

                ok = await tw_pool.sync_cookies_once(_DummyTab(th1))
                self.assertTrue(ok)
                self.assertEqual(len(captured_cookies), 1)
                self.assertIn("auth_token=tok_profile2", captured_cookies[0])
                await tw_pool.close_all()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
