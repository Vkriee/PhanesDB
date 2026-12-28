"""Pixiv 关注列表核心配置项、分页拉取、去重编排与故障注入单测。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urlparse

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PIXIV_DIR = os.path.join(PROJECT_ROOT, "plugins", "pixiv")
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from plugins.pixiv import core_hooks as pixiv_hooks
from plugins.pixiv import plugin_runner as pixiv_runner
from plugins.pixiv.spider import fetch_following_uids


class _FakeResp:
    def __init__(self, status_code: int = 200, payload: Any = None, json_exc: Exception | None = None):
        self.status_code = status_code
        self._payload = payload
        self._json_exc = json_exc

    def json(self) -> Any:
        if self._json_exc is not None:
            raise self._json_exc
        return self._payload


class _FakeDownloader:
    def __init__(self, handler):
        self._handler = handler
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.is_closed = False
        self.closed_count = 0

    def build_request(self, method: str, url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
        return {"method": method, "url": url, "headers": dict(headers or {})}

    async def send(self, req: dict[str, Any]) -> _FakeResp:
        self.requests.append((req["url"], req["headers"]))
        return self._handler(req["url"], req["headers"])

    async def aclose(self) -> None:
        self.is_closed = True
        self.closed_count += 1


class TestPixivFollowingFeature(unittest.IsolatedAsyncioTestCase):
    def test_schema_default_and_manifest_expose_crawl_following(self) -> None:
        with open(os.path.join(PIXIV_DIR, "config_schema.json"), "r", encoding="utf-8") as f:
            schema = json.load(f)
        with open(os.path.join(PIXIV_DIR, "default_config.json"), "r", encoding="utf-8") as f:
            dcfg = json.load(f)
        with open(os.path.join(PIXIV_DIR, "manifest.json"), "r", encoding="utf-8") as f:
            manifest = json.load(f)

        core_page = next(p for p in schema["pages"] if p["id"] == "core")
        switches_sec = next(s for s in core_page["sections"] if s["id"] == "switches")
        fields_by_key = {fld["key"]: fld for fld in switches_sec["fields"]}

        self.assertIn("targets.crawl_following", fields_by_key)
        self.assertEqual(fields_by_key["targets.crawl_following"]["label"], "抓取关注列表")
        self.assertEqual(fields_by_key["targets.crawl_following"]["type"], "boolean")
        self.assertEqual(fields_by_key["targets.crawl_following"]["on_enable_action"], "sync_following")
        self.assertFalse(dcfg["targets"]["crawl_following"])
        self.assertNotIn("仅抓取", manifest["description"])
        self.assertNotIn("仅抓取", schema["subtitle"])

    async def test_fetch_following_uids_merges_show_hide_and_handles_clamped_limit(self) -> None:
        def handler(url: str, headers: dict[str, str]) -> _FakeResp:
            qs = parse_qs(urlparse(url).query)
            rest = qs["rest"][0]
            offset = int(qs["offset"][0])
            if rest == "show":
                if offset == 0:
                    return _FakeResp(200, {"error": False, "body": {"total": 3, "users": [{"userId": "101"}, {"userId": "102"}]}})
                if offset == 2:
                    return _FakeResp(200, {"error": False, "body": {"total": 3, "users": [{"userId": "103"}]}})
                return _FakeResp(200, {"error": False, "body": {"total": 3, "users": []}})
            if rest == "hide":
                return _FakeResp(
                    200,
                    {
                        "error": False,
                        "body": {
                            "total": 4,
                            "users": [
                                {"userId": "102"},
                                {"userId": "999999"},
                                {"userId": "bad-id"},
                                {"userId": "201"},
                            ],
                        },
                    },
                )
            return _FakeResp(200, {"error": False, "body": {"total": 0, "users": []}})

        dl = _FakeDownloader(handler)
        with mock.patch("plugins.pixiv.spider.asyncio.sleep", new=mock.AsyncMock()):
            uids = await fetch_following_uids(
                "999999",
                cookies_str="PHPSESSID=999999_token",
                downloader=dl,
                api_delay=0.05,
            )

        self.assertEqual(uids, ["101", "102", "103", "201"])
        self.assertEqual(len(dl.requests), 3)
        self.assertEqual(dl.requests[0][1]["Referer"], "https://www.pixiv.net/")
        self.assertEqual(dl.requests[0][1]["Cookie"], "PHPSESSID=999999_token")

    async def test_fetch_following_uids_fault_injection_partial_network_http_and_json_errors(self) -> None:
        # 故障注入 1：show 第 2 页网络异常，应保留第 1 页并继续拉取 hide
        def handler_partial(url: str, _headers: dict[str, str]) -> _FakeResp:
            qs = parse_qs(urlparse(url).query)
            rest = qs["rest"][0]
            offset = int(qs["offset"][0])
            if rest == "show":
                if offset == 0:
                    return _FakeResp(200, {"error": False, "body": {"total": 200, "users": [{"userId": "101"}]}})
                raise TimeoutError("simulated timeout")
            return _FakeResp(200, {"error": False, "body": {"total": 1, "users": [{"userId": "202"}]}})

        dl_partial = _FakeDownloader(handler_partial)
        with mock.patch("plugins.pixiv.spider.asyncio.sleep", new=mock.AsyncMock()):
            uids = await fetch_following_uids("999", cookies_str="PHPSESSID=999_x", downloader=dl_partial)
        self.assertEqual(uids, ["101", "202"])

        # 故障注入 2：HTTP 429 与 error=true / 非法 JSON 均不崩溃
        def handler_fail(url: str, _headers: dict[str, str]) -> _FakeResp:
            rest = parse_qs(urlparse(url).query)["rest"][0]
            if rest == "show":
                return _FakeResp(429, {"error": True, "message": "rate limited"})
            return _FakeResp(200, json_exc=ValueError("invalid json"))

        dl_fail = _FakeDownloader(handler_fail)
        with mock.patch("plugins.pixiv.spider.asyncio.sleep", new=mock.AsyncMock()):
            uids_fail = await fetch_following_uids("999", cookies_str="PHPSESSID=999_x", downloader=dl_fail)
        self.assertEqual(uids_fail, [])

    async def test_fetch_following_uids_fault_injection_duplicate_page_stops_loop(self) -> None:
        # 故障注入 3：服务端忽略 offset 持续返回重复页，必须自动熔断退出
        def handler_stuck(_url: str, _headers: dict[str, str]) -> _FakeResp:
            return _FakeResp(200, {"error": False, "body": {"total": 500, "users": [{"userId": "301"}]}})

        dl = _FakeDownloader(handler_stuck)
        with mock.patch("plugins.pixiv.spider.asyncio.sleep", new=mock.AsyncMock()):
            uids = await fetch_following_uids(
                "999",
                cookies_str="PHPSESSID=999_x",
                downloader=dl,
                rests=("show",),
            )
        self.assertEqual(uids, ["301"])
        self.assertEqual(len(dl.requests), 2)

    async def test_run_round_merges_following_uids_and_deduplicates_with_artists(self) -> None:
        runner = pixiv_runner
        captured_spiders: list[Any] = []
        created_downloaders: list[_FakeDownloader] = []

        class _FakeEngine:
            def __init__(self, downloader=None):
                self.downloader = downloader

            async def run(self, spiders, max_concurrent_spiders=1):
                captured_spiders.extend(spiders)

        def _make_dl(**_kwargs):
            dl = _FakeDownloader(lambda _u, _h: _FakeResp(200, {"error": False, "body": {"users": []}}))
            created_downloaders.append(dl)
            return dl

        with tempfile.TemporaryDirectory() as tmp:
            cfg = {
                "paths": {"library_path": tmp},
                "auth": {"cookies": "PHPSESSID=999_secret", "uid": "999"},
                "targets": {
                    "crawl_my_bookmarks": True,
                    "crawl_private_bookmarks": True,
                    "crawl_following": True,
                    "artist_uids": ["101", "102", "101"],
                },
                "crawler": {"api_delay": 0.1, "api_concurrency": 2},
                "downloader": {},
            }
            args = argparse.Namespace(mode="update", single_creator=None, max_pages=None)
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"targets": {"artist_uids": ["101", "102"]}, "custom_keep": "yes"}, f)
            with (
                mock.patch.object(runner, "_load_cfg", return_value=cfg),
                mock.patch.object(runner, "DEFAULT_DEDUP_CACHE_PATH", os.path.join(tmp, "cache.json")),
                mock.patch.object(runner, "DEFAULT_CONFIG_PATH", cfg_path),
                mock.patch.object(runner, "Downloader", side_effect=_make_dl),
                mock.patch.object(runner, "Engine", _FakeEngine),
                mock.patch.object(runner, "emit_event"),
                mock.patch.object(
                    runner,
                    "fetch_following_uids",
                    new=mock.AsyncMock(return_value=["102", "103", "999", "104"]),
                ) as fetch_mock,
            ):
                stats = await runner._run_round(args, "update", 1)
            with open(cfg_path, "r", encoding="utf-8") as f:
                persisted = json.load(f)
            self.assertEqual(persisted["targets"]["artist_uids"], ["101", "102", "103", "104"])
            self.assertEqual(persisted["custom_keep"], "yes")

        fetch_mock.assert_awaited_once()
        self.assertEqual(
            [sp.name for sp in captured_spiders],
            [
                "PixivBookmarksSpider<Bookmarks:999:show>",
                "PixivBookmarksSpider<Bookmarks:999:hide>",
                "PixivIllustsSpider<Illusts:101>",
                "PixivIllustsSpider<Illusts:102>",
                "PixivIllustsSpider<Illusts:103>",
                "PixivIllustsSpider<Illusts:104>",
            ],
        )
        self.assertEqual(stats["users"], 6)

        # --single-creator 模式不应触发全量关注列表拉取
        captured_spiders.clear()
        with tempfile.TemporaryDirectory() as tmp:
            cfg["paths"]["library_path"] = tmp
            single_args = argparse.Namespace(mode="update", single_creator="555", max_pages=None)
            with (
                mock.patch.object(runner, "_load_cfg", return_value=cfg),
                mock.patch.object(runner, "DEFAULT_DEDUP_CACHE_PATH", os.path.join(tmp, "cache.json")),
                mock.patch.object(runner, "DEFAULT_CONFIG_PATH", os.path.join(tmp, "config.json")),
                mock.patch.object(runner, "Downloader", side_effect=_make_dl),
                mock.patch.object(runner, "Engine", _FakeEngine),
                mock.patch.object(runner, "emit_event"),
                mock.patch.object(
                    runner,
                    "fetch_following_uids",
                    new=mock.AsyncMock(return_value=["103"]),
                ) as fetch_single_mock,
            ):
                await runner._run_round(single_args, "update", 1)

        fetch_single_mock.assert_not_awaited()
        self.assertEqual([sp.name for sp in captured_spiders], ["PixivIllustsSpider<Illusts:555>"])

    async def test_run_round_closes_downloader_on_empty_following_or_cancellation(self) -> None:
        runner = pixiv_runner
        created_downloaders: list[_FakeDownloader] = []

        def _make_dl(**_kwargs):
            dl = _FakeDownloader(lambda _u, _h: _FakeResp(200, {"error": False, "body": {"users": []}}))
            created_downloaders.append(dl)
            return dl

        with tempfile.TemporaryDirectory() as tmp:
            cfg = {
                "paths": {"library_path": tmp},
                "auth": {"cookies": "PHPSESSID=999_secret", "uid": "999"},
                "targets": {
                    "crawl_my_bookmarks": False,
                    "crawl_private_bookmarks": False,
                    "crawl_following": True,
                    "artist_uids": [],
                },
                "crawler": {"api_delay": 0.1},
                "downloader": {},
            }
            args = argparse.Namespace(mode="update", single_creator=None, max_pages=None)

            # 场景 A：关注列表为空导致无可执行 Spider，必须关闭 Downloader
            with (
                mock.patch.object(runner, "_load_cfg", return_value=cfg),
                mock.patch.object(runner, "DEFAULT_DEDUP_CACHE_PATH", os.path.join(tmp, "cache.json")),
                mock.patch.object(runner, "DEFAULT_CONFIG_PATH", os.path.join(tmp, "config.json")),
                mock.patch.object(runner, "Downloader", side_effect=_make_dl),
                mock.patch.object(runner, "emit_event"),
                mock.patch.object(runner, "fetch_following_uids", new=mock.AsyncMock(return_value=[])),
            ):
                stats = await runner._run_round(args, "update", 1)
            self.assertEqual(stats["users"], 0)
            self.assertEqual(created_downloaders[-1].closed_count, 1)

            # 场景 B：拉取关注列表期间被取消，必须关闭 Downloader 并继续传播 CancelledError
            with (
                mock.patch.object(runner, "_load_cfg", return_value=cfg),
                mock.patch.object(runner, "DEFAULT_DEDUP_CACHE_PATH", os.path.join(tmp, "cache.json")),
                mock.patch.object(runner, "DEFAULT_CONFIG_PATH", os.path.join(tmp, "config.json")),
                mock.patch.object(runner, "Downloader", side_effect=_make_dl),
                mock.patch.object(runner, "emit_event"),
                mock.patch.object(
                    runner,
                    "fetch_following_uids",
                    new=mock.AsyncMock(side_effect=asyncio.CancelledError()),
                ),
            ):
                with self.assertRaises(asyncio.CancelledError):
                    await runner._run_round(args, "update", 1)
            self.assertEqual(created_downloaders[-1].closed_count, 1)

    async def test_run_action_sync_following_merge_idempotent_and_errors(self) -> None:
        # 1. 未登录 / 缺 PHPSESSID -> 返回清晰中文错误，不抛异常
        res_no_ck = await pixiv_hooks.run_action("sync_following", {}, {"auth": {"cookies": ""}}, {})
        self.assertFalse(res_no_ck["ok"])
        self.assertIn("Cookies", res_no_ck["error"])

        # 2. 正常拉取：合并去重、排除自身 UID、生成 config_patch
        class _FakeClient:
            def __init__(self, handler):
                self._handler = handler
                self.closed = False

            async def request(self, method: str, url: str, headers=None):
                return self._handler(url, headers or {})

            async def aclose(self):
                self.closed = True

        def handler_ok(url: str, _headers: dict[str, str]) -> _FakeResp:
            rest = parse_qs(urlparse(url).query)["rest"][0]
            if rest == "show":
                return _FakeResp(
                    200,
                    {"error": False, "body": {"total": 3, "users": [{"userId": "101"}, {"userId": "202"}, {"userId": "999"}]}},
                )
            return _FakeResp(200, {"error": False, "body": {"total": 1, "users": [{"userId": "303"}]}})

        cfg = {
            "auth": {"cookies": "PHPSESSID=999_secret_token", "uid": "999"},
            "targets": {"artist_uids": ["101", "https://www.pixiv.net/users/102"]},
            "crawler": {"api_delay": 0.05},
        }
        with mock.patch("plugins.pixiv.core_hooks.httpx.AsyncClient", return_value=_FakeClient(handler_ok)):
            res_ok = await pixiv_hooks.run_action("sync_following", {}, cfg, {})
        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["added_count"], 2)
        self.assertEqual(res_ok["total_count"], 4)
        self.assertEqual(
            res_ok["config_patch"],
            {"targets": {"artist_uids": ["101", "102", "202", "303"]}},
        )

        # 3. 重复触发幂等：无新增时不返回 config_patch
        cfg_synced = {
            **cfg,
            "targets": {"artist_uids": ["101", "102", "202", "303"]},
        }
        with mock.patch("plugins.pixiv.core_hooks.httpx.AsyncClient", return_value=_FakeClient(handler_ok)):
            res_idem = await pixiv_hooks.run_action("sync_following", {}, cfg_synced, {})
        self.assertTrue(res_idem["ok"])
        self.assertEqual(res_idem["added_count"], 0)
        self.assertEqual(res_idem["total_count"], 4)
        self.assertNotIn("config_patch", res_idem)

        # 4. 登录态失效 (HTTP 401) -> 返回 ok=False 中文提示
        def handler_401(_url: str, _headers: dict[str, str]) -> _FakeResp:
            return _FakeResp(401, {"error": True, "message": "login required"})

        with mock.patch("plugins.pixiv.core_hooks.httpx.AsyncClient", return_value=_FakeClient(handler_401)):
            res_401 = await pixiv_hooks.run_action("sync_following", {}, cfg, {})
        self.assertFalse(res_401["ok"])
        self.assertIn("登录态", res_401["error"])
        self.assertNotIn("999_secret_token", str(res_401))

    async def test_route_action_persists_config_patch_broadcasts_and_masks_secret(self) -> None:
        from types import SimpleNamespace
        from core.plugin_manager.helpers import SECRET_MASK_SENTINEL, mask_config_for_display
        from core.routes.plugins import handle_plugin_routes

        raw_cookie = "PHPSESSID=999_super_secret_cookie_val"
        broadcasts: list[dict[str, Any]] = []
        sent: list[tuple[int, dict[str, Any]]] = []

        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.json")
            schema = {
                "pages": [
                    {
                        "id": "core",
                        "sections": [
                            {
                                "id": "auth",
                                "fields": [
                                    {
                                        "key": "auth.cookies",
                                        "type": "secret_textarea",
                                        "mask_in_response": True,
                                    },
                                ],
                            }
                        ],
                    }
                ]
            }
            initial = {
                "auth": {"cookies": raw_cookie, "uid": "999"},
                "targets": {"artist_uids": ["101"], "crawl_following": True},
                "extra": {"keep": 42},
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(initial, f)

            async def fake_run_action(action, _payload, _cfg, ctx):
                assert action == "sync_following"
                assert callable(ctx.get("save_config"))
                return {
                    "ok": True,
                    "added_count": 2,
                    "total_count": 3,
                    "summary": "已同步 2 个新关注画师至目标列表（共 3 位）",
                    "config_patch": {"targets": {"artist_uids": ["101", "202", "303"]}},
                }

            class FakePlugin:
                id = "pixiv"
                source = "pixiv"
                plugin_dir = td
                db_path = os.path.join(td, "pixiv.db")
                project_root = td

                def load_schema(self):
                    return schema

                def load_raw_config(self):
                    with open(cfg_path, "r", encoding="utf-8") as f:
                        return json.load(f)

                def load_config(self, *, resolve_global=True):
                    return self.load_raw_config()

                def save_config(self, patch):
                    cur = self.load_raw_config()
                    for k, v in patch.items():
                        if isinstance(v, dict) and isinstance(cur.get(k), dict):
                            cur[k].update(v)
                        else:
                            cur[k] = v
                    tmp = f"{cfg_path}.tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(cur, f)
                    os.replace(tmp, cfg_path)
                    return cur

                def get_library_path(self):
                    return os.path.join(td, "lib")

                def get_hooks(self):
                    return {"run_action": fake_run_action}

            fake_plugin = FakePlugin()

            class FakePM:
                def get_plugin(self, pid: str):
                    if pid != "pixiv":
                        raise KeyError(pid)
                    return fake_plugin

                def serialize_plugin(self, p, *, probe_env=True):
                    return {
                        "id": p.id,
                        "source": p.source,
                        "config": mask_config_for_display(p.load_raw_config(), schema),
                    }

            async def send_json(payload, status=200):
                sent.append((status, payload))

            ctx = SimpleNamespace(
                server=SimpleNamespace(
                    plugin_manager=FakePM(),
                    broadcast_sync=lambda evt: broadcasts.append(evt),
                ),
                path="/api/plugins/pixiv/actions/sync_following",
                method="POST",
                json_body=lambda: {"payload": {}},
                send_json=send_json,
            )

            handled = await handle_plugin_routes(ctx)
            self.assertTrue(handled)
            self.assertEqual(len(sent), 1)
            status, resp = sent[0]
            self.assertEqual(status, 200)
            self.assertTrue(resp["ok"])
            self.assertTrue(resp["config_saved"])
            self.assertEqual(resp["config"]["targets"]["artist_uids"], ["101", "202", "303"])
            # 安全红线：响应与广播不得泄露 Cookie 明文
            self.assertEqual(resp["config"]["auth"]["cookies"], SECRET_MASK_SENTINEL)
            self.assertNotIn(raw_cookie, json.dumps(resp, ensure_ascii=False))
            self.assertEqual(len(broadcasts), 1)
            self.assertEqual(broadcasts[0]["type"], "plugin_updated")
            self.assertNotIn(raw_cookie, json.dumps(broadcasts[0], ensure_ascii=False))

            with open(cfg_path, "r", encoding="utf-8") as f:
                saved_disk = json.load(f)
            self.assertEqual(saved_disk["targets"]["artist_uids"], ["101", "202", "303"])
            self.assertEqual(saved_disk["extra"]["keep"], 42)
            self.assertEqual(saved_disk["auth"]["cookies"], raw_cookie)

    def test_persist_following_uids_preserves_other_fields_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.json")
            original = {
                "auth": {"cookies": "PHPSESSID=123_abc", "uid": "123"},
                "crawler": {"ugoira_format": "gif", "api_delay": 1.2},
                "targets": {"artist_uids": ["10", "20"], "crawl_following": True},
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(original, f)

            added_1 = pixiv_runner._persist_following_uids_to_config(
                ["20", "30", "https://www.pixiv.net/users/40"],
                config_path=cfg_path,
            )
            self.assertEqual(added_1, 2)
            with open(cfg_path, "r", encoding="utf-8") as f:
                after_1 = json.load(f)
            self.assertEqual(after_1["targets"]["artist_uids"], ["10", "20", "30", "40"])
            self.assertEqual(after_1["crawler"], {"ugoira_format": "gif", "api_delay": 1.2})
            self.assertEqual(after_1["auth"], {"cookies": "PHPSESSID=123_abc", "uid": "123"})

            # 再次写入相同 UID 应返回 0 且保持原样
            added_2 = pixiv_runner._persist_following_uids_to_config(["30", "40"], config_path=cfg_path)
            self.assertEqual(added_2, 0)

            # 损坏 JSON 不得覆盖用户文件
            bad_path = os.path.join(td, "bad.json")
            with open(bad_path, "w", encoding="utf-8") as f:
                f.write("{corrupt")
            self.assertEqual(
                pixiv_runner._persist_following_uids_to_config(["99"], config_path=bad_path),
                0,
            )
            with open(bad_path, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "{corrupt")


if __name__ == "__main__":
    unittest.main()
