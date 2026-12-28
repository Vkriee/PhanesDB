"""Twitter/X 接口模式与人工验证交接离线测试。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
TWITTER_DIR = REPO_ROOT / "plugins" / "twitter"
for _p in (str(REPO_ROOT), str(TWITTER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config as tw_config
import plugin_runner as tw_runner
import spider as tw_spider
from api_client import (
    TwitterApiClient,
    TwitterAuthError,
    TwitterRateLimitError,
    TwitterVerificationRequiredError,
)
from core_hooks import (
    _X_QID_OP_RE,
    _X_QUERY_IDS,
    inspect_crawl_readiness,
    normalize_config,
)


def _make_tweet_payload(
    *,
    tweet_id: str,
    screen_name: str = "alice",
    has_image: bool = True,
    has_video: bool = False,
    bottom_cursor: str | None = None,
    terminated: bool = False,
) -> dict:
    medias = []
    if has_image:
        medias.append(
            {
                "type": "photo",
                "url": f"https://t.co/img{tweet_id}",
                "media_url_https": f"https://pbs.twimg.com/media/img_{tweet_id}.jpg",
                "original_info": {"width": 1200, "height": 800},
            }
        )
    if has_video:
        medias.append(
            {
                "type": "video",
                "url": f"https://t.co/vid{tweet_id}",
                "media_url_https": f"https://pbs.twimg.com/media/vid_{tweet_id}.jpg",
                "original_info": {"width": 1920, "height": 1080},
                "video_info": {
                    "duration_millis": 5000,
                    "variants": [
                        {
                            "content_type": "video/mp4",
                            "bitrate": 2176000,
                            "url": f"https://video.twimg.com/vid_{tweet_id}.mp4",
                        }
                    ],
                },
            }
        )
    entries = [
        {
            "entryId": f"tweet-{tweet_id}",
            "content": {
                "entryType": "TimelineTimelineItem",
                "itemContent": {
                    "tweet_results": {
                        "result": {
                            "__typename": "Tweet",
                            "rest_id": tweet_id,
                            "core": {
                                "user_results": {
                                    "result": {
                                        "rest_id": "42",
                                        "legacy": {
                                            "screen_name": screen_name,
                                            "name": "Alice",
                                        },
                                    }
                                }
                            },
                            "legacy": {
                                "id_str": tweet_id,
                                "full_text": f"hello {tweet_id}",
                                "created_at": "Wed Oct 10 20:19:24 +0000 2024",
                                "extended_entities": {"media": medias},
                                "entities": {"hashtags": [], "urls": []},
                            },
                        }
                    }
                },
            },
        }
    ]
    if bottom_cursor is not None:
        entries.append(
            {
                "entryId": f"cursor-bottom-{bottom_cursor}",
                "content": {"cursorType": "Bottom", "value": bottom_cursor},
            }
        )
    instructions: list[dict] = [{"type": "TimelineAddEntries", "entries": entries}]
    if terminated:
        instructions.append({"type": "TimelineTerminateTimeline", "direction": "Bottom"})
    return {
        "data": {
            "user": {
                "result": {
                    "timeline_v2": {
                        "timeline": {
                            "instructions": instructions,
                        }
                    }
                }
            }
        }
    }


def _make_empty_payload(*, bottom_cursor: str | None = None, terminated: bool = False) -> dict:
    entries: list[dict] = []
    if bottom_cursor is not None:
        entries.append(
            {
                "entryId": f"cursor-bottom-{bottom_cursor}",
                "content": {"cursorType": "Bottom", "value": bottom_cursor},
            }
        )
    instructions: list[dict] = [{"type": "TimelineAddEntries", "entries": entries}]
    if terminated:
        instructions.append({"type": "TimelineTerminateTimeline", "direction": "Bottom"})
    return {
        "data": {
            "user": {
                "result": {
                    "timeline_v2": {
                        "timeline": {
                            "instructions": instructions,
                        }
                    }
                }
            }
        }
    }


def _make_user_payload(uid: str = "42", screen_name: str = "alice", display_name: str = "Alice Art") -> dict:
    return {
        "data": {
            "user": {
                "result": {
                    "__typename": "User",
                    "rest_id": uid,
                    "legacy": {
                        "screen_name": screen_name,
                        "name": display_name,
                        "description": "artist bio",
                        "followers_count": 1234,
                        "friends_count": 56,
                    },
                }
            }
        }
    }


class TestTwitterApiConfigAndHooks(unittest.TestCase):
    def test_default_config_and_schema_expose_crawl_mode(self):
        default_cfg = json.loads((TWITTER_DIR / "default_config.json").read_text(encoding="utf-8"))
        self.assertEqual(default_cfg["crawler"]["crawl_mode"], "browser")

        schema = json.loads((TWITTER_DIR / "config_schema.json").read_text(encoding="utf-8"))
        core_page = next(p for p in schema["pages"] if p["id"] == "core")
        fields = [f for s in core_page["sections"] for f in s.get("fields", [])]
        cm_field = next(f for f in fields if f["key"] == "crawler.crawl_mode")
        self.assertEqual(cm_field["type"], "segmented")
        vals = [opt["value"] for opt in cm_field["options"]]
        self.assertEqual(vals, ["browser", "api"])

    def test_normalize_config_and_module_apply_crawl_mode(self):
        self.assertEqual(normalize_config({"crawler": {}}, {})["crawler"]["crawl_mode"], "browser")
        self.assertEqual(normalize_config({"crawler": {"crawl_mode": "API"}}, {})["crawler"]["crawl_mode"], "api")
        self.assertEqual(normalize_config({"crawler": {"crawl_mode": "invalid"}}, {})["crawler"]["crawl_mode"], "browser")

        prev_mode = tw_config.crawl_mode
        prev_data = tw_config.as_dict()
        try:
            merged = tw_config.get_default_config()
            merged["crawler"]["crawl_mode"] = "weird"
            tw_config._apply_to_module(merged)
            self.assertEqual(tw_config.crawl_mode, "browser")

            merged["crawler"]["crawl_mode"] = "api"
            tw_config._apply_to_module(merged)
            self.assertEqual(tw_config.crawl_mode, "api")
        finally:
            tw_config._apply_to_module(prev_data)
            tw_config.crawl_mode = prev_mode

    def test_reload_auth_cookies_updates_module_state(self):
        prev_cookies = tw_config.auth_cookies
        prev_uid = tw_config.auth_uid
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg_file = os.path.join(tmp, "config.json")
                with open(cfg_file, "w", encoding="utf-8") as f:
                    json.dump(
                        {"auth": {"cookies": "auth_token=tok_new; ct0=ct0_new", "uid": "999888"}},
                        f,
                    )
                reloaded = tw_config.reload_auth_cookies(path=cfg_file)
                self.assertEqual(reloaded, "auth_token=tok_new; ct0=ct0_new")
                self.assertEqual(tw_config.auth_cookies, "auth_token=tok_new; ct0=ct0_new")
                self.assertEqual(tw_config.auth_uid, "999888")
        finally:
            tw_config.auth_cookies = prev_cookies
            tw_config.auth_uid = prev_uid

    def test_inspect_crawl_readiness_browser_and_api(self):
        valid_cookies = "auth_token=abc123; ct0=def456"
        # API 模式：无浏览器也可凭 Cookies 就绪
        r_api_ok = inspect_crawl_readiness(
            {"crawler": {"crawl_mode": "api"}, "auth": {"cookies": valid_cookies}},
            cdp_connected=False,
            chrome_probed=False,
        )
        self.assertTrue(r_api_ok["ready"])
        self.assertEqual(r_api_ok["auth_kind"], "cookies")

        r_api_miss = inspect_crawl_readiness(
            {"crawler": {"crawl_mode": "api"}, "auth": {"cookies": "auth_token=only_one"}},
            cdp_connected=True,
            chrome_probed=True,
        )
        self.assertFalse(r_api_miss["ready"])
        self.assertEqual(r_api_miss["auth_kind"], "none")

        # 浏览器模式：行为保持不变
        r_br_miss = inspect_crawl_readiness(
            {"crawler": {"crawl_mode": "browser"}, "auth": {"cookies": valid_cookies}},
            cdp_connected=False,
            chrome_probed=False,
        )
        self.assertFalse(r_br_miss["ready"])
        self.assertEqual(r_br_miss["auth_kind"], "browser")

        r_br_ok = inspect_crawl_readiness(
            {"crawler": {"crawl_mode": "browser"}, "auth": {"cookies": ""}},
            cdp_connected=True,
        )
        self.assertTrue(r_br_ok["ready"])
        self.assertEqual(r_br_ok["auth_kind"], "browser")

    def test_query_ids_and_regex_cover_read_and_mutation_ops(self):
        required_ops = {
            "UnfavoriteTweet",
            "DeleteBookmark",
            "UserByScreenName",
            "UserMedia",
            "Likes",
        }
        self.assertTrue(required_ops.issubset(set(_X_QUERY_IDS.keys())))
        sample_js = ",".join(
            f'{{queryId:"qid_{op}",operationName:"{op}"}}' for op in sorted(required_ops)
        )
        matched = {op: qid for qid, op in _X_QID_OP_RE.findall(sample_js)}
        for op in required_ops:
            self.assertEqual(matched.get(op), f"qid_{op}")


class TestTwitterApiClient(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_endpoints_and_ct0_rotation(self):
        seen_requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_requests.append(request)
            path = request.url.path
            if path.endswith("/UserByScreenName"):
                return httpx.Response(
                    200,
                    json=_make_user_payload("42", "alice", "Alice"),
                    headers=[
                        ("set-cookie", "ct0=rotated_ct0_xyz; Path=/; Domain=.x.com"),
                        ("x-rate-limit-remaining", "149"),
                        ("x-rate-limit-limit", "150"),
                        ("x-rate-limit-reset", "2000000000"),
                    ],
                )
            if path.endswith("/UserMedia"):
                return httpx.Response(
                    200,
                    json=_make_tweet_payload(tweet_id="1001", bottom_cursor="cur2"),
                    headers={"x-rate-limit-remaining": "48", "x-rate-limit-limit": "50"},
                )
            if path.endswith("/Likes"):
                return httpx.Response(
                    200,
                    json=_make_tweet_payload(tweet_id="2002", terminated=True),
                    headers={"x-rate-limit-remaining": "47", "x-rate-limit-limit": "50"},
                )
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = TwitterApiClient(
                "auth_token=secret_auth_tok; ct0=initial_ct0",
                http_client=http_client,
                query_ids={
                    "UserByScreenName": "u1",
                    "UserMedia": "m1",
                    "Likes": "l1",
                },
            )
            user_res = await client.fetch_user_by_screen_name("alice")
            self.assertEqual(user_res["rest_id"], "42")
            self.assertEqual(client.ct0, "rotated_ct0_xyz")

            media_payload, media_headers = await client.fetch_user_media_page("42", cursor="cur1", count=20)
            self.assertIn("data", media_payload)
            self.assertEqual(media_headers["x-rate-limit-remaining"], "48")

            likes_payload, _ = await client.fetch_likes_page("42", count=20)
            self.assertIn("data", likes_payload)

        self.assertEqual(seen_requests[0].headers["x-csrf-token"], "initial_ct0")
        self.assertEqual(seen_requests[1].headers["x-csrf-token"], "rotated_ct0_xyz")
        self.assertIn("ct0=rotated_ct0_xyz", seen_requests[1].headers["cookie"])
        self.assertEqual(seen_requests[1].headers["x-twitter-auth-type"], "OAuth2Session")
        self.assertEqual(seen_requests[1].headers["x-twitter-active-user"], "yes")
        self.assertEqual(seen_requests[1].headers["x-twitter-client-language"], "en")

    async def test_http_404_refreshes_query_id_once_and_retries(self):
        attempts: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            attempts.append(request.url.path)
            if "/old_qid/" in request.url.path:
                return httpx.Response(404, text="not found")
            return httpx.Response(200, json=_make_user_payload("7", "bob", "Bob"))

        async def fake_refresher(_client: httpx.AsyncClient, _cookie: str) -> bool:
            qids["UserByScreenName"] = "new_qid"
            return True

        qids = {"UserByScreenName": "old_qid", "UserMedia": "m1", "Likes": "l1"}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = TwitterApiClient(
                "auth_token=tok_a; ct0=ct0_a",
                http_client=http_client,
                query_id_refresher=fake_refresher,
            )
            with patch.dict(_X_QUERY_IDS, qids, clear=False):
                async def _ref(_c, _ck):
                    _X_QUERY_IDS["UserByScreenName"] = "new_qid"
                    return True

                client._query_id_refresher = _ref
                res = await client.fetch_user_by_screen_name("bob")
                self.assertEqual(res["rest_id"], "7")
                self.assertEqual(len(attempts), 2)
                self.assertIn("/old_qid/", attempts[0])
                self.assertIn("/new_qid/", attempts[1])

    async def test_rate_limit_429_and_code_88_update_quota_tracker(self):
        mode = {"step": 1}

        def handler(_request: httpx.Request) -> httpx.Response:
            if mode["step"] == 1:
                return httpx.Response(
                    429,
                    headers={"x-rate-limit-remaining": "0", "x-rate-limit-limit": "50"},
                    json={"errors": [{"code": 88, "message": "Rate limit exceeded"}]},
                )
            return httpx.Response(
                200,
                headers={"x-rate-limit-remaining": "3", "x-rate-limit-limit": "50"},
                json={"errors": [{"code": 88, "message": "Rate limit exceeded"}]},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = TwitterApiClient(
                "auth_token=tok_a; ct0=ct0_a",
                http_client=http_client,
                query_ids={"UserMedia": "m1", "UserByScreenName": "u1", "Likes": "l1"},
            )
            with self.assertRaises(TwitterRateLimitError):
                await client.fetch_user_media_page("42")
            bucket = client.quota_tracker.buckets["UserMedia"]
            self.assertEqual(bucket["remaining"], 0.0)
            self.assertGreater(bucket["hit_429"], 0.0)

            mode["step"] = 2
            client.quota_tracker.reset()
            payload, _ = await client.fetch_user_media_page("42")
            self.assertEqual(payload["errors"][0]["code"], 88)
            bucket2 = client.quota_tracker.buckets["UserMedia"]
            self.assertEqual(bucket2["remaining"], 0.0)
            self.assertGreater(bucket2["hit_429"], 0.0)

    async def test_verification_326_emits_event_reloads_cookies_and_retries(self):
        events: list[tuple[str, dict]] = []
        seen_cookies: list[str] = []
        resume_event = asyncio.Event()
        stop_event = asyncio.Event()
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            seen_cookies.append(request.headers.get("cookie", ""))
            if calls == 1:
                return httpx.Response(
                    403,
                    json={"errors": [{"code": 326, "message": "Account locked"}]},
                )
            return httpx.Response(200, json=_make_user_payload("42", "alice", "Alice"))

        def emit_fn(etype: str, data: dict) -> None:
            events.append((etype, data))
            if etype == "verification_required":
                # 模拟用户完成浏览器验证并点击恢复
                asyncio.get_running_loop().call_soon(resume_event.set)

        def reloader() -> str:
            return "auth_token=fresh_tok_999; ct0=fresh_ct0_999"

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = TwitterApiClient(
                "auth_token=old_tok_111; ct0=old_ct0_111",
                http_client=http_client,
                resume_event=resume_event,
                stop_event=stop_event,
                cookie_reloader=reloader,
                emit_fn=emit_fn,
                query_ids={"UserByScreenName": "u1", "UserMedia": "m1", "Likes": "l1"},
            )
            res = await client.fetch_user_by_screen_name("alice")
            self.assertEqual(res["rest_id"], "42")

        self.assertEqual(calls, 2)
        self.assertEqual(len(events), 1)
        etype, payload = events[0]
        self.assertEqual(etype, "verification_required")
        self.assertEqual(payload["url"], "https://x.com/account/access")
        self.assertTrue(payload["supports_cookie_sync"])
        self.assertIn("fresh_tok_999", seen_cookies[1])
        self.assertIn("fresh_ct0_999", seen_cookies[1])

    async def test_cloudflare_403_challenge_and_no_resume_event(self):
        events: list[tuple[str, dict]] = []
        resume_event = asyncio.Event()
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(
                    403,
                    headers={"cf-mitigated": "challenge", "content-type": "text/html"},
                    text="<!DOCTYPE html><html><title>Just a moment...</title></html>",
                )
            return httpx.Response(200, json=_make_user_payload("5", "carol", "Carol"))

        def emit_fn(etype: str, data: dict) -> None:
            events.append((etype, data))
            if etype == "verification_required":
                asyncio.get_running_loop().call_soon(resume_event.set)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = TwitterApiClient(
                "auth_token=tok_cf; ct0=ct0_cf",
                http_client=http_client,
                resume_event=resume_event,
                cookie_reloader=lambda: "auth_token=tok_cf2; ct0=ct0_cf2",
                emit_fn=emit_fn,
                query_ids={"UserByScreenName": "u1", "UserMedia": "m1", "Likes": "l1"},
            )
            res = await client.fetch_user_by_screen_name("carol")
            self.assertEqual(res["rest_id"], "5")
            self.assertEqual(events[0][0], "verification_required")
            self.assertEqual(events[0][1]["reason"], "cloudflare_challenge")

        # 未注入 resume_event 时直接抛出 TwitterVerificationRequiredError
        def html_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                403,
                headers={"content-type": "text/html"},
                text="<html><body>arkose captcha required</body></html>",
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(html_handler)) as http_client:
            client = TwitterApiClient(
                "auth_token=tok_cf; ct0=ct0_cf",
                http_client=http_client,
                query_ids={"UserByScreenName": "u1", "UserMedia": "m1", "Likes": "l1"},
            )
            with self.assertRaises(TwitterVerificationRequiredError):
                await client.fetch_user_by_screen_name("carol")

    async def test_stop_cancels_verification_wait_cleanly(self):
        resume_event = asyncio.Event()
        stop_event = asyncio.Event()

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, json={"errors": [{"code": 326, "message": "Locked"}]})

        def emit_fn(etype: str, _data: dict) -> None:
            if etype == "verification_required":
                asyncio.get_running_loop().call_soon(stop_event.set)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = TwitterApiClient(
                "auth_token=tok_stop; ct0=ct0_stop",
                http_client=http_client,
                resume_event=resume_event,
                stop_event=stop_event,
                emit_fn=emit_fn,
                query_ids={"UserByScreenName": "u1", "UserMedia": "m1", "Likes": "l1"},
            )
            with self.assertRaises(asyncio.CancelledError):
                await client.fetch_user_by_screen_name("alice")

    async def test_auth_errors_and_secret_redaction(self):
        secret_auth = "SUPER_SECRET_AUTH_TOKEN_7788"
        secret_ct0 = "SUPER_SECRET_CT0_VALUE_9900"
        events: list[tuple[str, dict]] = []

        def handler_401(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, text=f"unauthorized auth_token={secret_auth}")

        def handler_32(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "errors": [
                        {
                            "code": 32,
                            "message": f"Bad auth_token={secret_auth} ct0={secret_ct0} Bearer abc.def",
                        }
                    ]
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_401)) as http_client:
            client = TwitterApiClient(
                f"auth_token={secret_auth}; ct0={secret_ct0}",
                http_client=http_client,
                emit_fn=lambda t, d: events.append((t, d)),
                query_ids={"UserByScreenName": "u1", "UserMedia": "m1", "Likes": "l1"},
            )
            with self.assertRaises(TwitterAuthError) as ctx401:
                await client.fetch_user_by_screen_name("alice")
            self.assertNotIn(secret_auth, str(ctx401.exception))
            self.assertNotIn(secret_ct0, str(ctx401.exception))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_32)) as http_client:
            client = TwitterApiClient(
                f"auth_token={secret_auth}; ct0={secret_ct0}",
                http_client=http_client,
                emit_fn=lambda t, d: events.append((t, d)),
                query_ids={"UserByScreenName": "u1", "UserMedia": "m1", "Likes": "l1"},
            )
            with self.assertRaises(TwitterAuthError) as ctx32:
                await client.fetch_user_by_screen_name("alice")
            msg = str(ctx32.exception)
            self.assertNotIn(secret_auth, msg)
            self.assertNotIn(secret_ct0, msg)
            self.assertNotIn("Bearer abc.def", msg)

        for _etype, payload in events:
            raw = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn(secret_auth, raw)
            self.assertNotIn(secret_ct0, raw)


class TestTwitterSpiderApiMode(unittest.IsolatedAsyncioTestCase):
    async def test_medias_spider_api_mode_preserves_b5a_filter_and_active_flag(self):
        emitted: list[tuple[str, dict]] = []
        active_snapshots: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/UserByScreenName"):
                return httpx.Response(200, json=_make_user_payload("42", "alice", "Alice Art"))
            if path.endswith("/UserMedia"):
                return httpx.Response(
                    200,
                    json=_make_tweet_payload(
                        tweet_id="5001",
                        screen_name="alice",
                        has_image=True,
                        has_video=True,
                        terminated=True,
                    ),
                )
            return httpx.Response(404)

        prev_data = tw_config.as_dict()
        prev_emitter = tw_spider._EVENT_EMITTER
        try:
            with tempfile.TemporaryDirectory() as tmp_lib:
                cfg = tw_config.get_default_config()
                cfg["run_mode"] = tw_config.MODE_TRAVERSE
                cfg["paths"]["library_path"] = tmp_lib
                cfg["crawler"]["crawl_mode"] = "api"
                cfg["crawler"]["scroll_delay"] = 0.0
                cfg["crawler"]["tab_switch_delay"] = 0.0
                tw_config._apply_to_module(cfg)
                tw_spider.set_event_emitter(lambda t, d: emitted.append((t, d)))

                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                    client = TwitterApiClient(
                        "auth_token=tok_e2e; ct0=ct0_e2e",
                        http_client=http_client,
                        query_ids={"UserByScreenName": "u1", "UserMedia": "m1", "Likes": "l1"},
                    )
                    spider = tw_spider.MediasSpider(
                        "alice",
                        media_filter="image",
                        api_client=client,
                    )
                    with patch.object(
                        tw_spider.chrome,
                        "get_tab",
                        new=AsyncMock(side_effect=AssertionError("offline API test must not connect Chrome")),
                    ):
                        tw_spider.Library.load(tmp_lib, force=True)
                        coro = await spider.init()
                        self.assertTrue(spider._active)
                        active_snapshots.append(tw_runner._aggregate_stats([spider]))
                        self.assertEqual(active_snapshots[0]["active_target"], "Medias: @alice")
                        await coro
                    self.assertFalse(spider._active)
                    done_stats = tw_runner._aggregate_stats([spider])
                    self.assertEqual(done_stats["active_target"], "")
                    self.assertEqual(done_stats["completed_users"], 1)

                prof_events = [d for t, d in emitted if t == "creator_profile"]
                self.assertEqual(len(prof_events), 1)
                self.assertEqual(prof_events[0]["handle"], "alice")

                batch_events = [d for t, d in emitted if t == "works_batch"]
                self.assertEqual(len(batch_events), 1)
                media_files = batch_events[0]["items"][0]["media_files"]
                self.assertEqual(len(media_files), 1)
                self.assertEqual(media_files[0]["media_type"], "image")
                self.assertTrue(media_files[0]["rel_path"].endswith("5001-0.jpg"))
        finally:
            tw_spider.set_event_emitter(prev_emitter)
            tw_config._apply_to_module(prev_data)

    async def test_likes_spider_stops_on_5_empty_pages_with_new_cursors(self):
        page_idx = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal page_idx
            page_idx += 1
            return httpx.Response(200, json=_make_empty_payload(bottom_cursor=f"cur_{page_idx}"))

        prev_data = tw_config.as_dict()
        try:
            with tempfile.TemporaryDirectory() as tmp_lib:
                cfg = tw_config.get_default_config()
                cfg["run_mode"] = tw_config.MODE_TRAVERSE
                cfg["paths"]["library_path"] = tmp_lib
                cfg["crawler"]["crawl_mode"] = "api"
                cfg["crawler"]["scroll_delay"] = 0.0
                cfg["crawler"]["tab_switch_delay"] = 0.0
                tw_config._apply_to_module(cfg)

                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                    client = TwitterApiClient(
                        "auth_token=tok_l; ct0=ct0_l",
                        http_client=http_client,
                        query_ids={"UserByScreenName": "u1", "UserMedia": "m1", "Likes": "l1"},
                    )
                    spider = tw_spider.LikesSpider(
                        xid="",
                        api_client=client,
                        self_uid="123456",
                    )
                    with patch.object(
                        tw_spider.chrome,
                        "get_tab",
                        new=AsyncMock(side_effect=AssertionError("offline API test must not connect Chrome")),
                    ):
                        tw_spider.Library.load(tmp_lib, force=True)
                        coro = await spider.init()
                        await coro
                    self.assertEqual(page_idx, 5)
                    self.assertFalse(spider._active)
        finally:
            tw_config._apply_to_module(prev_data)


if __name__ == "__main__":
    unittest.main()
