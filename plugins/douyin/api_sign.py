"""抖音 Web 纯 Python 签名原语：SM3、a_bogus、x-secsdk-web-signature 与令牌生成。"""

from __future__ import annotations

import hashlib
import random
import re
import threading
import time
import urllib.parse
from typing import Any, Callable, Sequence

# Chrome 155 桌面端实录指纹基线
DEFAULT_USER_AGENT = (
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
  "AppleWebKit/537.36 (KHTML, like Gecko) "
  "Chrome/155.0.0.0 Safari/537.36"
)
DEFAULT_BROWSER_PROFILE: dict[str, Any] = {
  "ua": DEFAULT_USER_AGENT,
  "sec_ch_ua": '"Google Chrome";v="155", "Chromium";v="155", "Not(A:Brand";v="24"',
  "sec_ch_ua_platform": '"Windows"',
  "browser_name": "Chrome",
  "browser_version": "155.0.0.0",
  "engine_name": "Blink",
  "engine_version": "155.0.0.0",
  "os_name": "Windows",
  "os_version": "10",
  "platform": "Win32",
  "cpu_core_num": "20",
  "device_memory": "32",
  "screen_width": "2560",
  "screen_height": "1440",
  "accept_language": "zh-CN,zh;q=0.9,en;q=0.8,zh-TW;q=0.7,ja;q=0.6",
  "webgl_vendor": "Google Inc. (NVIDIA)",
  "webgl_renderer": "ANGLE (NVIDIA, NVIDIA GeForce RTX 5060 Ti (0x00002D04) Direct3D11 vs_5_0 ps_5_0, D3D11)",
  "geo": (2560, 1215, 2560, 1392, 2560, 1392, 2560, 1440),
}

# SM3 标准初始向量 (GM/T 0004-2012)
_SM3_IV: tuple[int, ...] = (
  0x7380166F, 0x4914B2B9, 0x172442D7, 0xDA8A0600,
  0xA96F30BC, 0x163138AA, 0xE38DEE4D, 0xB0FB0E4E,
)

# a_bogus 协议常量
_AB_SALT = "dhzx"
_AB_SDK_VERSION_CODE = 1
_AB_SDK_MINOR_FALLBACK = 12
_AB_HOST_CONFIGS: dict[str, dict[str, int]] = {
  "www.douyin.com": {"sdk_minor": 8, "l40": 132, "l41": 1, "l42": 1},
  "login.douyin.com": {"sdk_minor": 14, "l40": 0, "l41": 0, "l42": 0},
}
_AB_HOST_APP_IDS: dict[str, tuple[int, int]] = {
  "www.douyin.com": (6383, 11881),
  "live.douyin.com": (6383, 7571),
  "creator.douyin.com": (2906, 33638),
  "login.douyin.com": (6383, 6241),
}
_DEFAULT_HOST = "www.douyin.com"
_FORTNIGHT_EPOCH = 1721836800000
_DUMP_CLOSURE_TIME = 1720000000000
_DUMP_COUNTER_INIT = 2
_RC4_KEY_BYTE = 211
_FIXED_NOW = 1720000000000
_FIXED_RAND = 0.4142135623730951
_FIREFOX_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/117.0"
_ALPHABET_S3 = "ckdp1h4ZKsUB80/Mfvw36XIgR25+WQAlEi7NLboqYTOPuzmFjJnryx9HVGDaStCe"
_ALPHABET_S4 = "Dkdpgh2ZmsQB80/MfvV36XI1R45-WUAlEixNLwoqYTOPuzKFjJnry79HbGcaStCe"
_BROWSER_TABLE: tuple[tuple[str, tuple[str, ...]], ...] = (
  ("Huawei", (r"\bhuawei\b",)),
  ("Chrome", (r"(chrome)\/([\w.]+)(?!.*chromium)",)),
  ("Edge", (r"(edg|edge)\/([\w.]+)",)),
  ("Firefox", (r"\bfocus\/([\w.]+)", r"fxios\/([-\w.]+)", r"mobile vr; rv:([\w.]+)\).+firefox", r"(firefox)\/([\w.]+)")),
  ("IE", (r"(msie |trident.*rv:)([\w.]+)",)),
  ("Opera", (r"(opera|opr)\/([\w.]+)",)),
  ("Safari", (r"(safari)\/([\w.]+)(?!.*chrome)",)),
)
_BROWSER_OFFSET = {"Chrome": 0, "Firefox": 40, "Safari": 81, "Edge": 125, "Huawei": 170}
_A98_PERM: tuple[int, ...] = (
  34, 44, 56, 61, 73, 29, 70, 45, 35, 49, 38, 66, 51, 68, 28, 48, 64, 47,
  30, 71, 26, 55, 31, 69, 59, 40, 62, 63, 27, 72, 41, 74, 57, 52, 42, 39,
  33, 67, 53, 43, 65, 46, 36, 24, 60, 32, 79, 80, 84, 85,
)
_Z148_R_MASKS = (145, 66, 44)
_Z148_IN_MASKS = (110, 189, 211)

# x-secsdk-web-signature 协议常量
_WEBSIGN_CONST = "A96D855A08C0A9707F8BEF0D9A527E4E"
_WEBSIGN_ENCODE_SAFE = "!*'()"
_WEBSIGN_SIG_KEY = "x-secsdk-web-signature"
_WEBSIGN_TS_KEY = "timestamp"
PROTECTED_PATHS_GET: frozenset[str] = frozenset({
  "/aweme/v1/web/aweme/detail/",
  "/aweme/v1/web/aweme/post/",
  "/aweme/v1/web/aweme/favorite/",
  "/aweme/v1/web/aweme/listcollection/",
  "/aweme/v1/web/mix/aweme/",
  "/aweme/v1/web/tab/feed/",
  "/aweme/v1/web/mix/list/",
  "/aweme/v1/web/music/aweme/",
  "/aweme/v1/web/music/list/",
  "/aweme/v1/web/mix/detail/",
  "/aweme/v1/web/mix/listcollection/",
  "/aweme/v1/web/music/detail/",
  "/aweme/v1/web/collects/list/",
  "/aweme/v1/web/collects/video/list/",
})
PROTECTED_PATHS_POST: frozenset[str] = frozenset({
  "/aweme/v1/web/aweme/detail/",
  "/aweme/v1/web/aweme/post/",
  "/aweme/v1/web/aweme/favorite/",
  "/aweme/v1/web/aweme/listcollection/",
  "/aweme/v1/web/mix/aweme/",
  "/aweme/v1/web/tab/feed/",
})

_SV_CHARSET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"
_MS_FALLBACK_CHARSET = "ABCDEFGHIGKLMNOPQRSTUVWXYZabcdefghigklmnopqrstuvwxyz0123456789="


def _rotl32(x: int, n: int) -> int:
  n &= 31
  x &= 0xFFFFFFFF
  return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF


def _sm3_cf(v: list[int], block: bytes) -> list[int]:
  w = [int.from_bytes(block[i * 4 : i * 4 + 4], "big") for i in range(16)]
  for j in range(16, 68):
    x = w[j - 16] ^ w[j - 9] ^ _rotl32(w[j - 3], 15)
    p1 = x ^ _rotl32(x, 15) ^ _rotl32(x, 23)
    w.append((p1 ^ _rotl32(w[j - 13], 7) ^ w[j - 6]) & 0xFFFFFFFF)
  w1 = [(w[j] ^ w[j + 4]) & 0xFFFFFFFF for j in range(64)]

  a, b, c, d, e, f, g, h = v
  for j in range(64):
    tj = 0x79CC4519 if j < 16 else 0x7A879D8A
    ss1 = _rotl32((_rotl32(a, 12) + e + _rotl32(tj, j)) & 0xFFFFFFFF, 7)
    ss2 = ss1 ^ _rotl32(a, 12)
    ff = (a ^ b ^ c) if j < 16 else ((a & b) | (a & c) | (b & c))
    gg = (e ^ f ^ g) if j < 16 else ((e & f) | ((~e & 0xFFFFFFFF) & g))
    tt1 = (ff + d + ss2 + w1[j]) & 0xFFFFFFFF
    tt2 = (gg + h + ss1 + w[j]) & 0xFFFFFFFF
    d, c, b, a = c, _rotl32(b, 9), a, tt1
    h, g, f = g, _rotl32(f, 19), e
    e = tt2 ^ _rotl32(tt2, 9) ^ _rotl32(tt2, 17)
  return [(x ^ y) & 0xFFFFFFFF for x, y in zip((a, b, c, d, e, f, g, h), v)]


def sm3_hash(msg: bytes | str) -> bytes:
  """计算 SM3 哈希摘要（32 字节）。"""
  raw = msg.encode("utf-8") if isinstance(msg, str) else bytes(msg)
  buf = bytearray(raw)
  bit_len = len(buf) * 8
  buf.append(0x80)
  while len(buf) % 64 != 56:
    buf.append(0x00)
  buf += bit_len.to_bytes(8, "big")
  v = list(_SM3_IV)
  for offset in range(0, len(buf), 64):
    v = _sm3_cf(v, bytes(buf[offset : offset + 64]))
  return b"".join(word.to_bytes(4, "big") for word in v)


def sm3_hex(msg: bytes | str) -> str:
  return sm3_hash(msg).hex()


def _b64_custom(data: Sequence[int], alphabet: str) -> str:
  out: list[str] = []
  n = len(data)
  for i in range(0, n, 3):
    b0 = data[i]
    b1 = data[i + 1] if i + 1 < n else 0
    b2 = data[i + 2] if i + 2 < n else 0
    v = (b0 << 16) | (b1 << 8) | b2
    out.append(alphabet[(v >> 18) & 63])
    out.append(alphabet[(v >> 12) & 63])
    out.append(alphabet[(v >> 6) & 63] if i + 1 < n else "=")
    out.append(alphabet[v & 63] if i + 2 < n else "=")
  return "".join(out)


def _rc4_variant(key: Sequence[int], data: Sequence[int]) -> list[int]:
  sbox = [255 - x for x in range(256)]
  j = 0
  klen = len(key)
  for i in range(256):
    j = (j * sbox[i] + j + key[i % klen]) % 256
    sbox[i], sbox[j] = sbox[j], sbox[i]
  out: list[int] = []
  i = j = 0
  for b in data:
    i = (i + 1) % 256
    j = (j + sbox[i]) % 256
    sbox[i], sbox[j] = sbox[j], sbox[i]
    out.append(b ^ sbox[(sbox[i] + sbox[j]) % 256])
  return out


def _str_to_bytes(s: str) -> list[int]:
  out: list[int] = []
  for ch in s:
    c = ord(ch)
    if c & 65280:
      out.append(c >> 8)
      out.append(c & 255)
    else:
      out.append(c)
  return out


def _le_bytes(value: int, count: int) -> list[int]:
  return [(int(value) >> (8 * i)) & 255 for i in range(count)]


def _z146_blend(c0: int, c1: int, r0: int, r1: int) -> list[int]:
  return [
    (r0 & 170) | (c0 & 85),
    (r0 & 85) | (c0 & 170),
    (r1 & 170) | (c1 & 85),
    (r1 & 85) | (c1 & 170),
  ]


def _z148_expand(arr: list[int], rand_fn: Callable[[], float]) -> list[int]:
  out: list[int] = []
  i, n = 0, len(arr)
  while i < n:
    if i + 2 < n:
      r = int(rand_fn() * 1000) & 255
      b0 = (r & _Z148_R_MASKS[0]) | (arr[i] & _Z148_IN_MASKS[0])
      b1 = (r & _Z148_R_MASKS[1]) | (arr[i + 1] & _Z148_IN_MASKS[1])
      b2 = (r & _Z148_R_MASKS[2]) | (arr[i + 2] & _Z148_IN_MASKS[2])
      b3 = (arr[i] & _Z148_R_MASKS[0]) | (arr[i + 1] & _Z148_R_MASKS[1]) | (arr[i + 2] & _Z148_R_MASKS[2])
      out.extend((b0, b1, b2, b3))
    else:
      out.append(arr[i])
      if i + 1 < n and arr[i + 1]:
        out.append(arr[i + 1])
    i += 3
  return out


def _escape_digest(digest: bytes, idx: int, reserved: int, fallback: int, force: bool) -> int:
  v = digest[idx] if idx < len(digest) else fallback
  while v == reserved:
    idx += 1
    v = digest[idx] if idx < len(digest) else fallback
  return reserved if force else v


def _browser_name(ua: str) -> str:
  for name, regs in _BROWSER_TABLE:
    if any(re.search(p, ua, re.I) for p in regs):
      return name
  return "Other"


def _counter_bucket(counter: int) -> int:
  if counter > 10745:
    return 3
  if counter > 1283:
    return 4
  if counter > 139:
    return 5
  return 6


class ABogusSigner:
  """线程安全的抖音 Web a_bogus 纯 Python 签名器（对齐 bdms 1.0.1.19-fix.01）。"""

  def __init__(self, *, fixed: bool = False, ua: str | None = None, fixed_now_ms: int | None = None,
    fixed_rand_seq: Sequence[float] | None = None, fixed_counter: int | None = None) -> None:
    self.fixed = bool(fixed)
    self.ua = str(ua or (_FIREFOX_UA if self.fixed else DEFAULT_BROWSER_PROFILE["ua"]))
    self.counter = int(fixed_counter) if fixed_counter is not None else _DUMP_COUNTER_INIT
    self._fixed_now_ms = None if fixed_now_ms is None else int(fixed_now_ms)
    self._fixed_rand_seq = [float(v) for v in fixed_rand_seq] if fixed_rand_seq is not None else None
    self.geo: tuple[int, ...] = tuple(DEFAULT_BROWSER_PROFILE["geo"])
    self.offset_name = "Firefox" if self.fixed else _browser_name(self.ua)
    self._lock = threading.Lock()

  def sign_query(self, query: str, body: str = "", *, host: str = _DEFAULT_HOST) -> str:
    eff_host = host or _DEFAULT_HOST
    aid, page_id = _AB_HOST_APP_IDS.get(eff_host, _AB_HOST_APP_IDS[_DEFAULT_HOST])
    hcfg = _AB_HOST_CONFIGS.get(eff_host, {})

    with self._lock:
      self.counter += 1
      counter = self.counter

    rand_idx = 0

    def _rand() -> float:
      nonlocal rand_idx
      if self._fixed_rand_seq is not None and rand_idx < len(self._fixed_rand_seq):
        val = self._fixed_rand_seq[rand_idx]
        rand_idx += 1
        return val
      return _FIXED_RAND if self.fixed else random.random()

    t = self._fixed_now_ms if self._fixed_now_ms is not None else (_FIXED_NOW if self.fixed else int(time.time() * 1000))
    v129 = hcfg.get("sdk_version", _AB_SDK_VERSION_CODE)
    v14 = hcfg.get("sdk_minor", _AB_SDK_MINOR_FALLBACK)
    h1 = sm3_hash(sm3_hash((query + _AB_SALT).encode("utf-8")))
    h2 = sm3_hash(sm3_hash((body + _AB_SALT).encode("utf-8")))
    ua_key = [v129 // 256, v129 % 256, v14 % 256]
    ua_cipher = _rc4_variant(ua_key, [ord(c) for c in self.ua.strip()])
    h_ua = sm3_hash(_b64_custom(ua_cipher, _ALPHABET_S3).encode("utf-8"))

    flags = 1 | (int(self.fixed) << 2) | (int(_browser_name(self.ua) == "Firefox") << 5)
    closure_t = _DUMP_CLOSURE_TIME if self.fixed else t
    slots: dict[int, int] = {
      24: 41,
      26: int((t - _FORTNIGHT_EPOCH) / 1000 / 60 / 60 / 24 / 14),
      27: _counter_bucket(counter),
      28: (t - closure_t + 3) & 255 if closure_t > 0 else 2,
      40: hcfg.get("l40", 0),
      41: hcfg.get("l41", 0),
      42: hcfg.get("l42", 0),
      43: 0,
      48: h1[9], 49: h1[18], 51: _escape_digest(h1, 3, 11, 12, bool(flags & 2)),
      52: h2[10], 53: h2[19], 55: _escape_digest(h2, 4, 8, 9, bool(flags & 4)),
      56: h_ua[11], 57: h_ua[21], 59: _escape_digest(h_ua, 5, 12, 13, bool(flags & 8)),
      66: 3,
    }
    for i, b in enumerate(_le_bytes(t, 6)):
      slots[29 + i] = b
    slots[35], slots[36] = _le_bytes(v129, 2)
    slots[38], slots[39] = _le_bytes(flags, 2)
    for i, b in enumerate(_le_bytes(v14, 4)):
      slots[44 + i] = b
    for i, b in enumerate(_le_bytes(t - 1, 6)):
      slots[60 + i] = b
    for i, b in enumerate(_le_bytes(page_id, 4)):
      slots[67 + i] = b
    for i, b in enumerate(_le_bytes(aid, 4)):
      slots[71 + i] = b

    geo_bytes = _str_to_bytes("|".join([str(v) for v in self.geo] + ["Win32"]))
    slots[79], slots[80] = _le_bytes(len(geo_bytes), 2)
    tail_bytes = _str_to_bytes(f"{(t + 3) & 255},")
    slots[84], slots[85] = _le_bytes(len(tail_bytes), 2)

    v6 = _rand() * 65535
    a8 = _z146_blend(1, 0, int(v6) & 255, (int(v6) >> 8) & 255)
    _rand()
    if flags & 64:
      r144 = int(_rand() * 109)
      z144 = r144 + 110 + (r144 % 2)
    else:
      r144 = int(_rand() * 240)
      z144 = r144 + (r144 % 2) + 1 if r144 > 109 else r144
    z145 = (int(_rand() * 255) & 77) | 2 | 16 | 32 | 128
    a8 += _z146_blend(1, 0, z144, z145)

    chk = 0
    for b in a8 + [slots[s] for s in (
      24, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 38, 39, 40, 41, 42, 43,
      44, 45, 46, 47, 48, 49, 51, 52, 53, 55, 56, 57, 59, 60, 61, 62, 63, 64,
      65, 66, 67, 68, 69, 70, 71, 72, 73, 74, 79, 80, 84, 85,
    )]:
      chk ^= b
    chk32 = chk & 0xFFFFFFFF
    chk_signed = chk32 - 0x100000000 if chk32 >= 0x80000000 else chk32

    a98 = [slots[s] for s in _A98_PERM] + geo_bytes + tail_bytes + [chk_signed]
    hr0 = int(_rand() * 65535) & 255
    hr1 = int(_rand() * 40) + _BROWSER_OFFSET.get(self.offset_name, 210)
    prefix = _z146_blend(3, 82, hr0, hr1)
    plain = a8 + _z148_expand(a98, _rand)
    cipher = _rc4_variant([_RC4_KEY_BYTE], [x & 0xFFFF for x in plain])
    return _b64_custom(prefix + [c & 255 for c in cipher], _ALPHABET_S4)


_default_signer = ABogusSigner(fixed=False)


def generate_a_bogus(query: str, body: str = "", *, host: str = _DEFAULT_HOST) -> str:
  """为指定 query/body 生成抖音 Web a_bogus 签名。"""
  return _default_signer.sign_query(query, body, host=host)


def _encode_uri_component(value: str) -> str:
  return urllib.parse.quote(str(value), safe=_WEBSIGN_ENCODE_SAFE, encoding="utf-8")


def canonical_websign_query(query: str) -> str:
  parts: list[str] = []
  for pair in query.split("&"):
    if not pair:
      continue
    key, value = pair.split("=", 1) if "=" in pair else (pair, "")
    key = urllib.parse.unquote_plus(key, encoding="utf-8", errors="replace")
    value = urllib.parse.unquote_plus(value, encoding="utf-8", errors="replace")
    parts.append(f"{key}={_encode_uri_component(value)}")
  return "&".join(parts)


def sign_web_url(url: str, *, ts: int | None = None, uifid: str = "") -> str:
  """为受 secsdk webSign 保护的抖音接口 URL 附加规范化 timestamp 与 x-secsdk-web-signature。"""
  base, _, raw_query = url.partition("?")
  kept = [p for p in raw_query.split("&") if p and p.split("=", 1)[0] not in (_WEBSIGN_TS_KEY, _WEBSIGN_SIG_KEY)]
  canon = canonical_websign_query("&".join(kept))

  names = [p.split("=", 1)[0] for p in canon.split("&") if p]
  if "uifid" not in names and uifid:
    enc_uifid = _encode_uri_component(uifid)
    canon = f"{canon}&uifid={enc_uifid}" if canon else f"uifid={enc_uifid}"

  eff_ts = int(time.time()) if ts is None else int(ts)
  signed_query = f"{canon}&{_WEBSIGN_TS_KEY}={eff_ts}" if canon else f"{_WEBSIGN_TS_KEY}={eff_ts}"

  uifid_val = ""
  for pair in signed_query.split("&"):
    if pair.startswith("uifid="):
      uifid_val = urllib.parse.unquote_plus(pair[6:], encoding="utf-8", errors="replace")
      break
  if not uifid_val and uifid:
    uifid_val = uifid

  plain = f"{uifid_val}_{eff_ts}_{_WEBSIGN_CONST}_{signed_query}"
  sig = hashlib.md5(plain.encode("utf-8")).hexdigest()
  return f"{base}?{signed_query}&{_WEBSIGN_SIG_KEY}={sig}"


def is_websign_protected(path: str, method: str = "GET") -> bool:
  table = PROTECTED_PATHS_POST if str(method).upper() == "POST" else PROTECTED_PATHS_GET
  return path in table


def splice_url(params: dict[str, Any]) -> str:
  """按浏览器 URLSearchParams 规则拼接查询或表单串（`/` 编码为 `%2F`）。"""
  parts = [
    f"{k}={urllib.parse.quote('' if v is None else str(v), safe='')}"
    for k, v in params.items()
  ]
  return "&".join(parts)


def generate_s_v_web_id(*, timestamp_ms: int | None = None, rng: random.Random | None = None) -> str:
  """生成 s_v_web_id（同时用于 verifyFp / fp）。"""
  n = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
  ts36 = ""
  if n <= 0:
    ts36 = "0"
  else:
    while n:
      n, rem = divmod(n, 36)
      ts36 = _BASE36[rem] + ts36
  src = rng if rng is not None else random.SystemRandom()

  def _rnd(k: int) -> str:
    return "".join(src.choice(_SV_CHARSET) for _ in range(k))

  groups = [_rnd(8), _rnd(4), "4" + _rnd(3), src.choice("89ab") + _rnd(3), _rnd(12)]
  return f"verify_{ts36}_{'_'.join(groups)}"


def generate_fallback_ms_token(length: int = 107, *, rng: random.Random | None = None) -> str:
  """动态交换失败时的 msToken 随机兜底串。"""
  src = rng if rng is not None else random.SystemRandom()
  return "".join(src.choice(_MS_FALLBACK_CHARSET) for _ in range(max(16, int(length))))


def generate_fake_webid(length: int = 19, *, rng: random.Random | None = None) -> str:
  """引导阶段或设备号查询失败时的数字 webid 兜底串。"""
  src = rng if rng is not None else random.SystemRandom()
  return "".join(src.choice("0123456789") for _ in range(max(8, int(length))))


__all__ = [
  "ABogusSigner",
  "DEFAULT_BROWSER_PROFILE",
  "DEFAULT_USER_AGENT",
  "PROTECTED_PATHS_GET",
  "PROTECTED_PATHS_POST",
  "canonical_websign_query",
  "generate_a_bogus",
  "generate_fake_webid",
  "generate_fallback_ms_token",
  "generate_s_v_web_id",
  "is_websign_protected",
  "sign_web_url",
  "sm3_hash",
  "sm3_hex",
  "splice_url",
]
