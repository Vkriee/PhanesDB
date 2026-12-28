"""抖音接口模式与人机验证交接离线自动化测试套件。"""

from __future__ import annotations

import asyncio
import json
import os
import random
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import httpx

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.plugin_manager.hook_loader import MoveFavoriteContext, UnfavoriteContext
from plugins.douyin import (
    abogus as dy_abogus,
    api_client as dy_api,
    config as dy_config,
    core_hooks as dy_hooks,
    online_actions as dy_online,
    plugin_runner as dy_runner,
    spider as dy_spider,
)

FAKE_SESSION = "s3cr3t_session_val_abc123456"
FAKE_MS_TOKEN = "s3cr3t_mstoken_val_xyz987654"
FAKE_ODIN_TT = "s3cr3t_odin_tt_val_qwe456789"
FAKE_COOKIE = f"sessionid={FAKE_SESSION}; msToken={FAKE_MS_TOKEN}; odin_tt={FAKE_ODIN_TT}"
FAKE_COOKIE_REFRESHED = f"sessionid=refreshed_session_999888; msToken={FAKE_MS_TOKEN}; odin_tt={FAKE_ODIN_TT}"


def _make_mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class TestDouyinAbogus(unittest.TestCase):
    def test_sm3_known_vector_abc(self) -> None:
        # GB/T 32905-2016 / GM/T 0004-2012 标准测试向量 SM3("abc")
        digest_hex = bytes(dy_abogus.sm3_digest(b"abc")).hex()
        self.assertEqual(
            digest_hex,
            "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0",
        )

    def test_rc4_roundtrip(self) -> None:
        key = b"douyin-key"
        plain = b"device_platform=webapp&aid=6383"
        cipher = dy_abogus.rc4_encrypt(key, plain)
        self.assertNotEqual(cipher, plain)
        self.assertEqual(dy_abogus.rc4_encrypt(key, cipher), plain)

    def test_abogus_determinism_and_tokens(self) -> None:
        sig1 = dy_abogus.generate_abogus(
            "device_platform=webapp&aid=6383",
            "",
            dy_abogus.DEFAULT_USER_AGENT,
            timestamp_ms=1735000000000,
            rng=random.Random(42),
        )
        sig2 = dy_abogus.generate_abogus(
            "device_platform=webapp&aid=6383",
            "",
            dy_abogus.DEFAULT_USER_AGENT,
            timestamp_ms=1735000000000,
            rng=random.Random(42),
        )
        sig_diff = dy_abogus.generate_abogus(
            "device_platform=webapp&aid=6383&cursor=20",
            "",
            dy_abogus.DEFAULT_USER_AGENT,
            timestamp_ms=1735000000000,
            rng=random.Random(42),
        )
        self.assertTrue(len(sig1) > 40)
        self.assertEqual(sig1, sig2)
        self.assertNotEqual(sig1, sig_diff)

        ms = dy_abogus.generate_ms_token(126, rng=random.Random(7))
        self.assertEqual(len(ms), 126)
        vfp = dy_abogus.generate_verify_fp(timestamp_ms=1735000000000, rng=random.Random(7))
        self.assertTrue(vfp.startswith("verify_"))
        self.assertIn("_4", vfp)


class TestDouyinConfigAndHooks(unittest.TestCase):
    def test_manifest_defaults_schema_invariants(self) -> None:
        pdir = os.path.join(PROJECT_ROOT, "plugins", "douyin")
        with open(os.path.join(pdir, "manifest.json"), "r", encoding="utf-8") as f:
            mf = json.load(f)
        with open(os.path.join(pdir, "default_config.json"), "r", encoding="utf-8") as f:
            dcfg = json.load(f)
        with open(os.path.join(pdir, "config_schema.json"), "r", encoding="utf-8") as f:
            schema = json.load(f)

        self.assertTrue(mf["supports_browser_probe"])
        self.assertTrue(mf["supports_cookie_sync"])
        self.assertEqual(mf["cookie_domains"], ["douyin.com", "www.douyin.com"])

        self.assertEqual(dcfg["crawler"]["crawl_mode"], "browser")
        self.assertEqual(dcfg["crawler"]["api_delay"], 1.2)
        self.assertEqual(dcfg["auth"]["cookies"], "")
        self.assertEqual(dcfg["auth"]["cookie_updated_at"], 0)

        core_page = next(p for p in schema["pages"] if p["id"] == "core")
        auth_sec = next(s for s in core_page["sections"] if s["id"] == "auth")
        self.assertEqual(auth_sec["env_widgets"], ["cookie_sync"])
        fields_by_key = {f["key"]: f for f in auth_sec["fields"]}
        self.assertEqual(fields_by_key["crawler.crawl_mode"]["type"], "segmented")
        self.assertEqual(
            [o["value"] for o in fields_by_key["crawler.crawl_mode"]["options"]],
            ["browser", "api"],
        )
        ck_field = fields_by_key["auth.cookies"]
        self.assertEqual(ck_field["type"], "secret_textarea")
        self.assertTrue(ck_field["mask_in_response"])

        net_page = next(p for p in schema["pages"] if p["id"] == "network")
        net_fields = {f["key"]: f for s in net_page["sections"] for f in s.get("fields", [])}
        delay_field = net_fields["crawler.api_delay"]
        self.assertEqual(delay_field["type"], "number")
        self.assertEqual(delay_field["min"], 0.2)
        self.assertEqual(delay_field["max"], 15)
        self.assertEqual(delay_field["step"], 0.2)
        self.assertEqual(delay_field["unit"], "s")

    def test_inspect_cookies_and_normalize_config(self) -> None:
        empty = dy_api.inspect_douyin_cookies("")
        self.assertFalse(empty["logged_in"])
        self.assertFalse(empty["has_session"])
        self.assertEqual(empty["cookie_count"], 0)

        logged = dy_api.inspect_douyin_cookies(FAKE_COOKIE)
        self.assertTrue(logged["logged_in"])
        self.assertTrue(logged["has_session"])
        self.assertEqual(logged["cookie_count"], 3)
        self.assertEqual(logged["uid"], "")
        serialized = json.dumps(logged)
        self.assertNotIn(FAKE_SESSION, serialized)
        self.assertNotIn(FAKE_MS_TOKEN, serialized)
        self.assertNotIn(FAKE_ODIN_TT, serialized)

        merged = {
            "auth": {"cookies": FAKE_COOKIE, "cookie_updated_at": 1700000001},
            "crawler": {"crawl_mode": "invalid", "api_delay": 99.0},
            "targets": {"creators": ["MS4wLjABAAAA_test_creator_0001"]},
        }
        norm = dy_hooks.normalize_config(merged, {})
        self.assertEqual(norm["crawler"]["crawl_mode"], "browser")
        self.assertEqual(norm["crawler"]["api_delay"], 15.0)
        self.assertEqual(norm["auth"]["cookies"], FAKE_COOKIE)
        self.assertEqual(norm["auth"]["cookie_updated_at"], 1700000001)

    def test_persist_auth_state_preserves_cookies_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "auth": {
                            "cookies": FAKE_COOKIE,
                            "cookie_updated_at": 12345,
                            "account_status": "已登录",
                        },
                        "crawler": {"crawl_mode": "api"},
                    },
                    f,
                )
            dy_config.persist_auth_state(
                uid="1001",
                account_name="Tester",
                config_path=cfg_path,
            )
            with open(cfg_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(saved["auth"]["cookies"], FAKE_COOKIE)
            self.assertEqual(saved["auth"]["cookie_updated_at"], 12345)
            self.assertEqual(saved["auth"]["uid"], "1001")

            reloaded = dy_config.reload_auth_cookies(cfg_path)
            self.assertEqual(reloaded, FAKE_COOKIE)

    def test_inspect_crawl_readiness_browser_and_api(self) -> None:
        b_no = dy_hooks.inspect_crawl_readiness({"crawler": {"crawl_mode": "browser"}}, cdp_connected=False)
        self.assertFalse(b_no["ready"])
        self.assertEqual(b_no["auth_kind"], "none")

        b_ok = dy_hooks.inspect_crawl_readiness({"crawler": {"crawl_mode": "browser"}}, cdp_connected=True)
        self.assertTrue(b_ok["ready"])
        self.assertEqual(b_ok["auth_kind"], "browser")

        a_no = dy_hooks.inspect_crawl_readiness({"crawler": {"crawl_mode": "api"}, "auth": {"cookies": ""}})
        self.assertFalse(a_no["ready"])
        self.assertEqual(a_no["auth_kind"], "none")

        a_ok = dy_hooks.inspect_crawl_readiness({"crawler": {"crawl_mode": "api"}, "auth": {"cookies": FAKE_COOKIE}})
        self.assertTrue(a_ok["ready"])
        self.assertEqual(a_ok["auth_kind"], "cookie")


class TestDouyinApiClientAndFaults(unittest.IsolatedAsyncioTestCase):
    async def test_all_endpoints_signed_with_headers(self) -> None:
        seen_requests: list[tuple[str, str, dict[str, list[str]], dict[str, str]]] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            parsed = urlparse(str(request.url))
            qs = parse_qs(parsed.query)
            seen_requests.append((request.method, parsed.path, qs, dict(request.headers)))
            assert "a_bogus" in qs and qs["a_bogus"][0]
            assert "msToken" in qs and qs["msToken"][0] == FAKE_MS_TOKEN
            assert "verifyFp" in qs and qs["verifyFp"][0]
            assert request.headers.get("user-agent") == dy_abogus.DEFAULT_USER_AGENT
            assert request.headers.get("referer", "").startswith("https://www.douyin.com/")
            if request.method == "POST":
                assert request.headers.get("origin") == "https://www.douyin.com"

            if parsed.path.endswith("/user/profile/self/"):
                return httpx.Response(200, json={"status_code": 0, "user": {"uid": "1001", "nickname": "Me"}})
            if parsed.path.endswith("/user/profile/other/"):
                return httpx.Response(200, json={"status_code": 0, "user": {"uid": "2002", "nickname": "Creator"}})
            if parsed.path.endswith("/aweme/post/"):
                return httpx.Response(200, json={"status_code": 0, "aweme_list": [], "has_more": 0, "max_cursor": 0})
            if parsed.path.endswith("/aweme/listcollection/"):
                return httpx.Response(200, json={"status_code": 0, "aweme_list": [], "has_more": 0, "cursor": 0})
            if parsed.path.endswith("/collects/list/"):
                cur = int(qs.get("cursor", ["0"])[0])
                if cur == 0:
                    return httpx.Response(
                        200,
                        json={
                            "status_code": 0,
                            "has_more": 1,
                            "cursor": 10,
                            "collects_list": [{"collects_id_str": "7401", "collects_name": "FavA", "total_number": 3}],
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "status_code": 0,
                        "has_more": 0,
                        "cursor": 20,
                        "collects_list": [{"collects_id_str": "7402", "collects_name": "FavB", "total_number": 1}],
                    },
                )
            if parsed.path.endswith("/collects/video/list/"):
                return httpx.Response(200, json={"status_code": 0, "aweme_list": [], "has_more": 0, "cursor": 0})
            if parsed.path.endswith("/aweme/collect/"):
                return httpx.Response(200, json={"status_code": 0, "status_msg": ""})
            if parsed.path.endswith("/collects/video/move/"):
                return httpx.Response(200, json={"status_code": 0, "status_msg": ""})
            return httpx.Response(404, json={"status_code": -1})

        async with _make_mock_client(_handler) as mc:
            client = dy_api.DouyinApiClient(FAKE_COOKIE, api_delay=0.0, http_client=mc)
            st, b, _ = await client.get_self_profile()
            self.assertEqual((st, b["user"]["uid"]), (200, "1001"))

            st, b, _ = await client.get_other_profile("MS4wLjABAAAA_target")
            self.assertEqual((st, b["user"]["uid"]), (200, "2002"))

            st, b, _ = await client.get_aweme_post_page("MS4wLjABAAAA_target", max_cursor=0, count=18)
            self.assertEqual(st, 200)

            st, b, _ = await client.get_listcollection_page(cursor=0, count=20)
            self.assertEqual(st, 200)

            cols = await client.fetch_all_collections()
            self.assertEqual([c.collects_id for c in cols], ["7401", "7402"])

            st, b, _ = await client.get_collects_video_list_page("7401", cursor=0, count=10)
            self.assertEqual(st, 200)

            ok, sc, _ = await client.uncollect_aweme("7500001", aweme_type=0, uid="1001")
            self.assertEqual((ok, sc), (True, 0))

            ok, sc, _ = await client.move_aweme_to_collect("7500001", to_collects_id="7402", to_collects_name="FavB", from_collects_id="7401")
            self.assertEqual((ok, sc), (True, 0))

        self.assertEqual(len(seen_requests), 9)

    async def test_verification_empty_body_and_verify_data_pause_resume_reload(self) -> None:
        calls = 0
        reloaded_calls = 0
        events: list[tuple[str, dict]] = []
        resume_event = asyncio.Event()
        stop_event = asyncio.Event()

        def _handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(200, text="   ")
            if calls == 2:
                return httpx.Response(200, json={"status_code": 0, "verify_data": {"subtype": "slide"}})
            self.assertIn("refreshed_session_999888", request.headers.get("cookie", ""))
            return httpx.Response(200, json={"status_code": 0, "user": {"uid": "1001", "nickname": "Verified"}})

        def _reload() -> str:
            nonlocal reloaded_calls
            reloaded_calls += 1
            return FAKE_COOKIE_REFRESHED

        async def _auto_resume() -> None:
            for _ in range(2):
                while len(events) == 0 or (calls == 2 and len(events) < 2):
                    await asyncio.sleep(0.01)
                resume_event.set()
                await asyncio.sleep(0.02)

        async with _make_mock_client(_handler) as mc:
            client = dy_api.DouyinApiClient(
                FAKE_COOKIE,
                api_delay=0.0,
                http_client=mc,
                resume_event=resume_event,
                stop_event=stop_event,
                cookie_reloader=_reload,
                event_emitter=lambda et, payload: events.append((et, payload)),
            )
            resumer = asyncio.create_task(_auto_resume())
            st, body, _ = await client.get_self_profile()
            await resumer

        self.assertEqual(st, 200)
        self.assertEqual(body["user"]["nickname"], "Verified")
        self.assertEqual(calls, 3)
        self.assertEqual(reloaded_calls, 2)
        self.assertEqual([e[0] for e in events], ["verification_required", "verification_required"])
        for _, payload in events:
            self.assertTrue(payload["url"].startswith("https://www.douyin.com/"))
            self.assertTrue(payload["supports_cookie_sync"])
            dump = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn(FAKE_SESSION, dump)
            self.assertNotIn(FAKE_MS_TOKEN, dump)
            self.assertNotIn(FAKE_ODIN_TT, dump)

    async def test_verification_stop_cancels_cleanly(self) -> None:
        events: list[tuple[str, dict]] = []
        resume_event = asyncio.Event()
        stop_event = asyncio.Event()

        def _handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>captcha verifycenter</html>")

        async def _trigger_stop() -> None:
            while not events:
                await asyncio.sleep(0.01)
            stop_event.set()

        async with _make_mock_client(_handler) as mc:
            client = dy_api.DouyinApiClient(
                FAKE_COOKIE,
                api_delay=0.0,
                http_client=mc,
                resume_event=resume_event,
                stop_event=stop_event,
                event_emitter=lambda et, payload: events.append((et, payload)),
            )
            stopper = asyncio.create_task(_trigger_stop())
            with self.assertRaises(asyncio.CancelledError):
                await client.get_other_profile("MS4wLjABAAAA_cancel_test")
            await stopper

        self.assertEqual(events[0][1]["url"], "https://www.douyin.com/user/MS4wLjABAAAA_cancel_test")

    async def test_auth_error_status_8_and_http_401_and_no_cookie_leak(self) -> None:
        for resp in (
            httpx.Response(200, json={"status_code": 8, "status_msg": f"expired {FAKE_SESSION}"}),
            httpx.Response(401, text=f"unauthorized {FAKE_ODIN_TT}"),
        ):
            async with _make_mock_client(lambda _r, r=resp: r) as mc:
                client = dy_api.DouyinApiClient(FAKE_COOKIE, api_delay=0.0, http_client=mc)
                with self.assertRaises(dy_api.DouyinAuthError) as ctx:
                    await client.get_self_profile()
                msg = str(ctx.exception)
                self.assertNotIn(FAKE_SESSION, msg)
                self.assertNotIn(FAKE_MS_TOKEN, msg)
                self.assertNotIn(FAKE_ODIN_TT, msg)

        # 非子进程模式遇到 403/444/verify_data 直接抛 DouyinVerificationRequiredError
        for resp in (
            httpx.Response(403, text="forbidden"),
            httpx.Response(444, text="risk"),
            httpx.Response(200, json={"status_code": 10000, "status_msg": "captcha"}),
        ):
            async with _make_mock_client(lambda _r, r=resp: r) as mc:
                client = dy_api.DouyinApiClient(FAKE_COOKIE, api_delay=0.0, http_client=mc)
                with self.assertRaises(dy_api.DouyinVerificationRequiredError) as ctx:
                    await client.get_self_profile()
                self.assertNotIn(FAKE_SESSION, str(ctx.exception))


class TestDouyinApiIntegrationSpidersAndActions(unittest.IsolatedAsyncioTestCase):
    async def test_sync_collects_and_online_actions_api_mode(self) -> None:
        cfg = {
            "auth": {"cookies": FAKE_COOKIE, "uid": "1001"},
            "crawler": {"crawl_mode": "api", "api_delay": 0.2},
            "downloader": {"proxy": None, "use_system_proxy": False},
        }
        fake_col = SimpleNamespace(collects_id="7401", name="API夹", total_number=5, cover_url="")
        with patch("plugins.douyin.core_hooks.DouyinApiClient") as mock_cls:
            inst = mock_cls.return_value
            inst.fetch_all_collections = AsyncMock(return_value=[fake_col])
            inst.aclose = AsyncMock()
            res = await dy_hooks.sync_collects(cfg, Path(PROJECT_ROOT))
        self.assertEqual([c["id"] for c in res["collects"]], ["7401"])

        with tempfile.TemporaryDirectory() as td:
            ctx_u = UnfavoriteContext(
                plugin_id="douyin",
                source="douyin",
                plugin_dir=Path(td),
                has_running_instance=lambda: False,
            )
            with patch("plugins.douyin.online_actions.DouyinApiClient") as mock_cls:
                inst = mock_cls.return_value
                inst.uncollect_aweme = AsyncMock(return_value=(True, 0, ""))
                inst.aclose = AsyncMock()
                out_ok = await dy_online.unfavorite_work({"work_id": "750000001"}, cfg, ctx_u)
            self.assertEqual(out_ok["mode"], "instant")

            # 人机验证时平滑降级到待办队列
            with patch("plugins.douyin.online_actions.DouyinApiClient") as mock_cls:
                inst = mock_cls.return_value
                inst.uncollect_aweme = AsyncMock(
                    side_effect=dy_api.DouyinVerificationRequiredError(url="https://www.douyin.com/", reason="captcha", message="verify")
                )
                inst.aclose = AsyncMock()
                out_q = await dy_online.unfavorite_work({"work_id": "750000002"}, cfg, ctx_u)
            self.assertEqual(out_q["mode"], "queued")
            self.assertIn("人机验证", out_q["message"])

            # MoveFavorite 缺少 Cookie 时优雅入队
            ctx_m = MoveFavoriteContext(
                plugin_id="douyin",
                source="douyin",
                plugin_dir=Path(td),
                has_running_instance=lambda: False,
            )
            out_m = await dy_online.move_favorite_work(
                {"work_id": "750000003"},
                {"folder_id": "7401", "name": "API夹"},
                {"crawler": {"crawl_mode": "api"}, "auth": {"cookies": ""}},
                ctx_m,
            )
            self.assertEqual(out_m["mode"], "queued")

    async def test_spiders_api_mode_never_touch_chrome(self) -> None:
        fake_api = SimpleNamespace(
            get_self_profile=AsyncMock(return_value=(200, {"status_code": 0, "user": {"uid": "1001", "nickname": "Me"}}, "")),
            fetch_all_collections=AsyncMock(return_value=[]),
            get_listcollection_page=AsyncMock(return_value=(200, {"status_code": 0, "aweme_list": [], "has_more": 0, "cursor": 0}, "")),
            get_other_profile=AsyncMock(return_value=(200, {"status_code": 0, "user": {"uid": "2002", "sec_uid": "MS4wLjABAAAA_test", "nickname": "Alice"}}, "")),
            get_aweme_post_page=AsyncMock(return_value=(200, {"status_code": 0, "aweme_list": [], "has_more": 0, "max_cursor": 0}, "")),
            uncollect_aweme=AsyncMock(return_value=(True, 0, "")),
            move_aweme_to_collect=AsyncMock(return_value=(True, 0, "")),
        )
        old_mode = dy_config.crawl_mode
        old_lib = dy_config.library_path
        old_db = dy_config.DB_PATH
        old_uncat = dy_config.crawl_uncategorized_favorites
        old_disabled = set(dy_config.disabled_collects_ids)
        with tempfile.TemporaryDirectory() as td:
            try:
                dy_config.crawl_mode = "api"
                dy_config.library_path = td
                dy_config.DB_PATH = os.path.join(td, "douyin.db")
                dy_config.crawl_uncategorized_favorites = True
                dy_config.disabled_collects_ids = set()
                with patch("plugins.douyin.spider.chrome.get_tab", side_effect=AssertionError("API模式不得调用chrome.get_tab")), patch(
                    "plugins.douyin.spider.config.persist_auth_state"
                ), patch("plugins.douyin.spider.config.load_pending_unfavorites", return_value=[]), patch(
                    "plugins.douyin.spider.config.load_pending_moves", return_value=[]
                ):
                    fav = dy_spider.FavoritesSpider(api_client=fake_api)
                    await fav._run()
                    cre = dy_spider.CreatorSpider("MS4wLjABAAAA_test", api_client=fake_api)
                    await cre._run()
            finally:
                dy_config.crawl_mode = old_mode
                dy_config.library_path = old_lib
                dy_config.DB_PATH = old_db
                dy_config.crawl_uncategorized_favorites = old_uncat
                dy_config.disabled_collects_ids = old_disabled

        fake_api.get_self_profile.assert_awaited_once()
        fake_api.get_listcollection_page.assert_awaited_once()
        fake_api.get_other_profile.assert_awaited_once()
        fake_api.get_aweme_post_page.assert_awaited_once()

    async def test_creator_api_mode_decreasing_cursor_four_pages_and_loop_guard(self) -> None:
        def _make_aweme(aid: str, ts: int) -> dict:
            return {
                "aweme_id": aid,
                "desc": f"work-{aid}",
                "create_time": ts,
                "aweme_type": 0,
                "author": {"uid": "2002", "sec_uid": "MS4wLjABAAAA_dec", "nickname": "DecCreator"},
                "video": {
                    "play_addr": {
                        "uri": f"v0200_{aid}",
                        "url_list": [f"https://v26-web.douyinvod.com/{aid}.mp4"],
                    }
                },
            }

        # 4 页 × 18 条 = 72 条作品，游标严格递减：0 -> 1700000004000 -> 1700000003000 -> 1700000002000 -> 0
        cursors_seen: list[int] = []
        pages = {
            0: (1700000004000, 1, [_make_aweme(str(7500000 + i), 1700000004) for i in range(18)]),
            1700000004000: (1700000003000, 1, [_make_aweme(str(7500100 + i), 1700000003) for i in range(18)]),
            1700000003000: (1700000002000, 1, [_make_aweme(str(7500200 + i), 1700000002) for i in range(18)]),
            1700000002000: (0, 0, [_make_aweme(str(7500300 + i), 1700000001) for i in range(18)]),
        }

        async def _get_post(_uid: str, *, max_cursor: int = 0, count: int = 18):
            cursors_seen.append(max_cursor)
            next_c, has_more, items = pages[max_cursor]
            return (200, {"status_code": 0, "has_more": has_more, "max_cursor": next_c, "aweme_list": items}, "")

        captured_ids: list[str] = []

        async def _fake_process(_spider, works, **_kw):
            captured_ids.extend(w.aweme_id for w in works)
            return {"processed": len(works), "new_queued": len(works), "copied": 0, "non_top_total": len(works), "non_top_with_new": len(works)}

        fake_api = SimpleNamespace(
            get_other_profile=AsyncMock(return_value=(200, {"status_code": 0, "user": {"uid": "2002", "sec_uid": "MS4wLjABAAAA_dec", "nickname": "DecCreator"}}, "")),
            get_aweme_post_page=_get_post,
        )
        old_mode, old_lib, old_db, old_run = dy_config.crawl_mode, dy_config.library_path, dy_config.DB_PATH, dy_config.run_mode
        with tempfile.TemporaryDirectory() as td:
            try:
                dy_config.crawl_mode = "api"
                dy_config.run_mode = dy_config.MODE_TRAVERSE
                dy_config.library_path = td
                dy_config.DB_PATH = os.path.join(td, "douyin.db")
                with patch("plugins.douyin.spider.process_works_batch", side_effect=_fake_process):
                    cre = dy_spider.CreatorSpider("MS4wLjABAAAA_dec", api_client=fake_api)
                    await cre._run()
            finally:
                dy_config.crawl_mode, dy_config.library_path, dy_config.DB_PATH, dy_config.run_mode = old_mode, old_lib, old_db, old_run

        self.assertEqual(cursors_seen, [0, 1700000004000, 1700000003000, 1700000002000])
        self.assertEqual(len(set(captured_ids)), 72)

        # 故障注入：异常重复/倒退/归零游标必须立即停止防死循环
        for label, bad_pages, expected_calls in (
            ("duplicate", {0: (5000, 1), 5000: (5000, 1)}, [0, 5000]),
            ("backward_increase", {0: (5000, 1), 5000: (6000, 1)}, [0, 5000]),
            ("zero_with_has_more", {0: (0, 1)}, [0]),
        ):
            with self.subTest(case=label):
                seen_c: list[int] = []

                async def _bad_post(_uid: str, *, max_cursor: int = 0, count: int = 18, _bp=bad_pages, _sc=seen_c):
                    _sc.append(max_cursor)
                    nxt, hm = _bp[max_cursor]
                    return (
                        200,
                        {"status_code": 0, "has_more": hm, "max_cursor": nxt, "aweme_list": [_make_aweme(f"900{len(_sc)}", 1700000000)]},
                        "",
                    )

                bad_api = SimpleNamespace(
                    get_other_profile=AsyncMock(return_value=(200, {"status_code": 0, "user": {"uid": "2002", "sec_uid": "MS4wLjABAAAA_bad", "nickname": "Bad"}}, "")),
                    get_aweme_post_page=_bad_post,
                )
                old_mode, old_lib, old_db, old_run = dy_config.crawl_mode, dy_config.library_path, dy_config.DB_PATH, dy_config.run_mode
                with tempfile.TemporaryDirectory() as td:
                    try:
                        dy_config.crawl_mode = "api"
                        dy_config.run_mode = dy_config.MODE_TRAVERSE
                        dy_config.library_path = td
                        dy_config.DB_PATH = os.path.join(td, "douyin.db")
                        with patch("plugins.douyin.spider.process_works_batch", side_effect=_fake_process):
                            cre = dy_spider.CreatorSpider("MS4wLjABAAAA_bad", api_client=bad_api)
                            await cre._run()
                    finally:
                        dy_config.crawl_mode, dy_config.library_path, dy_config.DB_PATH, dy_config.run_mode = old_mode, old_lib, old_db, old_run
                self.assertEqual(seen_c, expected_calls)

    async def test_runner_rpc_dispatches_via_active_api_client(self) -> None:
        emitted: list[tuple[str, dict]] = []
        fake_api = SimpleNamespace(
            uncollect_aweme=AsyncMock(return_value=(True, 0, "")),
            move_aweme_to_collect=AsyncMock(return_value=(True, 0, "")),
        )
        old_client = dy_runner._active_api_client
        try:
            dy_runner._active_api_client = fake_api  # type: ignore[assignment]
            with patch("plugins.douyin.plugin_runner.emit_event", side_effect=lambda t, d: emitted.append((t, d))):
                await dy_runner._handle_unfavorite_rpc({"req_id": "r1", "aweme_id": "7500001", "aweme_type": 0})
                await dy_runner._handle_move_favorite_rpc(
                    {"req_id": "r2", "aweme_id": "7500001", "to_collects_id": "7401", "to_collects_name": "FavA"}
                )
        finally:
            dy_runner._active_api_client = old_client

        self.assertEqual(emitted[0][0], "douyin_unfavorite_result")
        self.assertTrue(emitted[0][1]["ok"])
        self.assertEqual(emitted[1][0], "douyin_move_favorite_result")
        self.assertTrue(emitted[1][1]["ok"])


if __name__ == "__main__":
    unittest.main()
