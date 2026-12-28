"""离线自动化测试：Pixiv & Twitter 取消在线收藏（含喜欢/书签、CSRF/queryId 刷新与 Cookie 校验）。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx
from PIL import Image

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.db import MediaDatabase, MultiSourceDatabaseHub
from core.plugin_manager.hook_loader import OnlineActionError
from core.server import PhanesDBCoreServer
from plugins.pixiv.core_hooks import (
    _PIXIV_CSRF_CACHE,
    _extract_pixiv_csrf_token,
    unfavorite_pixiv_work,
)
from plugins.twitter.core_hooks import (
    _X_QUERY_IDS,
    inspect_twitter_cookies,
    unfavorite_twitter_work,
)


class TestOnlineActions(unittest.TestCase):
    def setUp(self) -> None:
        _PIXIV_CSRF_CACHE.clear()
        _X_QUERY_IDS["UnfavoriteTweet"] = "OLD_UNFAV_QID"
        _X_QUERY_IDS["DeleteBookmark"] = "OLD_BM_QID"

    def test_01_inspect_twitter_cookies(self):
        ok = inspect_twitter_cookies("auth_token=abc123; ct0=csrf456; twid=u%3D987654321")
        self.assertTrue(ok["logged_in"])
        self.assertEqual(ok["uid"], "987654321")
        self.assertTrue(ok["has_auth_token"])
        self.assertTrue(ok["has_ct0"])

        bad = inspect_twitter_cookies("auth_token=abc123")
        self.assertFalse(bad["logged_in"])
        self.assertFalse(bad["has_ct0"])

    def test_02_pixiv_unfavorite_and_csrf_retry(self):
        calls: list[tuple[str, str]] = []
        del_attempts = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal del_attempts
            calls.append((req.method, req.url.path))
            if req.url.path == "/ajax/illust/123456":
                return httpx.Response(
                    200,
                    json={"error": False, "body": {"bookmarkData": {"id": "99887766"}}},
                )
            if req.url.path == "/":
                tok = "aaaaaaaaaaaaaaaa1111111111111111" if del_attempts == 0 else "bbbbbbbbbbbbbbbb2222222222222222"
                return httpx.Response(200, text=f'<html>"token":"{tok}"</html>')
            if req.url.path == "/ajax/illusts/bookmarks/delete":
                del_attempts += 1
                if del_attempts == 1:
                    return httpx.Response(403, json={"error": True, "message": "csrf expired"})
                self.assertEqual(req.headers.get("x-csrf-token"), "bbbbbbbbbbbbbbbb2222222222222222")
                return httpx.Response(200, json={"error": False, "body": []})
            return httpx.Response(404)

        async def _run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                res = await unfavorite_pixiv_work(
                    "123456",
                    cookie_str="PHPSESSID=10086_abcdefg",
                    client=client,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["results"]["bookmark"], "removed")
                self.assertEqual(del_attempts, 2)

        asyncio.run(_run())

    def test_02b_pixiv_csrf_html_escaped_and_fallback_pages(self):
        # 1. HTML 实体转义 (<meta name="global-data" content="{&quot;token&quot;:&quot;...&quot;}">)
        meta_html = (
            '<meta name="global-data" id="meta-global-data" '
            'content="{&quot;token&quot;:&quot;0123456789abcdef0123456789abcdef&quot;}">'
        )
        self.assertEqual(_extract_pixiv_csrf_token(meta_html), "0123456789abcdef0123456789abcdef")

        # 2. Next.js RSC 反斜杠转义 (\"token\":\"...\")
        rsc_html = r'self.__next_f.push([1,"{\"token\":\"fedcba9876543210fedcba9876543210\"}"])'
        self.assertEqual(_extract_pixiv_csrf_token(rsc_html), "fedcba9876543210fedcba9876543210")

        # 3. 首页无 token 时自动回退到作品页/收藏页提取
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/ajax/illust/246810":
                return httpx.Response(200, json={"error": False, "body": {"bookmarkData": {"id": "777888"}}})
            if req.url.path == "/":
                return httpx.Response(200, text="<html><body>empty shell</body></html>")
            if req.url.path == "/artworks/246810":
                return httpx.Response(200, text=meta_html)
            if req.url.path == "/ajax/illusts/bookmarks/delete":
                self.assertEqual(req.headers.get("x-csrf-token"), "0123456789abcdef0123456789abcdef")
                return httpx.Response(200, json={"error": False, "body": []})
            return httpx.Response(404)

        async def _run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                res = await unfavorite_pixiv_work(
                    "246810",
                    cookie_str="PHPSESSID=10086_abcdefg",
                    client=client,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["results"]["bookmark"], "removed")

        asyncio.run(_run())

    def test_03_pixiv_not_bookmarked(self):
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/ajax/illust/654321":
                return httpx.Response(200, json={"error": False, "body": {"bookmarkData": None}})
            return httpx.Response(404)

        async def _run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                res = await unfavorite_pixiv_work(
                    "654321",
                    cookie_str="PHPSESSID=10086_abcdefg",
                    client=client,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["results"]["bookmark"], "not_found")

        asyncio.run(_run())

    def test_04_twitter_unfavorite_like_and_bookmark_with_qid_refresh(self):
        seen_ops: list[tuple[str, str]] = []

        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/home":
                return httpx.Response(
                    200,
                    text='<script src="https://abs.twimg.com/responsive-web/client-web/main.abc123.js"></script>',
                )
            if req.url.host == "abs.twimg.com":
                return httpx.Response(
                    200,
                    text=(
                        'foo={queryId:"NEW_UNFAV_999",operationName:"UnfavoriteTweet"},'
                        'bar={queryId:"NEW_BM_888",operationName:"DeleteBookmark"}'
                    ),
                )
            if req.url.path.endswith("/UnfavoriteTweet"):
                qid = req.url.path.split("/")[-2]
                seen_ops.append(("UnfavoriteTweet", qid))
                if qid == "OLD_UNFAV_QID":
                    return httpx.Response(404)
                self.assertEqual(req.headers.get("x-csrf-token"), "ct0_token_val")
                return httpx.Response(200, json={"data": {"unfavorite_tweet": "Done"}})
            if req.url.path.endswith("/DeleteBookmark"):
                qid = req.url.path.split("/")[-2]
                seen_ops.append(("DeleteBookmark", qid))
                return httpx.Response(
                    200,
                    json={"errors": [{"code": 144, "message": "Tweet not bookmarked"}]},
                )
            return httpx.Response(404)

        async def _run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                res = await unfavorite_twitter_work(
                    "1888888888888888888",
                    cookie_str="auth_token=tok_val; ct0=ct0_token_val",
                    actions=["like", "bookmark"],
                    client=client,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["results"]["like"], "removed")
                self.assertEqual(res["results"]["bookmark"], "not_found")
                self.assertIn(("UnfavoriteTweet", "NEW_UNFAV_999"), seen_ops)
                self.assertIn(("DeleteBookmark", "NEW_BM_888"), seen_ops)

        asyncio.run(_run())

    def test_05_twitter_missing_cookies_raises(self):
        async def _run():
            with self.assertRaises(OnlineActionError):
                await unfavorite_twitter_work("1234567890", cookie_str="")

        asyncio.run(_run())

    def test_06_http_endpoint_online_unfavorite_and_local_delete(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                lib_dir = os.path.join(tmp, "tw_lib")
                artist_dir = os.path.join(lib_dir, "Artist(art1)")
                os.makedirs(artist_dir, exist_ok=True)
                img_path = os.path.join(artist_dir, "1900000000000000001-0.jpg")
                Image.new("RGB", (320, 240), (30, 90, 150)).save(img_path)

                db_path = os.path.join(tmp, "tw.db")
                srv = PhanesDBCoreServer(
                    http_port=0,
                    ws_port=0,
                    auto_scan_on_start=False,
                    snapshot_path=os.path.join(tmp, "snap.json"),
                )
                srv.db.close_all()
                srv.db = MultiSourceDatabaseHub({"twitter": MediaDatabase(db_path)})
                srv.db.scan_library_folder("twitter", lib_dir)
                works = srv.db.query_works_stream(source="twitter")["items"]
                self.assertEqual(len(works), 1)
                row_id = works[0]["id"]

                await srv.start()
                try:
                    async def _fake_tw(*args, **kwargs):
                        return {
                            "ok": True,
                            "source": "twitter",
                            "work_id": "1900000000000000001",
                            "results": {"like": "removed", "bookmark": "removed"},
                            "message": "Twitter 在线操作完成：已取消喜欢，已取消书签",
                        }

                    with patch("plugins.twitter.core_hooks.unfavorite_twitter_work", side_effect=_fake_tw):
                        async with httpx.AsyncClient(base_url=srv.base_url, timeout=10.0, trust_env=False) as client:
                            # 1) 仅取消在线收藏（保留本地）
                            r1 = await client.post(
                                f"/api/works/{row_id}/online-unfavorite",
                                json={
                                    "source": "twitter",
                                    "actions": ["like", "bookmark"],
                                    "also_delete_local": False,
                                },
                            )
                            self.assertEqual(r1.status_code, 200)
                            d1 = r1.json()
                            self.assertTrue(d1["ok"])
                            self.assertFalse(d1["deleted_local"])
                            self.assertTrue(os.path.isfile(img_path))

                            detail = srv.db.get_work_detail(row_id, source="twitter")
                            self.assertIsNotNone(detail)
                            self.assertIn("online_unfavorited", detail["extra_metadata"])

                            # 2) 取消在线收藏并删除本地
                            r2 = await client.post(
                                f"/api/works/{row_id}/online-unfavorite",
                                json={
                                    "source": "twitter",
                                    "actions": ["like"],
                                    "also_delete_local": True,
                                },
                            )
                            self.assertEqual(r2.status_code, 200)
                            d2 = r2.json()
                            self.assertTrue(d2["deleted_local"])
                            self.assertEqual(d2["removed_disk_files"], 1)
                            self.assertFalse(os.path.isfile(img_path))
                finally:
                    await srv.stop()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
