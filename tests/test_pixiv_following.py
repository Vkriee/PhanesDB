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
            with (
                mock.patch.object(runner, "_load_cfg", return_value=cfg),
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


if __name__ == "__main__":
    unittest.main()
