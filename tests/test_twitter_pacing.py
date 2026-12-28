"""
Twitter / X 插件配额平滑控速、全局跨画师发车节拍器与迁移 026 离线单元测试。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TWITTER_DIR = os.path.join(PROJECT_ROOT, "plugins", "twitter")
for _p in (PROJECT_ROOT, TWITTER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from plugins.twitter.rate_pacing import ArtistSwitchPacer, TwitterQuotaTracker, extract_graphql_endpoint


def _load_migration_026():
    path = os.path.join(PROJECT_ROOT, "tools", "migrations", "026_twitter_pacing_defaults.py")
    spec = importlib.util.spec_from_file_location("mig_026_twitter_pacing", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestTwitterQuotaTracker(unittest.TestCase):
    def test_extract_endpoint_and_ema_cost_updates(self) -> None:
        url = "https://x.com/i/api/graphql/abc123/UserPhotoTimeline?variables={}"
        self.assertEqual(extract_graphql_endpoint(url), "UserPhotoTimeline")

        tracker = TwitterQuotaTracker()
        now = 10000.0
        reset_ts = now + 700.0
        tracker.record_rate_limit(
            url,
            {
                "x-rate-limit-limit": "50",
                "x-rate-limit-remaining": "18",
                "x-rate-limit-reset": str(int(reset_ts)),
            },
            200,
            now=now,
        )
        b = tracker.buckets["UserPhotoTimeline"]
        self.assertAlmostEqual(b["cost_ema"], 1.2, places=2)

        # 模拟单次跳转消耗 6 点配额（18 -> 12）
        tracker.record_rate_limit(
            url,
            {
                "x-rate-limit-limit": "50",
                "x-rate-limit-remaining": "12",
                "x-rate-limit-reset": str(int(reset_ts)),
            },
            200,
            now=now + 20.0,
        )
        self.assertGreater(tracker.buckets["UserPhotoTimeline"]["cost_ema"], 2.5)

    def test_full_window_proportional_pacing_avoids_cliff(self) -> None:
        tracker = TwitterQuotaTracker()
        url = "https://x.com/i/api/graphql/qid/UserPhotoTimeline"
        now = 20000.0
        # 剩余 22/50（44%）且窗口还剩 750s，说明消耗偏快，应提前介入平滑分摊
        tracker.record_rate_limit(
            url,
            {
                "x-rate-limit-limit": "50",
                "x-rate-limit-remaining": "22",
                "x-rate-limit-reset": str(int(now + 750.0)),
            },
            200,
            now=now,
        )
        wait_mid, reason_mid = tracker.compute_adaptive_switch_wait(15.0, now=now)
        self.assertGreater(wait_mid, 18.0)
        self.assertIn("UserPhotoTimeline", reason_mid)
        self.assertIn("22/50", reason_mid)

        # 剩余 22/50 但窗口只剩 60s（配额充裕），不应无意义降速
        tracker.record_rate_limit(
            url,
            {
                "x-rate-limit-limit": "50",
                "x-rate-limit-remaining": "22",
                "x-rate-limit-reset": str(int(now + 60.0)),
            },
            200,
            now=now,
        )
        wait_surplus, reason_surplus = tracker.compute_adaptive_switch_wait(15.0, now=now)
        self.assertEqual(wait_surplus, 0.0)
        self.assertEqual(reason_surplus, "")

        # 剩余 1/50 时直接提前等待窗口重置，避免硬撞 429
        tracker.record_rate_limit(
            url,
            {
                "x-rate-limit-limit": "50",
                "x-rate-limit-remaining": "1",
                "x-rate-limit-reset": str(int(now + 180.0)),
            },
            200,
            now=now,
        )
        wait_last, reason_last = tracker.compute_adaptive_switch_wait(15.0, now=now)
        self.assertAlmostEqual(wait_last, 183.0, delta=0.5)
        self.assertIn("防 429", reason_last)

    def test_page_pace_window_aware_and_pre_reset_guard(self) -> None:
        tracker = TwitterQuotaTracker()
        now = 30000.0

        # 剩余 18/50 且窗口还有 700s -> 翻页间隔应平滑抬升
        factor, wait_reset, msg = tracker.compute_page_pace(
            {
                "x-rate-limit-limit": "50",
                "x-rate-limit-remaining": "18",
                "x-rate-limit-reset": str(int(now + 700.0)),
            },
            base_scroll_delay=1.6,
            now=now,
        )
        self.assertGreater(factor, 2.0)
        self.assertEqual(wait_reset, 0.0)
        self.assertIn("18/50", msg)

        # 剩余 1/50 -> 返回翻下一页前的重置等待秒数
        factor2, wait_reset2, msg2 = tracker.compute_page_pace(
            {
                "x-rate-limit-limit": "50",
                "x-rate-limit-remaining": "1",
                "x-rate-limit-reset": str(int(now + 120.0)),
            },
            base_scroll_delay=1.6,
            now=now,
        )
        self.assertEqual(factor2, 4.0)
        self.assertAlmostEqual(wait_reset2, 123.0, delta=0.5)
        self.assertIn("即将耗尽", msg2)


class TestArtistSwitchPacerAndChromeIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_global_pacer_enforces_delay_across_concurrent_callers_and_logs_short_waits(self) -> None:
        tracker = TwitterQuotaTracker()
        pacer = ArtistSwitchPacer(tracker)
        logs: list[str] = []
        sleeps: list[float] = []

        async def _fake_sleep(sec: float) -> None:
            sleeps.append(sec)

        # 首位画师零等待立即出发
        w1 = await pacer.wait_before_next_artist(
            switch_delay=5.0,
            artist_rest_every=0,
            log_fn=logs.append,
            sleep_fn=_fake_sleep,
        )
        self.assertEqual(w1, 0.0)
        self.assertEqual(len(sleeps), 0)

        # 第 2 位画师即使在首位未释放（模拟双标签页并发）时，也必须严格遵守 switch_delay 并输出日志（不再被 >=8s 隐藏）
        w2 = await pacer.wait_before_next_artist(
            switch_delay=5.0,
            artist_rest_every=0,
            log_fn=logs.append,
            sleep_fn=_fake_sleep,
        )
        self.assertGreaterEqual(w2, 4.0)
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(len(logs), 1)
        self.assertIn("跨画师主页拟人跳转冷却", logs[0])

    async def test_chrome_get_tab_enforces_switch_delay_even_after_broken_tab_rebuild(self) -> None:
        from plugins.twitter import chrome as tw_chrome_mod

        class _FakeCDP:
            def __init__(self) -> None:
                self.is_closed = False
                self.ws_url = "ws://127.0.0.1:9222/devtools/browser/fake"
                self.calls: list[tuple[str, dict, str | None]] = []
                self._seq = 0

            def register_session(self, session_id: str, cb) -> None:
                pass

            def unregister_session(self, session_id: str) -> None:
                pass

            async def send(self, method: str, params=None, *, session_id=None, timeout=30.0):
                self.calls.append((method, dict(params or {}), session_id))
                if method == "Target.createTarget":
                    self._seq += 1
                    return {"targetId": f"tw{self._seq}"}
                if method == "Target.attachToTarget":
                    return {"sessionId": f"s_{params['targetId']}"}
                if method == "Runtime.evaluate":
                    return {"result": {"value": 1}}
                return {}

            async def aclose(self) -> None:
                self.is_closed = True

        fake_cdp = _FakeCDP()
        mgr = tw_chrome_mod._Chrome()
        sleep_calls: list[float] = []

        async def _fake_sleep(sec: float) -> None:
            sleep_calls.append(sec)

        with (
            mock.patch.object(tw_chrome_mod.config, "chrome_profile", ""),
            mock.patch.object(tw_chrome_mod.config, "chrome_max_tabs", 1),
            mock.patch.object(tw_chrome_mod.config, "tab_switch_delay", 15.0),
            mock.patch.object(tw_chrome_mod.config, "artist_rest_every", 0),
            mock.patch.object(tw_chrome_mod.CDPClient, "connect", new=mock.AsyncMock(return_value=fake_cdp)),
            mock.patch("plugins.twitter.rate_pacing.asyncio.sleep", side_effect=_fake_sleep),
        ):
            tab1 = await mgr.get_tab()
            self.assertEqual(len(sleep_calls), 0)

            # 校验单标签页屏蔽规则包含旁路噪音接口
            block_calls = [c for c in fake_cdp.calls if c[0] == "Network.setBlockedURLs"]
            self.assertTrue(block_calls)
            blocked_urls = block_calls[-1][1].get("urls") or []
            self.assertTrue(any("ExploreSidebar" in u for u in blocked_urls))
            self.assertTrue(any("video.twimg.com" in u for u in blocked_urls))

            # pause_listening 清空队列并关闭监听
            tab1._listening = True
            tab1._packet_queue.put_nowait(object())  # type: ignore[arg-type]
            tab1.pause_listening()
            self.assertFalse(tab1._listening)
            self.assertFalse(tab1.has_packets)

            # 即使 tab1 标记 broken 触发重建，第 2 位画师仍必须遵守 15s 跨画师间隔
            tab1._broken = True
            await tab1.close()

            tab2 = await mgr.get_tab()
            self.assertEqual(len(sleep_calls), 1)
            self.assertGreaterEqual(sleep_calls[0], 12.0)
            self.assertLessEqual(sleep_calls[0], 19.5)
            await tab2.close()
            await mgr.close_all()


class TestTwitterDefaultsAndMigration026(unittest.TestCase):
    def test_default_config_and_config_module_aligned_at_15s_single_tab(self) -> None:
        with open(os.path.join(TWITTER_DIR, "default_config.json"), "r", encoding="utf-8") as f:
            tpl = json.load(f)
        self.assertEqual(tpl["crawler"]["tab_switch_delay"], 15.0)
        self.assertEqual(tpl["browser"]["chrome_max_tabs"], 1)

        from plugins.twitter import config as tw_cfg

        self.assertEqual(tw_cfg.DEFAULT_CONFIG["crawler"]["tab_switch_delay"], 15.0)
        self.assertEqual(tw_cfg.DEFAULT_CONFIG["browser"]["chrome_max_tabs"], 1)

    def test_migration_026_upgrades_old_defaults_and_preserves_custom(self) -> None:
        mig = _load_migration_026()
        with tempfile.TemporaryDirectory() as tmpdir:
            tw_dir = os.path.join(tmpdir, "plugins", "twitter")
            os.makedirs(tw_dir, exist_ok=True)
            cfg_path = os.path.join(tw_dir, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "browser": {"chrome_max_tabs": 2, "chrome_debug_addr": ""},
                        "crawler": {"tab_switch_delay": 6.0, "scroll_delay": 1.6},
                    },
                    f,
                )

            res1 = mig.migrate(tmpdir)
            self.assertEqual(res1["migrated"], 1)
            self.assertFalse(res1["skipped"])
            self.assertTrue(res1["backup_dir"] and os.path.isdir(res1["backup_dir"]))

            with open(cfg_path, "r", encoding="utf-8") as f:
                after = json.load(f)
            self.assertEqual(after["crawler"]["tab_switch_delay"], 15.0)
            self.assertEqual(after["browser"]["chrome_max_tabs"], 1)

            # 幂等性：二次运行应直接跳过
            res2 = mig.migrate(tmpdir)
            self.assertEqual(res2["migrated"], 0)
            self.assertTrue(res2["skipped"])

            # 自定义值不被覆盖
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "browser": {"chrome_max_tabs": 3},
                        "crawler": {"tab_switch_delay": 25.0},
                    },
                    f,
                )
            res3 = mig.migrate(tmpdir)
            self.assertTrue(res3["skipped"])
            with open(cfg_path, "r", encoding="utf-8") as f:
                custom_after = json.load(f)
            self.assertEqual(custom_after["crawler"]["tab_switch_delay"], 25.0)
            self.assertEqual(custom_after["browser"]["chrome_max_tabs"], 3)


class TestTwitter429RootCauseFixes(unittest.IsolatedAsyncioTestCase):
    async def test_first_page_zero_cells_does_not_force_reload(self) -> None:
        from plugins.twitter.tab_recovery import (
            _ListeningConfig,
            _ListeningState,
            handle_no_packets_stall,
        )

        class _FakeTab:
            def __init__(self) -> None:
                self.reloaded = 0
                self.reload_args: list[bool] = []

            def oldest_inflight_age(self) -> float | None:
                return None

            async def _inspect_page_state(self) -> dict:
                return {
                    "innerWidth": 1200,
                    "innerHeight": 800,
                    "hidden": False,
                    "hasSpinner": False,
                    "hasRetry": False,
                    "hasEmptyState": False,
                    "cellCount": 0,
                    "scrollHeight": 800,
                    "distanceToBottom": 0,
                }

            async def _scroll_bottom(self) -> None:
                return None

            async def _scroll_stepped_recovery(self, **kwargs) -> None:
                return None

            async def click_retry_if_present(self) -> bool:
                return False

            async def reload(self, *, ignore_cache: bool = True) -> None:
                self.reloaded += 1
                self.reload_args.append(ignore_cache)

        cfg = _ListeningConfig(
            stall_timeout=35.0,
            end_confirm_timeout=8.0,
            inflight_timeout=45.0,
            page_load_timeout=25.0,
            base_scroll_delay=1.6,
            human_rest_every=0,
            human_rest_min=0.0,
            human_rest_max=0.0,
            max_rl_wait=900.0,
            activate_on_stall=False,
        )
        st = _ListeningState.create(cfg)
        st.last_packet_time -= 12.0
        st.last_progress_time = st.last_packet_time
        tab = _FakeTab()
        await handle_no_packets_stall(tab, cfg, st, "Test")
        self.assertEqual(tab.reloaded, 0)
        self.assertFalse(st.reloaded_for_first_page)

    async def test_extra_info_records_late_rate_limit_headers(self) -> None:
        from plugins.twitter.chrome import _Chrome
        from plugins.twitter.tab_controller import XTab

        class _FakeCDP:
            is_closed = False

            def register_session(self, sid: str, cb) -> None:
                pass

            def unregister_session(self, sid: str) -> None:
                pass

        class _FakeHandle:
            session_id = "s1"
            target_id = "t1"

        pool = _Chrome()
        tab = XTab(_FakeCDP(), _FakeHandle(), pool)
        url_media = "https://x.com/i/api/graphql/abc123/UserMedia?variables={}"
        url_prof = "https://x.com/i/api/graphql/abc123/UserByScreenName?variables={}"
        import re

        tab._listening = True
        tab._patterns = [re.compile(r"UserMedia")]

        # 场景 1：时间线请求先收到 responseReceived（无限流头），后收到 responseReceivedExtraInfo（带 429 配额头）
        tab._on_response_received(
            {"requestId": "req-m", "type": "XHR", "response": {"url": url_media, "status": 200, "headers": {}}}
        )
        tab._on_response_extra_info(
            {
                "requestId": "req-m",
                "headers": {
                    "x-rate-limit-limit": "50",
                    "x-rate-limit-remaining": "7",
                    "x-rate-limit-reset": "2000000000",
                },
            }
        )
        self.assertEqual(pool._quota_tracker.buckets["UserMedia"]["remaining"], 7.0)

        # 场景 2：UserByScreenName 后到 ExtraInfo 也要补记限流头
        tab._on_response_received(
            {"requestId": "req-p", "type": "XHR", "response": {"url": url_prof, "status": 429, "headers": {}}}
        )
        tab._on_response_extra_info(
            {
                "requestId": "req-p",
                "headers": {
                    "x-rate-limit-limit": "150",
                    "x-rate-limit-remaining": "0",
                    "x-rate-limit-reset": "2000000500",
                },
            }
        )
        self.assertEqual(pool._quota_tracker.buckets["UserByScreenName"]["remaining"], 0.0)
        self.assertEqual(pool._quota_tracker.buckets["UserByScreenName"]["reset"], 2000000500.0)
        self.assertEqual(tab.profile_rate_limited.get("x-rate-limit-reset"), "2000000500")

    async def test_medias_spider_filter_switch_uses_adaptive_pacing(self) -> None:
        from plugins.twitter import spider as tw_spider

        sp = tw_spider.MediasSpider("demo_artist")
        slept: list[float] = []
        navs: list[str] = []

        class _FakeTab:
            stubbed_image_count = 0

            async def listen(self, target, screen_name=None) -> None:
                pass

            async def get(self, url, allow_spa=True) -> None:
                navs.append(url)

            async def close(self) -> None:
                pass

        sp._xtab = _FakeTab()

        async def _fake_crawl(page_url: str) -> None:
            return None

        async def _fake_sleep(sec: float) -> None:
            slept.append(sec)

        with (
            mock.patch.object(sp, "_crawl_current_page", side_effect=_fake_crawl),
            mock.patch.object(tw_spider.config, "scroll_delay", 2.0),
            mock.patch.object(
                tw_spider.chrome,
                "compute_adaptive_switch_wait",
                return_value=(42.0, "UserMedia 剩余配额极低"),
            ),
            mock.patch.object(tw_spider.asyncio, "sleep", side_effect=_fake_sleep),
        ):
            await sp.getMedias()

        self.assertEqual(navs, ["https://x.com/demo_artist/media?filter=videos"])
        self.assertEqual(slept, [42.0])

    async def test_wait_page_ready_uses_dom_elements_not_tab_title(self) -> None:
        from plugins.twitter import spider as tw_spider

        sp = tw_spider.MediasSpider("demo_pacing_u")

        class _FakeTab:
            def __init__(self) -> None:
                self.profile_ready = asyncio.Event()
                self.profile_rate_limited = None
                self.profile_unavailable = False
                self.profile_name = None
                self.profile_data = None
                self.has_packets = False
                self.has_inflight_request = False

            async def current_url(self) -> str:
                return "https://x.com/home"

            async def listen(self, target, screen_name=None) -> None:
                pass

            async def get(self, url, allow_spa=True) -> None:
                pass

            async def inspect_profile_dom(self, expected_xid: str = "", *, is_likes_page: bool = False) -> dict:
                return {
                    "url": "https://x.com/demo_pacing_u/media?filter=photo",
                    "handle": "demo_pacing_u",
                    "displayName": "示例画师A",
                    "matchedHandle": True,
                    "urlMatchesTarget": True,
                    "cellCount": 0,
                    "hasEmptyState": False,
                }

            async def check_page_error(self) -> str | None:
                return None

        sp._xtab = _FakeTab()
        display_name = await sp._wait_page_ready()
        self.assertEqual(display_name, "示例画师A")


if __name__ == "__main__":
    unittest.main()
