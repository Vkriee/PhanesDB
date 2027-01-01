"""Twitter/X twifork 接口模式、交易签名、登录状态机与人工验证交接离线测试。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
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

from core.plugin_manager.helpers import (
  SECRET_MASK_SENTINEL,
  extract_masked_schema_keys,
  mask_config_for_display,
  restore_masked_secrets,
)
import config as tw_config
import spider as tw_spider
from core_hooks import _X_QID_OP_RE, _X_QUERY_IDS, inspect_crawl_readiness, inspect_twitter_cookies, normalize_config
from twifork import (
  AccountLocked,
  ClientTransaction,
  ClientTransactionError,
  InvalidSession,
  LoginFlow,
  LoginRetired,
  TooManyRequests,
  TwiforkClient,
  TwiforkVerificationRequiredError,
  Unauthorized,
  clear_x_web_indices_cache,
  generate_totp_code,
  page_headers,
  parse_cookies_input,
  sanitize_error_text,
)
from twifork.transaction import HomePageDocument

_FAKE_SITE_KEY = base64.b64encode(bytes(range(48))).decode("ascii")
_ANIM_SEG = "10,20,30,40,50,60,120,10,20,30,40"
_ANIM_D = "M0,0H100" + "".join(f"C{_ANIM_SEG}" for _ in range(16))
_VALID_ANIM_SVGS = "".join(
  f'<svg id="loading-x-anim-{i}"><g><path d="M0,0"/><path d="{_ANIM_D}"/></g></svg>' for i in range(4)
)
_X_WEB_HOME_HTML = (
  "<!doctype html><html><head>"
  f'<meta name="twitter-site-verification" content="{_FAKE_SITE_KEY}">'
  '<script>var entryHref="https://abs.twimg.com/x-web/entry-client-test123.js";</script>'
  "</head><body>"
  '<svg id="loading-x-anim-css"></svg><svg id="loading-x-anim-svgs"></svg>'
  f"{_VALID_ANIM_SVGS}</body></html>"
)
_X_WEB_ENTRY_JS = 'import "./chunk-tx-123.js";'
_X_WEB_TX_CHUNK_JS = 'const h="x-client-transaction-id";import("./signer-123.js").then(m=>m.default());'
_X_WEB_SIGNER_JS = "function s(e){return [e[2], 16, e[5], 16, e[7], 16, e[11], 16];}"
_LOGGED_OUT_HTML = "<!doctype html><html><head></head><body>logged out shell</body></html>"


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


def _make_empty_payload(*, bottom_cursor: str | None = None, terminated: bool = False) -> dict:
  entries: list[dict] = []
  if bottom_cursor:
    entries.append({"entryId": f"cursor-bottom-{bottom_cursor}", "content": {"cursorType": "Bottom", "value": bottom_cursor}})
  instructions: list[dict] = [{"type": "TimelineAddEntries", "entries": entries}]
  if terminated:
    instructions.append({"type": "TimelineTerminateTimeline", "direction": "Bottom"})
  return {"data": {"user": {"result": {"timeline_v2": {"timeline": {"instructions": instructions}}}}}}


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


def _serve_x_web_handshake(req: httpx.Request) -> httpx.Response | None:
  url_str = str(req.url)
  if req.url.host == "x.com" and req.url.path in ("", "/"):
    return httpx.Response(200, text=_X_WEB_HOME_HTML, headers={"content-type": "text/html"})
  if url_str.endswith("entry-client-test123.js"):
    return httpx.Response(200, text=_X_WEB_ENTRY_JS, headers={"content-type": "application/javascript"})
  if url_str.endswith("chunk-tx-123.js"):
    return httpx.Response(200, text=_X_WEB_TX_CHUNK_JS, headers={"content-type": "application/javascript"})
  if url_str.endswith("signer-123.js"):
    return httpx.Response(200, text=_X_WEB_SIGNER_JS, headers={"content-type": "application/javascript"})
  return None


class TestTwitterTwiforkConfigAndHooks(unittest.TestCase):
  def test_default_config_and_schema_expose_twifork_auth_and_impersonate(self):
    def_cfg = json.loads((TWITTER_DIR / "default_config.json").read_text(encoding="utf-8"))
    self.assertEqual(def_cfg["crawler"]["crawl_mode"], "browser")
    self.assertEqual(def_cfg["crawler"]["api_impersonate"], "chrome136")
    for k in ("cookies", "auth_info_1", "auth_info_2", "password", "totp_secret", "language"):
      self.assertIn(k, def_cfg["auth"])

    schema = json.loads((TWITTER_DIR / "config_schema.json").read_text(encoding="utf-8"))
    core_page = next(p for p in schema["pages"] if p["id"] == "core")
    fields = {f["key"]: f for s in core_page["sections"] for f in s.get("fields", [])}
    self.assertEqual(fields["crawler.crawl_mode"]["type"], "segmented")
    self.assertEqual(fields["crawler.api_impersonate"]["type"], "select")
    self.assertEqual(fields["auth.auth_info_1"]["type"], "text")
    self.assertEqual(fields["auth.auth_info_2"]["type"], "text")
    self.assertEqual(fields["auth.password"]["type"], "secret_text")
    self.assertEqual(fields["auth.totp_secret"]["type"], "secret_text")
    self.assertEqual(fields["auth.language"]["type"], "select")

  def test_secret_masking_and_restore_for_twifork_credentials(self):
    schema = json.loads((TWITTER_DIR / "config_schema.json").read_text(encoding="utf-8"))
    masked_keys = extract_masked_schema_keys(schema)
    self.assertIn("auth.password", masked_keys)
    self.assertIn("auth.totp_secret", masked_keys)
    cfg = {"auth": {"password": "  p@ss word! ", "totp_secret": "JBSWY3DPEHPK3PXP", "auth_info_1": "alice"}}
    displayed = mask_config_for_display(cfg, schema)
    self.assertEqual(displayed["auth"]["password"], SECRET_MASK_SENTINEL)
    self.assertEqual(displayed["auth"]["totp_secret"], SECRET_MASK_SENTINEL)
    restored = restore_masked_secrets(
      {"auth": {"password": SECRET_MASK_SENTINEL, "totp_secret": SECRET_MASK_SENTINEL, "auth_info_1": "bob"}},
      cfg,
      schema,
    )
    self.assertEqual(restored["auth"]["password"], "  p@ss word! ")
    self.assertEqual(restored["auth"]["totp_secret"], "JBSWY3DPEHPK3PXP")
    self.assertEqual(restored["auth"]["auth_info_1"], "bob")

  def test_normalize_config_and_module_apply_preserve_password_spaces(self):
    orig = tw_config.as_dict()
    try:
      raw_json_cookies = json.dumps([{"name": "auth_token", "value": "t1"}, {"name": "ct0", "value": "c1"}, {"name": "twid", "value": "u%3D777"}])
      merged = normalize_config(
        {
          "crawler": {"crawl_mode": "API", "api_impersonate": "invalid_fp"},
          "auth": {
            "cookies": raw_json_cookies,
            "auth_info_1": "  alice  ",
            "password": " keep spaces ",
            "totp_secret": " ABCD ",
            "language": "xx-XX",
          },
        },
        {},
      )
      self.assertEqual(merged["crawler"]["crawl_mode"], "api")
      self.assertEqual(merged["crawler"]["api_impersonate"], "chrome136")
      self.assertEqual(merged["auth"]["auth_info_1"], "alice")
      self.assertEqual(merged["auth"]["password"], " keep spaces ")
      self.assertEqual(merged["auth"]["totp_secret"], "ABCD")
      self.assertEqual(merged["auth"]["language"], "en-US")
      self.assertEqual(merged["auth"]["uid"], "777")

      creds_only = normalize_config({"auth": {"cookies": "", "auth_info_1": "alice", "password": "pw"}}, {})
      self.assertIn("已配置账号密码", creds_only["auth"]["account_status"])

      with tempfile.TemporaryDirectory() as tmp:
        cfg_path = os.path.join(tmp, "config.json")
        with patch.object(tw_config, "CONFIG_PATH", cfg_path):
          tw_config.save_config(merged, path=cfg_path)
          self.assertEqual(tw_config.auth_password, " keep spaces ")
          self.assertEqual(tw_config.api_impersonate, "chrome136")
    finally:
      tw_config._apply_to_module(orig)

  def test_parse_cookies_input_supports_header_dict_and_list(self):
    self.assertEqual(parse_cookies_input("auth_token=a1; ct0=c1; twid=u%3D99"), {"auth_token": "a1", "ct0": "c1", "twid": "u%3D99"})
    self.assertEqual(parse_cookies_input('{"auth_token": "a2", "ct0": "c2"}'), {"auth_token": "a2", "ct0": "c2"})
    self.assertEqual(
      parse_cookies_input('[{"name": "auth_token", "value": "a3"}, {"name": "ct0", "value": "c3"}]'),
      {"auth_token": "a3", "ct0": "c3"},
    )
    info = inspect_twitter_cookies('[{"name":"auth_token","value":"a3"},{"name":"ct0","value":"c3"},{"name":"twid","value":"u%3D55"}]')
    self.assertTrue(info["logged_in"])
    self.assertEqual(info["uid"], "55")

  def test_inspect_crawl_readiness_matrix(self):
    self.assertEqual(inspect_crawl_readiness({"crawler": {"crawl_mode": "api"}, "auth": {"cookies": "auth_token=a; ct0=c"}})["auth_kind"], "cookies")
    self.assertTrue(inspect_crawl_readiness({"crawler": {"crawl_mode": "api"}, "auth": {"cookies": "auth_token=only"}})["ready"])
    self.assertEqual(
      inspect_crawl_readiness({"crawler": {"crawl_mode": "api"}, "auth": {"cookies": "", "auth_info_1": "u", "password": "p"}})["auth_kind"],
      "credentials",
    )
    self.assertFalse(inspect_crawl_readiness({"crawler": {"crawl_mode": "api"}, "auth": {"cookies": ""}})["ready"])
    self.assertFalse(inspect_crawl_readiness({"crawler": {"crawl_mode": "browser"}}, cdp_connected=False)["ready"])
    self.assertTrue(inspect_crawl_readiness({"crawler": {"crawl_mode": "browser"}}, cdp_connected=True)["ready"])

  def test_core_hooks_query_ids_only_keep_mutations(self):
    self.assertEqual(set(_X_QUERY_IDS.keys()), {"UnfavoriteTweet", "DeleteBookmark"})
    self.assertIsNone(_X_QID_OP_RE.search('queryId:"x",operationName:"UserMedia"'))
    self.assertIsNotNone(_X_QID_OP_RE.search('queryId:"x",operationName:"UnfavoriteTweet"'))


class TestClientTransaction(unittest.TestCase):
  def setUp(self) -> None:
    clear_x_web_indices_cache()

  def test_x_web_vite_handshake_cache_and_frame_filtering(self):
    hits: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
      hits.append(str(req.url))
      res = _serve_x_web_handshake(req)
      return res if res is not None else httpx.Response(404)

    async def _run():
      tx = ClientTransaction()
      async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await tx.init(client, {"authorization": "Bearer secret", "x-csrf-token": "c1", "User-Agent": "UA"})
        self.assertTrue(tx.is_inited())
        self.assertEqual(tx.DEFAULT_ROW_INDEX, 2)
        self.assertEqual(tx.DEFAULT_KEY_BYTES_INDICES, [5, 7, 11])
        tid = tx.generate_transaction_id("GET", "/i/api/graphql/abc/UserMedia")
        self.assertTrue(len(tid) > 20)
        self.assertNotIn("=", tid)
        first_signer_hits = sum(1 for u in hits if u.endswith("signer-123.js"))
        self.assertEqual(first_signer_hits, 1)
        tx.reset()
        await tx.init(client, {"User-Agent": "UA"})
        self.assertEqual(sum(1 for u in hits if u.endswith("signer-123.js")), 1)

    asyncio.run(_run())

  def test_legacy_ondemand_webpack_and_migration_form(self):
    legacy_html = (
      "<!doctype html><html><head>"
      f'<meta name="twitter-site-verification" content="{_FAKE_SITE_KEY}">'
      '<script>,42:"ondemand.s",42:"deadbeef"</script>'
      f"</head><body>{_VALID_ANIM_SVGS}</body></html>"
    )
    migrate_html = '<form name="f" action="https://x.com/x/migrate" method="POST"><input name="tok" value="abc"></form>'

    def handler(req: httpx.Request) -> httpx.Response:
      if req.url.host == "x.com" and req.url.path in ("", "/"):
        return httpx.Response(200, text=migrate_html)
      if req.url.path.startswith("/x/migrate"):
        return httpx.Response(200, text=legacy_html)
      if "ondemand.s.deadbeefa.js" in str(req.url):
        return httpx.Response(200, text=_X_WEB_SIGNER_JS)
      return httpx.Response(404)

    async def _run():
      tx = ClientTransaction()
      async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await tx.init(client, {"User-Agent": "UA"})
        self.assertTrue(tx.is_inited())

    asyncio.run(_run())

  def test_handshake_fault_injection_and_page_headers(self):
    cleaned = page_headers({"Authorization": "Bearer x", "X-Csrf-Token": "c", "X-Twitter-Auth-Type": "OAuth2Session", "User-Agent": "UA"})
    self.assertEqual(cleaned, {"User-Agent": "UA"})

    async def _run():
      async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(403, text="denied"))) as c:
        with self.assertRaises(ClientTransactionError):
          await ClientTransaction().init(c, {})
      async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="<a href='/account/access'>locked</a>"))) as c:
        with self.assertRaises(AccountLocked):
          await ClientTransaction().init(c, {})
      async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=_LOGGED_OUT_HTML))) as c:
        with self.assertRaises(InvalidSession):
          await ClientTransaction().init(c, {})

    asyncio.run(_run())


class TestTwiforkAuthAndLoginFlow(unittest.TestCase):
  def test_totp_rfc6238_vector(self):
    secret = base64.b32encode(b"12345678901234567890").decode("ascii").rstrip("=")
    spaced = f"{secret[:4].lower()} {secret[4:8]} - {secret[8:]}"
    self.assertEqual(generate_totp_code(spaced, for_time=59, digits=6), "287082")

  def test_full_login_flow_with_alt_identifier_and_totp(self):
    steps: list[str] = []

    class FakeClient:
      async def v11_guest_activate(self):
        steps.append("guest")
        return "gt-1"

      async def v11_sso_init(self, provider, gt):
        steps.append(f"sso:{provider}:{gt}")

      async def v11_onboarding_task(self, gt, token, subtask_inputs, data=None, params=None):
        sid = subtask_inputs[0]["subtask_id"] if subtask_inputs else f"start:{(params or {}).get('flow_name')}"
        steps.append(sid)
        mapping = {
          "start:login": {"flow_token": "f1", "subtasks": [{"subtask_id": "LoginJsInstrumentationSubtask"}]},
          "LoginJsInstrumentationSubtask": {"flow_token": "f2", "subtasks": [{"subtask_id": "LoginEnterUserIdentifierSSO"}]},
          "LoginEnterUserIdentifierSSO": {"flow_token": "f3", "subtasks": [{"subtask_id": "LoginEnterAlternateIdentifierSubtask"}]},
          "LoginEnterAlternateIdentifierSubtask": {"flow_token": "f4", "subtasks": [{"subtask_id": "LoginEnterPassword"}]},
          "LoginEnterPassword": {"flow_token": "f5", "subtasks": [{"subtask_id": "LoginTwoFactorAuthChallenge"}]},
          "LoginTwoFactorAuthChallenge": {"flow_token": "f6", "subtasks": [{"subtask_id": "AccountDuplicationCheck"}]},
          "AccountDuplicationCheck": {"flow_token": "f7", "subtasks": [{"subtask_id": "Done", "open_account": {"user": {"id_str": "12345"}}}]},
        }
        return mapping[sid], None

    async def _run():
      res = await LoginFlow(FakeClient()).run(
        auth_info_1="alice", auth_info_2="alice@example.com", password="SecretPassword!", totp_secret="JBSWY3DPEHPK3PXP"
      )
      self.assertEqual(res["user_id"], "12345")
      self.assertEqual(steps[0], "guest")
      self.assertIn("sso:apple:gt-1", steps)
      self.assertIn("LoginEnterAlternateIdentifierSubtask", steps)
      self.assertIn("LoginTwoFactorAuthChallenge", steps)

    asyncio.run(_run())

  def test_login_flow_faults_and_secret_redaction(self):
    class RetiredClient:
      async def v11_guest_activate(self):
        return "gt"

      async def v11_sso_init(self, provider, gt):
        pass

      async def v11_onboarding_task(self, *args, **kwargs):
        return {"errors": [{"code": 366, "message": "flow name LoginFlow is currently not accessible"}]}, None

    class AcidClient:
      async def v11_guest_activate(self):
        return "gt"

      async def v11_sso_init(self, provider, gt):
        pass

      async def v11_onboarding_task(self, gt, token, subtask_inputs, data=None, params=None):
        sid = subtask_inputs[0]["subtask_id"] if subtask_inputs else "start"
        if sid == "LoginEnterPassword":
          return {"flow_token": "f", "subtasks": [{"subtask_id": "LoginAcid"}]}, None
        return {"flow_token": "f", "subtasks": [{"subtask_id": "Next"}]}, None

    async def _run():
      with self.assertRaises(LoginRetired):
        await LoginFlow(RetiredClient()).run(auth_info_1="u", password="pw")
      with self.assertRaises(Unauthorized):
        await LoginFlow(AcidClient()).run(auth_info_1="u", password="MySuperSecretPass123!")

    asyncio.run(_run())
    redacted = sanitize_error_text(
      "Bearer SECRET_BEARER auth_token=TOK_123456 ct0=CSRF_123456 MySuperSecretPass123!",
      secrets=("MySuperSecretPass123!", "TOK_123456", "CSRF_123456"),
    )
    self.assertNotIn("SECRET_BEARER", redacted)
    self.assertNotIn("TOK_123456", redacted)
    self.assertNotIn("CSRF_123456", redacted)
    self.assertNotIn("MySuperSecretPass123!", redacted)


class TestTwiforkClient(unittest.TestCase):
  def setUp(self) -> None:
    clear_x_web_indices_cache()

  def test_cookie_domain_isolation_and_auto_ct0_synthesis(self):
    seen_cookies: dict[str, str] = {}

    def handler(req: httpx.Request) -> httpx.Response:
      seen_cookies[req.url.host] = req.headers.get("cookie", "")
      hs = _serve_x_web_handshake(req)
      if hs is not None:
        return hs
      if req.url.path.endswith("/UserByScreenName"):
        return httpx.Response(200, json=_make_user_payload())
      return httpx.Response(404)

    async def _run():
      async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = TwiforkClient("auth_token=ONLY_AUTH_TOK", http_client=hc)
        ct0 = client.get_cookies().get("ct0", "")
        self.assertTrue(bool(re.fullmatch(r"[0-9a-f]{32}", ct0)))
        user = await client.get_user_by_screen_name("alice")
        self.assertEqual(user["rest_id"], "42")
        self.assertIn("auth_token=ONLY_AUTH_TOK", seen_cookies.get("x.com", ""))
        self.assertNotIn("auth_token", seen_cookies.get("abs.twimg.com", ""))

    asyncio.run(_run())

  def test_fetch_endpoints_ct0_rotation_and_tx_id_header(self):
    tx_headers: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
      hs = _serve_x_web_handshake(req)
      if hs is not None:
        return hs
      tx_headers.append(req.headers.get("x-client-transaction-id", ""))
      if req.url.path.endswith("/UserMedia"):
        return httpx.Response(200, json=_make_tweet_payload(tweet_id="101"), headers={"set-cookie": "ct0=NEW_CT0_VAL; Domain=.x.com; Path=/"})
      if req.url.path.endswith("/Likes"):
        self.assertEqual(req.headers.get("x-csrf-token"), "NEW_CT0_VAL")
        return httpx.Response(200, json=_make_tweet_payload(tweet_id="102"))
      return httpx.Response(404)

    async def _run():
      async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = TwiforkClient("auth_token=A1; ct0=OLD_CT0", http_client=hc)
        await client.get_user_media_page("42")
        self.assertEqual(client.get_cookies().get("ct0"), "NEW_CT0_VAL")
        await client.get_user_likes_page("42")
        self.assertTrue(all(h for h in tx_headers))

    asyncio.run(_run())

  def test_http_404_refreshes_transaction_once_and_retries(self):
    attempts = 0
    seen_tx_ids: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
      nonlocal attempts
      hs = _serve_x_web_handshake(req)
      if hs is not None:
        return hs
      if req.url.path.endswith("/UserByScreenName"):
        attempts += 1
        seen_tx_ids.append(req.headers.get("x-client-transaction-id", ""))
        if attempts == 1:
          return httpx.Response(404)
        return httpx.Response(200, json=_make_user_payload())
      return httpx.Response(404)

    async def _run():
      async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = TwiforkClient("auth_token=A1; ct0=C1", http_client=hc)
        with patch.object(client, "refresh_transaction", wraps=client.refresh_transaction) as refresh_spy:
          user = await client.get_user_by_screen_name("alice")
          self.assertEqual(user["rest_id"], "42")
          self.assertEqual(attempts, 2)
          self.assertEqual(refresh_spy.call_count, 1)

    asyncio.run(_run())

  def test_rate_limit_429_preserves_headers_when_user_state_fails(self):
    def handler(req: httpx.Request) -> httpx.Response:
      hs = _serve_x_web_handshake(req)
      if hs is not None:
        return hs
      if req.url.path.endswith("/UserMedia"):
        return httpx.Response(429, headers={"x-rate-limit-remaining": "0", "x-rate-limit-reset": "9999999999"})
      if "user_state.json" in str(req.url):
        return httpx.Response(500, text="boom")
      return httpx.Response(404)

    async def _run():
      async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = TwiforkClient("auth_token=A1; ct0=C1", http_client=hc)
        with self.assertRaises(TooManyRequests) as ctx:
          await client.get_user_media_page("42")
        self.assertEqual(ctx.exception.headers.get("x-rate-limit-remaining"), "0")
        self.assertEqual(client.rate_limit_remaining, 0)
        self.assertEqual(client.rate_limit_reset, 9999999999)

    asyncio.run(_run())

  def test_verification_326_and_cloudflare_403_pause_resume_and_stop(self):
    calls = 0
    events: list[tuple[str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
      nonlocal calls
      hs = _serve_x_web_handshake(req)
      if hs is not None:
        return hs
      if req.url.path.endswith("/UserByScreenName"):
        calls += 1
        if calls == 1:
          return httpx.Response(200, json={"errors": [{"code": 326, "message": "locked"}]})
        self.assertEqual(req.headers.get("x-csrf-token"), "NEW_AFTER_VERIFY")
        return httpx.Response(200, json=_make_user_payload())
      return httpx.Response(404)

    async def _run():
      resume_ev = asyncio.Event()
      stop_ev = asyncio.Event()
      async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = TwiforkClient(
          "auth_token=A1; ct0=OLD",
          http_client=hc,
          resume_event=resume_ev,
          stop_event=stop_ev,
          cookie_reloader=lambda: "auth_token=A1; ct0=NEW_AFTER_VERIFY",
          emit_fn=lambda t, p: events.append((t, p)),
        )
        task = asyncio.create_task(client.get_user_by_screen_name("alice"))
        await asyncio.sleep(0.05)
        self.assertTrue(any(t == "verification_required" for t, _ in events))
        resume_ev.set()
        res = await task
        self.assertEqual(res["rest_id"], "42")

      # Cloudflare 403 without resume_event raises immediately
      def cf_handler(req: httpx.Request) -> httpx.Response:
        hs = _serve_x_web_handshake(req)
        if hs is not None:
          return hs
        return httpx.Response(403, text="<html>Just a moment Cloudflare</html>", headers={"cf-mitigated": "challenge"})

      async with httpx.AsyncClient(transport=httpx.MockTransport(cf_handler)) as hc:
        client = TwiforkClient("auth_token=A1; ct0=C1", http_client=hc)
        with self.assertRaises(TwiforkVerificationRequiredError):
          await client.get_user_by_screen_name("alice")

      # STOP cancels waiting cleanly
      stop_ev2 = asyncio.Event()
      async with httpx.AsyncClient(transport=httpx.MockTransport(cf_handler)) as hc:
        client = TwiforkClient("auth_token=A1; ct0=C1", http_client=hc, resume_event=asyncio.Event(), stop_event=stop_ev2)
        t = asyncio.create_task(client.get_user_by_screen_name("alice"))
        await asyncio.sleep(0.05)
        stop_ev2.set()
        with self.assertRaises(asyncio.CancelledError):
          await t

    asyncio.run(_run())

  def test_invalid_session_falls_back_to_credential_login_once(self):
    logged_in = False

    def handler(req: httpx.Request) -> httpx.Response:
      if req.url.host == "x.com" and req.url.path in ("", "/"):
        return httpx.Response(200, text=_X_WEB_HOME_HTML if logged_in else _LOGGED_OUT_HTML)
      hs = _serve_x_web_handshake(req)
      if hs is not None:
        return hs
      if req.url.path.endswith("/UserByScreenName"):
        return httpx.Response(200, json=_make_user_payload())
      return httpx.Response(404)

    async def _run():
      async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = TwiforkClient("auth_token=EXPIRED; ct0=C1", auth_info_1="alice", password="pw", http_client=hc)

        async def _fake_login():
          nonlocal logged_in
          logged_in = True
          client._login_attempted = True
          client.set_cookies("auth_token=FRESH; ct0=C2", clear_cookies=True)
          return client.get_cookies()

        with patch.object(client, "login", side_effect=_fake_login) as login_spy:
          user = await client.get_user_by_screen_name("alice")
          self.assertEqual(user["rest_id"], "42")
          self.assertEqual(login_spy.call_count, 1)

    asyncio.run(_run())

  def test_curl_cffi_bridge_contract(self):
    recorded: list[dict] = []

    class FakeCookie:
      def __init__(self, name, value, domain):
        self.name, self.value, self.domain = name, value, domain

    class FakeJar:
      def __init__(self):
        self.jar = []

      def clear(self):
        self.jar.clear()

    class FakeResp:
      def __init__(self, status_code, content, headers=None, cookies=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self.cookies = FakeJar()
        self.cookies.jar = list(cookies or [])

    class FakeCurlSession:
      def __init__(self):
        self.cookies = FakeJar()
        self.cleared_count = 0

      async def request(self, method, url, **kwargs):
        recorded.append({"method": method, "url": url, "kwargs": kwargs})
        if "abs.twimg.com" in url:
          return FakeResp(200, b"js", headers={"content-encoding": "br", "content-length": "999"})
        return FakeResp(
          200,
          b'{"ok":true}',
          headers={"content-type": "application/json", "content-encoding": "gzip"},
          cookies=[FakeCookie("ct0", "ROTATED", ".x.com")],
        )

    async def _run():
      curl_sess = FakeCurlSession()
      orig_clear = curl_sess.cookies.clear

      def _tracked_clear():
        curl_sess.cleared_count += 1
        orig_clear()

      curl_sess.cookies.clear = _tracked_clear
      client = TwiforkClient("auth_token=SECRET; ct0=OLD", curl_session=curl_sess)
      r_cdn = await client._send("GET", "https://abs.twimg.com/x.js")
      self.assertEqual(recorded[-1]["kwargs"]["allow_redirects"], False)
      self.assertNotIn("auth_token", recorded[-1]["kwargs"]["cookies"])
      self.assertNotIn("content-encoding", r_cdn.headers)
      self.assertEqual(r_cdn.headers.get("content-length"), "2")
      await client._send("GET", "https://x.com/i/api/graphql/test")
      self.assertEqual(recorded[-1]["kwargs"]["cookies"].get("auth_token"), "SECRET")
      self.assertEqual(client.get_cookies().get("ct0"), "ROTATED")
      self.assertEqual(curl_sess.cleared_count, 2)
      await client.close()

    asyncio.run(_run())


class TestTwitterSpiderTwiforkMode(unittest.TestCase):
  def test_medias_spider_twifork_mode_media_filter_and_early_stop(self):
    async def _run():
      with tempfile.TemporaryDirectory() as tmp:
        orig_cfg = tw_config.as_dict()
        try:
          tw_config.crawl_mode = "api"
          tw_config.library_path = tmp
          tw_config.load_json_method = tw_config.UPDATE
          tw_config.update_stop_batches = 1
          tw_config.scroll_delay = 0.0
          tw_config.tab_switch_delay = 0.0
          tw_config.artist_rest_every = 0

          fake_api = AsyncMock()
          fake_api.stop_event = asyncio.Event()
          fake_api.quota_tracker.compute_page_pace = lambda h, b, max_rl_wait=900.0: (1.0, 0.0, "")
          fake_api.switch_pacer.wait_before_next_artist = AsyncMock(return_value=0.0)
          fake_api.switch_pacer.mark_artist_finished = lambda: None
          fake_api.get_user_by_screen_name = AsyncMock(return_value=_make_user_payload("42", "alice", "Alice")["data"]["user"]["result"])
          fake_api.get_user_media_page = AsyncMock(
            return_value=(_make_tweet_payload(tweet_id="201", has_image=True, has_video=True, bottom_cursor="cur2"), {})
          )

          seen_events: list[tuple[str, dict]] = []
          tw_spider.set_event_emitter(lambda t, p: seen_events.append((t, p)))
          sp = tw_spider.MediasSpider("alice", media_filter="image", api_client=fake_api)

          async def _fake_batch(spider_obj, likes, emit_fn):
            emit_fn("works_batch", {"items": [spider_obj._serialize_like_for_db(likes[0])]})
            return 1, 0, 0

          with patch("twifork.crawl_runner.process_likes_batch", side_effect=_fake_batch):
            coro = await sp.init()
            await coro
          self.assertFalse(sp._active)
          self.assertEqual(fake_api.get_user_media_page.call_count, 1)
          works = [p["items"][0] for t, p in seen_events if t == "works_batch"]
          self.assertEqual(len(works), 1)
          self.assertEqual([m["media_type"] for m in works[0]["media_files"]], ["image"])
        finally:
          tw_spider.set_event_emitter(None)
          tw_config._apply_to_module(orig_cfg)

    asyncio.run(_run())

  def test_likes_spider_resolves_self_account_and_stops_on_5_empty_pages(self):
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

          call_idx = 0

          async def _empty_page(uid, cursor=None, count=20):
            nonlocal call_idx
            call_idx += 1
            return _make_empty_payload(bottom_cursor=f"c{call_idx}"), {}

          fake_api = AsyncMock()
          fake_api.stop_event = asyncio.Event()
          fake_api.quota_tracker.compute_page_pace = lambda h, b, max_rl_wait=900.0: (1.0, 0.0, "")
          fake_api.switch_pacer.wait_before_next_artist = AsyncMock(return_value=0.0)
          fake_api.switch_pacer.mark_artist_finished = lambda: None
          fake_api.resolve_self_account = AsyncMock(return_value=("99", "me_user"))
          fake_api.get_user_by_screen_name = AsyncMock(return_value=_make_user_payload("99", "me_user", "Me")["data"]["user"]["result"])
          fake_api.get_user_likes_page = AsyncMock(side_effect=_empty_page)

          sp = tw_spider.LikesSpider("", api_client=fake_api, self_uid="")
          coro = await sp.init()
          await coro
          self.assertEqual(call_idx, 5)
          self.assertEqual(sp.xid, "me_user")
        finally:
          tw_config._apply_to_module(orig_cfg)

    asyncio.run(_run())


if __name__ == "__main__":
  unittest.main()
