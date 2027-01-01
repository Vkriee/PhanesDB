"""Twitter/X twifork 接口模式功能对齐与防 429 稳定性回归测试。"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import tempfile
import time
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
import core_hooks as tw_hooks
import plugin_runner as tw_runner
import spider as tw_spider
from twifork import (
  Forbidden,
  ServerError,
  TooManyRequests,
  TwiforkClient,
  Unauthorized,
  clear_x_web_indices_cache,
)
from twifork.crawl_runner import run_twifork_crawl

_FAKE_SITE_KEY = base64.b64encode(bytes(range(48))).decode("ascii")
_ANIM_SEG = "10,20,30,40,50,60,120,10,20,30,40"
_ANIM_D = "M0,0H100" + "".join(f"C{_ANIM_SEG}" for _ in range(16))
_VALID_ANIM_SVGS = "".join(
  f'<svg id="loading-x-anim-{i}"><g><path d="M0,0"/><path d="{_ANIM_D}"/></g></svg>' for i in range(4)
)
_X_WEB_HOME_HTML = (
  "<!doctype html><html><head>"
  f'<meta name="twitter-site-verification" content="{_FAKE_SITE_KEY}">'
  '<script>var entryHref="https://abs.twimg.com/x-web/entry-client-parity1.js";</script>'
  '<script src="https://abs.twimg.com/responsive-web/client-web/main.parity1.js"></script>'
  "</head><body>"
  f"{_VALID_ANIM_SVGS}</body></html>"
)
_X_WEB_ENTRY_JS = 'import "./chunk-tx-parity1.js";'
_X_WEB_TX_CHUNK_JS = 'const h="x-client-transaction-id";import("./signer-parity1.js").then(m=>m.default());'
_X_WEB_SIGNER_JS = "function s(e){return [e[2], 16, e[5], 16, e[7], 16, e[11], 16];}"
_MAIN_JS_WITH_FRESH_QIDS = (
  'a={queryId:"FRESH_MEDIA_QID_999",operationName:"UserMedia"},'
  'b={operationName:"Likes",queryId:"FRESH_LIKES_QID_888"},'
  'c={queryId:"FRESH_UNFAV_QID_777",operationName:"UnfavoriteTweet"}'
)


def _make_user_payload(uid: str = "42", screen_name: str = "alice", display_name: str = "Alice") -> dict:
  return {
    "data": {
      "user": {
        "result": {
          "__typename": "User",
          "rest_id": uid,
          "legacy": {"screen_name": screen_name, "name": display_name, "followers_count": 100, "friends_count": 10},
        }
      }
    }
  }


def _make_tweet_payload(*, tweet_id: str, screen_name: str = "alice", has_image: bool = True, has_video: bool = False,
  bottom_cursor: str | None = None, terminated: bool = False) -> dict:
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
          "variants": [{"content_type": "video/mp4", "bitrate": 2176000, "url": f"https://video.twimg.com/vid_{tweet_id}.mp4"}],
        },
      }
    )
  entries: list[dict] = [
    {
      "entryId": f"tweet-{tweet_id}",
      "content": {
        "itemContent": {
          "tweet_results": {
            "result": {
              "__typename": "Tweet",
              "rest_id": tweet_id,
              "core": {
                "user_results": {
                  "result": {
                    "rest_id": "42",
                    "legacy": {"screen_name": screen_name, "name": screen_name.title()},
                  }
                }
              },
              "legacy": {
                "id_str": tweet_id,
                "full_text": f"Post {tweet_id}",
                "created_at": "Wed Oct 10 20:19:24 +0000 2024",
                "extended_entities": {"media": medias},
              },
            }
          }
        }
      },
    }
  ]
  if bottom_cursor:
    entries.append({"entryId": f"cursor-bottom-{tweet_id}", "content": {"cursorType": "Bottom", "value": bottom_cursor}})
  instructions: list[dict] = [{"type": "TimelineAddEntries", "entries": entries}]
  if terminated:
    instructions.append({"type": "TimelineTerminateTimeline", "direction": "Bottom"})
  return {"data": {"user": {"result": {"timeline_v2": {"timeline": {"instructions": instructions}}}}}}


def _serve_handshake(req: httpx.Request) -> httpx.Response | None:
  url_str = str(req.url)
  if req.url.host == "x.com" and req.url.path in ("", "/", "/home"):
    return httpx.Response(200, text=_X_WEB_HOME_HTML, headers={"content-type": "text/html"})
  if url_str.endswith("entry-client-parity1.js"):
    return httpx.Response(200, text=_X_WEB_ENTRY_JS, headers={"content-type": "application/javascript"})
  if url_str.endswith("chunk-tx-parity1.js"):
    return httpx.Response(200, text=_X_WEB_TX_CHUNK_JS, headers={"content-type": "application/javascript"})
  if url_str.endswith("signer-parity1.js"):
    return httpx.Response(200, text=_X_WEB_SIGNER_JS, headers={"content-type": "application/javascript"})
  if url_str.endswith("main.parity1.js"):
    return httpx.Response(200, text=_MAIN_JS_WITH_FRESH_QIDS, headers={"content-type": "application/javascript"})
  return None


class TestTwiforkClientProtocolFixes(unittest.TestCase):
  def setUp(self) -> None:
    clear_x_web_indices_cache()

  def test_http_404_refreshes_graphql_query_id_after_transaction_refresh(self):
    seen_qids: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
      hs = _serve_handshake(req)
      if hs is not None:
        return hs
      if req.url.path.endswith("/UserMedia"):
        qid = req.url.path.split("/")[-2]
        seen_qids.append(qid)
        if qid == "FRESH_MEDIA_QID_999":
          return httpx.Response(200, json=_make_tweet_payload(tweet_id="501", terminated=True))
        return httpx.Response(404)
      return httpx.Response(404)

    async def _run():
      async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = TwiforkClient("auth_token=A1; ct0=C1", http_client=hc)
        payload, _ = await client.get_user_media_page("42")
        self.assertIn("data", payload)
        self.assertEqual(seen_qids[-1], "FRESH_MEDIA_QID_999")
        # 第二次请求应直接命中已刷新的 queryId，不再 404
        before = len(seen_qids)
        await client.get_user_media_page("42")
        self.assertEqual(seen_qids[before:], ["FRESH_MEDIA_QID_999"])

    asyncio.run(_run())

  def test_user_lookup_graphql_code_88_raises_too_many_requests_and_records_quota(self):
    reset_ts = str(int(time.time()) + 120)

    def handler(req: httpx.Request) -> httpx.Response:
      hs = _serve_handshake(req)
      if hs is not None:
        return hs
      if req.url.path.endswith("/UserByScreenName") or req.url.path.endswith("/UserByRestId"):
        return httpx.Response(
          200,
          json={"errors": [{"code": 88, "message": "Rate limit exceeded"}]},
          headers={"x-rate-limit-limit": "95", "x-rate-limit-remaining": "3", "x-rate-limit-reset": reset_ts},
        )
      return httpx.Response(404)

    async def _run():
      async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = TwiforkClient("auth_token=A1; ct0=C1", http_client=hc)
        with self.assertRaises(TooManyRequests) as ctx1:
          await client.get_user_by_screen_name("alice")
        self.assertEqual(ctx1.exception.rate_limit_reset, int(reset_ts))
        self.assertEqual(client.quota_tracker.buckets["UserByScreenName"]["remaining"], 0.0)

        with self.assertRaises(TooManyRequests) as ctx2:
          await client.get_user_by_rest_id("42")
        self.assertEqual(ctx2.exception.rate_limit_reset, int(reset_ts))
        self.assertEqual(client.quota_tracker.buckets["UserByRestId"]["remaining"], 0.0)

    asyncio.run(_run())

  def test_429_throttles_user_state_probe_and_keeps_quota_buckets_isolated(self):
    user_state_calls = 0
    reset_ts = str(int(time.time()) + 180)

    def handler(req: httpx.Request) -> httpx.Response:
      nonlocal user_state_calls
      hs = _serve_handshake(req)
      if hs is not None:
        return hs
      if req.url.path.endswith("/UserMedia"):
        return httpx.Response(
          429,
          headers={"x-rate-limit-limit": "50", "x-rate-limit-remaining": "0", "x-rate-limit-reset": reset_ts},
        )
      if "user_state.json" in str(req.url):
        user_state_calls += 1
        return httpx.Response(200, json={"user_state": "normal"})
      return httpx.Response(404)

    async def _run():
      async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = TwiforkClient("auth_token=A1; ct0=C1", http_client=hc)
        with self.assertRaises(TooManyRequests):
          await client.get_user_media_page("42")
        with self.assertRaises(TooManyRequests):
          await client.get_user_media_page("42")
        self.assertLessEqual(user_state_calls, 1)
        self.assertNotIn("graphql", client.quota_tracker.buckets)

    asyncio.run(_run())

  def test_transaction_handshake_retries_transient_502_and_429(self):
    home_attempts = 0

    def handler(req: httpx.Request) -> httpx.Response:
      nonlocal home_attempts
      if req.url.host == "x.com" and req.url.path in ("", "/"):
        home_attempts += 1
        if home_attempts == 1:
          return httpx.Response(502, text="bad gateway")
        if home_attempts == 2:
          return httpx.Response(429, headers={"x-rate-limit-reset": str(int(time.time()) + 1)})
      hs = _serve_handshake(req)
      if hs is not None:
        return hs
      if req.url.path.endswith("/UserByScreenName"):
        return httpx.Response(200, json=_make_user_payload())
      return httpx.Response(404)

    async def _run():
      async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = TwiforkClient("auth_token=A1; ct0=C1", http_client=hc)
        with patch("twifork.client.asyncio.sleep", new=AsyncMock()):
          user = await client.get_user_by_screen_name("alice")
        self.assertEqual(user["rest_id"], "42")
        self.assertEqual(home_attempts, 3)

    asyncio.run(_run())

  def test_rotated_ct0_persists_once_via_cookie_persister(self):
    persisted: list[tuple[dict[str, str], str, str]] = []
    call_idx = 0

    def handler(req: httpx.Request) -> httpx.Response:
      nonlocal call_idx
      hs = _serve_handshake(req)
      if hs is not None:
        return hs
      if req.url.path.endswith("/UserMedia"):
        call_idx += 1
        headers = {}
        if call_idx == 1:
          headers["set-cookie"] = "ct0=ROTATED_CT0_XYZ; Domain=.x.com; Path=/"
        return httpx.Response(200, json=_make_tweet_payload(tweet_id=str(600 + call_idx), terminated=True), headers=headers)
      return httpx.Response(404)

    async def _run():
      async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = TwiforkClient(
          "auth_token=A1; ct0=C1; twid=u%3D42",
          http_client=hc,
          cookie_persister=lambda cks, uid, acct: persisted.append((dict(cks), uid, acct)),
        )
        await client.get_user_media_page("42")
        await client.get_user_media_page("42")
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0][0].get("ct0"), "ROTATED_CT0_XYZ")
        self.assertEqual(persisted[0][1], "42")

    asyncio.run(_run())

  def test_impersonate_selects_matching_user_agent(self):
    async def _run():
      async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200))) as hc:
        c136 = TwiforkClient("auth_token=A1; ct0=C1", impersonate="chrome136", http_client=hc)
        c124 = TwiforkClient("auth_token=A1; ct0=C1", impersonate="chrome124", http_client=hc)
        ce101 = TwiforkClient("auth_token=A1; ct0=C1", impersonate="edge101", http_client=hc)
        self.assertIn("Chrome/136.", c136._user_agent)
        self.assertIn("Chrome/124.", c124._user_agent)
        self.assertIn("Edg/101.", ce101._user_agent)

    asyncio.run(_run())

  def test_twifork_client_graphql_mutation_with_tx_id_and_qid_refresh(self):
    seen: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
      hs = _serve_handshake(req)
      if hs is not None:
        return hs
      if req.url.path.endswith("/UnfavoriteTweet"):
        qid = req.url.path.split("/")[-2]
        seen.append((qid, req.headers.get("x-client-transaction-id", "")))
        if qid != "FRESH_UNFAV_QID_777":
          return httpx.Response(404)
        return httpx.Response(200, json={"data": {"unfavorite_tweet": "Done"}})
      return httpx.Response(404)

    async def _run():
      async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = TwiforkClient("auth_token=A1; ct0=C1", http_client=hc)
        data, resp = await client.graphql_mutation(
          "UnfavoriteTweet",
          {"tweet_id": "1888888888888888888"},
          default_query_id="STALE_UNFAV_QID",
          referer="https://x.com/i/web/status/1888888888888888888",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(data["data"]["unfavorite_tweet"], "Done")
        self.assertEqual(seen[-1][0], "FRESH_UNFAV_QID_777")
        self.assertTrue(all(tx for _, tx in seen))

    asyncio.run(_run())

  def test_unfavorite_twitter_work_routes_through_twifork_when_no_injected_client(self):
    async def _run():
      fake_api = AsyncMock()
      fake_api.__aenter__.return_value = fake_api
      fake_api.__aexit__.return_value = None
      fake_api._gql_query_ids = {"UnfavoriteTweet": "FRESH_UNFAV_QID_777"}
      fake_api.graphql_mutation = AsyncMock(return_value=({"data": {"unfavorite_tweet": "Done"}}, httpx.Response(200)))
      with patch("twifork.client.TwiforkClient", return_value=fake_api) as cls_mock:
        res = await tw_hooks.unfavorite_twitter_work(
          "1888888888888888888",
          cookie_str="auth_token=A1; ct0=C1",
          actions=["like"],
          impersonate="chrome124",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["results"]["like"], "removed")
        self.assertEqual(cls_mock.call_args.kwargs.get("impersonate"), "chrome124")
        fake_api.graphql_mutation.assert_awaited_once()

    asyncio.run(_run())


def _make_text_only_payload(*, tweet_id: str, bottom_cursor: str | None = None) -> dict:
  entries: list[dict] = [
    {
      "entryId": f"tweet-{tweet_id}",
      "content": {
        "itemContent": {
          "tweet_results": {
            "result": {
              "__typename": "Tweet",
              "rest_id": tweet_id,
              "core": {"user_results": {"result": {"rest_id": "42", "legacy": {"screen_name": "alice", "name": "Alice"}}}},
              "legacy": {"id_str": tweet_id, "full_text": f"Text only {tweet_id}", "created_at": "Wed Oct 10 20:19:24 +0000 2024"},
            }
          }
        }
      },
    }
  ]
  if bottom_cursor:
    entries.append({"entryId": f"cursor-bottom-{tweet_id}", "content": {"cursorType": "Bottom", "value": bottom_cursor}})
  return {"data": {"user": {"result": {"timeline_v2": {"timeline": {"instructions": [{"type": "TimelineAddEntries", "entries": entries}]}}}}}}


def _make_empty_payload(*, bottom_cursor: str | None = None) -> dict:
  entries: list[dict] = []
  if bottom_cursor:
    entries.append({"entryId": f"cursor-bottom-{bottom_cursor}", "content": {"cursorType": "Bottom", "value": bottom_cursor}})
  return {"data": {"user": {"result": {"timeline_v2": {"timeline": {"instructions": [{"type": "TimelineAddEntries", "entries": entries}]}}}}}}


def _make_multi_tweet_payload(specs: list[tuple[str, bool, bool]], *, bottom_cursor: str | None = None,
  terminated: bool = False) -> dict:
  entries: list[dict] = []
  for tid, has_img, has_vid in specs:
    single = _make_tweet_payload(tweet_id=tid, has_image=has_img, has_video=has_vid)
    entries.append(single["data"]["user"]["result"]["timeline_v2"]["timeline"]["instructions"][0]["entries"][0])
  if bottom_cursor:
    entries.append({"entryId": f"cursor-bottom-{bottom_cursor}", "content": {"cursorType": "Bottom", "value": bottom_cursor}})
  instructions: list[dict] = [{"type": "TimelineAddEntries", "entries": entries}]
  if terminated:
    instructions.append({"type": "TimelineTerminateTimeline", "direction": "Bottom"})
  return {"data": {"user": {"result": {"timeline_v2": {"timeline": {"instructions": instructions}}}}}}


class TestTwiforkCrawlRunnerParityAndAnti429(unittest.TestCase):
  def setUp(self) -> None:
    clear_x_web_indices_cache()

  def test_profile_lookup_429_and_code_88_waits_and_retries_instead_of_dropping_artist(self):
    user_calls = 0
    sleeps: list[float] = []
    reset_ts = str(int(time.time()) + 25)

    def handler(req: httpx.Request) -> httpx.Response:
      nonlocal user_calls
      hs = _serve_handshake(req)
      if hs is not None:
        return hs
      if "user_state.json" in str(req.url):
        return httpx.Response(200, json={"user_state": "normal"})
      if req.url.path.endswith("/UserByScreenName"):
        user_calls += 1
        if user_calls == 1:
          return httpx.Response(429, headers={"x-rate-limit-remaining": "0", "x-rate-limit-reset": reset_ts})
        if user_calls == 2:
          return httpx.Response(
            200,
            json={"errors": [{"code": 88, "message": "Rate limit exceeded"}]},
            headers={"x-rate-limit-remaining": "2", "x-rate-limit-reset": reset_ts},
          )
        return httpx.Response(200, json=_make_user_payload("42", "alice", "Alice"))
      if req.url.path.endswith("/UserMedia"):
        return httpx.Response(200, json=_make_tweet_payload(tweet_id="701", terminated=True))
      return httpx.Response(404)

    async def _fake_sleep(sec: float, stop_event=None) -> bool:
      sleeps.append(float(sec))
      return False

    async def _run():
      with tempfile.TemporaryDirectory() as tmp:
        orig_cfg = tw_config.as_dict()
        try:
          tw_config.crawl_mode = "api"
          tw_config.library_path = tmp
          tw_config.load_json_method = tw_config.TRAVERSE
          tw_config.scroll_delay = 0.0
          tw_config.tab_switch_delay = 0.0
          tw_config.artist_rest_every = 0
          tw_config.human_rest_every_pages = 0

          async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
            api = TwiforkClient("auth_token=A1; ct0=C1", http_client=hc)
            sp = tw_spider.MediasSpider("alice", api_client=api)
            with (
              patch("twifork.crawl_runner._sleep_interruptible", side_effect=_fake_sleep),
              patch("twifork.crawl_runner.process_likes_batch", new=AsyncMock(return_value=(1, 1, 0))),
            ):
              await run_twifork_crawl(sp, lambda t, p: None, config_mod=tw_config)
            self.assertEqual(user_calls, 3)
            self.assertEqual(sp.stats["tweets"], 1)
            self.assertEqual(len(sleeps), 2)
            self.assertTrue(all(s >= 5.0 for s in sleeps))
        finally:
          tw_config._apply_to_module(orig_cfg)

    asyncio.run(_run())

  def test_likes_text_only_pages_do_not_prematurely_stop_and_empty_no_cursor_stops_fast(self):
    async def _run():
      with tempfile.TemporaryDirectory() as tmp:
        orig_cfg = tw_config.as_dict()
        try:
          tw_config.crawl_mode = "api"
          tw_config.library_path = tmp
          tw_config.load_json_method = tw_config.TRAVERSE
          tw_config.scroll_delay = 0.0
          tw_config.tab_switch_delay = 0.0
          tw_config.artist_rest_every = 0
          tw_config.human_rest_every_pages = 0

          page_idx = 0

          async def _likes_pages(uid, cursor=None, count=20):
            nonlocal page_idx
            page_idx += 1
            if page_idx <= 6:
              return _make_text_only_payload(tweet_id=str(800 + page_idx), bottom_cursor=f"cur{page_idx}"), {}
            return _make_tweet_payload(tweet_id="899", has_image=True, terminated=True), {}

          fake_api = AsyncMock()
          fake_api._auth_fatal = None
          fake_api.stop_event = asyncio.Event()
          fake_api.quota_tracker.buckets = {}
          fake_api.quota_tracker.record_rate_limit = lambda *a, **kw: None
          fake_api.quota_tracker.compute_page_pace = lambda h, b, max_rl_wait=900.0: (1.0, 0.0, "")
          fake_api.switch_pacer.wait_before_next_artist = AsyncMock(return_value=0.0)
          fake_api.switch_pacer.mark_artist_finished = lambda: None
          fake_api.get_user_by_screen_name = AsyncMock(return_value=_make_user_payload("99", "me_user", "Me")["data"]["user"]["result"])
          fake_api.get_user_likes_page = AsyncMock(side_effect=_likes_pages)

          sp = tw_spider.LikesSpider("me_user", api_client=fake_api, self_uid="99")
          with patch("twifork.crawl_runner.process_likes_batch", new=AsyncMock(return_value=(1, 1, 0))):
            await run_twifork_crawl(sp, lambda t, p: None, config_mod=tw_config)
          self.assertEqual(page_idx, 7)
          self.assertEqual(sp.stats["tweets"], 1)

          # 空时间线页且无游标应立即停止（1 次请求），而非误继续
          fake_api.get_user_likes_page = AsyncMock(return_value=(_make_empty_payload(bottom_cursor=None), {}))
          sp2 = tw_spider.LikesSpider("me_user", api_client=fake_api, self_uid="99")
          await run_twifork_crawl(sp2, lambda t, p: None, config_mod=tw_config)
          self.assertEqual(fake_api.get_user_likes_page.call_count, 1)
        finally:
          tw_config._apply_to_module(orig_cfg)

    asyncio.run(_run())

  def test_per_run_tweet_dedup_and_media_filter_accurate_tweet_stats(self):
    async def _run():
      with tempfile.TemporaryDirectory() as tmp:
        orig_cfg = tw_config.as_dict()
        try:
          tw_config.crawl_mode = "api"
          tw_config.library_path = tmp
          tw_config.load_json_method = tw_config.TRAVERSE
          tw_config.scroll_delay = 0.0
          tw_config.tab_switch_delay = 0.0
          tw_config.artist_rest_every = 0
          tw_config.human_rest_every_pages = 0

          pages = [
            _make_multi_tweet_payload([("901", True, False), ("902", False, True)], bottom_cursor="c2"),
            _make_multi_tweet_payload([("901", True, False), ("903", True, False)], terminated=True),
          ]
          idx = 0

          async def _media_pages(uid, cursor=None, count=20):
            nonlocal idx
            p = pages[idx]
            idx += 1
            return p, {}

          fake_api = AsyncMock()
          fake_api._auth_fatal = None
          fake_api.stop_event = asyncio.Event()
          fake_api.quota_tracker.buckets = {}
          fake_api.quota_tracker.record_rate_limit = lambda *a, **kw: None
          fake_api.quota_tracker.compute_page_pace = lambda h, b, max_rl_wait=900.0: (1.0, 0.0, "")
          fake_api.switch_pacer.wait_before_next_artist = AsyncMock(return_value=0.0)
          fake_api.switch_pacer.mark_artist_finished = lambda: None
          fake_api.get_user_by_screen_name = AsyncMock(return_value=_make_user_payload()["data"]["user"]["result"])
          fake_api.get_user_media_page = AsyncMock(side_effect=_media_pages)

          seen_work_ids: list[str] = []

          async def _capture_batch(spider_obj, likes, emit_fn):
            for lk in likes:
              seen_work_ids.append(lk.entryId)
            return len(likes), len(likes), 0

          sp = tw_spider.MediasSpider("alice", media_filter="image", api_client=fake_api)
          with patch("twifork.crawl_runner.process_likes_batch", side_effect=_capture_batch):
            await run_twifork_crawl(sp, lambda t, p: None, config_mod=tw_config)

          self.assertEqual(seen_work_ids, ["901", "903"])
          self.assertEqual(sp.stats["tweets"], 2)
        finally:
          tw_config._apply_to_module(orig_cfg)

    asyncio.run(_run())

  def test_soft_rate_limit_code_88_uses_reset_header_and_escalating_fallback_backoff(self):
    async def _run():
      with tempfile.TemporaryDirectory() as tmp:
        orig_cfg = tw_config.as_dict()
        try:
          tw_config.crawl_mode = "api"
          tw_config.library_path = tmp
          tw_config.load_json_method = tw_config.TRAVERSE
          tw_config.scroll_delay = 0.0
          tw_config.tab_switch_delay = 0.0
          tw_config.artist_rest_every = 0
          tw_config.human_rest_every_pages = 0

          # 场景 A：code 88 携带未来 reset 头（即使 remaining 仍非 0），应精确按窗口等待而非死等 60s
          sleeps_a: list[float] = []
          future_reset = str(int(time.time()) + 180)
          seq_a = [
            ({"errors": [{"code": 88, "message": "Rate limit exceeded"}]}, {"x-rate-limit-remaining": "4", "x-rate-limit-reset": future_reset}),
            (_make_tweet_payload(tweet_id="910", terminated=True), {}),
          ]
          idx_a = 0

          async def _pages_a(uid, cursor=None, count=20):
            nonlocal idx_a
            res = seq_a[idx_a]
            idx_a += 1
            return res

          fake_api = AsyncMock()
          fake_api._auth_fatal = None
          fake_api.stop_event = asyncio.Event()
          fake_api.quota_tracker.buckets = {}
          fake_api.quota_tracker.record_rate_limit = lambda *a, **kw: None
          fake_api.quota_tracker.compute_page_pace = lambda h, b, max_rl_wait=900.0: (1.0, 0.0, "")
          fake_api.switch_pacer.wait_before_next_artist = AsyncMock(return_value=0.0)
          fake_api.switch_pacer.mark_artist_finished = lambda: None
          fake_api.get_user_by_screen_name = AsyncMock(return_value=_make_user_payload()["data"]["user"]["result"])
          fake_api.get_user_media_page = AsyncMock(side_effect=_pages_a)

          async def _rec_sleep_a(sec: float, stop_event=None) -> bool:
            sleeps_a.append(float(sec))
            return False

          sp_a = tw_spider.MediasSpider("alice", api_client=fake_api)
          with (
            patch("twifork.crawl_runner._sleep_interruptible", side_effect=_rec_sleep_a),
            patch("twifork.crawl_runner.process_likes_batch", new=AsyncMock(return_value=(1, 1, 0))),
          ):
            await run_twifork_crawl(sp_a, lambda t, p: None, config_mod=tw_config)
          self.assertEqual(len(sleeps_a), 1)
          self.assertGreater(sleeps_a[0], 150.0)

          # 场景 B：code 88 无 reset 头，连续 2 次触发应递增退避（第 2 次明显大于第 1 次）
          sleeps_b: list[float] = []
          seq_b = [
            ({"errors": [{"code": 88, "message": "Rate limit exceeded"}]}, {}),
            ({"errors": [{"code": 88, "message": "Rate limit exceeded"}]}, {}),
            (_make_tweet_payload(tweet_id="911", terminated=True), {}),
          ]
          idx_b = 0

          async def _pages_b(uid, cursor=None, count=20):
            nonlocal idx_b
            res = seq_b[idx_b]
            idx_b += 1
            return res

          fake_api.get_user_media_page = AsyncMock(side_effect=_pages_b)

          async def _rec_sleep_b(sec: float, stop_event=None) -> bool:
            sleeps_b.append(float(sec))
            return False

          sp_b = tw_spider.MediasSpider("alice", api_client=fake_api)
          with (
            patch("twifork.crawl_runner._sleep_interruptible", side_effect=_rec_sleep_b),
            patch("twifork.crawl_runner.process_likes_batch", new=AsyncMock(return_value=(1, 1, 0))),
          ):
            await run_twifork_crawl(sp_b, lambda t, p: None, config_mod=tw_config)
          self.assertEqual(len(sleeps_b), 2)
          self.assertGreater(sleeps_b[1], sleeps_b[0] * 1.5)
        finally:
          tw_config._apply_to_module(orig_cfg)

    asyncio.run(_run())

  def test_periodic_human_rest_triggers_during_long_timeline(self):
    async def _run():
      with tempfile.TemporaryDirectory() as tmp:
        orig_cfg = tw_config.as_dict()
        try:
          tw_config.crawl_mode = "api"
          tw_config.library_path = tmp
          tw_config.load_json_method = tw_config.TRAVERSE
          tw_config.scroll_delay = 1.0
          tw_config.tab_switch_delay = 0.0
          tw_config.artist_rest_every = 0
          tw_config.human_rest_every_pages = 4
          tw_config.human_rest_min = 6.0
          tw_config.human_rest_max = 6.0

          sleeps: list[float] = []
          page_n = 0

          async def _pages(uid, cursor=None, count=20):
            nonlocal page_n
            page_n += 1
            return _make_tweet_payload(
              tweet_id=str(920 + page_n),
              bottom_cursor=None if page_n >= 8 else f"cur{page_n}",
              terminated=(page_n >= 8),
            ), {}

          fake_api = AsyncMock()
          fake_api._auth_fatal = None
          fake_api.stop_event = asyncio.Event()
          fake_api.quota_tracker.buckets = {}
          fake_api.quota_tracker.record_rate_limit = lambda *a, **kw: None
          fake_api.quota_tracker.compute_page_pace = lambda h, b, max_rl_wait=900.0: (1.0, 0.0, "")
          fake_api.switch_pacer.wait_before_next_artist = AsyncMock(return_value=0.0)
          fake_api.switch_pacer.mark_artist_finished = lambda: None
          fake_api.get_user_by_screen_name = AsyncMock(return_value=_make_user_payload()["data"]["user"]["result"])
          fake_api.get_user_media_page = AsyncMock(side_effect=_pages)

          async def _rec_sleep(sec: float, stop_event=None) -> bool:
            sleeps.append(float(sec))
            return False

          sp = tw_spider.MediasSpider("alice", api_client=fake_api)
          with (
            patch("twifork.crawl_runner._sleep_interruptible", side_effect=_rec_sleep),
            patch("twifork.crawl_runner.process_likes_batch", new=AsyncMock(return_value=(1, 1, 0))),
          ):
            await run_twifork_crawl(sp, lambda t, p: None, config_mod=tw_config)

          self.assertEqual(page_n, 8)
          self.assertTrue(any(abs(s - 6.0) < 0.01 for s in sleeps), f"expected 6.0s human rest in {sleeps}")
        finally:
          tw_config._apply_to_module(orig_cfg)

    asyncio.run(_run())

  def test_transient_5xx_timeout_and_malformed_timeline_retry_and_recover(self):
    async def _run():
      with tempfile.TemporaryDirectory() as tmp:
        orig_cfg = tw_config.as_dict()
        try:
          tw_config.crawl_mode = "api"
          tw_config.library_path = tmp
          tw_config.load_json_method = tw_config.TRAVERSE
          tw_config.scroll_delay = 0.0
          tw_config.tab_switch_delay = 0.0
          tw_config.artist_rest_every = 0
          tw_config.human_rest_every_pages = 0

          attempts = 0
          sleeps: list[float] = []

          async def _flaky_pages(uid, cursor=None, count=20):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
              raise ServerError("status: 502, message: bad gateway")
            if attempts == 2:
              raise httpx.ReadTimeout("timed out")
            if attempts == 3:
              return {"errors": [{"code": 131, "message": "Internal error"}]}, {}
            return _make_tweet_payload(tweet_id="940", terminated=True), {}

          fake_api = AsyncMock()
          fake_api._auth_fatal = None
          fake_api.stop_event = asyncio.Event()
          fake_api.quota_tracker.buckets = {}
          fake_api.quota_tracker.record_rate_limit = lambda *a, **kw: None
          fake_api.quota_tracker.compute_page_pace = lambda h, b, max_rl_wait=900.0: (1.0, 0.0, "")
          fake_api.switch_pacer.wait_before_next_artist = AsyncMock(return_value=0.0)
          fake_api.switch_pacer.mark_artist_finished = lambda: None
          fake_api.get_user_by_screen_name = AsyncMock(return_value=_make_user_payload()["data"]["user"]["result"])
          fake_api.get_user_media_page = AsyncMock(side_effect=_flaky_pages)

          async def _rec_sleep(sec: float, stop_event=None) -> bool:
            sleeps.append(float(sec))
            return False

          sp = tw_spider.MediasSpider("alice", api_client=fake_api)
          with (
            patch("twifork.crawl_runner._sleep_interruptible", side_effect=_rec_sleep),
            patch("twifork.crawl_runner.process_likes_batch", new=AsyncMock(return_value=(1, 1, 0))),
          ):
            await run_twifork_crawl(sp, lambda t, p: None, config_mod=tw_config)

          self.assertEqual(attempts, 4)
          self.assertEqual(sp.stats["tweets"], 1)
          self.assertEqual(len(sleeps), 3)
        finally:
          tw_config._apply_to_module(orig_cfg)

    asyncio.run(_run())

  def test_plain_403_emits_auth_error_and_fatal_auth_short_circuits_remaining_targets(self):
    async def _run():
      with tempfile.TemporaryDirectory() as tmp:
        orig_cfg = tw_config.as_dict()
        try:
          tw_config.crawl_mode = "api"
          tw_config.library_path = tmp
          tw_config.load_json_method = tw_config.TRAVERSE
          tw_config.scroll_delay = 0.0
          tw_config.tab_switch_delay = 0.0
          tw_config.artist_rest_every = 0
          tw_config.human_rest_every_pages = 0

          # 场景 A：非挑战型 403 发出 auth_error 并安全退出
          events_a: list[tuple[str, dict]] = []
          fake_api_a = AsyncMock()
          fake_api_a._auth_fatal = None
          fake_api_a.stop_event = asyncio.Event()
          fake_api_a.switch_pacer.wait_before_next_artist = AsyncMock(return_value=0.0)
          fake_api_a.switch_pacer.mark_artist_finished = lambda: None
          fake_api_a.get_user_by_screen_name = AsyncMock(side_effect=Forbidden("status: 403, message: forbidden"))

          sp_a = tw_spider.MediasSpider("alice", api_client=fake_api_a)
          await run_twifork_crawl(sp_a, lambda t, p: events_a.append((t, p)), config_mod=tw_config)
          auth_ev_a = [p for t, p in events_a if t == "auth_error"]
          self.assertEqual(len(auth_ev_a), 1)
          self.assertEqual(auth_ev_a[0].get("reason"), "http_403")

          # 场景 B：前一个目标遇到致命认证失败后，后续画师直接短路，不再发车等待或请求接口
          events_b: list[tuple[str, dict]] = []
          fake_api_b = AsyncMock()
          fake_api_b._auth_fatal = None
          fake_api_b.stop_event = asyncio.Event()
          fake_api_b.switch_pacer.wait_before_next_artist = AsyncMock(return_value=0.0)
          fake_api_b.switch_pacer.mark_artist_finished = lambda: None
          fake_api_b.get_user_by_screen_name = AsyncMock(side_effect=Unauthorized("HTTP 401"))

          sp1 = tw_spider.MediasSpider("alice", api_client=fake_api_b)
          with self.assertRaises(Unauthorized):
            await run_twifork_crawl(sp1, lambda t, p: events_b.append((t, p)), config_mod=tw_config)
          self.assertIsInstance(fake_api_b._auth_fatal, Unauthorized)
          self.assertEqual(fake_api_b.switch_pacer.wait_before_next_artist.call_count, 1)

          sp2 = tw_spider.MediasSpider("bob", api_client=fake_api_b)
          await run_twifork_crawl(sp2, lambda t, p: events_b.append((t, p)), config_mod=tw_config)
          self.assertEqual(fake_api_b.switch_pacer.wait_before_next_artist.call_count, 1)
          self.assertEqual(fake_api_b.get_user_by_screen_name.call_count, 1)
          self.assertEqual(len([p for t, p in events_b if t == "auth_error"]), 1)
        finally:
          tw_config._apply_to_module(orig_cfg)

    asyncio.run(_run())

  def test_multi_target_adaptive_switch_pacing_and_api_self_account_resolution(self):
    async def _run():
      with tempfile.TemporaryDirectory() as tmp:
        orig_cfg = tw_config.as_dict()
        try:
          tw_config.crawl_mode = "api"
          tw_config.library_path = tmp
          tw_config.load_json_method = tw_config.TRAVERSE
          tw_config.scroll_delay = 0.0
          tw_config.tab_switch_delay = 10.0
          tw_config.artist_rest_every = 0
          tw_config.human_rest_every_pages = 0

          reset_ts = str(int(time.time()) + 300)

          def handler(req: httpx.Request) -> httpx.Response:
            hs = _serve_handshake(req)
            if hs is not None:
              return hs
            if req.url.path.endswith("/UserByScreenName"):
              return httpx.Response(200, json=_make_user_payload("42", "alice", "Alice"))
            if req.url.path.endswith("/UserMedia"):
              return httpx.Response(
                200,
                json=_make_tweet_payload(tweet_id="950", terminated=True),
                headers={"x-rate-limit-limit": "50", "x-rate-limit-remaining": "2", "x-rate-limit-reset": reset_ts},
              )
            return httpx.Response(404)

          pacer_sleeps: list[float] = []

          async def _fake_pacer_sleep(sec: float) -> None:
            pacer_sleeps.append(float(sec))

          async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
            api = TwiforkClient("auth_token=A1; ct0=C1", http_client=hc)
            orig_wait = api.switch_pacer.wait_before_next_artist

            async def _wrapped_wait(**kwargs):
              kwargs["sleep_fn"] = _fake_pacer_sleep
              return await orig_wait(**kwargs)

            with (
              patch.object(api.switch_pacer, "wait_before_next_artist", side_effect=_wrapped_wait),
              patch("twifork.crawl_runner.process_likes_batch", new=AsyncMock(return_value=(1, 1, 0))),
            ):
              await run_twifork_crawl(tw_spider.MediasSpider("alice", api_client=api), lambda t, p: None, config_mod=tw_config)
              await run_twifork_crawl(tw_spider.MediasSpider("bob", api_client=api), lambda t, p: None, config_mod=tw_config)

          self.assertEqual(len(pacer_sleeps), 1)
          self.assertGreater(pacer_sleeps[0], 40.0)

          # plugin_runner 在接口模式下解析自身账号应走 api_client 而非裸 httpx verify_twitter_login
          tw_config.auth_account_name = ""
          tw_config.auth_uid = ""
          tw_config.auth_cookies = "auth_token=A1; ct0=C1"
          fake_api = AsyncMock()
          fake_api.resolve_self_account = AsyncMock(return_value=("777", "self_user"))
          with (
            patch.object(tw_runner, "verify_twitter_login", side_effect=AssertionError("should not call naked httpx")),
            patch.object(tw_config, "persist_account_name"),
          ):
            acct, uid = await tw_runner._resolve_self_identity({}, is_api_mode=True, api_client=fake_api)
          self.assertEqual((acct, uid), ("self_user", "777"))
        finally:
          tw_config._apply_to_module(orig_cfg)

    asyncio.run(_run())


if __name__ == "__main__":
  unittest.main()
