"""Bilibili API 客户端、Web 端点与弹幕/字幕/评论编解码单元测试。"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlparse

from plugins.bilibili.api_client import BilibiliApiClient
from plugins.bilibili.danmaku_codec import (
  MAX_DANMAKU_TEXT_LEN,
  decode_dm_seg_reply,
  decode_dm_xml,
  normalize_comments_archive,
  parse_subtitle_body,
  thin_danmaku_items,
)
from plugins.bilibili.endpoints import (
  batch_deal_fav,
  fetch_fav_folders,
  fetch_fav_resources,
  fetch_danmaku,
  fetch_hot_comments,
  fetch_nav,
  fetch_playurl,
  fetch_subtitles,
  fetch_up_card,
  fetch_up_videos,
  fetch_video_tags,
  fetch_video_view,
)
from plugins.bilibili.risk_control import (
  BilibiliApiError,
  BilibiliAuthError,
  RiskCooldownError,
  VerificationRequiredError,
)


def _encode_varint(val: int) -> bytes:
  out = bytearray()
  n = val & ((1 << 64) - 1) if val < 0 else val
  while True:
    byte = n & 0x7F
    n >>= 7
    if n:
      out.append(byte | 0x80)
    else:
      out.append(byte)
      break
  return bytes(out)


def _pb_varint(field_num: int, val: int) -> bytes:
  return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def _pb_bytes(field_num: int, data: bytes) -> bytes:
  return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def _pb_elem(
  *,
  dm_id: int = 1001,
  progress: int = 1234,
  mode: int = 1,
  font_size: int = 25,
  color: int = 16777215,
  content: str = "hello",
  weight: int = 7,
  id_str: str = "1001",
  colorful: int = 0,
  extra_fixed32: bool = False,
) -> bytes:
  buf = (
    _pb_varint(1, dm_id)
    + _pb_varint(2, progress)
    + _pb_varint(3, mode)
    + _pb_varint(4, font_size)
    + _pb_varint(5, color)
    + _pb_bytes(7, content.encode("utf-8"))
    + _pb_varint(9, weight)
    + _pb_bytes(12, id_str.encode("utf-8"))
    + _pb_varint(24, colorful)
  )
  if extra_fixed32:
    buf += _encode_varint((99 << 3) | 5) + b"\x01\x02\x03\x04"
  return _pb_bytes(1, buf)


class _FakeResponse:
  def __init__(
    self,
    status_code: int = 200,
    json_data: dict | None = None,
    *,
    content: bytes | None = None,
    headers: dict[str, str] | None = None,
  ) -> None:
    self.status_code = status_code
    self.headers = dict(headers or {})
    if content is not None:
      self.content = content
    elif json_data is not None:
      self.content = json.dumps(json_data, ensure_ascii=False).encode("utf-8")
    else:
      self.content = b""
    self.text = self.content.decode("utf-8", errors="replace")

  def json(self) -> dict:
    return json.loads(self.text)


class _FakeSession:
  def __init__(self, handler) -> None:
    self._handler = handler
    self.calls: list[dict] = []
    self.closed = False

  async def request(self, method: str, url: str, **kwargs):
    self.calls.append({"method": method, "url": url, **kwargs})
    return self._handler(method, url, kwargs)

  async def close(self) -> None:
    self.closed = True


_IMG_KEY_URL = "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png"
_SUB_KEY_URL = "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png"


def _make_config(**overrides) -> dict:
  cfg = {
    "auth": {"cookies": "SESSDATA=fake_sess; bili_jct=fake_csrf; DedeUserID=10001"},
    "crawler": {
      "api_impersonate": "chrome136",
      "api_delay": 0.0,
    },
    "downloader": {
      "connect_timeout": 5.0,
      "read_timeout": 10.0,
      "use_system_proxy": False,
      "proxy": None,
    },
  }
  for k, v in overrides.items():
    if isinstance(v, dict) and isinstance(cfg.get(k), dict):
      cfg[k].update(v)
    else:
      cfg[k] = v
  return cfg


class TestBilibiliApiClientAndRisk(unittest.IsolatedAsyncioTestCase):
  async def test_wbi_minus_403_invalidates_and_retries_once(self) -> None:
    nav_calls = 0
    target_calls = 0

    def handler(method: str, url: str, kw: dict):
      nonlocal nav_calls, target_calls
      if "/x/web-interface/nav" in url:
        nav_calls += 1
        return _FakeResponse(
          200,
          {
            "code": 0,
            "data": {
              "isLogin": True,
              "wbi_img": {"img_url": _IMG_KEY_URL, "sub_url": _SUB_KEY_URL},
            },
          },
        )
      target_calls += 1
      if target_calls == 1:
        return _FakeResponse(200, {"code": -403, "message": "wbi mismatch"})
      return _FakeResponse(200, {"code": 0, "data": {"ok": True}})

    session = _FakeSession(handler)
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(
        _make_config(), Path(tmp), session_factory=lambda **_: session
      ) as client:
        data = await client.get_json(
          "https://api.bilibili.com/x/space/wbi/arc/search",
          params={"mid": "10001", "q": "a b"},
          wbi=True,
        )
        self.assertEqual(data["data"], {"ok": True})
        self.assertEqual(nav_calls, 2)
        self.assertEqual(target_calls, 2)
        # Ensure wire encoding matches wbi.py urlencode ('+' for spaces, not '%20')
        target_reqs = [c for c in session.calls if "/x/space/wbi/arc/search" in c["url"]]
        self.assertIn("q=a+b", target_reqs[0]["url"])
        self.assertNotIn("q=a%20b", target_reqs[0]["url"])
        self.assertIn("w_rid=", target_reqs[0]["url"])

  async def test_wbi_minus_403_stops_after_single_retry(self) -> None:
    nav_calls = 0
    target_calls = 0

    def handler(method: str, url: str, kw: dict):
      nonlocal nav_calls, target_calls
      if "/x/web-interface/nav" in url:
        nav_calls += 1
        return _FakeResponse(
          200,
          {"code": -101, "data": {"wbi_img": {"img_url": _IMG_KEY_URL, "sub_url": _SUB_KEY_URL}}},
        )
      target_calls += 1
      return _FakeResponse(200, {"code": -403, "message": "still denied"})

    session = _FakeSession(handler)
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(
        _make_config(), Path(tmp), session_factory=lambda **_: session
      ) as client:
        with self.assertRaises(BilibiliApiError) as ctx:
          await client.get_json(
            "https://api.bilibili.com/x/player/wbi/v2",
            params={"aid": "100001", "cid": "200001"},
            wbi=True,
          )
        self.assertEqual(ctx.exception.code, -403)
        self.assertEqual(nav_calls, 2)
        self.assertEqual(target_calls, 2)

  async def test_post_batch_deal_503_zero_retries(self) -> None:
    calls = 0

    def handler(method: str, url: str, kw: dict):
      nonlocal calls
      calls += 1
      return _FakeResponse(503, {"code": -503, "message": "service unavailable"})

    session = _FakeSession(handler)
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(
        _make_config(), Path(tmp), session_factory=lambda **_: session
      ) as client:
        with self.assertRaises(BilibiliApiError) as ctx:
          await batch_deal_fav(client, 100001, add_media_id="22", del_media_id="11")
        self.assertEqual(ctx.exception.http_status, 503)
        self.assertEqual(calls, 1)
        sent = session.calls[0]
        self.assertEqual(sent["method"], "POST")
        self.assertEqual(sent["data"]["resources"], "100001:2")
        self.assertEqual(sent["data"]["add_media_ids"], "22")
        self.assertEqual(sent["data"]["del_media_ids"], "11")
        self.assertEqual(sent["data"]["csrf"], "fake_csrf")

  async def test_risk_code_and_v_voucher_zero_retry_and_cooldown(self) -> None:
    for payload in (
      {"code": -352, "message": "risk blocked"},
      {"code": 0, "data": {"nested": {"v_voucher": "voucher_abc123"}}},
    ):
      calls = 0

      def handler(method: str, url: str, kw: dict, body=payload):
        nonlocal calls
        calls += 1
        return _FakeResponse(200, body, headers={"Retry-After": "45"})

      session = _FakeSession(handler)
      with tempfile.TemporaryDirectory() as tmp:
        async with BilibiliApiClient(
          _make_config(), Path(tmp), session_factory=lambda **_: session
        ) as client:
          with self.assertRaises(VerificationRequiredError):
            await fetch_video_view(client, "BV1000000001")
          self.assertEqual(calls, 1)
          with self.assertRaises(RiskCooldownError):
            await fetch_video_view(client, "BV1000000001")
          self.assertEqual(calls, 1)

  async def test_transient_502_get_retries_and_recovers(self) -> None:
    attempts = 0

    def handler(method: str, url: str, kw: dict):
      nonlocal attempts
      attempts += 1
      if attempts < 3:
        return _FakeResponse(502, {"message": "bad gateway"})
      return _FakeResponse(200, {"code": 0, "data": [{"tag_name": "python"}, {"tag_name": ""}]})

    session = _FakeSession(handler)
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(
        _make_config(), Path(tmp), session_factory=lambda **_: session
      ) as client:
        tags = await fetch_video_tags(client, "BV1000000001")
        self.assertEqual(tags, ["python"])
        self.assertEqual(attempts, 3)

  async def test_reload_cookies_keeps_web_device_identity(self) -> None:
    seen_cookies: list[str] = []

    def handler(method: str, url: str, kw: dict):
      seen_cookies.append(kw.get("headers", {}).get("Cookie", ""))
      return _FakeResponse(200, {"code": 0, "data": {"isLogin": True}})

    session = _FakeSession(handler)
    with tempfile.TemporaryDirectory() as tmp:
      device_file = Path(tmp) / "web_device.json"
      device_file.write_text(
        json.dumps(
          {"buvid3": "DEV3-ID", "buvid4": "DEV4-ID", "b_nut": "1700000000", "updated_at": 1700000000}
        ),
        encoding="utf-8",
      )
      async with BilibiliApiClient(
        _make_config(), Path(tmp), session_factory=lambda **_: session
      ) as client:
        await fetch_nav(client)
        client.reload_cookies("SESSDATA=new_sess; bili_jct=new_csrf")
        await fetch_nav(client)

    self.assertIn("buvid3=DEV3-ID", seen_cookies[0])
    self.assertIn("SESSDATA=fake_sess", seen_cookies[0])
    self.assertIn("buvid3=DEV3-ID", seen_cookies[1])
    self.assertIn("SESSDATA=new_sess", seen_cookies[1])
    self.assertNotIn("fake_sess", seen_cookies[1])

  async def test_loopback_bypasses_proxy_and_external_uses_configured_proxy(self) -> None:
    factory_kwargs: list[dict] = []

    def factory(**kw):
      factory_kwargs.append(kw)
      return _FakeSession(lambda *_: _FakeResponse(200, {"code": 0, "data": {}}))

    cfg = _make_config(
      crawler={"api_impersonate": "chrome136", "api_delay": 0.0},
      downloader={"proxy": "http://127.0.0.1:7890", "use_system_proxy": True},
    )
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(cfg, Path(tmp), session_factory=factory) as client:
        await client.get_json("http://127.0.0.1:18080/ping")
        await client.get_json("https://api.bilibili.com/x/web-interface/nav")

    self.assertEqual(len(factory_kwargs), 2)
    self.assertFalse(factory_kwargs[0]["trust_env"])
    self.assertNotIn("proxy", factory_kwargs[0])
    self.assertEqual(factory_kwargs[1]["proxy"], "http://127.0.0.1:7890")
    self.assertFalse(factory_kwargs[1]["trust_env"])

  async def test_503_with_risk_api_code_zero_retry_and_cooldown(self) -> None:
    calls = 0

    def handler(method: str, url: str, kw: dict):
      nonlocal calls
      calls += 1
      return _FakeResponse(503, {"code": -352, "message": "risk challenge"}, headers={"Retry-After": "40"})

    session = _FakeSession(handler)
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(
        _make_config(), Path(tmp), session_factory=lambda **_: session
      ) as client:
        with self.assertRaises(VerificationRequiredError):
          await fetch_video_view(client, "BV1000000001")
        self.assertEqual(calls, 1)
        with self.assertRaises(RiskCooldownError):
          await fetch_video_view(client, "BV1000000001")
        self.assertEqual(calls, 1)

  async def test_get_bytes_streaming_wire_cap_and_content_length_reject(self) -> None:
    chunks_read = 0
    stream_closed = False

    class _StreamResp:
      def __init__(self, headers: dict[str, str], chunks: list[bytes]) -> None:
        self.status_code = 200
        self.headers = headers
        self._chunks = chunks

      async def aiter_content(self):
        nonlocal chunks_read
        for ch in self._chunks:
          chunks_read += 1
          yield ch

    class _StreamSession:
      def __init__(self, resp_factory) -> None:
        self._resp_factory = resp_factory
        self.used_stream = False

      @asynccontextmanager
      async def stream(self, method: str, url: str, **kwargs):
        nonlocal stream_closed
        self.used_stream = True
        try:
          yield self._resp_factory()
        finally:
          stream_closed = True

      async def close(self) -> None:
        pass

    # 1. Content-Length pre-check rejects before reading a single chunk
    s_cl = _StreamSession(lambda: _StreamResp({"Content-Length": "100"}, [b"x" * 100]))
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(_make_config(), Path(tmp), session_factory=lambda **_: s_cl) as client:
        with self.assertRaises(BilibiliApiError):
          await client.get_bytes("https://api.bilibili.com/x/v2/dm/web/seg.so", max_bytes=10)
    self.assertTrue(s_cl.used_stream)
    self.assertTrue(stream_closed)
    self.assertEqual(chunks_read, 0)

    # 2. Mid-stream abort stops iterating once accumulated bytes exceed max_bytes
    stream_closed = False
    s_mid = _StreamSession(lambda: _StreamResp({}, [b"a" * 6, b"b" * 6, b"c" * 6]))
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(_make_config(), Path(tmp), session_factory=lambda **_: s_mid) as client:
        with self.assertRaises(BilibiliApiError):
          await client.get_bytes("https://api.bilibili.com/x/v2/dm/web/seg.so", max_bytes=10)
    self.assertTrue(stream_closed)
    self.assertEqual(chunks_read, 2)


class TestBilibiliEndpoints(unittest.IsolatedAsyncioTestCase):
  async def test_fetch_fav_folders_annotates_flags_and_falls_back(self) -> None:
    def handler(method: str, url: str, kw: dict):
      if "/list-all" in url:
        return _FakeResponse(
          200,
          {
            "code": 0,
            "data": {
              "list": [
                {"id": 10, "title": "Default", "attr": 0, "media_count": 5},
                {"id": 20, "title": "Custom Private", "attr": 3, "media_count": 2},
              ]
            },
          },
        )
      return _FakeResponse(200, {"code": -404, "message": "not found"})

    session = _FakeSession(handler)
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(
        _make_config(), Path(tmp), session_factory=lambda **_: session
      ) as client:
        folders = await fetch_fav_folders(client, "10001")
    self.assertEqual(len(folders), 2)
    self.assertTrue(folders[0]["is_default"])
    self.assertFalse(folders[0]["is_private"])
    self.assertFalse(folders[1]["is_default"])
    self.assertTrue(folders[1]["is_private"])

  async def test_fetch_fav_resources_filters_invalid_and_computes_has_more(self) -> None:
    def handler(method: str, url: str, kw: dict):
      return _FakeResponse(
        200,
        {
          "code": 0,
          "data": {
            "info": {"id": 99, "media_count": 25},
            "medias": [
              {"id": 1, "bvid": "BV1000000001", "title": "Valid", "attr": 0, "type": 2},
              {"id": 2, "bvid": "", "title": "No Bvid", "attr": 0, "type": 2},
              {"id": 3, "bvid": "BV1000000003", "title": "已失效视频", "attr": 0, "type": 2},
              {"id": 4, "bvid": "BV1000000004", "title": "AttrInvalid", "attr": 1, "type": 2},
              {"id": 5, "bvid": "BV1000000005", "title": "NotVideo", "attr": 0, "type": 12},
            ],
          },
        },
      )

    session = _FakeSession(handler)
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(
        _make_config(), Path(tmp), session_factory=lambda **_: session
      ) as client:
        res = await fetch_fav_resources(client, "99", pn=1, ps=20)
        res_end = await fetch_fav_resources(client, "99", pn=2, ps=20)
    self.assertEqual([x["bvid"] for x in res["items"]], ["BV1000000001"])
    self.assertTrue(res["has_more"])
    self.assertFalse(res_end["has_more"])

  async def test_fetch_playurl_rejects_preview_and_detects_silent(self) -> None:
    preview_payload = {
      "code": 0,
      "data": {"is_preview": 1, "accept_description": ["试看"], "dash": {"video": [], "audio": []}},
    }
    session = _FakeSession(lambda *_: _FakeResponse(200, preview_payload))
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(
        _make_config(), Path(tmp), session_factory=lambda **_: session
      ) as client:
        client.wbi._mixin_key = "a" * 32
        client.wbi._fetched_at = 9e12
        with self.assertRaises(BilibiliApiError):
          await fetch_playurl(client, "BV1000000001", 200001)

    silent_payload = {
      "code": 0,
      "data": {
        "is_preview": 0,
        "accept_description": ["1080P"],
        "accept_quality": [80],
        "dash": {
          "video": [{"id": 80, "codecid": 7, "bandwidth": 1000, "baseUrl": "https://v.example/1"}],
          "audio": [],
          "dolby": {"type": 0, "audio": None},
          "flac": None,
        },
      },
    }
    session2 = _FakeSession(lambda *_: _FakeResponse(200, silent_payload))
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(
        _make_config(), Path(tmp), session_factory=lambda **_: session2
      ) as client:
        client.wbi._mixin_key = "a" * 32
        client.wbi._fetched_at = 9e12
        res = await fetch_playurl(client, "BV1000000001", 200001, target_qn=80)
    self.assertTrue(res["is_silent"])
    self.assertIsNone(res["audio"])

  async def test_fetch_playurl_supplemental_query_and_audio_priority(self) -> None:
    seen_qns: list[str] = []

    def handler(method: str, url: str, kw: dict):
      qs = parse_qs(urlparse(url).query)
      qn = qs.get("qn", [""])[0]
      seen_qns.append(qn)
      self.assertEqual(qs.get("gaia_source"), ["pre-load"])
      self.assertEqual(qs.get("isGaiaAvoided"), ["true"])
      self.assertEqual(qs.get("web_location"), ["1315873"])
      self.assertEqual(qs.get("dm_img_inter"), ['{"ds":[],"wh":[0,0,0],"of":[0,0,0]}'])
      if qn == "129":
        return _FakeResponse(
          200,
          {
            "code": 0,
            "data": {
              "accept_quality": [120, 80],
              "dash": {
                "video": [{"id": 80, "codecid": 7, "bandwidth": 800, "baseUrl": "https://v/80"}],
                "audio": [{"id": 30232, "bandwidth": 128, "baseUrl": "https://a/128"}],
                "flac": {"audio": {"id": 30251, "bandwidth": 999, "baseUrl": "https://a/flac"}},
                "dolby": {"type": 2, "audio": [{"id": 30250, "bandwidth": 500, "baseUrl": "https://a/dolby"}]},
              },
            },
          },
        )
      return _FakeResponse(
        200,
        {
          "code": 0,
          "data": {
            "accept_quality": [120, 80],
            "dash": {
              "video": [{"id": 120, "codecid": 7, "bandwidth": 5000, "baseUrl": "https://v/120"}],
              "audio": [{"id": 30280, "bandwidth": 192, "baseUrl": "https://a/192"}],
            },
          },
        },
      )

    session = _FakeSession(handler)
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(
        _make_config(), Path(tmp), session_factory=lambda **_: session
      ) as client:
        client.wbi._mixin_key = "a" * 32
        client.wbi._fetched_at = 9e12
        res = await fetch_playurl(client, "BV1000000001", 200001, target_qn=120, codec_pref="avc")
    self.assertEqual(seen_qns, ["129", "120"])
    self.assertEqual(res["video"]["id"], 120)
    # AAC 30280 must outrank FLAC 30251 and Dolby 30250
    self.assertEqual(res["audio"]["id"], 30280)
    self.assertEqual([a["id"] for a in res["audios"][:4]], [30280, 30232, 30251, 30250])

  async def test_fetch_playurl_falls_back_to_flac_when_no_aac(self) -> None:
    payload = {
      "code": 0,
      "data": {
        "accept_quality": [80],
        "dash": {
          "video": [{"id": 80, "codecid": 7, "bandwidth": 1000, "baseUrl": "https://v/80"}],
          "audio": [],
          "flac": {"audio": {"id": 30251, "bandwidth": 900, "baseUrl": "https://a/flac"}},
          "dolby": {"type": 2, "audio": [{"id": 30250, "bandwidth": 500, "baseUrl": "https://a/dolby"}]},
        },
      },
    }
    session = _FakeSession(lambda *_: _FakeResponse(200, payload))
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(
        _make_config(), Path(tmp), session_factory=lambda **_: session
      ) as client:
        client.wbi._mixin_key = "a" * 32
        client.wbi._fetched_at = 9e12
        res = await fetch_playurl(client, "BV1000000001", 200001, target_qn=80)
    self.assertFalse(res["is_silent"])
    self.assertIn(res["audio"]["id"], (30251, 30250))

  async def test_fetch_subtitles_ssrf_guard_and_cookie_strip(self) -> None:
    def handler(method: str, url: str, kw: dict):
      if "/x/player/wbi/v2" in url:
        return _FakeResponse(
          200,
          {
            "code": 0,
            "data": {
              "subtitle": {
                "subtitles": [
                  {"lan": "zh-CN", "lan_doc": "中文", "subtitle_url": "//aisubtitle.hdslb.com/bfs/sub/1.json"},
                  {"lan": "xx-evil", "lan_doc": "Evil", "subtitle_url": "https://hdslb.com.evil.example/sub.json"},
                  {"lan": "yy-ip", "lan_doc": "Local", "subtitle_url": "http://127.0.0.1:9999/secret.json"},
                ]
              }
            },
          },
        )
      self.assertTrue(url.startswith("https://aisubtitle.hdslb.com/"))
      self.assertNotIn("Cookie", kw.get("headers", {}))
      return _FakeResponse(200, {"body": [{"from": 1.2, "to": 2.5, "content": "hi"}]})

    session = _FakeSession(handler)
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(
        _make_config(), Path(tmp), session_factory=lambda **_: session
      ) as client:
        client.wbi._mixin_key = "a" * 32
        client.wbi._fetched_at = 9e12
        subs = await fetch_subtitles(client, 100001, 200001)
    self.assertEqual(len(subs), 1)
    self.assertEqual(subs[0]["lan"], "zh-CN")
    self.assertEqual(subs[0]["cues"], [[1200, 2500, "hi"]])
    self.assertEqual(len(session.calls), 2)

    def huge_handler(method: str, url: str, kw: dict):
      if "/x/player/wbi/v2" in url:
        return _FakeResponse(200, {"code": 0, "data": {"subtitle": {"subtitles": [{"lan": "zh-CN", "lan_doc": "超大", "subtitle_url": "//aisubtitle.hdslb.com/bfs/sub/huge.json"}]}}})
      return _FakeResponse(200, content=b"", headers={"Content-Length": str(5 * 1024 * 1024)})

    huge_session = _FakeSession(huge_handler)
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(_make_config(), Path(tmp), session_factory=lambda **_: huge_session) as client:
        client.wbi._mixin_key = "a" * 32
        client.wbi._fetched_at = 9e12
        with self.assertRaises(BilibiliApiError):
          await fetch_subtitles(client, 100001, 200001)

  async def test_fetch_up_videos_and_card_and_comments_and_dm_fallback(self) -> None:
    def handler(method: str, url: str, kw: dict):
      if "/x/web-interface/card" in url:
        return _FakeResponse(200, {"code": 0, "data": {"card": {"mid": "10001", "name": "Demo"}, "follower": 12}})
      if "/x/space/wbi/arc/search" in url:
        qs = parse_qs(urlparse(url).query)
        self.assertEqual(qs.get("web_location"), ["1550101"])
        return _FakeResponse(
          200,
          {
            "code": 0,
            "data": {
              "list": {"vlist": [{"bvid": "BV1000000001", "length": "01:02:03"}, {"bvid": "BV1000000002", "length": "03:04"}]},
              "page": {"count": 2},
            },
          },
        )
      if "/x/v2/dm/web/seg.so" in url:
        return _FakeResponse(200, content=b"\x0a\xff\xff")  # truncated protobuf -> XML fallback
      if "comment.bilibili.com/200001.xml" in url:
        self.assertNotIn("Cookie", kw.get("headers", {}))
        xml = '<i><d p="1.5,1,25,16777215,0,0,0,0,8">fallback dm</d></i>'
        return _FakeResponse(200, content=xml.encode("utf-8"))
      if "/x/v2/reply/wbi/main" in url:
        qs = parse_qs(urlparse(url).query)
        self.assertEqual(qs.get("web_location"), ["1315875"])
        self.assertEqual(qs.get("pagination_str"), ['{"offset":""}'])
        return _FakeResponse(
          200,
          {
            "code": 0,
            "data": {
              "cursor": {"all_count": 1, "is_end": True, "pagination_reply": {"next_offset": ""}},
              "top": {"upper": {"rpid": 1, "member": {"mid": "1", "uname": "UP"}, "content": {"message": "pin"}}},
              "replies": [],
            },
          },
        )
      raise AssertionError(f"Unexpected URL: {url}")

    session = _FakeSession(handler)
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(
        _make_config(), Path(tmp), session_factory=lambda **_: session
      ) as client:
        client.wbi._mixin_key = "a" * 32
        client.wbi._fetched_at = 9e12
        card = await fetch_up_card(client, "10001")
        vids = await fetch_up_videos(client, "10001")
        dm = await fetch_danmaku(client, 200001, 10000)
        cm = await fetch_hot_comments(client, 100001, max_pages=2)
    self.assertEqual(card["card"]["name"], "Demo")
    self.assertEqual([v["duration_sec"] for v in vids["items"]], [3723, 184])
    self.assertEqual(dm["source"], "xml")
    self.assertEqual(dm["items"], [[1500, 1, 25, 16777215, "fallback dm", 8]])
    self.assertEqual(cm["pinned"]["message"], "pin")

  async def test_fetch_danmaku_raises_on_http_200_json_risk_payload(self) -> None:
    def handler(_method: str, url: str, _kw: dict[str, object]):
      if "/x/v2/dm/web/seg.so" in url:
        return _FakeResponse(
          200,
          {"code": -352, "message": "risk", "data": {"v_voucher": "dm_voucher_1"}},
          headers={"Content-Type": "application/json; charset=utf-8"},
        )
      raise AssertionError(f"Should not fallback to XML: {url}")

    session = _FakeSession(handler)
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(
        _make_config(), Path(tmp), session_factory=lambda **_: session
      ) as client:
        with self.assertRaises(VerificationRequiredError):
          await fetch_danmaku(client, 200001, 10000)

  async def test_batch_deal_requires_csrf(self) -> None:
    session = _FakeSession(lambda *_: _FakeResponse(200, {"code": 0}))
    with tempfile.TemporaryDirectory() as tmp:
      async with BilibiliApiClient(
        _make_config(auth={"cookies": "SESSDATA=only_sess"}),
        Path(tmp),
        session_factory=lambda **_: session,
      ) as client:
        with self.assertRaises(BilibiliAuthError):
          await batch_deal_fav(client, 100001, del_media_id="11")
    self.assertEqual(len(session.calls), 0)


class TestDanmakuCodec(unittest.TestCase):
  def test_decode_dm_seg_reply_valid_filter_truncate_and_unknown_field(self) -> None:
    long_text = "x" * (MAX_DANMAKU_TEXT_LEN + 50)
    raw = (
      _pb_elem(progress=5000, mode=1, font_size=25, color=16711680, content="scroll", weight=9, extra_fixed32=True)
      + _pb_elem(progress=2000, mode=7, content="advanced-skipped")
      + _pb_elem(progress=3000, mode=4, font_size=18, color=65280, content=long_text, weight=15)
      + _pb_elem(progress=1000, mode=5, font_size=25, color=255, content="top", weight=2)
    )
    rows = decode_dm_seg_reply(raw)
    self.assertEqual(len(rows), 3)
    self.assertEqual(rows[0], [5000, 1, 25, 16711680, "scroll", 9])
    self.assertEqual(len(rows[1][4]), MAX_DANMAKU_TEXT_LEN)
    self.assertEqual(rows[1][5], 10)  # clamped to 0..10
    self.assertEqual(rows[2], [1000, 5, 25, 255, "top", 2])

  def test_decode_dm_seg_reply_malformed_raises(self) -> None:
    with self.assertRaises(ValueError):
      decode_dm_seg_reply(b"\x0a\x10short")

  def test_thin_danmaku_items_deterministic_cap_and_sort(self) -> None:
    items = [[i * 10, 1, 25, 16777215, "dm", 5] for i in range(60500, -1, -1)]
    thinned = thin_danmaku_items(items, max_count=60000)
    self.assertEqual(len(thinned), 60000)
    self.assertEqual(thinned[0][0], 0)
    self.assertEqual(thinned[-1][0], 605000)
    self.assertEqual(thinned, thin_danmaku_items(items, max_count=60000))
    self.assertTrue(all(thinned[i][0] <= thinned[i + 1][0] for i in range(len(thinned) - 1)))

  def test_decode_dm_xml_and_subtitle_body(self) -> None:
    xml = '<i><d p="2.5,5,25,16777215,0,0,0,0,4">top &amp; ok</d><d p="3.0,7,25,16777215">skip</d></i>'
    self.assertEqual(decode_dm_xml(xml), [[2500, 5, 25, 16777215, "top & ok", 4]])
    with self.assertRaises(ValueError):
      decode_dm_xml(f"<!-- {'a' * 1200} --><!DOCTYPE x [<!ENTITY y 'z'>]><i></i>")
    cues = parse_subtitle_body(
      [{"from": 3.0, "to": 4.2, "content": "second"}, {"from": 1.0, "to": 2.0, "content": "first"}, {"from": 0.0, "to": 0.5, "content": "  "}]
    )
    self.assertEqual(cues, [[1000, 2000, "first"], [3000, 4200, "second"]])

  def test_normalize_comments_archive_pinned_subs_and_up_flags(self) -> None:
    pinned = {
      "rpid": 100,
      "member": {"mid": "1", "uname": "UP", "avatar": "https://a/1", "level_info": {"current_level": 6}},
      "content": {"message": "Pinned"},
      "like": 50,
      "ctime": 1700000000,
      "rcount": 1,
      "up_action": {"like": False, "reply": True},
      "reply_control": {"is_up_top": True},
      "replies": [
        {
          "rpid": 101,
          "member": {"mid": "2", "uname": "Fan", "avatar": "https://a/2", "level_info": {"current_level": 4}},
          "content": {"message": "Sub reply"},
          "like": 5,
          "ctime": 1700000010,
          "rcount": 0,
          "up_action": {"like": True, "reply": False},
          "replies": [{"rpid": 102, "content": {"message": "too deep"}}],
        }
      ],
    }
    top = [
      pinned,  # duplicate of pinned should be skipped
      {
        "rpid": 200,
        "member": {"mid": "3", "uname": "Viewer", "avatar": "https://a/3", "level_info": {"current_level": 5}},
        "content": {"message": "Great", "emote": {"[ok]": {"url": "https://e/ok.png"}}},
        "like": 20,
        "ctime": 1700000020,
        "rcount": 0,
        "up_action": {"like": True, "reply": True},
      },
    ]
    archive = normalize_comments_archive(pinned, top, 42, fetched_at=1700001000)
    self.assertEqual(archive["fetched_at"], 1700001000)
    self.assertEqual(archive["total_count"], 42)
    self.assertEqual(archive["pinned"]["rpid"], "100")
    self.assertTrue(archive["pinned"]["is_up_top"])
    self.assertTrue(archive["pinned"]["up_replied"])
    self.assertEqual(len(archive["pinned"]["sub_replies"]), 1)
    self.assertEqual(archive["pinned"]["sub_replies"][0]["sub_replies"], [])
    self.assertTrue(archive["pinned"]["sub_replies"][0]["up_liked"])
    self.assertEqual([r["rpid"] for r in archive["replies"]], ["200"])
    self.assertTrue(archive["replies"][0]["up_liked"])
    self.assertTrue(archive["replies"][0]["up_replied"])
    self.assertEqual(archive["replies"][0]["emotes"], {"[ok]": "https://e/ok.png"})


if __name__ == "__main__":
  unittest.main()
