"""离线回归与故障注入测试：插件协议 Hook 隔离加载、坏 Hook 降级与通用子进程 RPC 健壮性。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.db import MultiSourceDatabaseHub
from core.plugin_manager import PluginManager
from core.plugin_manager.hook_loader import (
    clear_hook_cache,
    load_plugin_hooks,
    load_plugin_hooks_by_id,
)
from core.thumbs import ThumbnailService


class TestPluginHookIsolationAndFaultInjection(unittest.IsolatedAsyncioTestCase):
    def test_01_load_all_five_plugins_zero_sys_modules_pollution(self) -> None:
        """同时加载全部 5 个插件 Hook：sys.path 不变，sys.modules 零同名模块污染。"""
        clear_hook_cache()
        sys_path_before = list(sys.path)
        sentinel_names = ("config", "parser", "spider", "chrome", "cdp_client")
        had_before = {name: (name in sys.modules) for name in sentinel_names}

        plugin_ids = ("twitter", "pixiv", "ehentai", "douyin", "hunter")
        loaded = {}
        for pid in plugin_ids:
            hooks = load_plugin_hooks_by_id(pid)
            self.assertIsNone(hooks.load_error, f"{pid} hook load failed: {hooks.load_error}")
            self.assertIsNotNone(hooks.module, f"{pid} hook module is None")
            self.assertEqual(hooks.module.__name__, f"plugins.{pid}.core_hooks")
            loaded[pid] = hooks

        # 验证关键 Hook 接口存在
        self.assertTrue(loaded["twitter"].has("unfavorite_work"))
        self.assertTrue(loaded["twitter"].has("resolve_targets"))
        self.assertTrue(loaded["pixiv"].has("unfavorite_work"))
        self.assertTrue(loaded["pixiv"].has("verify_cookies_online"))
        self.assertTrue(loaded["ehentai"].has("normalize_config"))
        self.assertTrue(loaded["douyin"].has("sync_collects"))
        self.assertTrue(loaded["douyin"].has("unfavorite_work"))
        self.assertTrue(loaded["hunter"].has("verify_cookies_online"))

        # 严禁修改 sys.path，且不得向 sys.modules 注入任何顶层同名插件模块
        self.assertEqual(sys.path, sys_path_before)
        for name in sentinel_names:
            if not had_before[name]:
                self.assertNotIn(name, sys.modules, f"顶层模块 {name} 被 Hook 加载污染进 sys.modules")

    def test_02_broken_hook_syntax_and_import_error_isolated(self) -> None:
        """单插件 core_hooks.py 存在语法错或导入异常时，主后端正常启动且其他插件不受影响。"""
        clear_hook_cache()
        with tempfile.TemporaryDirectory() as td:
            plugins_root = os.path.join(td, "plugins")

            # 1) 语法错误插件
            bad_syn = os.path.join(plugins_root, "bad_syntax")
            os.makedirs(bad_syn)
            with open(os.path.join(bad_syn, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump({"id": "bad_syntax", "source": "bad_syntax", "name": "BadSyntax"}, f)
            with open(os.path.join(bad_syn, "core_hooks.py"), "w", encoding="utf-8") as f:
                f.write("def broken(:\n    pass\n")

            # 2) 导入错误插件
            bad_imp = os.path.join(plugins_root, "bad_import")
            os.makedirs(bad_imp)
            with open(os.path.join(bad_imp, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump({"id": "bad_import", "source": "bad_import", "name": "BadImport"}, f)
            with open(os.path.join(bad_imp, "core_hooks.py"), "w", encoding="utf-8") as f:
                f.write("import nonexistent_third_party_pkg_xyz_999\n")

            # 3) 正常插件
            good_dir = os.path.join(plugins_root, "good_site")
            os.makedirs(good_dir)
            with open(os.path.join(good_dir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump({"id": "good_site", "source": "good_site", "name": "GoodSite"}, f)
            with open(os.path.join(good_dir, "core_hooks.py"), "w", encoding="utf-8") as f:
                f.write(
                    "def normalize_config(merged, default_cfg):\n"
                    "    merged['normalized_by_hook'] = True\n"
                    "    return merged\n"
                )

            db = MultiSourceDatabaseHub()
            thumbs = ThumbnailService(os.path.join(td, "thumbs"), os.path.join(td, "avatars"))
            try:
                with self.assertLogs("phanes.plugin_hooks", level="ERROR"):
                    pm = PluginManager(plugins_root, db, thumbs)
                    syn_hooks = pm.get_plugin("bad_syntax").get_hooks()
                    imp_hooks = pm.get_plugin("bad_import").get_hooks()

                self.assertIsNone(syn_hooks.module)
                self.assertIn("SyntaxError", syn_hooks.load_error or "")
                self.assertIsNone(imp_hooks.module)
                self.assertIn("ModuleNotFoundError", imp_hooks.load_error or "")

                # 坏插件配置保存仍正常降级运行，不抛异常
                saved_bad = pm.get_plugin("bad_syntax").save_config({"run_mode": "update"})
                self.assertEqual(saved_bad["run_mode"], "update")

                # 正常插件完全不受影响
                good_hooks = pm.get_plugin("good_site").get_hooks()
                self.assertIsNone(good_hooks.load_error)
                saved_good = pm.get_plugin("good_site").save_config({"run_mode": "traverse"})
                self.assertTrue(saved_good.get("normalized_by_hook"))
            finally:
                db.close_all()
                thumbs.close()

    async def test_03_generic_plugin_rpc_concurrency_timeout_and_crash_cleanup(self) -> None:
        """通用子进程 RPC：并发多 req_id 乱序结算、超时清理与子进程崩溃零 Future 泄露。"""
        with tempfile.TemporaryDirectory() as td:
            plugins_root = os.path.join(td, "plugins")
            for pid in ("alpha", "beta"):
                pdir = os.path.join(plugins_root, pid)
                os.makedirs(pdir)
                with open(os.path.join(pdir, "manifest.json"), "w", encoding="utf-8") as f:
                    json.dump({"id": pid, "source": pid, "name": pid.title()}, f)

            db = MultiSourceDatabaseHub()
            thumbs = ThumbnailService(os.path.join(td, "thumbs"), os.path.join(td, "avatars"))
            try:
                pm = PluginManager(plugins_root, db, thumbs)
                alpha = pm.get_plugin("alpha")
                beta = pm.get_plugin("beta")
                inst_a = alpha.get_instance("default", create=True)
                inst_b = beta.get_instance("default", create=True)

                written_a: list[bytes] = []
                written_b: list[bytes] = []

                class _FakeStdin:
                    def __init__(self, sink: list[bytes]) -> None:
                        self._sink = sink

                    def write(self, data: bytes) -> None:
                        self._sink.append(data)

                    async def drain(self) -> None:
                        pass

                class _EOFStdout:
                    async def readline(self) -> bytes:
                        return b""

                class _FakeProc:
                    def __init__(self, sink: list[bytes]) -> None:
                        self.returncode = None
                        self.stdin = _FakeStdin(sink)
                        self.stdout = _EOFStdout()
                        self.stderr = None

                    async def wait(self) -> int:
                        self.returncode = 1
                        return 1

                proc_a = _FakeProc(written_a)
                proc_b = _FakeProc(written_b)
                inst_a.process = proc_a
                inst_b.process = proc_b

                # 1) 并发多 req_id，响应乱序到达
                t1 = asyncio.create_task(
                    pm.request_plugin_rpc("alpha", "PING", {"seq": 1}, "ping_result", timeout=5.0)
                )
                t2 = asyncio.create_task(
                    pm.request_plugin_rpc("alpha", "PING", {"seq": 2}, "ping_result", timeout=5.0)
                )
                await asyncio.sleep(0.02)
                self.assertEqual(len(written_a), 2)
                p1 = json.loads(written_a[0].decode("utf-8").split(" ", 1)[1])
                p2 = json.loads(written_a[1].decode("utf-8").split(" ", 1)[1])

                # 先回复第 2 个，再回复第 1 个
                await pm._handle_plugin_event(
                    alpha,
                    inst_a,
                    {"type": "ping_result", "data": {"req_id": p2["req_id"], "ok": True, "val": 2}},
                )
                await pm._handle_plugin_event(
                    alpha,
                    inst_a,
                    {"type": "ping_result", "data": {"req_id": p1["req_id"], "ok": True, "val": 1}},
                )
                r1, r2 = await asyncio.gather(t1, t2)
                self.assertEqual(r1["val"], 1)
                self.assertEqual(r2["val"], 2)
                self.assertEqual(len(pm._pending_rpc), 0)

                # 2) 超时结算且不泄露 Future
                r_timeout = await pm.request_plugin_rpc(
                    "alpha", "PING", {"seq": 3}, "ping_result", timeout=0.05
                )
                self.assertFalse(r_timeout["ok"])
                self.assertEqual(r_timeout["message"], "crawler_rpc_timeout")
                self.assertEqual(len(pm._pending_rpc), 0)

                # 3) alpha 崩溃时仅结算 alpha 的全部挂起 Future，不影响 beta
                t_a1 = asyncio.create_task(
                    pm.request_plugin_rpc("alpha", "PING", {"seq": 4}, "ping_result", timeout=10.0)
                )
                t_a2 = asyncio.create_task(
                    pm.request_plugin_rpc("alpha", "PING", {"seq": 5}, "ping_result", timeout=10.0)
                )
                t_b1 = asyncio.create_task(
                    pm.request_plugin_rpc("beta", "PING", {"seq": 6}, "ping_result", timeout=10.0)
                )
                await asyncio.sleep(0.02)
                self.assertEqual(len(pm._pending_rpc), 3)

                await pm._read_stdout_loop(alpha, inst_a, proc_a)
                ra1, ra2 = await asyncio.gather(t_a1, t_a2)
                self.assertFalse(ra1["ok"])
                self.assertEqual(ra1["message"], "crawler_exited")
                self.assertFalse(ra2["ok"])
                self.assertEqual(ra2["message"], "crawler_exited")

                # beta 仍挂起且可正常完成
                self.assertEqual(len(pm._pending_rpc), 1)
                pb1 = json.loads(written_b[0].decode("utf-8").split(" ", 1)[1])
                await pm._handle_plugin_event(
                    beta,
                    inst_b,
                    {"type": "ping_result", "data": {"req_id": pb1["req_id"], "ok": True, "val": 99}},
                )
                rb1 = await asyncio.wait_for(t_b1, timeout=1.0)
                self.assertTrue(rb1["ok"])
                self.assertEqual(rb1["val"], 99)
                self.assertEqual(len(pm._pending_rpc), 0)
            finally:
                db.close_all()
                thumbs.close()


if __name__ == "__main__":
    unittest.main()
