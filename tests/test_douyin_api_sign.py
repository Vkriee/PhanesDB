"""抖音接口模式纯 Python 签名、防篡改校验、安全头与 Cookie 规范化离线测试。"""

from __future__ import annotations

import hashlib
import os
import random
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
  sys.path.insert(0, PROJECT_ROOT)

from plugins.douyin import api_auth, api_security, api_sign


class TestDouyinApiSignParity(unittest.TestCase):
  def test_sm3_matches_standard_vector(self) -> None:
    self.assertEqual(
      api_sign.sm3_hex(b"abc"),
      "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0",
    )

  def test_abogus_byte_parity_fixed_and_chrome155(self) -> None:
    s_www = api_sign.ABogusSigner(fixed=True, fixed_now_ms=1720000000000, fixed_counter=2)
    self.assertEqual(
      s_www.sign_query("device_platform=webapp&aid=6383&count=18", "", host="www.douyin.com"),
      "df0bgq6idxW5cdMSuOTES1nlrHnMNsWyG0J/ROol9Oi1bwlGXbYeYYOWaxqEbMdfpWpwiFV7ZdGMYnncF07TZCHkLmpDSmwWkUA5V66oZ1wXbMiQLNfBCw8LeJtbWOvEmAojJ1UlWtmO2dC4LpaTUBlytApismipQHabdc4aE9ef6zT9Bqq2uxSdO7zqyD==",
    )

    s_post = api_sign.ABogusSigner(fixed=True, fixed_now_ms=1720000000000, fixed_counter=2)
    self.assertEqual(
      s_post.sign_query("device_platform=webapp&aid=6383", "action=0&aweme_id=7500001&aweme_type=0", host="www.douyin.com"),
      "df0bgq6idxW5cdMSuOTES1nlrHnMNsWyG0J/bCol9PL7bwUTXbYeYYOWaxqEbMdfpWpwiFV7ZdGqYnjPF07chCHkLmpDSmwWkUA5V66oZ1wXbMiQLNfBCw8LeJtbWOvEmAojJ1UlWtmO2dC4LpaTUBlytApismipQHabdc4aE9ef6zT9Bqq2uxSdO7zq6D==",
    )

    s_chrome = api_sign.ABogusSigner(
      fixed=False, fixed_now_ms=1735000000000, fixed_rand_seq=[0.25] * 64, fixed_counter=2
    )
    self.assertEqual(
      s_chrome.sign_query("device_platform=webapp&aid=6383&count=18", "", host="www.douyin.com"),
      "O7U5DzU7dqmfFV/buKO1CX-lcHnMrB8yGBiOROqleOi1YHMaWWPQwOGunoFLYDRJpRpkke37KnsMbjxcFT70ZK9kzmpDuQ7Wk4ACngXo/1wXY0JQLqfFCw0L9Jtb8YkEm5o6J1WlXtmOIDK4LZa0UBAyyApi4QJpQraWdcRaT9efgFG9BNqxuxtdN7zq6D==",
    )

  def test_secsdk_websign_byte_parity_and_idempotency(self) -> None:
    raw_url = "https://www.douyin.com/aweme/v1/web/aweme/post/?a=1+2&b=100%25&c=%E4%B8%AD%E6%96%87&d"
    signed = api_sign.sign_web_url(raw_url, ts=1735000000, uifid="TEST_UIFID_123")
    expected = (
      "https://www.douyin.com/aweme/v1/web/aweme/post/"
      "?a=1%202&b=100%25&c=%E4%B8%AD%E6%96%87&d=&uifid=TEST_UIFID_123"
      "&timestamp=1735000000&x-secsdk-web-signature=ffa4a12c548081706d181f3a8e2a85fb"
    )
    self.assertEqual(signed, expected)
    # 幂等：对已签名 URL 再次签名结果不变
    self.assertEqual(api_sign.sign_web_url(signed, ts=1735000000, uifid="TEST_UIFID_123"), expected)

    self.assertTrue(api_sign.is_websign_protected("/aweme/v1/web/aweme/post/", "GET"))
    self.assertTrue(api_sign.is_websign_protected("/aweme/v1/web/collects/list/", "GET"))
    self.assertTrue(api_sign.is_websign_protected("/aweme/v1/web/collects/video/list/", "GET"))
    self.assertTrue(api_sign.is_websign_protected("/aweme/v1/web/aweme/listcollection/", "GET"))
    self.assertFalse(api_sign.is_websign_protected("/aweme/v1/web/query/user/", "GET"))

  def test_splice_url_and_token_generators(self) -> None:
    self.assertEqual(api_sign.splice_url({"a": "https://x/y", "b": "", "c": None}), "a=https%3A%2F%2Fx%2Fy&b=&c=")
    sv = api_sign.generate_s_v_web_id(timestamp_ms=1735000000000, rng=random.Random(7))
    self.assertTrue(sv.startswith("verify_"))
    self.assertIn("_4", sv)
    ms = api_sign.generate_fallback_ms_token(107, rng=random.Random(7))
    self.assertEqual(len(ms), 107)
    wid = api_sign.generate_fake_webid(19, rng=random.Random(7))
    self.assertEqual(len(wid), 19)
    self.assertTrue(wid.isdigit())


class TestDouyinApiSecurityParity(unittest.TestCase):
  def test_dtrait_blob_and_session_header_byte_parity(self) -> None:
    blob = api_security.build_dtrait_blob()
    self.assertEqual(len(blob), 236)
    self.assertEqual(
      hashlib.sha256(blob.encode("utf-8")).hexdigest(),
      "05c44bdbf815499dff7b6e1fda14902ff7c0e954ed24b4558edc7fbb486d620d",
    )

    seed = bytes(range(1, 256))
    pos = 0

    def det_rand(n: int) -> bytes:
      nonlocal pos
      out = seed[pos : pos + n]
      pos += n
      return out

    hdr, material = api_security.build_session_dtrait(
      "/aweme/v1/web/aweme/collect/",
      blob,
      timestamp=1735000000,
      randbytes=det_rand,
      return_material=True,
    )
    self.assertTrue(hdr.startswith("d0_HH77Ht4GOgPxevFW5"))
    self.assertEqual(len(hdr), 820)
    self.assertEqual(
      hashlib.sha256(hdr.encode("utf-8")).hexdigest(),
      "13aed95bf49ada735d038ed0cb68ebc139442ae4bef577d5a79ed52d111ed91f",
    )
    # 复用同一 session_material 构造不同路径时保留第一段 RSA 密文
    hdr2 = api_security.build_session_dtrait(
      "/aweme/v1/web/collects/video/move/",
      blob,
      timestamp=1735000001,
      session_material=material,
    )
    self.assertEqual(hdr.split("_")[1], hdr2.split("_")[1])
    self.assertNotEqual(hdr.split("_")[2], hdr2.split("_")[2])

  def test_mstoken_report_body_byte_parity(self) -> None:
    body = api_security.build_mstoken_report_body(
      aid=6383,
      page_id=6241,
      fixed_nonce=42,
      fixed_timestamp=1735000000000,
      fixed_uuid="11111111-2222-4333-8444-555555555555",
      fixed_collect_time=50,
    )
    self.assertEqual(len(body), 9603)
    self.assertEqual(
      hashlib.sha256(body.encode("utf-8")).hexdigest(),
      "52c75c400479751c2409803d4cf2ca65088d87cbaa59a35ccb274bfcf4dfa1b6",
    )

  def test_dtrait_bool_buf_block1_offset_does_not_clobber_block0(self) -> None:
    import base64
    import copy

    prof = copy.deepcopy(api_security._load_profiles()["dtrait"])
    base_raw = base64.b64decode(api_security.build_dtrait_blob(prof))
    prof["bools"][32] = True
    ext_raw = base64.b64decode(api_security.build_dtrait_blob(prof))
    # block 0 (bytes 1..5) 必须保持完全不变，block 1 header 在 byte 6 (index 1 + 5)
    self.assertEqual(ext_raw[1:6], base_raw[1:6])
    self.assertEqual(ext_raw[6], 4)


class TestDouyinApiAuthAndSanitize(unittest.TestCase):
  def test_cookie_wire_ordering_auto_complete_and_strip_mstoken(self) -> None:
    raw = "odin_tt=o1; msToken=stale_ms; sessionid=s1; UIFID=uif1; ttwid=t1; custom_x=cx"
    state = api_auth.DouyinAuthState(raw)
    self.assertNotIn("msToken", state.cookies)
    self.assertTrue(state.cookies.get("s_v_web_id", "").startswith("verify_"))
    self.assertEqual(state.cookies.get("__security_server_data_status"), "1")
    self.assertTrue(bool(state.cookies.get("csrf_session_id")))
    self.assertEqual(state.uifid, "uif1")

    wire = state.cookie_header()
    self.assertNotIn("msToken=", wire)
    # 浏览器 wire 序中 UIFID 位于 sessionid 之前，ttwid 位于 odin_tt 之前
    self.assertLess(wire.index("UIFID=uif1"), wire.index("sessionid=s1"))
    self.assertLess(wire.index("ttwid=t1"), wire.index("odin_tt=o1"))
    self.assertTrue(wire.endswith("custom_x=cx"))

    state.merge_response_cookies({"ttwid": "t2", "msToken": "ignored_in_cookie"})
    self.assertEqual(state.cookies["ttwid"], "t2")
    self.assertNotIn("msToken", state.cookies)

  def test_inspect_and_sanitize_redacts_all_secrets(self) -> None:
    raw = "sessionid=sec_sess_1234; UIFID=sec_uifid_5678; ttwid=sec_ttwid_9012; csrf_session_id=sec_csrf_3456"
    meta = api_auth.inspect_douyin_cookies(raw)
    self.assertTrue(meta["logged_in"])
    self.assertTrue(meta["has_session"])
    self.assertTrue(meta["has_uifid"])
    self.assertEqual(meta["cookie_count"], 4)
    self.assertNotIn("sec_sess_1234", str(meta))
    self.assertNotIn("sec_uifid_5678", str(meta))

    dirty = f"failed with {raw} and UIFID=sec_uifid_5678"
    cleaned = api_auth.sanitize_error_text(dirty, raw)
    for secret in ("sec_sess_1234", "sec_uifid_5678", "sec_ttwid_9012", "sec_csrf_3456"):
      self.assertNotIn(secret, cleaned)

    # 扩展敏感键与运行时服务端下发的 Cookie 也必须全部脱敏
    state = api_auth.DouyinAuthState(f"{raw}; sid_ucp_v1=ucp_secret_7777; fpk1=fpk1_secret_8888")
    state.merge_response_cookies({"ttwid": "rotated_ttwid_9999"})
    dirty2 = "err ucp_secret_7777 fpk1_secret_8888 rotated_ttwid_9999"
    cleaned2 = api_auth.sanitize_error_text(dirty2, state.all_sensitive_cookie_str())
    for sec in ("ucp_secret_7777", "fpk1_secret_8888", "rotated_ttwid_9999"):
      self.assertNotIn(sec, cleaned2)

  def test_headers_and_platform_params(self) -> None:
    custom_ua = "Mozilla/5.0 CustomTest/1.0 Chrome/155.0.0.0 Safari/537.36"
    hdrs_custom = api_auth.build_xhr_headers("GET", user_agent=custom_ua)
    self.assertEqual(hdrs_custom["user-agent"], custom_ua)
    self.assertEqual(api_auth.build_csrf_head_headers("sessionid=s1", user_agent=custom_ua)["user-agent"], custom_ua)
    self.assertEqual(api_auth.build_mssdk_headers(user_agent=custom_ua)["user-agent"], custom_ua)

    hdrs = api_auth.build_xhr_headers(
      "POST",
      referer="https://www.douyin.com/?recommend=1",
      uifid="uif1",
      cookie_str="sessionid=s1",
      has_form=True,
      csrf_token="csrf_tok",
      session_dtrait="d0_a_b",
    )
    self.assertEqual(hdrs["user-agent"], api_sign.DEFAULT_USER_AGENT)
    self.assertEqual(hdrs["sec-ch-ua-platform"], '"Windows"')
    self.assertEqual(hdrs["uifid"], "uif1")
    self.assertEqual(hdrs["x-secsdk-csrf-token"], "csrf_tok")
    self.assertEqual(hdrs["x-tt-session-dtrait"], "d0_a_b")
    self.assertEqual(hdrs["origin"], "https://www.douyin.com")
    self.assertEqual(hdrs["content-type"], "application/x-www-form-urlencoded; charset=UTF-8")

    params = api_auth.build_platform_params(webid="7300001", uifid="uif1", verify_fp="verify_abc")
    self.assertEqual(params["pc_libra_divert"], "Windows")
    self.assertEqual(params["support_h265"], "1")
    self.assertEqual(params["support_dash"], "1")
    self.assertEqual(params["round_trip_time"], "0")
    self.assertEqual(params["webid"], "7300001")
    self.assertEqual(params["uifid"], "uif1")
    self.assertEqual(params["verifyFp"], "verify_abc")
    self.assertEqual(params["fp"], "verify_abc")


if __name__ == "__main__":
  unittest.main()
