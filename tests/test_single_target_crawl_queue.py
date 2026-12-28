"""单目标快捷爬取、每插件串行去重队列、就绪判定与异常熔断离线测试。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.plugin_manager import PluginManager
from plugins.douyin import core_hooks as douyin_hooks
from plugins.ehentai import core_hooks as ehentai_hooks
from plugins.ehentai.spider import EHentaiFavoritesSpider
from plugins.jmcomic import core_hooks as jmcomic_hooks
from plugins.pixiv import core_hooks as pixiv_hooks
from plugins.twitter import core_hooks as twitter_hooks


_MOCK_RUNNER_CODE = r'''
import json
import os
import sys
import time

args = sys.argv[1:]
mode = "update"
single = ""
for i, a in enumerate(args):
    if a == "--mode" and i + 1 < len(args):
        mode = args[i + 1]
    elif a == "--single-creator" and i + 1 < len(args):
        single = args[i + 1]

log_file = os.environ.get("MOCK_RUN_LOG", "")
if log_file:
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(json.dumps({"mode": mode, "single": single}, ensure_ascii=False) + "\n")

if single == "auth_fail":
    print('@@EVENT@@' + json.dumps({"type": "auth_error", "data": {"kind": "cookies", "message": "Cookie 已失效，请重新同步"}}, ensure_ascii=False), flush=True)
    sys.exit(2)

if single == "auth_reason_only":
    print('@@EVENT@@' + json.dumps({"type": "auth_error", "data": {"reason": "session_expired"}}, ensure_ascii=False), flush=True)
    sys.exit(0)

if single == "log_auth_fail_exit0":
    print('@@EVENT@@' + json.dumps({"type": "log", "data": {"level": "WARN", "message": "CDP WebSocket 已断开，请重新连接"}}, ensure_ascii=False), flush=True)
    sys.exit(0)

if single == "stderr_auth_fail_exit0":
    sys.stderr.write("无法连接 Chrome 调试端口\n")
    sys.stderr.flush()
    sys.exit(0)

if single == "target_404":
    print('@@EVENT@@' + json.dumps({"type": "log", "data": {"level": "WARN", "message": "目标画师 404 不存在，已跳过"}}, ensure_ascii=False), flush=True)
    sys.exit(1)

if single.startswith("slow_"):
    # 等待 stdin STOP 或超时退出
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        line = sys.stdin.readline()
        if not line or line.strip().upper() == "STOP":
            if single == "slow_graceful":
                time.sleep(0.25)
            break
    sys.exit(0)

time.sleep(0.08)
sys.exit(0)
'''


class PluginHooksAndReadinessTest(unittest.TestCase):
    def test_twitter_readiness_and_target_resolution(self) -> None:
        r_none = twitter_hooks.inspect_crawl_readiness({"auth": {}}, cdp_connected=False, chrome_probed=False)
        self.assertFalse(r_none["ready"])

        r_cdp = twitter_hooks.inspect_crawl_readiness({"auth": {}}, cdp_connected=True)
        self.assertTrue(r_cdp["ready"])
        self.assertEqual(r_cdp["auth_kind"], "browser")

        r_probe = twitter_hooks.inspect_crawl_readiness({"auth": {}}, chrome_probed=True)
        self.assertTrue(r_probe["ready"])
        self.assertEqual(r_probe["auth_kind"], "browser")

        # 仅有 Cookies 但未连接 Chrome 调试浏览器时必须返回未就绪，避免自动开爬直接撞墙
        r_ck = twitter_hooks.inspect_crawl_readiness(
            {"auth": {"cookies": "auth_token=abc; ct0=def"}},
            cdp_connected=False,
            chrome_probed=False,
        )
        self.assertFalse(r_ck["ready"])
        self.assertEqual(r_ck["auth_kind"], "browser")

        t1 = twitter_hooks.resolve_single_crawl_target({}, {"kind": "config_target", "value": "@Alice_Art"})
        self.assertIsNotNone(t1)
        self.assertEqual(t1["cli_token"], "Alice_Art")
        self.assertEqual(t1["dedup_key"], "creator:alice_art")

    def test_pixiv_readiness_and_bookmarks_resolution(self) -> None:
        self.assertFalse(pixiv_hooks.inspect_crawl_readiness({"auth": {}})["ready"])
        r_ok = pixiv_hooks.inspect_crawl_readiness({"auth": {"cookies": "PHPSESSID=123456_abcdef"}})
        self.assertTrue(r_ok["ready"])
        self.assertEqual(r_ok["auth_kind"], "cookies")

        t_uid = pixiv_hooks.resolve_single_crawl_target({}, {"kind": "config_target", "value": "987654"})
        self.assertEqual(t_uid["cli_token"], "987654")
        self.assertEqual(t_uid["dedup_key"], "creator:987654")

        t_bm = pixiv_hooks.resolve_single_crawl_target(
            {"auth": {"cookies": "PHPSESSID=123456_abcdef"}},
            {"kind": "creator", "creator_id": 1},
            creator_row={"handle": "my_bookmarks", "group_type": "favorites", "display_name": "我的收藏"},
        )
        self.assertEqual(t_bm["cli_token"], "bookmarks:123456")
        self.assertEqual(t_bm["dedup_key"], "bookmarks:123456")
        self.assertEqual(t_bm["target_kind"], "collection")

        # 支持直接以 kind="collection" 无 creator_row 解析本人收藏夹（即使未开启 crawl_my_bookmarks）
        t_col_only = pixiv_hooks.resolve_single_crawl_target(
            {"auth": {"cookies": "PHPSESSID=123456_abcdef"}, "targets": {"crawl_my_bookmarks": False}},
            {"kind": "collection", "value": "bookmarks"},
        )
        self.assertIsNotNone(t_col_only)
        self.assertEqual(t_col_only["cli_token"], "bookmarks:123456")
        self.assertEqual(t_col_only["dedup_key"], "bookmarks:123456")
        self.assertEqual(t_col_only["target_kind"], "collection")

        # 验证 Pixiv plugin_runner 单目标路由：bookmarks:<uid> 不受 crawl_my_bookmarks=False 阻断且遵循 crawl_private_bookmarks
        from plugins.pixiv.plugin_runner import build_single_creator_spiders
        from plugins.pixiv.spider import PixivBookmarksSpider, PixivIllustsSpider

        with tempfile.TemporaryDirectory() as tmp:
            cfg_priv = {
                "paths": {"library_path": tmp},
                "targets": {"crawl_my_bookmarks": False, "crawl_private_bookmarks": True},
            }
            sp_both = build_single_creator_spiders(
                "bookmarks:123456",
                my_uid="123456",
                cfg=cfg_priv,
                dedup=MagicMock(),
                crawl_mode="update",
                max_pages=2,
            )
            self.assertEqual(len(sp_both), 2)
            self.assertTrue(all(isinstance(s, PixivBookmarksSpider) for s in sp_both))
            self.assertEqual([s.rest for s in sp_both], ["show", "hide"])

            cfg_pub_only = {
                "paths": {"library_path": tmp},
                "targets": {"crawl_my_bookmarks": False, "crawl_private_bookmarks": False},
            }
            sp_pub = build_single_creator_spiders(
                "bookmarks:123456",
                my_uid="123456",
                cfg=cfg_pub_only,
                dedup=MagicMock(),
                crawl_mode="update",
                max_pages=None,
            )
            self.assertEqual(len(sp_pub), 1)
            self.assertIsInstance(sp_pub[0], PixivBookmarksSpider)
            self.assertEqual(sp_pub[0].rest, "show")

            sp_artist = build_single_creator_spiders(
                "987654",
                my_uid="123456",
                cfg=cfg_pub_only,
                dedup=MagicMock(),
                crawl_mode="update",
                max_pages=None,
            )
            self.assertEqual(len(sp_artist), 1)
            self.assertIsInstance(sp_artist[0], PixivIllustsSpider)

    def test_douyin_readiness_and_collection_resolution(self) -> None:
        self.assertFalse(douyin_hooks.inspect_crawl_readiness({}, cdp_connected=False, chrome_probed=False)["ready"])
        self.assertTrue(douyin_hooks.inspect_crawl_readiness({}, cdp_connected=True)["ready"])

        t_def = douyin_hooks.resolve_single_crawl_target({}, {"kind": "collection", "value": "favorites"})
        self.assertEqual(t_def["cli_token"], "favorites")
        self.assertEqual(t_def["dedup_key"], "collection:favorites")

        t_col = douyin_hooks.resolve_single_crawl_target(
            {"crawler": {"known_collects": [{"id": "778899", "name": "精选舞蹈"}]}},
            {"kind": "collection", "value": "778899"},
        )
        self.assertEqual(t_col["cli_token"], "favorites_778899")
        self.assertEqual(t_col["display_label"], "精选舞蹈")

    def test_ehentai_readiness_favcat_and_spider_support(self) -> None:
        self.assertFalse(ehentai_hooks.inspect_crawl_readiness({"auth": {}})["ready"])
        self.assertTrue(
            ehentai_hooks.inspect_crawl_readiness(
                {"auth": {"cookies": "ipb_member_id=100; ipb_pass_hash=xyz"}}
            )["ready"]
        )

        t_cat = ehentai_hooks.resolve_single_crawl_target({}, {"kind": "collection", "value": "3"})
        self.assertEqual(t_cat["cli_token"], "favcat_3")
        self.assertEqual(t_cat["dedup_key"], "collection:favcat_3")
        self.assertEqual(t_cat["target_kind"], "collection")

        t_row = ehentai_hooks.resolve_single_crawl_target(
            {},
            {"kind": "creator", "creator_id": 5},
            creator_row={"handle": "favcat_7", "favcat": 7, "display_name": "Cosplay"},
        )
        self.assertEqual(t_row["cli_token"], "favcat_7")
        self.assertEqual(t_row["display_label"], "Cosplay")

        t_gal = ehentai_hooks.resolve_single_crawl_target(
            {},
            {"kind": "work", "value": "https://e-hentai.org/g/12345/abcdef1234/"},
        )
        self.assertEqual(t_gal["dedup_key"], "work:12345")

        # 验证 EHentaiFavoritesSpider 正确解析 favcat_3 并保留增量跳过语义
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"crawler": {"favcats": [0, 1, 2, 3, 4]}, "paths": {"library_path": tmp}}
            spider_cat = EHentaiFavoritesSpider(
                cfg=cfg, db_path=os.path.join(tmp, "eh.db"), downloader=MagicMock(), mode="update", single_creator="favcat_3"
            )
            self.assertEqual(spider_cat.favcats, [3])
            self.assertEqual(spider_cat._single_favcat, 3)
            self.assertFalse(spider_cat._is_single_gallery)

            spider_gal = EHentaiFavoritesSpider(
                cfg=cfg, db_path=os.path.join(tmp, "eh.db"), downloader=MagicMock(), mode="update", single_creator="12345/abcdef"
            )
            self.assertIsNone(spider_gal._single_favcat)
            self.assertTrue(spider_gal._is_single_gallery)

    def test_jmcomic_readiness_public_vs_collection(self) -> None:
        r_pub = jmcomic_hooks.inspect_crawl_readiness({"auth": {}}, target_kind="creator")
        self.assertTrue(r_pub["ready"])
        self.assertEqual(r_pub["auth_kind"], "public")

        r_col_unauth = jmcomic_hooks.inspect_crawl_readiness({"auth": {}}, target_kind="collection")
        self.assertFalse(r_col_unauth["ready"])

        r_col_auth = jmcomic_hooks.inspect_crawl_readiness(
            {"auth": {"cookies": "AVS=token123"}}, target_kind="collection"
        )
        self.assertTrue(r_col_auth["ready"])

        t_local = jmcomic_hooks.resolve_single_crawl_target({}, {"kind": "collection", "value": "local_favorites"})
        self.assertEqual(t_local["cli_token"], "local_favorites")
        self.assertEqual(t_local["target_kind"], "local_collection")

        t_fav = jmcomic_hooks.resolve_single_crawl_target(
            {"crawler": {"known_collects": [{"id": "42", "name": "精选"}]}},
            {"kind": "collection", "value": "42"},
        )
        self.assertEqual(t_fav["cli_token"], "fav_42")
        self.assertEqual(t_fav["display_label"], "精选")

        t_album = jmcomic_hooks.resolve_single_crawl_target(
            {}, {"kind": "config_target", "field": "targets.albums", "value": "JM556677"}
        )
        self.assertEqual(t_album["cli_token"], "556677")
        self.assertEqual(t_album["target_kind"], "work")


class PluginQueueOrchestrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.plugins_root = self.root / "plugins"
        self.pdir = self.plugins_root / "mocksite"
        self.pdir.mkdir(parents=True)
        self.run_log = self.root / "runs.jsonl"

        manifest = {
            "id": "mocksite",
            "source": "mocksite",
            "name": "MockSite",
            "entry": "runner.py",
            "supports_single_creator_crawl": True,
            "supports_cookie_sync": True,
            "modes": [{"id": "update"}, {"id": "traverse"}],
        }
        (self.pdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (self.pdir / "config.json").write_text(
            json.dumps({"auth": {"cookies": "session=ok"}, "paths": {"library_path": str(self.root / "lib")}}),
            encoding="utf-8",
        )
        (self.pdir / "runner.py").write_text(_MOCK_RUNNER_CODE, encoding="utf-8")

        self.events: list[dict] = []
        self.db = MagicMock()
        self.db.get_creator_detail.return_value = {"id": 9, "handle": "alice", "display_name": "Alice"}

        self.pm = PluginManager(
            str(self.plugins_root),
            db=self.db,
            thumbs=MagicMock(),
            broadcast_cb=lambda msg: self.events.append(msg),
            extra_env_provider=lambda: {"MOCK_RUN_LOG": str(self.run_log)},
        )

    async def asyncTearDown(self) -> None:
        await self.pm.stop_all_instances("mocksite", timeout=2.0)
        self._tmp.cleanup()

    def _read_runs(self) -> list[dict]:
        if not self.run_log.exists():
            return []
        return [json.loads(line) for line in self.run_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    async def _wait_idle(self, timeout: float = 5.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        plugin = self.pm.get_plugin("mocksite")
        while asyncio.get_running_loop().time() < deadline:
            inst = plugin.get_instance()
            if not inst.is_running() and not inst.task_queue and inst.active_task is None:
                await asyncio.sleep(0.05)
                if not inst.is_running() and not inst.task_queue and inst.active_task is None:
                    return
            await asyncio.sleep(0.05)
        self.fail("PluginManager did not become idle within timeout")

    async def test_fifo_queue_dedup_and_mode_upgrade(self) -> None:
        res1 = await self.pm.enqueue_single_targets(
            "mocksite",
            [
                {"kind": "config_target", "value": "u1"},
                {"kind": "config_target", "value": "u2"},
                {"kind": "config_target", "value": "u2"},  # 幂等去重
                {"kind": "config_target", "value": "u3"},
            ],
            mode="update",
            trigger="auto_add",
        )
        statuses = [r["status"] for r in res1["results"]]
        self.assertEqual(statuses, ["started", "queued", "deduped", "queued"])

        # 将排队中的 u2 从 update 原地升级为 traverse
        res_up = await self.pm.enqueue_single_targets(
            "mocksite",
            [{"kind": "config_target", "value": "u2"}],
            mode="traverse",
            trigger="manual",
        )
        self.assertEqual(res_up["results"][0]["status"], "deduped")
        self.assertTrue(res_up["results"][0]["upgraded"])

        await self._wait_idle()
        runs = self._read_runs()
        self.assertEqual(
            runs,
            [
                {"mode": "update", "single": "u1"},
                {"mode": "traverse", "single": "u2"},
                {"mode": "update", "single": "u3"},
            ],
        )

    async def test_auth_error_circuit_breaker_clears_remaining_queue(self) -> None:
        res = await self.pm.enqueue_single_targets(
            "mocksite",
            [
                {"kind": "config_target", "value": "auth_fail"},
                {"kind": "config_target", "value": "should_not_run_1"},
                {"kind": "config_target", "value": "should_not_run_2"},
            ],
            mode="update",
        )
        self.assertEqual([r["status"] for r in res["results"]], ["started", "queued", "queued"])
        await self._wait_idle()

        runs = self._read_runs()
        self.assertEqual(runs, [{"mode": "update", "single": "auth_fail"}])
        halted = [e for e in self.events if e.get("type") == "plugin_queue_halted"]
        self.assertEqual(len(halted), 1)
        self.assertEqual(halted[0]["data"]["dropped"], 2)

    async def test_non_auth_single_target_error_continues_queue(self) -> None:
        await self.pm.enqueue_single_targets(
            "mocksite",
            [
                {"kind": "config_target", "value": "target_404"},
                {"kind": "config_target", "value": "after_404"},
            ],
            mode="update",
        )
        await self._wait_idle()
        runs = self._read_runs()
        self.assertEqual(
            runs,
            [
                {"mode": "update", "single": "target_404"},
                {"mode": "update", "single": "after_404"},
            ],
        )

    async def test_skip_current_vs_stop_all_and_remove_task(self) -> None:
        res = await self.pm.enqueue_single_targets(
            "mocksite",
            [
                {"kind": "config_target", "value": "slow_1"},
                {"kind": "config_target", "value": "remove_me"},
                {"kind": "config_target", "value": "u_after_skip"},
            ],
            mode="update",
        )
        rm_id = res["results"][1]["task_id"]
        rm_res = await self.pm.remove_queued_task("mocksite", rm_id)
        self.assertTrue(rm_res["removed"])

        # 仅停止当前 slow_1，保留队列并自动启动 u_after_skip
        await self.pm.stop_plugin("mocksite", clear_queue=False)
        await self._wait_idle()
        runs = self._read_runs()
        self.assertEqual(
            runs,
            [
                {"mode": "update", "single": "slow_1"},
                {"mode": "update", "single": "u_after_skip"},
            ],
        )

    async def test_not_ready_blocks_spawn_and_creator_lookup_uses_source(self) -> None:
        # 清空 cookies -> 未就绪，不应拉起进程
        (self.pdir / "config.json").write_text(json.dumps({"auth": {"cookies": ""}}), encoding="utf-8")
        res = await self.pm.enqueue_single_targets(
            "mocksite",
            [{"kind": "creator", "creator_id": 9}],
            mode="update",
        )
        self.assertEqual(res["results"][0]["status"], "not_ready")
        self.db.get_creator_detail.assert_called_with(9, source="mocksite")
        self.assertEqual(self._read_runs(), [])

    async def test_log_and_stderr_auth_error_exit0_halts_queue(self) -> None:
        # 1. 日志正则命中且子进程以退出码 0 结束 -> 仍须熔断清空后续队列
        await self.pm.enqueue_single_targets(
            "mocksite",
            [
                {"kind": "config_target", "value": "log_auth_fail_exit0"},
                {"kind": "config_target", "value": "blocked_by_log"},
            ],
            mode="update",
        )
        await self._wait_idle()
        self.assertEqual(self._read_runs(), [{"mode": "update", "single": "log_auth_fail_exit0"}])
        halted = [e for e in self.events if e.get("type") == "plugin_queue_halted"]
        self.assertEqual(len(halted), 1)
        self.assertEqual(halted[0]["data"]["dropped"], 1)

        # 2. 仅 stderr 输出浏览器断连文本且退出码 0 -> 等待 stderr_task 排空后触发熔断
        self.events.clear()
        await self.pm.enqueue_single_targets(
            "mocksite",
            [
                {"kind": "config_target", "value": "stderr_auth_fail_exit0"},
                {"kind": "config_target", "value": "blocked_by_stderr"},
            ],
            mode="update",
        )
        await self._wait_idle()
        self.assertEqual(
            self._read_runs(),
            [
                {"mode": "update", "single": "log_auth_fail_exit0"},
                {"mode": "update", "single": "stderr_auth_fail_exit0"},
            ],
        )
        halted_stderr = [e for e in self.events if e.get("type") == "plugin_queue_halted"]
        self.assertEqual(len(halted_stderr), 1)
        self.assertEqual(halted_stderr[0]["data"]["dropped"], 1)

    async def test_auth_error_reason_only_halts_queue(self) -> None:
        await self.pm.enqueue_single_targets(
            "mocksite",
            [
                {"kind": "config_target", "value": "auth_reason_only"},
                {"kind": "config_target", "value": "blocked_by_reason"},
            ],
            mode="update",
        )
        await self._wait_idle()
        self.assertEqual(self._read_runs(), [{"mode": "update", "single": "auth_reason_only"}])
        halted = [e for e in self.events if e.get("type") == "plugin_queue_halted"]
        self.assertEqual(len(halted), 1)
        self.assertEqual(halted[0]["data"]["reason"], "session_expired")

    async def test_concurrent_start_and_enqueue_prevents_duplicate_spawn(self) -> None:
        # 并发触发 start_plugin 与 enqueue_single_targets，验证默认槽位互斥，不产生并发双进程或孤儿句柄
        spawn_pids: list[int] = []
        orig_create = asyncio.create_subprocess_exec

        async def _tracked_spawn(*args, **kwargs):
            await asyncio.sleep(0.05)
            proc = await orig_create(*args, **kwargs)
            spawn_pids.append(proc.pid)
            return proc

        from unittest.mock import patch

        with patch("core.plugin_manager.lifecycle.asyncio.create_subprocess_exec", side_effect=_tracked_spawn):
            await asyncio.gather(
                self.pm.start_plugin("mocksite", mode="update"),
                self.pm.enqueue_single_targets(
                    "mocksite",
                    [{"kind": "config_target", "value": "u_race"}],
                    mode="update",
                ),
            )
            await self._wait_idle()

        runs = self._read_runs()
        # 若 start_plugin 先拿锁，则全量先跑、u_race 排队后跑（2 次顺序运行）；若 enqueue 先拿锁，start_plugin 见运行中直接返回（1 次运行）
        self.assertIn(len(spawn_pids), (1, 2))
        self.assertEqual(len(runs), len(spawn_pids))
        self.assertTrue(any(r["single"] == "u_race" for r in runs))

    async def test_stop_all_clears_queue_and_new_enqueue_during_stop_survives(self) -> None:
        # 1. stop_plugin(clear_queue=True) 应彻底清空排队任务
        await self.pm.enqueue_single_targets(
            "mocksite",
            [
                {"kind": "config_target", "value": "slow_1"},
                {"kind": "config_target", "value": "drop_1"},
                {"kind": "config_target", "value": "drop_2"},
            ],
            mode="update",
        )
        await self.pm.stop_plugin("mocksite", clear_queue=True)
        await self._wait_idle()
        self.assertEqual(self._read_runs(), [{"mode": "update", "single": "slow_1"}])

        # 2. stop_all 阶段二等待旧进程退出期间，用户显式追加的新任务不应被旧进程退出误清空
        await self.pm.enqueue_single_targets(
            "mocksite",
            [
                {"kind": "config_target", "value": "slow_graceful"},
                {"kind": "config_target", "value": "old_drop"},
            ],
            mode="update",
        )
        stop_task = asyncio.create_task(self.pm.stop_plugin("mocksite", clear_queue=True))
        await asyncio.sleep(0.08)
        enq_res = await self.pm.enqueue_single_targets(
            "mocksite",
            [{"kind": "config_target", "value": "fresh_after_stop"}],
            mode="update",
        )
        self.assertIn(enq_res["results"][0]["status"], ("queued", "started"))
        await stop_task
        await self._wait_idle()

        singles = [r["single"] for r in self._read_runs()]
        self.assertNotIn("old_drop", singles)
        self.assertIn("fresh_after_stop", singles)

    async def test_cdp_disconnect_clears_stale_probe_and_halts_queue_before_drain(self) -> None:
        from unittest.mock import patch

        plugin = self.pm.get_plugin("mocksite")
        plugin.manifest["supports_browser_probe"] = True
        plugin._last_env = {"ready": True, "mode": "cdp", "addr": "127.0.0.1:9222"}

        cdp_state = {"connected": True}
        self.pm.cdp_status_provider = lambda: dict(cdp_state)

        hooks = plugin.get_hooks()

        def _fake_browser_ready(_cfg, *, cdp_connected=False, chrome_probed=False, target_kind=""):
            return {
                "ready": bool(cdp_connected or chrome_probed),
                "auth_kind": "browser",
                "reason": "浏览器在线" if (cdp_connected or chrome_probed) else "浏览器已断开",
            }

        class _ProxyHooks:
            def get(self, name: str):
                if name == "inspect_crawl_readiness":
                    return _fake_browser_ready
                return hooks.get(name)

        with patch.object(plugin, "get_hooks", return_value=_ProxyHooks()):
            res = await self.pm.enqueue_single_targets(
                "mocksite",
                [
                    {"kind": "config_target", "value": "slow_1"},
                    {"kind": "config_target", "value": "after_cdp_drop"},
                ],
                mode="update",
            )
            self.assertEqual([r["status"] for r in res["results"]], ["started", "queued"])

            # 模拟 CDP Hub 推送断连事件：必须清除陈旧 _last_env 并立即推送最新 readiness=False
            self.events.clear()
            cdp_state["connected"] = False
            self.pm.on_cdp_status_changed({"connected": False})

            self.assertFalse(plugin._last_env.get("ready"))
            self.assertFalse(plugin.status["readiness"]["ready"])
            status_evts = [
                e for e in self.events if e.get("type") == "plugin_status" and e.get("plugin_id") == "mocksite"
            ]
            self.assertTrue(status_evts)
            self.assertFalse(status_evts[-1]["data"]["readiness"]["ready"])

            # 结束当前任务（保留队列）触发出队前就绪校验 -> 应拦截并熔断清空剩余队列
            await self.pm.stop_plugin("mocksite", clear_queue=False)
            await self._wait_idle()
            self.assertEqual(self._read_runs(), [{"mode": "update", "single": "slow_1"}])
            halted = [e for e in self.events if e.get("type") == "plugin_queue_halted"]
            self.assertEqual(len(halted), 1)
            self.assertEqual(halted[0]["data"]["dropped"], 1)

    async def test_event_plugin_updated_includes_fresh_readiness(self) -> None:
        plugin = self.pm.get_plugin("mocksite")
        inst = plugin.get_instance()
        self.events.clear()

        for etype, payload in (
            ("cookies_synced", {"status_text": "已同步", "cookie_count": 3}),
            ("collects_synced", {"count": 2, "status_text": "已同步 2 组"}),
            ("config_updated", {"message": "配置已更新"}),
        ):
            await self.pm._handle_plugin_event(plugin, inst, {"type": etype, "data": payload})

        updated_evts = [e for e in self.events if e.get("type") == "plugin_updated"]
        self.assertEqual(len(updated_evts), 3)
        for evt in updated_evts:
            data = evt["data"]
            self.assertIn("readiness", data)
            self.assertTrue(data["readiness"]["ready"])
            self.assertEqual(data["status"]["readiness"], data["readiness"])

    async def test_start_plugin_returns_already_running_and_preserves_creator_id(self) -> None:
        self.db.get_creator_detail.return_value = {"id": 42, "handle": "slow_1", "display_name": "SlowCreator"}
        enq = await self.pm.enqueue_single_targets(
            "mocksite",
            [{"kind": "creator", "creator_id": 42}],
            mode="update",
        )
        self.assertEqual(enq["results"][0]["status"], "started")
        self.assertEqual(enq["status"]["active_task"]["creator_id"], 42)

        # 默认槽位运行中再调 start_plugin，应显式返回 already_running=True 且不污染 inst.status
        dup = await self.pm.start_plugin("mocksite", mode="traverse")
        self.assertTrue(dup.get("already_running"))
        plugin = self.pm.get_plugin("mocksite")
        self.assertNotIn("already_running", plugin.get_instance().status)

        await self.pm.stop_plugin("mocksite", clear_queue=True)
        await self._wait_idle()


class PluginAuthErrorEmissionTest(unittest.IsolatedAsyncioTestCase):
    async def test_pixiv_emits_auth_error_on_401_not_429(self) -> None:
        from plugins.pixiv import spider as pixiv_spider

        captured: list[tuple[str, dict]] = []
        pixiv_spider.set_event_emitter(lambda t, p: captured.append((t, p)))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = {"auth": {"cookies": "PHPSESSID=1_x"}, "paths": {"library_path": tmp}}
                sp = pixiv_spider.PixivIllustsSpider("123", cfg=cfg, dedup=MagicMock())
                fake_dl = MagicMock()
                fake_dl.build_request.return_value = object()

                # 429 限流不触发 auth_error
                resp_429 = MagicMock(status_code=429)

                async def _send_429(_req):
                    return resp_429

                fake_dl.send = _send_429
                with self.assertRaises(RuntimeError):
                    await sp._fetch_user_profile(fake_dl)
                self.assertEqual([e for e in captured if e[0] == "auth_error"], [])

                # 401 登录失效必须触发 auth_error
                resp_401 = MagicMock(status_code=401)

                async def _send_401(_req):
                    return resp_401

                fake_dl.send = _send_401
                with self.assertRaises(RuntimeError):
                    await sp._fetch_user_profile(fake_dl)
                auth_evts = [e for e in captured if e[0] == "auth_error"]
                self.assertEqual(len(auth_evts), 1)
                self.assertEqual(auth_evts[0][1]["reason"], "http_401")
        finally:
            pixiv_spider.set_event_emitter(None)

    async def test_jmcomic_emits_auth_error_when_credentials_missing_for_fav(self) -> None:
        from plugins.jmcomic.spider import JMComicSpider

        captured: list[tuple[str, dict]] = []
        with tempfile.TemporaryDirectory() as tmp:
            adapter = MagicMock()
            adapter.has_credentials.return_value = False
            sp = JMComicSpider(
                cfg={"paths": {"library_path": tmp}},
                db_path=os.path.join(tmp, "jm.db"),
                plugin_dir=tmp,
                adapter=adapter,
                decoder=MagicMock(),
                emit_fn=lambda t, p: captured.append((t, p)),
            )
            await sp._run_favorites_phase(local_states={}, disk_index={}, target_fid="42")
            auth_evts = [e for e in captured if e[0] == "auth_error"]
            self.assertEqual(len(auth_evts), 1)
            self.assertEqual(auth_evts[0][1]["reason"], "missing_credentials")

    async def test_douyin_and_twitter_tab_listener_emit_auth_error_on_401(self) -> None:
        from plugins.douyin import spider_common as dy_common, tab_listener as dy_listener

        dy_events: list[tuple[str, dict]] = []
        tw_events: list[tuple[str, dict]] = []
        dy_common.set_event_emitter(lambda t, p: dy_events.append((t, p)))
        twitter_dir = os.path.join(PROJECT_ROOT, "plugins", "twitter")
        orig_path = list(sys.path)
        added_tw_mods: set[str] = set()
        tw_listener = None
        try:
            dy_tab = MagicMock()
            pkt_401 = MagicMock(status=401, error=None, body=None)

            async def _dy_wait(_step):
                return [pkt_401]

            dy_tab.wait_packets = _dy_wait
            async for _ in dy_listener.run_listening_loop(dy_tab):
                pass
            self.assertEqual(len([e for e in dy_events if e[0] == "auth_error"]), 1)

            before_mods = set(sys.modules.keys())
            if twitter_dir not in sys.path:
                sys.path.insert(0, twitter_dir)
            from plugins.twitter import tab_listener as _tw_listener

            tw_listener = _tw_listener
            added_tw_mods = set(sys.modules.keys()) - before_mods
            tw_listener.set_event_emitter(lambda t, p: tw_events.append((t, p)))

            tw_tab = MagicMock()
            tw_tab._pool = None
            tw_pkt = MagicMock(status=403, headers={}, error=None, body=None)

            async def _tw_wait(_step):
                return [tw_pkt]

            tw_tab._wait_packets = _tw_wait
            async for _ in tw_listener.run_listening_loop(tw_tab, max_pages=1, owner="alice"):
                pass
            self.assertEqual(len([e for e in tw_events if e[0] == "auth_error"]), 1)
        finally:
            dy_common.set_event_emitter(None)
            if tw_listener is not None:
                tw_listener.set_event_emitter(None)
            sys.path[:] = orig_path
            for mod_name in added_tw_mods:
                if not mod_name.startswith(("core.", "plugins.")):
                    sys.modules.pop(mod_name, None)

    async def test_cdp_client_emits_auth_error_only_on_unexpected_disconnect(self) -> None:
        from plugins.douyin import cdp_client as dy_cdp

        captured: list[tuple[str, dict]] = []
        dy_cdp.set_event_emitter(lambda t, p: captured.append((t, p)))
        try:
            # 1. 意外断连（async for 抛异常 / EOF 且未调用 aclose）-> 必须触发 auth_error
            class _BrokenWS:
                def __aiter__(self):
                    return self

                async def __anext__(self):
                    raise RuntimeError("ws dropped")

                async def close(self):
                    return None

            client1 = dy_cdp.CDPClient(_BrokenWS())
            await client1._reader_task
            self.assertEqual(len([e for e in captured if e[0] == "auth_error"]), 1)

            # 2. 主动 aclose() 正常关闭 -> 不应误触发 auth_error
            captured.clear()

            class _IdleWS:
                def __aiter__(self):
                    return self

                async def __anext__(self):
                    await asyncio.sleep(10)
                    raise StopAsyncIteration

                async def close(self):
                    return None

            client2 = dy_cdp.CDPClient(_IdleWS())
            await asyncio.sleep(0.02)
            await client2.aclose()
            self.assertEqual([e for e in captured if e[0] == "auth_error"], [])
        finally:
            dy_cdp.set_event_emitter(None)


if __name__ == "__main__":
    unittest.main()
