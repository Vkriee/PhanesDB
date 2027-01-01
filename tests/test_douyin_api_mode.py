"""抖音接口模式、安全通信与人机验证交接离线自动化测试套件。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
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
  api_client as dy_api,
  api_sign as dy_sign,
  config as dy_config,
  core_hooks as dy_hooks,
  library_index as dy_lib,
  online_actions as dy_online,
  parser as dy_parser,
  plugin_runner as dy_runner,
  spider as dy_spider,
)
from plugins.douyin.models import DouyinCollection

FAKE_SESSION = "s3cr3t_session_val_abc123456"
FAKE_UIFID = "uifid_s3cr3t_token_11223344"
FAKE_TTWID = "ttwid_s3cr3t_val_55667788"
FAKE_ODIN_TT = "s3cr3t_odin_tt_val_qwe456789"
FAKE_COOKIE = f"sessionid={FAKE_SESSION}; UIFID={FAKE_UIFID}; ttwid={FAKE_TTWID}; odin_tt={FAKE_ODIN_TT}"
FAKE_COOKIE_REFRESHED = (
  f"sessionid=refreshed_session_999888; UIFID={FAKE_UIFID}; ttwid={FAKE_TTWID}; odin_tt={FAKE_ODIN_TT}"
)


def _make_mock_client(handler) -> httpx.AsyncClient:
  return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class TestDouyinConfigAndHooks(unittest.TestCase):
  def test_legacy_abogus_module_removed(self) -> None:
    self.assertFalse(os.path.exists(os.path.join(PROJECT_ROOT, "plugins", "douyin", "abogus.py")))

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
    self.assertEqual([o["value"] for o in fields_by_key["crawler.crawl_mode"]["options"]], ["browser", "api"])
    self.assertTrue(fields_by_key["auth.cookies"]["mask_in_response"])

  def test_inspect_cookies_and_normalize_config(self) -> None:
    empty = dy_api.inspect_douyin_cookies("")
    self.assertFalse(empty["logged_in"])
    self.assertFalse(empty["has_session"])
    self.assertFalse(empty["has_uifid"])
    self.assertEqual(empty["cookie_count"], 0)

    logged = dy_api.inspect_douyin_cookies(FAKE_COOKIE)
    self.assertTrue(logged["logged_in"])
    self.assertTrue(logged["has_session"])
    self.assertTrue(logged["has_uifid"])
    self.assertEqual(logged["cookie_count"], 4)
    serialized = json.dumps(logged)
    for sec in (FAKE_SESSION, FAKE_UIFID, FAKE_TTWID, FAKE_ODIN_TT):
      self.assertNotIn(sec, serialized)

    merged = {
      "auth": {"cookies": FAKE_COOKIE, "cookie_updated_at": 1700000001},
      "crawler": {"crawl_mode": "invalid", "api_delay": 99.0},
      "targets": {"creators": ["MS4wLjABAAAA_test_creator_0001"]},
    }
    norm = dy_hooks.normalize_config(merged, {})
    self.assertEqual(norm["crawler"]["crawl_mode"], "browser")
    self.assertEqual(norm["crawler"]["api_delay"], 15.0)
    self.assertEqual(norm["auth"]["cookies"], FAKE_COOKIE)

  def test_persist_auth_state_preserves_cookies_and_reload(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      cfg_path = os.path.join(td, "config.json")
      with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(
          {"auth": {"cookies": FAKE_COOKIE, "cookie_updated_at": 12345, "account_status": "已登录"}, "crawler": {"crawl_mode": "api"}},
          f,
        )
      dy_config.persist_auth_state(uid="1001", account_name="Tester", config_path=cfg_path)
      with open(cfg_path, "r", encoding="utf-8") as f:
        saved = json.load(f)
      self.assertEqual(saved["auth"]["cookies"], FAKE_COOKIE)
      self.assertEqual(saved["auth"]["uid"], "1001")
      self.assertEqual(dy_config.reload_auth_cookies(cfg_path), FAKE_COOKIE)

  def test_inspect_crawl_readiness_browser_and_api(self) -> None:
    self.assertFalse(dy_hooks.inspect_crawl_readiness({"crawler": {"crawl_mode": "browser"}}, cdp_connected=False)["ready"])
    self.assertTrue(dy_hooks.inspect_crawl_readiness({"crawler": {"crawl_mode": "browser"}}, cdp_connected=True)["ready"])
    self.assertFalse(dy_hooks.inspect_crawl_readiness({"crawler": {"crawl_mode": "api"}, "auth": {"cookies": ""}})["ready"])
    a_ok = dy_hooks.inspect_crawl_readiness({"crawler": {"crawl_mode": "api"}, "auth": {"cookies": FAKE_COOKIE}})
    self.assertTrue(a_ok["ready"])
    self.assertEqual(a_ok["auth_kind"], "cookie")
    self.assertNotIn("缺少 UIFID", a_ok["reason"])

    a_no_uifid = dy_hooks.inspect_crawl_readiness(
      {"crawler": {"crawl_mode": "api"}, "auth": {"cookies": f"sessionid={FAKE_SESSION}"}}
    )
    self.assertTrue(a_no_uifid["ready"])
    self.assertIn("UIFID", a_no_uifid["reason"])
    self.assertIn("UIFID", dy_hooks.format_cookie_status(dy_hooks.inspect_cookies(f"sessionid={FAKE_SESSION}")))


class TestDouyinApiClientAndFaults(unittest.IsolatedAsyncioTestCase):
  def test_broken_profile_methods_removed(self) -> None:
    self.assertFalse(hasattr(dy_api.DouyinApiClient, "get_other_profile"))
    self.assertFalse(hasattr(dy_api.DouyinApiClient, "get_self_profile"))

  async def test_all_verified_endpoints_signed_with_websign_dtrait_csrf_and_mstoken(self) -> None:
    seen: list[tuple[str, str, str, dict[str, list[str]], dict[str, str]]] = []
    expected_uid_md5 = hashlib.md5(b"1001").hexdigest()

    def _handler(request: httpx.Request) -> httpx.Response:
      parsed = urlparse(str(request.url))
      qs = parse_qs(parsed.query, keep_blank_values=True)
      hdrs = {k.lower(): v for k, v in request.headers.items()}
      seen.append((request.method, parsed.netloc, parsed.path, qs, hdrs))

      if parsed.netloc == "mssdk.bytedance.com" and parsed.path == "/web/r/token":
        self.assertNotIn("cookie", hdrs)
        return httpx.Response(200, text="ok", headers={"x-ms-token": "REAL_DYNAMIC_MS_TOKEN_164CHARS"})

      if parsed.path == "/service/2/abtest_config/" and request.method == "HEAD":
        self.assertEqual(hdrs.get("x-secsdk-csrf-request"), "1")
        return httpx.Response(200, headers={"X-Ware-Csrf-Token": "0,CSRF_TOK_ABCD,0,0,CSRF_2"})

      if parsed.netloc == "creator.douyin.com" and parsed.path == "/web/api/media/user/info/":
        return httpx.Response(
          200,
          json={"user": {"sec_uid": "MS4wLjABAAAA_self_sec", "nickname": "SelfNick", "avatar_url": "https://img/a.jpg"}},
        )

      if parsed.path.rstrip("/") == "/aweme/v1/web/query/user":
        self.assertEqual(hdrs.get("user-agent"), dy_sign.DEFAULT_USER_AGENT)
        self.assertEqual(hdrs.get("uifid"), FAKE_UIFID)
        self.assertIn("a_bogus", qs)
        return httpx.Response(200, json={"id": "7388888888888888888", "user_uid": "1001"})

      # 所有主站受保护只读接口必须带 a_bogus + webid + uifid + msToken + timestamp + x-secsdk-web-signature
      self.assertEqual(hdrs.get("user-agent"), dy_sign.DEFAULT_USER_AGENT)
      self.assertEqual(hdrs.get("uifid"), FAKE_UIFID)
      self.assertIn("sec-ch-ua", hdrs)
      self.assertIn("a_bogus", qs)
      self.assertEqual(qs.get("webid"), ["7388888888888888888"])
      self.assertEqual(qs.get("uifid"), [FAKE_UIFID])
      self.assertEqual(qs.get("msToken"), ["REAL_DYNAMIC_MS_TOKEN_164CHARS"])

      if parsed.path == "/aweme/v1/web/aweme/post/":
        self.assertEqual(qs.get("version_code"), ["290100"])
        self.assertEqual(qs.get("whale_cut_token"), [""])
        self.assertIn("timestamp", qs)
        self.assertIn("x-secsdk-web-signature", qs)
        # verifyFp 在 a_bogus 之后
        raw_q = parsed.query
        self.assertLess(raw_q.index("a_bogus="), raw_q.index("verifyFp="))
        return httpx.Response(200, json={"status_code": 0, "aweme_list": [], "has_more": 0, "max_cursor": 0})

      if parsed.path == "/aweme/v1/web/collects/list/":
        self.assertIn("x-secsdk-web-signature", qs)
        cur = int(qs.get("cursor", ["0"])[0])
        if cur == 0:
          return httpx.Response(
            200,
            json={
              "status_code": 0,
              "has_more": True,
              "cursor": 20,
              "collects_list": [{"collects_id_str": "7401", "collects_name": "FavA", "total_number": 3}],
            },
          )
        return httpx.Response(
          200,
          json={
            "status_code": 0,
            "has_more": False,
            "cursor": 40,
            "collects_list": [{"collects_id_str": "7402", "collects_name": "FavB", "total_number": 1}],
          },
        )

      if parsed.path in ("/aweme/v1/web/collects/video/list/", "/aweme/v1/web/aweme/listcollection/"):
        self.assertIn("x-secsdk-web-signature", qs)
        return httpx.Response(200, json={"status_code": 0, "aweme_list": [], "has_more": 0, "cursor": 0})

      if parsed.path == "/aweme/v1/web/aweme/collect/":
        self.assertEqual(request.method, "POST")
        self.assertEqual(hdrs.get("x-secsdk-csrf-token"), "CSRF_TOK_ABCD")
        self.assertTrue(hdrs.get("x-tt-session-dtrait", "").startswith("d0_"))
        self.assertEqual(qs.get("uid"), [expected_uid_md5])
        return httpx.Response(200, json={"status_code": 0, "status_msg": ""})

      if parsed.path == "/aweme/v1/web/collects/video/move/":
        self.assertEqual(request.method, "POST")
        self.assertEqual(hdrs.get("x-secsdk-csrf-token"), "CSRF_TOK_ABCD")
        self.assertTrue(hdrs.get("x-tt-session-dtrait", "").startswith("d0_"))
        return httpx.Response(200, json={"status_code": 0, "status_msg": ""})

      return httpx.Response(404, json={"status_code": -1})

    async with _make_mock_client(_handler) as mc:
      client = dy_api.DouyinApiClient(FAKE_COOKIE, api_delay=0.0, http_client=mc)
      prof = await client.get_self_account()
      self.assertIsNotNone(prof)
      assert prof is not None
      self.assertEqual(prof.uid, "1001")
      self.assertEqual(prof.sec_uid, "MS4wLjABAAAA_self_sec")
      self.assertEqual(prof.nickname, "SelfNick")

      st, _, _ = await client.get_aweme_post_page("MS4wLjABAAAA_target", max_cursor=0, count=18)
      self.assertEqual(st, 200)

      cols = await client.fetch_all_collections()
      self.assertEqual([c.collects_id for c in cols], ["7401", "7402"])

      st, _, _ = await client.get_collects_video_list_page("7401", cursor=0, count=20)
      self.assertEqual(st, 200)

      st, _, _ = await client.get_listcollection_page(cursor=0, count=20)
      self.assertEqual(st, 200)

      ok, sc, _ = await client.uncollect_aweme("7500001", aweme_type=0, uid="1001")
      self.assertEqual((ok, sc), (True, 0))

      ok, sc, _ = await client.move_aweme_to_collect(
        "7500001", to_collects_id="7402", to_collects_name="FavB", from_collects_id="7401"
      )
      self.assertEqual((ok, sc), (True, 0))

    async with _make_mock_client(_handler) as mc:
      client = dy_api.DouyinApiClient(FAKE_COOKIE, api_delay=0.0, http_client=mc)
      await client.aclose()
    # 验证默认 curl_cffi 会话配置与回环直连绕过代理
    with patch("curl_cffi.requests.AsyncSession") as mock_curl:
      loopback_client = dy_api.DouyinApiClient(
        FAKE_COOKIE, proxy="http://127.0.0.1:7890", use_system_proxy=True, base_url="http://127.0.0.1:18080"
      )
      loopback_client._ensure_curl_session()
      _, kw = mock_curl.call_args
      self.assertFalse(kw["default_headers"])
      self.assertEqual(kw["http_version"], "v2")
      self.assertTrue(kw["discard_cookies"])
      self.assertFalse(kw["trust_env"])
      self.assertNotIn("proxy", kw)

    # mssdk / csrf 均只交换一次并缓存复用
    mssdk_hits = [x for x in seen if x[1] == "mssdk.bytedance.com"]
    csrf_hits = [x for x in seen if x[2] == "/service/2/abtest_config/"]
    self.assertEqual(len(mssdk_hits), 1)
    self.assertEqual(len(csrf_hits), 1)

  async def test_risk_headers_acrawler_and_transient_retry_and_429(self) -> None:
    # 1. bdturing 与 passport decision 响应头识别为验证异常并带 logid 且不泄密
    bdturing_val = base64.b64encode(json.dumps({"subtype": "slide"}).encode()).decode()
    for resp, expected_hint in (
      (httpx.Response(200, text="", headers={"X-Vc-Bdturing-Parameters": bdturing_val, "X-Tt-Logid": "LOG123"}), "bdturing"),
      (
        httpx.Response(
          200,
          text="",
          headers={"X-Tt-Verify-Passport-Decision": json.dumps({"event_params": {"verify_scene": "collect"}})},
        ),
        "passport",
      ),
      (httpx.Response(200, text="<html>__ac_nonce _$jsvmprt</html>"), "acrawler"),
    ):
      async with _make_mock_client(lambda req, r=resp: httpx.Response(200, json={"id": "73001", "user_uid": "1"}) if "query/user" in str(req.url) else r) as mc:
        client = dy_api.DouyinApiClient(FAKE_COOKIE, api_delay=0.0, http_client=mc)
        with self.assertRaises(dy_api.DouyinVerificationRequiredError) as ctx:
          await client.get_listcollection_page()
        self.assertIn(expected_hint, ctx.exception.reason)
        self.assertNotIn(FAKE_SESSION, str(ctx.exception))
        self.assertNotIn(FAKE_UIFID, str(ctx.exception))

    # 2. 瞬时网络抖动与 502 自动重试后成功
    attempts = 0

    def _flaky_handler(req: httpx.Request) -> httpx.Response:
      nonlocal attempts
      if "mssdk" in str(req.url):
        return httpx.Response(200, text="ok", headers={"x-ms-token": "TOK"})
      if "query/user" in str(req.url):
        return httpx.Response(200, json={"id": "73001", "user_uid": "1"})
      attempts += 1
      if attempts == 1:
        raise httpx.ConnectError("transient")
      if attempts == 2:
        return httpx.Response(502, text="bad gateway")
      return httpx.Response(200, json={"status_code": 0, "aweme_list": [], "has_more": 0, "cursor": 0})

    async with _make_mock_client(_flaky_handler) as mc:
      client = dy_api.DouyinApiClient(FAKE_COOKIE, api_delay=0.0, http_client=mc)
      st, body, _ = await client.get_listcollection_page()
      self.assertEqual(st, 200)
      self.assertIsNotNone(body)
      self.assertEqual(attempts, 3)

    # 3. 持续 429 重试后如实返回 status=429，便于批量动作熔断中止
    hits_429 = 0

    def _429_handler(req: httpx.Request) -> httpx.Response:
      nonlocal hits_429
      if "mssdk" in str(req.url):
        return httpx.Response(200, text="ok", headers={"x-ms-token": "TOK"})
      if "query/user" in str(req.url):
        return httpx.Response(200, json={"id": "73001", "user_uid": "1"})
      hits_429 += 1
      return httpx.Response(429, text="too many requests")

    async with _make_mock_client(_429_handler) as mc:
      client = dy_api.DouyinApiClient(FAKE_COOKIE, api_delay=0.0, http_client=mc)
      st, body, err = await client.get_listcollection_page()
      self.assertEqual(st, 429)
      self.assertIsNone(body)
      self.assertIn("429", err)
      self.assertEqual(hits_429, 3)

  async def test_verification_pause_resume_reload_and_nonblocking_rpc(self) -> None:
    calls = 0
    reloaded = 0
    events: list[tuple[str, dict]] = []
    resume_event = asyncio.Event()
    stop_event = asyncio.Event()

    def _handler(request: httpx.Request) -> httpx.Response:
      nonlocal calls
      if "mssdk" in str(request.url):
        return httpx.Response(200, text="ok", headers={"x-ms-token": "TOK_NEW"})
      if "query/user" in str(request.url):
        return httpx.Response(200, json={"id": "73001", "user_uid": "1001"})
      if "abtest_config" in str(request.url):
        return httpx.Response(200, headers={"X-Ware-Csrf-Token": "0,CSRF,0,0,0"})
      calls += 1
      if calls == 1:
        return httpx.Response(200, text="   ")
      if calls == 2:
        return httpx.Response(200, json={"status_code": 0, "verify_data": {"subtype": "slide"}})
      self.assertIn("refreshed_session_999888", request.headers.get("cookie", ""))
      return httpx.Response(200, json={"status_code": 0, "aweme_list": [], "has_more": 0, "cursor": 0})

    def _reload() -> str:
      nonlocal reloaded
      reloaded += 1
      return FAKE_COOKIE_REFRESHED

    async def _auto_resume() -> None:
      for target in (1, 2):
        while len(events) < target:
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
      st, _, _ = await client.get_listcollection_page()
      await resumer

    self.assertEqual(st, 200)
    self.assertEqual(reloaded, 2)
    self.assertEqual([e[0] for e in events], ["verification_required", "verification_required"])
    for _, payload in events:
      dump = json.dumps(payload, ensure_ascii=False)
      self.assertNotIn(FAKE_SESSION, dump)
      self.assertNotIn(FAKE_UIFID, dump)

    # pause_on_verify=False（供并发 RPC 使用）遇到验证立即抛异常且绝不发出 verification_required 事件
    rpc_events: list[tuple[str, dict]] = []

    def _verify_only(req: httpx.Request) -> httpx.Response:
      if "query/user" in str(req.url):
        return httpx.Response(200, json={"id": "73001", "user_uid": "1001"})
      if "abtest_config" in str(req.url):
        return httpx.Response(200, headers={"X-Ware-Csrf-Token": "0,CSRF,0,0,0"})
      return httpx.Response(200, text="<html>verifycenter</html>")

    async with _make_mock_client(_verify_only) as mc:
      client = dy_api.DouyinApiClient(
        FAKE_COOKIE,
        api_delay=0.0,
        http_client=mc,
        resume_event=asyncio.Event(),
        event_emitter=lambda et, payload: rpc_events.append((et, payload)),
      )
      with self.assertRaises(dy_api.DouyinVerificationRequiredError):
        await client.uncollect_aweme("7500001", pause_on_verify=False)
    self.assertEqual(rpc_events, [])

  async def test_auth_error_status_8_and_http_401_no_cookie_leak(self) -> None:
    for resp in (
      httpx.Response(200, json={"status_code": 8, "status_msg": f"expired {FAKE_SESSION}"}),
      httpx.Response(401, text=f"unauthorized {FAKE_UIFID}"),
    ):
      async with _make_mock_client(lambda _r, r=resp: r) as mc:
        client = dy_api.DouyinApiClient(FAKE_COOKIE, api_delay=0.0, http_client=mc)
        with self.assertRaises(dy_api.DouyinAuthError) as ctx:
          await client.get_self_account()
        msg = str(ctx.exception)
        self.assertNotIn(FAKE_SESSION, msg)
        self.assertNotIn(FAKE_UIFID, msg)
        self.assertNotIn(FAKE_ODIN_TT, msg)

  async def test_fetch_all_collections_raises_on_error_and_sync_collects_preserves_config(self) -> None:
    # 首页 429 与翻页中途业务报错均必须抛错，绝不静默返回空/截断列表
    def _fail_page1(req: httpx.Request) -> httpx.Response:
      if "mssdk" in str(req.url):
        return httpx.Response(200, text="ok", headers={"x-ms-token": "TOK"})
      if "query/user" in str(req.url):
        return httpx.Response(200, json={"id": "73001", "user_uid": "1001"})
      return httpx.Response(429, text="rate limited")

    async with _make_mock_client(_fail_page1) as mc:
      client = dy_api.DouyinApiClient(FAKE_COOKIE, api_delay=0.0, http_client=mc)
      with self.assertRaises(RuntimeError):
        await client.fetch_all_collections()

    def _fail_page2(req: httpx.Request) -> httpx.Response:
      if "mssdk" in str(req.url):
        return httpx.Response(200, text="ok", headers={"x-ms-token": "TOK"})
      if "query/user" in str(req.url):
        return httpx.Response(200, json={"id": "73001", "user_uid": "1001"})
      qs = parse_qs(urlparse(str(req.url)).query)
      if int(qs.get("cursor", ["0"])[0]) == 0:
        return httpx.Response(
          200,
          json={
            "status_code": 0,
            "has_more": True,
            "cursor": 20,
            "collects_list": [{"collects_id_str": "7401", "collects_name": "FavA", "total_number": 3}],
          },
        )
      return httpx.Response(200, json={"status_code": 5, "status_msg": "server busy"})

    async with _make_mock_client(_fail_page2) as mc:
      client = dy_api.DouyinApiClient(FAKE_COOKIE, api_delay=0.0, http_client=mc)
      with self.assertRaises(RuntimeError):
        await client.fetch_all_collections()

    # sync_collects 透传失败而非下发 known_collects=[] 清空配置
    with patch("plugins.douyin.core_hooks.DouyinApiClient") as mock_cls:
      inst = mock_cls.return_value
      inst.fetch_all_collections = AsyncMock(side_effect=RuntimeError("获取抖音收藏夹分组失败 (HTTP 429)"))
      inst.aclose = AsyncMock()
      with self.assertRaises(RuntimeError):
        await dy_hooks.sync_collects(
          {"crawler": {"crawl_mode": "api"}, "auth": {"cookies": FAKE_COOKIE}}, Path(".")
        )

  async def test_get_self_account_verify_pause_and_expired_zero_uid(self) -> None:
    # 1. 有 resume_event 时，get_self_account 触发人机验证必须暂停并支持恢复
    calls = 0
    events: list[str] = []
    resume_event = asyncio.Event()

    def _verify_then_ok(req: httpx.Request) -> httpx.Response:
      nonlocal calls
      if "creator.douyin.com" in str(req.url):
        return httpx.Response(200, json={"user": {"sec_uid": "MS4wLjAB_me", "nickname": "ResumedUser"}})
      calls += 1
      if calls == 1:
        return httpx.Response(200, text="   ")
      return httpx.Response(200, json={"id": "73001", "user_uid": "1001"})

    async def _trigger_resume() -> None:
      while not events:
        await asyncio.sleep(0.01)
      resume_event.set()

    async with _make_mock_client(_verify_then_ok) as mc:
      client = dy_api.DouyinApiClient(
        FAKE_COOKIE,
        api_delay=0.0,
        http_client=mc,
        resume_event=resume_event,
        event_emitter=lambda et, _p: events.append(et),
      )
      rtask = asyncio.create_task(_trigger_resume())
      prof = await client.get_self_account()
      await rtask
    self.assertEqual(events, ["verification_required"])
    self.assertIsNotNone(prof)
    assert prof is not None
    self.assertEqual(prof.nickname, "ResumedUser")

    # 2. 过期 Cookie 返回 user_uid="0" 且 creator 401 时必须判定为登录失效而非有效账号
    def _guest_zero_uid(req: httpx.Request) -> httpx.Response:
      if "creator.douyin.com" in str(req.url):
        return httpx.Response(401, text="unauthorized")
      return httpx.Response(200, json={"id": "73999", "user_uid": "0"})

    async with _make_mock_client(_guest_zero_uid) as mc:
      client = dy_api.DouyinApiClient(FAKE_COOKIE, api_delay=0.0, http_client=mc)
      with self.assertRaises(dy_api.DouyinAuthError):
        await client.get_self_account()

  async def test_csrf_cookie_merge_retry_webid_cooldown_and_concurrent_verify_dedup(self) -> None:
    # 1. HEAD 换取 CSRF 时合并服务端 Set-Cookie；首调遇 CSRF 失败自动刷新重试一次
    csrf_calls = 0
    post_cookies: list[str] = []
    post_csrf: list[str] = []

    def _csrf_handler(req: httpx.Request) -> httpx.Response:
      nonlocal csrf_calls
      if "mssdk" in str(req.url):
        return httpx.Response(200, text="ok", headers={"set-cookie": "msToken=MS_FROM_COOKIE; Path=/"})
      if "query/user" in str(req.url):
        return httpx.Response(200, json={"id": "73001", "user_uid": "1001"})
      if "abtest_config" in str(req.url):
        csrf_calls += 1
        return httpx.Response(
          200,
          headers={
            "X-Ware-Csrf-Token": f"0,CSRF_{csrf_calls},0,0,0",
            "Set-Cookie": f"csrf_session_id=srv_csrf_sess_{csrf_calls}; Path=/",
          },
        )
      post_cookies.append(req.headers.get("cookie", ""))
      post_csrf.append(req.headers.get("x-secsdk-csrf-token", ""))
      if len(post_csrf) == 1:
        return httpx.Response(200, json={"status_code": 1001, "status_msg": "invalid csrf token"})
      return httpx.Response(200, json={"status_code": 0, "status_msg": ""})

    async with _make_mock_client(_csrf_handler) as mc:
      client = dy_api.DouyinApiClient(FAKE_COOKIE, api_delay=0.0, http_client=mc)
      ok, sc, _ = await client.uncollect_aweme("7500001", uid="1001")
    self.assertEqual((ok, sc), (True, 0))
    self.assertEqual(csrf_calls, 2)
    self.assertEqual(post_csrf, ["CSRF_1", "CSRF_2"])
    self.assertIn("csrf_session_id=srv_csrf_sess_1", post_cookies[0])
    self.assertIn("csrf_session_id=srv_csrf_sess_2", post_cookies[1])

    # 2. _ensure_webid 失败后进入冷却缓存，避免每页重复打 query/user
    query_hits = 0

    def _webid_fail(req: httpx.Request) -> httpx.Response:
      nonlocal query_hits
      if "query/user" in str(req.url):
        query_hits += 1
        return httpx.Response(500, text="err")
      return httpx.Response(200, json={"status_code": 0})

    async with _make_mock_client(_webid_fail) as mc:
      client = dy_api.DouyinApiClient(FAKE_COOKIE, api_delay=0.0, http_client=mc, max_transient_retries=0)
      w1 = await client._ensure_webid()
      w2 = await client._ensure_webid()
    self.assertEqual(w1, w2)
    self.assertEqual(query_hits, 1)

    # 3. 并发双请求同时触发人机验证时，仅发出一次 verification_required，一次 RESUME 全部恢复
    verify_events: list[str] = []
    resume_ev = asyncio.Event()
    fail_phase = True

    def _concurrent_verify(req: httpx.Request) -> httpx.Response:
      if "mssdk" in str(req.url):
        return httpx.Response(200, text="ok", headers={"x-ms-token": "TOK"})
      if "query/user" in str(req.url):
        return httpx.Response(200, json={"id": "73001", "user_uid": "1001"})
      if fail_phase:
        return httpx.Response(200, text="   ")
      return httpx.Response(200, json={"status_code": 0, "aweme_list": [], "has_more": 0, "cursor": 0})

    async def _resume_once() -> None:
      nonlocal fail_phase
      while not verify_events:
        await asyncio.sleep(0.01)
      await asyncio.sleep(0.03)
      fail_phase = False
      resume_ev.set()

    async with _make_mock_client(_concurrent_verify) as mc:
      client = dy_api.DouyinApiClient(
        FAKE_COOKIE,
        api_delay=0.0,
        http_client=mc,
        resume_event=resume_ev,
        event_emitter=lambda et, _p: verify_events.append(et),
      )
      rtask = asyncio.create_task(_resume_once())
      r1, r2 = await asyncio.gather(client.get_listcollection_page(), client.get_listcollection_page())
      await rtask
    self.assertEqual((r1[0], r2[0]), (200, 200))
    self.assertEqual(verify_events, ["verification_required"])


class TestDouyinApiIntegrationSpidersAndActions(unittest.IsolatedAsyncioTestCase):
  def test_duplicate_collection_names_and_special_chars_disambiguation(self) -> None:
    cols = [
      DouyinCollection(collects_id="7001", name="cute", total_number=102),
      DouyinCollection(collects_id="7002", name="Cute", total_number=5),
      DouyinCollection(collects_id="7003", name="期待ヾ(◍°∇°◍)ﾉﾞ", total_number=12),
      DouyinCollection(collects_id="7004", name="A/B:C*?", total_number=3),
    ]
    paths = dy_lib.build_collection_rel_paths(cols)
    self.assertEqual(paths["7001"], "收藏夹/cute(7001)")
    self.assertEqual(paths["7002"], "收藏夹/Cute(7002)")
    self.assertEqual(paths["7003"], "收藏夹/期待ヾ(◍°∇°◍)ﾉﾞ")
    self.assertTrue(paths["7004"].startswith("收藏夹/"))
    for bad_ch in ("\\", ":", "*", "?", '"', "<", ">", "|"):
      self.assertNotIn(bad_ch, paths["7004"])

  async def test_creator_api_mode_derives_profile_from_aweme_post_without_other_profile(self) -> None:
    def _make_aweme(aid: str, ts: int) -> dict:
      return {
        "aweme_id": aid,
        "desc": f"work-{aid}",
        "create_time": ts,
        "aweme_type": 0,
        "author": {
          "uid": "2002",
          "sec_uid": "MS4wLjABAAAA_dec",
          "nickname": "DecCreator",
          "signature": "bio-from-post",
          "follower_count": 321,
        },
        "video": {"play_addr": {"uri": f"v0200_{aid}", "url_list": [f"https://v26-web.douyinvod.com/{aid}.mp4"]}},
      }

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

    emitted_profiles: list[dict] = []
    captured_ids: list[str] = []

    async def _fake_process(_spider, works, **_kw):
      captured_ids.extend(w.aweme_id for w in works)
      return {"processed": len(works), "new_queued": len(works), "copied": 0, "non_top_total": len(works), "non_top_with_new": len(works)}

    # 刻意不提供 get_other_profile，验证 CreatorSpider._run_api 彻底绕开该失效接口
    fake_api = SimpleNamespace(get_aweme_post_page=_get_post)
    old_mode, old_lib, old_db, old_run = dy_config.crawl_mode, dy_config.library_path, dy_config.DB_PATH, dy_config.run_mode
    with tempfile.TemporaryDirectory() as td:
      try:
        dy_config.crawl_mode = "api"
        dy_config.run_mode = dy_config.MODE_TRAVERSE
        dy_config.library_path = td
        dy_config.DB_PATH = os.path.join(td, "douyin.db")
        with patch("plugins.douyin.spider.process_works_batch", side_effect=_fake_process), patch(
          "plugins.douyin.spider.emit",
          side_effect=lambda et, data: emitted_profiles.append(data) if et == "creator_profile" else None,
        ):
          cre = dy_spider.CreatorSpider("MS4wLjABAAAA_dec", api_client=fake_api)
          await cre._run()
      finally:
        dy_config.crawl_mode, dy_config.library_path, dy_config.DB_PATH, dy_config.run_mode = old_mode, old_lib, old_db, old_run

    self.assertEqual(cursors_seen, [0, 1700000004000, 1700000003000, 1700000002000])
    self.assertEqual(len(set(captured_ids)), 72)
    self.assertEqual(len(emitted_profiles), 1)
    self.assertEqual(emitted_profiles[0]["display_name"], "DecCreator")
    self.assertEqual(emitted_profiles[0]["external_id"], "2002")
    self.assertEqual(emitted_profiles[0]["bio"], "bio-from-post")

  async def test_spiders_api_mode_use_get_self_account_and_never_touch_chrome(self) -> None:
    fake_self = dy_parser.DouyinProfile(uid="1001", sec_uid="MS4wLjABAAAA_me", nickname="Me")
    fake_api = SimpleNamespace(
      get_self_account=AsyncMock(return_value=fake_self),
      fetch_all_collections=AsyncMock(return_value=[]),
      get_listcollection_page=AsyncMock(return_value=(200, {"status_code": 0, "aweme_list": [], "has_more": 0, "cursor": 0}, "")),
      get_aweme_post_page=AsyncMock(return_value=(200, {"status_code": 0, "aweme_list": [], "has_more": 0, "max_cursor": 0}, "")),
      uncollect_aweme=AsyncMock(return_value=(True, 0, "")),
      move_aweme_to_collect=AsyncMock(return_value=(True, 0, "")),
    )
    old_mode, old_lib, old_db = dy_config.crawl_mode, dy_config.library_path, dy_config.DB_PATH
    old_uncat, old_disabled = dy_config.crawl_uncategorized_favorites, set(dy_config.disabled_collects_ids)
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
          await dy_spider.FavoritesSpider(api_client=fake_api)._run()
          await dy_spider.CreatorSpider("MS4wLjABAAAA_test", api_client=fake_api)._run()
      finally:
        dy_config.crawl_mode, dy_config.library_path, dy_config.DB_PATH = old_mode, old_lib, old_db
        dy_config.crawl_uncategorized_favorites, dy_config.disabled_collects_ids = old_uncat, old_disabled

    fake_api.get_self_account.assert_awaited_once()
    fake_api.get_listcollection_page.assert_awaited_once()
    fake_api.get_aweme_post_page.assert_awaited_once()

  async def test_online_actions_reuses_api_client_across_batch_and_verify_cookies(self) -> None:
    cfg = {
      "auth": {"cookies": FAKE_COOKIE, "uid": "1001"},
      "crawler": {"crawl_mode": "api", "api_delay": 0.2},
      "downloader": {"proxy": None, "use_system_proxy": False},
    }
    fake_prof = dy_parser.DouyinProfile(uid="1001", sec_uid="MS4wLjABAAAA_self", nickname="VerifiedMe")
    with patch("plugins.douyin.core_hooks.DouyinApiClient") as mock_cls:
      inst = mock_cls.return_value
      inst.get_self_account = AsyncMock(return_value=fake_prof)
      inst.aclose = AsyncMock()
      meta = await dy_hooks.verify_cookies_online(FAKE_COOKIE)
    self.assertTrue(meta["verified"])
    self.assertEqual(meta["uid"], "1001")
    self.assertEqual(meta["account_name"], "VerifiedMe")

    # 批量取消收藏在 API 模式下应复用同一个 DouyinApiClient，而不是逐条新建关闭
    from contextlib import AsyncExitStack

    with tempfile.TemporaryDirectory() as td:
      async with AsyncExitStack() as stack:
        batch_state: dict = {}
        ctx_u = UnfavoriteContext(
          plugin_id="douyin",
          source="douyin",
          plugin_dir=Path(td),
          has_running_instance=lambda: False,
          batch_stack=stack,
          batch_state=batch_state,
        )
        with patch("plugins.douyin.online_actions.DouyinApiClient") as mock_cls:
          inst = mock_cls.return_value
          inst.uncollect_aweme = AsyncMock(return_value=(True, 0, ""))
          inst.aclose = AsyncMock()
          r1 = await dy_online.unfavorite_work({"work_id": "750000001"}, cfg, ctx_u)
          r2 = await dy_online.unfavorite_work({"work_id": "750000002"}, cfg, ctx_u)
          self.assertEqual(r1["mode"], "instant")
          self.assertEqual(r2["mode"], "instant")
          self.assertEqual(mock_cls.call_count, 1)
          self.assertEqual(inst.uncollect_aweme.await_count, 2)
      inst.aclose.assert_awaited_once()

      # MoveFavorite 缺少 Cookie 时优雅入队
      ctx_m = MoveFavoriteContext(
        plugin_id="douyin", source="douyin", plugin_dir=Path(td), has_running_instance=lambda: False
      )
      out_m = await dy_online.move_favorite_work(
        {"work_id": "750000003"},
        {"folder_id": "7401", "name": "API夹"},
        {"crawler": {"crawl_mode": "api"}, "auth": {"cookies": ""}},
        ctx_m,
      )
      self.assertEqual(out_m["mode"], "queued")

  async def test_runner_rpc_uses_nonblocking_verify_mode(self) -> None:
    emitted: list[tuple[str, dict]] = []
    fake_api = SimpleNamespace(
      uncollect_aweme=AsyncMock(return_value=(True, 0, "")),
      move_aweme_to_collect=AsyncMock(return_value=(True, 0, "")),
    )
    old_client = dy_runner._active_api_client
    try:
      dy_runner._active_api_client = fake_api  # type: ignore[assignment]
      with patch("plugins.douyin.plugin_runner.emit_event", side_effect=lambda t, d: emitted.append((t, d))):
        await dy_runner._handle_unfavorite_rpc({"req_id": "r1", "aweme_id": "7500001", "aweme_type": 0, "uid": "1001"})
        await dy_runner._handle_move_favorite_rpc(
          {"req_id": "r2", "aweme_id": "7500001", "to_collects_id": "7401", "to_collects_name": "FavA"}
        )
    finally:
      dy_runner._active_api_client = old_client

    fake_api.uncollect_aweme.assert_awaited_once_with("7500001", aweme_type=0, uid="1001", pause_on_verify=False)
    fake_api.move_aweme_to_collect.assert_awaited_once_with(
      "7500001", to_collects_id="7401", to_collects_name="FavA", from_collects_id="", pause_on_verify=False
    )
    self.assertTrue(emitted[0][1]["ok"])
    self.assertTrue(emitted[1][1]["ok"])

  async def test_creator_preserves_existing_folder_on_error_or_empty_page(self) -> None:
    old_mode, old_lib, old_db = dy_config.crawl_mode, dy_config.library_path, dy_config.DB_PATH
    with tempfile.TemporaryDirectory() as td:
      exist_dir = os.path.join(td, "真实昵称(MS4wLjABAAAA_keep)")
      os.makedirs(exist_dir, exist_ok=True)
      dy_lib.Library.load(td, force=True)
      emitted: list[tuple[str, dict]] = []
      try:
        dy_config.crawl_mode = "api"
        dy_config.library_path = td
        dy_config.DB_PATH = os.path.join(td, "douyin.db")
        for body in (
          {"status_code": 5, "status_msg": "private", "aweme_list": []},
          {"status_code": 0, "has_more": 0, "max_cursor": 0, "aweme_list": []},
        ):
          fake_api = SimpleNamespace(get_aweme_post_page=AsyncMock(return_value=(200, body, "")))
          with patch("plugins.douyin.spider.emit", side_effect=lambda et, d: emitted.append((et, d))):
            await dy_spider.CreatorSpider("MS4wLjABAAAA_keep", api_client=fake_api)._run()
      finally:
        dy_config.crawl_mode, dy_config.library_path, dy_config.DB_PATH = old_mode, old_lib, old_db
      self.assertTrue(os.path.isdir(exist_dir))
      self.assertEqual([e for e in emitted if e[0] == "creator_profile"], [])

  async def test_favorites_aborts_on_collects_error_and_emits_auth_error_with_short_circuit(self) -> None:
    old_mode, old_lib, old_db = dy_config.crawl_mode, dy_config.library_path, dy_config.DB_PATH
    old_uncat = dy_config.crawl_uncategorized_favorites
    with tempfile.TemporaryDirectory() as td:
      try:
        dy_config.crawl_mode = "api"
        dy_config.library_path = td
        dy_config.DB_PATH = os.path.join(td, "douyin.db")
        dy_config.crawl_uncategorized_favorites = True
        # 1. fetch_all_collections 报 RuntimeError 时中止，不误抓未分类收藏
        api_err = SimpleNamespace(
          get_self_account=AsyncMock(return_value=dy_parser.DouyinProfile(uid="1001", sec_uid="s1", nickname="Me")),
          fetch_all_collections=AsyncMock(side_effect=RuntimeError("network_429")),
          get_listcollection_page=AsyncMock(),
        )
        with patch("plugins.douyin.spider.config.persist_auth_state"), patch(
          "plugins.douyin.spider.config.load_pending_unfavorites", return_value=[]
        ), patch("plugins.douyin.spider.config.load_pending_moves", return_value=[]):
          await dy_spider.FavoritesSpider(api_client=api_err)._run()
        api_err.get_listcollection_page.assert_not_awaited()

        # 2. FavoritesSpider 遇 DouyinAuthError 主动发 auth_error，后续 CreatorSpider 短路不再请求
        emitted: list[tuple[str, dict]] = []
        api_auth = SimpleNamespace(
          get_self_account=AsyncMock(side_effect=dy_api.DouyinAuthError("expired")),
          get_aweme_post_page=AsyncMock(),
        )
        with patch("plugins.douyin.spider.emit", side_effect=lambda et, d: emitted.append((et, d))):
          await dy_spider.FavoritesSpider(api_client=api_auth)._run()
          await dy_spider.CreatorSpider("MS4wLjABAAAA_next", api_client=api_auth)._run()
        self.assertEqual([e[0] for e in emitted], ["auth_error"])
        api_auth.get_aweme_post_page.assert_not_awaited()
      finally:
        dy_config.crawl_mode, dy_config.library_path, dy_config.DB_PATH = old_mode, old_lib, old_db
        dy_config.crawl_uncategorized_favorites = old_uncat

  async def test_online_actions_batch_circuit_breaker_and_api_no_cookie_copy(self) -> None:
    from contextlib import AsyncExitStack

    cfg = {
      "auth": {"cookies": FAKE_COOKIE, "uid": "1001"},
      "crawler": {"crawl_mode": "api", "api_delay": 0.0},
      "downloader": {"proxy": None, "use_system_proxy": False},
    }
    with tempfile.TemporaryDirectory() as td:
      # 1. 批量取消收藏第 1 条触发人机验证后，同批剩余条目短路入队，不再请求抖音
      async with AsyncExitStack() as stack:
        bstate: dict = {}
        ctx_u = UnfavoriteContext(
          plugin_id="douyin", source="douyin", plugin_dir=Path(td),
          has_running_instance=lambda: False, batch_stack=stack, batch_state=bstate,
        )
        with patch("plugins.douyin.online_actions.DouyinApiClient") as mock_cls:
          inst = mock_cls.return_value
          inst.uncollect_aweme = AsyncMock(
            side_effect=dy_api.DouyinVerificationRequiredError(url="https://www.douyin.com", reason="captcha", message="verify")
          )
          inst.aclose = AsyncMock()
          res = [await dy_online.unfavorite_work({"work_id": str(750000100 + i)}, cfg, ctx_u) for i in range(3)]
          self.assertTrue(all(r["mode"] == "queued" for r in res))
          self.assertEqual(inst.uncollect_aweme.await_count, 1)

      # 2. 批量移动收藏夹第 1 条遇登录失效后，同批剩余条目短路入队
      async with AsyncExitStack() as stack:
        bstate2: dict = {}
        ctx_m = MoveFavoriteContext(
          plugin_id="douyin", source="douyin", plugin_dir=Path(td),
          has_running_instance=lambda: False, batch_stack=stack, batch_state=bstate2,
        )
        with patch("plugins.douyin.online_actions.DouyinApiClient") as mock_cls:
          inst = mock_cls.return_value
          inst.move_aweme_to_collect = AsyncMock(side_effect=dy_api.DouyinAuthError("expired"))
          inst.aclose = AsyncMock()
          res_m = [
            await dy_online.move_favorite_work(
              {"work_id": str(750000200 + i)}, {"folder_id": "7401", "name": "FavA"}, cfg, ctx_m
            )
            for i in range(3)
          ]
          self.assertTrue(all(r["mode"] == "queued" for r in res_m))
          self.assertEqual(inst.move_aweme_to_collect.await_count, 1)

      # 3. 接口模式缺 Cookie 时提示文案应说明缺 Cookie，而非“未连接调试浏览器”
      ctx_no = UnfavoriteContext(plugin_id="douyin", source="douyin", plugin_dir=Path(td), has_running_instance=lambda: False)
      out_no = await dy_online.unfavorite_work(
        {"work_id": "750000300"}, {"crawler": {"crawl_mode": "api"}, "auth": {"cookies": ""}}, ctx_no
      )
      self.assertEqual(out_no["mode"], "queued")
      self.assertIn("Cookie", out_no["message"])
      self.assertNotIn("调试浏览器", out_no["message"])


if __name__ == "__main__":
  unittest.main()
