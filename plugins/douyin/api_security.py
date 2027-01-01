"""抖音 Web 安全协议载荷生成：mssdk msToken strData 与写接口 x-tt-session-dtrait。"""

from __future__ import annotations

import base64
import json
import math
import os
import random
import time
import uuid
from typing import Any, Callable

try:
  from .api_sign import DEFAULT_BROWSER_PROFILE
except ImportError:
  from api_sign import DEFAULT_BROWSER_PROFILE

_PROFILES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "api_profiles.json")
_PROFILES_CACHE: dict[str, Any] | None = None

_STRDATA_ALPHABET = "Dkdpgh4ZKsQB80/Mfvw36XI1R25+WUAlEi7NLboqYTOPuzmFjJnryx9HVGcaStCe"
_DTRAIT_STR_TAGS = {n: (31 + n if n <= 33 else 71) for n in range(1, 35)}
_V8_EXPM1_1 = 1.7182818284590453
DEFAULT_TRAIT_SDK_VERSION = "1.0.0.16"
BUILTIN_TRAIT_PK1_VERSION = "d0"
_BUILTIN_TRAIT_PK1_B64 = (
  "LS0tLS1CRUdJTiBSU0EgUFVCTElDIEtFWS0tLS0tCk1JSUJDZ0tDQVFFQTQrZHZ2WTd1"
  "TStvcGMrbkxHL0R1bVNlRm83YVZjSW0xTE8rbVVJcldwclJ6UDBhMUdwRVEKNHF0TzlN"
  "UmYvbHdFSXgzOCs0Qlo0WE9HemV2VnR1VXZmSU9VRTdBVHRRVzdGS0pmNVBuU0xDSTYv"
  "azB2bDFGQwpMVVNWbUVQNnFQSnJJalo0elhvcWkzeXVOWisxb2RiUkEvL0dIZ2NnU3l5"
  "eWFMcXp3amtwV0dYb3VNWW12WXNTCnBway9mdjJFV0FCc3RQTnhXYTRFT0JDYWRUVVBr"
  "WE5RNzZOQkVQOXh6ZkpTMjB3aUR2MW9TL3ZLdnJTVXBXY0oKbmF6a2tCdnFRYmJBcVZi"
  "UUZURi9EUGlrcHB1NlpUNmxHSVh2SktDcmVlRmlIQTJxSzZ0UzE4U1dWSFc5QVJ6MQor"
  "cGpCMWVxSUlZdG9oV3BUMkI0ME9DNE84dFZlQkFuYmlRSURBUUFCCi0tLS0tRU5EIFJT"
  "QSBQVUJMSUMgS0VZLS0tLS0="
)


def _load_profiles() -> dict[str, Any]:
  global _PROFILES_CACHE
  if _PROFILES_CACHE is None:
    with open(_PROFILES_PATH, "r", encoding="utf-8") as f:
      raw = json.load(f)
    dtrait = dict(raw["dtrait"])
    dtrait["bools"] = {int(k): bool(v) for k, v in (dtrait.get("bools") or {}).items()}
    dtrait["render_hashes"] = {int(k): int(v) for k, v in (dtrait.get("render_hashes") or {}).items()}
    _PROFILES_CACHE = {"mstoken": raw["mstoken"], "dtrait": dtrait}
  return _PROFILES_CACHE


def _rc4_std(key: bytes, data: bytes) -> bytes:
  s = list(range(256))
  j = 0
  klen = len(key)
  for i in range(256):
    j = (j + s[i] + key[i % klen]) & 255
    s[i], s[j] = s[j], s[i]
  out = bytearray(len(data))
  i = j = 0
  for idx, b in enumerate(data):
    i = (i + 1) & 255
    j = (j + s[i]) & 255
    s[i], s[j] = s[j], s[i]
    out[idx] = b ^ s[(s[i] + s[j]) & 255]
  return bytes(out)


def _b64_strdata(data: bytes) -> str:
  out: list[str] = []
  n = len(data)
  for i in range(0, n, 3):
    b0 = data[i]
    b1 = data[i + 1] if i + 1 < n else 0
    b2 = data[i + 2] if i + 2 < n else 0
    trip = (b0 << 16) | (b1 << 8) | b2
    out.append(_STRDATA_ALPHABET[(trip >> 18) & 63])
    out.append(_STRDATA_ALPHABET[(trip >> 12) & 63])
    out.append(_STRDATA_ALPHABET[(trip >> 6) & 63] if i + 1 < n else "=")
    out.append(_STRDATA_ALPHABET[trip & 63] if i + 2 < n else "=")
  return "".join(out)


def build_mstoken_report_body(*, aid: int = 6383, page_id: int = 6241, fixed_nonce: int | None = None,
  fixed_timestamp: int | None = None, fixed_uuid: str | None = None,
  fixed_collect_time: int | float | None = None) -> str:
  """构造 mssdk `/web/r/token` 上报 JSON 封包（对齐新版 nWID/wID 协议）。"""
  data = _load_profiles()["mstoken"]
  prof = DEFAULT_BROWSER_PROFILE
  n = json.loads(json.dumps(data["nWID"]))
  w, h = int(prof["screen_width"]), int(prof["screen_height"])
  g = prof["geo"]
  n["screen"].update({"height": h, "width": w, "availHeight": g[5], "availWidth": g[4], "availTop": 0, "availLeft": 0})
  n["navigator"]["hardwareConcurrency"] = int(prof["cpu_core_num"])
  n["navigator"]["userAgent"] = prof["ua"]
  n["webgl"]["renderer"] = prof["webgl_renderer"]
  n["webgl"]["vendor"] = prof["webgl_vendor"]
  audio = n.get("audio") or {}
  ac = audio.get("audioContext") or {}
  ac["state"] = "running"
  audio["audioContext"] = ac
  n["audio"] = audio

  ms_version = n.pop("ms_version", "0.0.0.1")
  req_uuid = fixed_uuid if fixed_uuid is not None else str(uuid.uuid4())
  collect_time = fixed_collect_time if fixed_collect_time is not None else round(random.uniform(40, 160), 10)
  n["custom"] = json.dumps(
    {"version": ms_version, "fxgDid": "", "uuid": req_uuid, "collectTime": collect_time, "aid": aid, "pageId": page_id},
    ensure_ascii=False,
    separators=(",", ":"),
  )
  n["ms_version"] = ms_version
  plaintext = json.dumps({"nWID": n, "wID": data["wID"]}, ensure_ascii=False, separators=(",", ":"))
  nonce = random.randint(0, 255) if fixed_nonce is None else int(fixed_nonce)
  ts = int(time.time() * 1000) if fixed_timestamp is None else int(fixed_timestamp)
  raw_strdata = bytes((0x41, nonce)) + _rc4_std(bytes((nonce,)), plaintext.encode("utf-8"))
  envelope = {
    "magic": 538969122,
    "version": 1,
    "dataType": 8,
    "strData": _b64_strdata(raw_strdata),
    "tspFromClient": ts,
    "ulr": 0,
  }
  return json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))


def _js_number_to_str(x: float) -> str:
  if x != x:
    return "NaN"
  if x == math.inf:
    return "Infinity"
  if x == -math.inf:
    return "-Infinity"
  if x == 0:
    return "0"
  sign = "-" if x < 0 else ""
  r = repr(abs(x))
  if "e" in r:
    mant, exp_s = r.split("e")
    exp = int(exp_s)
    digits = mant.replace(".", "").rstrip("0") or "0"
    n = exp + (1 if "." not in mant else len(mant.split(".")[0]))
  elif "." in r:
    ip, fp = r.split(".")
    if ip == "0":
      stripped = fp.lstrip("0")
      n = -(len(fp) - len(stripped))
      digits = stripped.rstrip("0") or "0"
    else:
      digits = (ip + fp).rstrip("0") or "0"
      n = len(ip)
  else:
    digits = r.rstrip("0") or "0"
    n = len(r)
  k = len(digits)
  if k <= n <= 21:
    s = digits + "0" * (n - k)
  elif 0 < n <= 21:
    s = digits[:n] + "." + digits[n:]
  elif -6 < n <= 0:
    s = "0." + "0" * (-n) + digits
  else:
    e = n - 1
    s = digits[0] + ("." + digits[1:] if k > 1 else "") + f"e{'+' if e >= 0 else '-'}{abs(e)}"
  return sign + s


def _murmur3_32(s: str | bytes, seed: int = 0) -> int:
  data = s.encode("utf-8") if isinstance(s, str) else s
  c1, c2 = 0xCC9E2D51, 0x1B873593
  h = seed & 0xFFFFFFFF
  n = len(data) // 4 * 4
  for i in range(0, n, 4):
    k = int.from_bytes(data[i : i + 4], "little")
    k = (k * c1) & 0xFFFFFFFF
    k = ((k << 15) | (k >> 17)) & 0xFFFFFFFF
    k = (k * c2) & 0xFFFFFFFF
    h ^= k
    h = ((h << 13) | (h >> 19)) & 0xFFFFFFFF
    h = (h * 5 + 0xE6546B64) & 0xFFFFFFFF
  k = 0
  for i, b in enumerate(data[n:]):
    k |= b << (8 * i)
  if data[n:]:
    k = (k * c1) & 0xFFFFFFFF
    k = ((k << 15) | (k >> 17)) & 0xFFFFFFFF
    k = (k * c2) & 0xFFFFFFFF
    h ^= k
  h ^= len(data)
  h ^= h >> 16
  h = (h * 0x85EBCA6B) & 0xFFFFFFFF
  h ^= h >> 13
  h = (h * 0xC2B2AE35) & 0xFFFFFFFF
  h ^= h >> 16
  return h


def build_dtrait_blob(profile: dict[str, Any] | None = None, *, access_type: int = 0) -> str:
  """生成 x-tt-session-dtrait 内层设备特征 blob（Base64）。"""
  p = profile if profile is not None else _load_profiles()["dtrait"]
  j = _js_number_to_str
  tan_v = math.tan(-1e300)
  atanh_v = math.atanh(0.5)
  atanh_pf = math.log((1 + 0.5) / (1 - 0.5)) / 2
  cos_v = math.cos(10.000000000123)
  sin_v = math.sin(-1e300)
  pow_pi = math.pow(math.pi, -100)
  computed: dict[int, str] = {
    11: f"{j(tan_v)},{j(atanh_v)},{j(atanh_pf)},{j(cos_v)}",
    12: f"{j(_V8_EXPM1_1)},{j(pow_pi)},{j(sin_v)},{j(tan_v)}",
    14: f"{p['downlink']},{p['effective_type']}",
    15: f"{p['language']},{','.join(p['languages'])}",
    16: f"{','.join(p['str16_list'])},{p['vendor']}",
    17: f"{p['platform']},{p['str17_tail']}",
    18: ",".join(p["str18_list"]),
    19: p["ua"],
    27: f"{p['locale']}+{p['timezone']}",
    28: p["notification_permission"],
    29: f"{p['str29_head']},{p['device_memory']},{p['hardware_concurrency']},{p['max_touch_points']}",
    30: f"{p['avail_height']},{p['avail_left']},{p['avail_top']},{p['avail_width']}",
    31: f"{p['screen_height']},{p['screen_width']}",
    32: f"{p['color_depth']},{p['pixel_depth']},{p['device_pixel_ratio']}",
  }
  if "hook_score" in p:
    computed[34] = p["hook_score"]

  values = dict(p["render_hashes"])
  for idx, text in computed.items():
    values[idx] = _murmur3_32(text)

  bools: dict[int, bool] = p.get("bools") or {}
  bool_buf = bytearray((max(bools) // 32 + 1) * 5) if bools else bytearray()
  for idx in sorted(bools):
    if idx % 32 == 0:
      bool_buf[5 * (idx // 32)] = idx // 8
    if bools[idx]:
      pos = 5 * (idx // 32 + 1) - (idx % 32) // 8 - 1
      bool_buf[pos] |= 1 << (idx % 8)

  body = bytearray()
  for idx in range(1, 35):
    body.append(_DTRAIT_STR_TAGS[idx])
    body += values[idx].to_bytes(4, "big")

  head = (
    ((p.get("reserved", 0) & 0x3) << 6)
    | ((p.get("dtrait_type", 1) & 0x1) << 5)
    | ((access_type & 0x1) << 4)
    | (p.get("version", 0) & 0xF)
  )
  return base64.b64encode(bytes((head,)) + bytes(bool_buf) + bytes(body)).decode("ascii")


def _der_len(buf: bytes, i: int) -> tuple[int, int]:
  n = buf[i]
  i += 1
  if n < 0x80:
    return n, i
  k = n & 0x7F
  return int.from_bytes(buf[i : i + k], "big"), i + k


def _parse_rsa_public_key(pem: str) -> tuple[int, int]:
  body = "".join(line for line in pem.strip().splitlines() if "-----" not in line)
  der = base64.b64decode(body)
  if der[0] != 0x30:
    raise ValueError("invalid DER SEQUENCE")
  _, i = _der_len(der, 1)
  if der[i] != 0x02:
    raise ValueError("missing RSA modulus")
  ln, i = _der_len(der, i + 1)
  n = int.from_bytes(der[i : i + ln], "big")
  i += ln
  if der[i] != 0x02:
    raise ValueError("missing RSA exponent")
  le, i = _der_len(der, i + 1)
  e = int.from_bytes(der[i : i + le], "big")
  return n, e


def _rsa_encrypt_pkcs1v15(n: int, e: int, message: bytes, randbytes: Callable[[int], bytes]) -> bytes:
  k = (n.bit_length() + 7) // 8
  ps_len = k - len(message) - 3
  ps = bytearray()
  while len(ps) < ps_len:
    ps.extend(b for b in randbytes(ps_len - len(ps)) if b != 0)
  em = b"\x00\x02" + bytes(ps[:ps_len]) + b"\x00" + message
  return pow(int.from_bytes(em, "big"), e, n).to_bytes(k, "big")


def _aes_cbc_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
  pad = 16 - (len(plaintext) % 16)
  padded = plaintext + bytes((pad,)) * pad
  try:
    from Crypto.Cipher import AES  # type: ignore[import-untyped]

    return AES.new(key, AES.MODE_CBC, iv=iv).encrypt(padded)
  except ImportError:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # type: ignore[import-untyped]

    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return enc.update(padded) + enc.finalize()


_BUILTIN_RSA_KEY: tuple[int, int] | None = None


def _builtin_rsa_key() -> tuple[int, int]:
  global _BUILTIN_RSA_KEY
  if _BUILTIN_RSA_KEY is None:
    pem = base64.b64decode(_BUILTIN_TRAIT_PK1_B64).decode("ascii")
    _BUILTIN_RSA_KEY = _parse_rsa_public_key(pem)
  return _BUILTIN_RSA_KEY


def build_session_dtrait(path: str, dtrait_blob: str | None = None, *, timestamp: int | None = None,
  sdk_version: str = DEFAULT_TRAIT_SDK_VERSION, randbytes: Callable[[int], bytes] | None = None,
  session_material: tuple[str, bytes] | None = None,
  return_material: bool = False) -> str | tuple[str, tuple[str, bytes]]:
  """按请求 pathname 构造写接口所需的 x-tt-session-dtrait 安全头。"""
  rng_bytes = randbytes or os.urandom
  blob = dtrait_blob if dtrait_blob else build_dtrait_blob()
  if session_material is not None:
    key_hex, enc_key = session_material
    iv = rng_bytes(16)
  else:
    key_hex = rng_bytes(16).hex()
    iv = rng_bytes(16)
    n, e = _builtin_rsa_key()
    enc_key = _rsa_encrypt_pkcs1v15(n, e, key_hex.encode("ascii"), rng_bytes)

  payload = {
    "dtrait": blob,
    "timestamp": int(time.time()) if timestamp is None else int(timestamp),
    "sdkVersion": sdk_version or DEFAULT_TRAIT_SDK_VERSION,
    "path": path,
  }
  plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
  cipher = _aes_cbc_encrypt(bytes.fromhex(key_hex), iv, plaintext)
  header = (
    f"{BUILTIN_TRAIT_PK1_VERSION}_"
    f"{base64.b64encode(enc_key).decode('ascii')}_"
    f"{base64.b64encode(iv + cipher).decode('ascii')}"
  )
  return (header, (key_hex, enc_key)) if return_material else header


__all__ = [
  "BUILTIN_TRAIT_PK1_VERSION",
  "DEFAULT_TRAIT_SDK_VERSION",
  "build_dtrait_blob",
  "build_mstoken_report_body",
  "build_session_dtrait",
]
