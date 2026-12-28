"""抖音 Web a_bogus / msToken / verifyFp 纯 Python 签名生成器。"""

from __future__ import annotations

import random
import string
import time
from typing import Sequence

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_SCREEN_FP = "1920|1080|1920|1040|1920|1040|1920|1080|Win32"
DEFAULT_SALT = "cus"
DEFAULT_AID = 6383
DEFAULT_PAGE_ID = 6241

# SM3 标准初始向量与轮常量 (GM/T 0004-2012)
_SM3_IV: tuple[int, ...] = (
    0x7380166F,
    0x4914B2B9,
    0x172442D7,
    0xDA8A0600,
    0xA96F30BC,
    0x163138AA,
    0xE38DEE4D,
    0xB0FB0E4E,
)
_SM3_T0 = 0x79CC4519
_SM3_T1 = 0x7A879D8A

# 抖音自定义 Base64 字符表
_ALPHABET_S3 = "ckdp1h4ZKsUB80/Mfvw36XIgR25+WQAlEi7NLboqYTOPuzmFjJnryx9HVGDaStCe"
_ALPHABET_S4 = "Dkdpgh4ZKsQB80/Mfvw36XI1R25-WUAlEi7NLboqYTOPuzmFjJnryx9HVGcaStCe"
_MS_TOKEN_CHARS = string.ascii_letters + string.digits + "_-"
_VERIFY_FP_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_BASE36_CHARS = "0123456789abcdefghijklmnopqrstuvwxyz"


def _rotl32(x: int, n: int) -> int:
    n &= 31
    return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF


def _p0(x: int) -> int:
    return x ^ _rotl32(x, 9) ^ _rotl32(x, 17)


def _p1(x: int) -> int:
    return x ^ _rotl32(x, 15) ^ _rotl32(x, 23)


def _sm3_cf(v: list[int], block: bytes) -> list[int]:
    w = [int.from_bytes(block[i * 4 : i * 4 + 4], "big") for i in range(16)]
    for j in range(16, 68):
        w.append(
            _p1(w[j - 16] ^ w[j - 9] ^ _rotl32(w[j - 3], 15))
            ^ _rotl32(w[j - 13], 7)
            ^ w[j - 6]
        )
    w_prime = [w[j] ^ w[j + 4] for j in range(64)]

    a, b, c, d, e, f, g, h = v
    for j in range(64):
        tj = _SM3_T0 if j < 16 else _SM3_T1
        ss1 = _rotl32((_rotl32(a, 12) + e + _rotl32(tj, j)) & 0xFFFFFFFF, 7)
        ss2 = ss1 ^ _rotl32(a, 12)
        if j < 16:
            ff = a ^ b ^ c
            gg = e ^ f ^ g
        else:
            ff = (a & b) | (a & c) | (b & c)
            gg = (e & f) | ((~e & 0xFFFFFFFF) & g)
        tt1 = (ff + d + ss2 + w_prime[j]) & 0xFFFFFFFF
        tt2 = (gg + h + ss1 + w[j]) & 0xFFFFFFFF
        d = c
        c = _rotl32(b, 9)
        b = a
        a = tt1
        h = g
        g = _rotl32(f, 19)
        f = e
        e = _p0(tt2)

    return [
        (v[0] ^ a) & 0xFFFFFFFF,
        (v[1] ^ b) & 0xFFFFFFFF,
        (v[2] ^ c) & 0xFFFFFFFF,
        (v[3] ^ d) & 0xFFFFFFFF,
        (v[4] ^ e) & 0xFFFFFFFF,
        (v[5] ^ f) & 0xFFFFFFFF,
        (v[6] ^ g) & 0xFFFFFFFF,
        (v[7] ^ h) & 0xFFFFFFFF,
    ]


def sm3_digest(data: bytes | Sequence[int]) -> list[int]:
    """计算 SM3 哈希摘要，返回 32 个 0..255 的字节整数列表。"""
    msg = bytearray(data) if not isinstance(data, (bytes, bytearray)) else bytearray(data)
    bit_len = len(msg) * 8
    msg.append(0x80)
    while (len(msg) % 64) != 56:
        msg.append(0x00)
    msg.extend(bit_len.to_bytes(8, "big"))

    v = list(_SM3_IV)
    for offset in range(0, len(msg), 64):
        v = _sm3_cf(v, bytes(msg[offset : offset + 64]))

    out: list[int] = []
    for word in v:
        out.extend(word.to_bytes(4, "big"))
    return out


def rc4_encrypt(key: bytes, data: bytes) -> bytes:
    """标准 RC4 流加密（KSA + PRGA）。"""
    if not key:
        raise ValueError("RC4 key must not be empty")
    s = list(range(256))
    j = 0
    klen = len(key)
    for i in range(256):
        j = (j + s[i] + key[i % klen]) & 0xFF
        s[i], s[j] = s[j], s[i]

    i = 0
    j = 0
    out = bytearray(len(data))
    for idx, b in enumerate(data):
        i = (i + 1) & 0xFF
        j = (j + s[i]) & 0xFF
        s[i], s[j] = s[j], s[i]
        out[idx] = b ^ s[(s[i] + s[j]) & 0xFF]
    return bytes(out)


def custom_b64encode(data: bytes, alphabet: str = _ALPHABET_S4, *, pad: str = "=") -> str:
    """使用指定 64 字符表执行 Base64 编码。"""
    if len(alphabet) != 64:
        raise ValueError("Base64 alphabet must be exactly 64 characters")
    out: list[str] = []
    n = len(data)
    for i in range(0, n, 3):
        b0 = data[i]
        b1 = data[i + 1] if i + 1 < n else 0
        b2 = data[i + 2] if i + 2 < n else 0
        val = (b0 << 16) | (b1 << 8) | b2
        out.append(alphabet[(val >> 18) & 0x3F])
        out.append(alphabet[(val >> 12) & 0x3F])
        out.append(alphabet[(val >> 6) & 0x3F] if i + 1 < n else pad)
        out.append(alphabet[val & 0x3F] if i + 2 < n else pad)
    return "".join(out)


def _to_base36(value: int) -> str:
    if value <= 0:
        return "0"
    chars: list[str] = []
    n = int(value)
    while n > 0:
        n, rem = divmod(n, 36)
        chars.append(_BASE36_CHARS[rem])
    return "".join(reversed(chars))


def _mix_prefix_bytes(a: int, b: int, c: int) -> tuple[int, int, int, int]:
    return (
        (a & 0xAA) | (b & 0x55),
        (a & 0x55) | (c & 0xAA),
        (b & 0xAA) | (c & 0x55),
        (a ^ b ^ c) & 0xFF,
    )


def _build_env_bytes(screen_fp: str) -> list[int]:
    encoded = screen_fp.encode("utf-8")
    return [len(encoded) & 0xFF, (len(encoded) >> 8) & 0xFF, *encoded]


def _pack_u32_le(value: int) -> list[int]:
    v = int(value) & 0xFFFFFFFF
    return [v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF, (v >> 24) & 0xFF]


def _build_payload(
    *,
    params_hash: list[int],
    data_hash: list[int],
    ua_hash: list[int],
    start_ts: int,
    end_ts: int,
    aid: int,
    page_id: int,
    screen_fp: str,
) -> bytes:
    """组装待 RC4 加密的 a_bogus 载荷字节流并附带异或校验字节。"""
    payload: list[int] = [
        41,
        (start_ts >> 24) & 0xFF,
        (start_ts >> 16) & 0xFF,
        (start_ts >> 8) & 0xFF,
        start_ts & 0xFF,
        (end_ts >> 8) & 0xFF,
        end_ts & 0xFF,
        # 运行环境与版本特征槽位
        0x00,
        0x01,
        0x00,
        0x0E,
        # SM3(SM3(query + salt)) / SM3(SM3(body + salt)) / SM3(b64(rc4(ua))) 摘要切片
        params_hash[21],
        params_hash[22],
        params_hash[23],
        params_hash[24],
        data_hash[21],
        data_hash[22],
        data_hash[23],
        data_hash[24],
        ua_hash[23],
        ua_hash[24],
        ua_hash[25],
        ua_hash[26],
        # 请求标识与时间戳低位
        *_pack_u32_le(aid),
        *_pack_u32_le(page_id),
        *_pack_u32_le(start_ts & 0xFFFFFFFF),
        *_pack_u32_le(end_ts & 0xFFFFFFFF),
        # 屏幕指纹特征
        *_build_env_bytes(screen_fp),
    ]
    checksum = 0
    for b in payload:
        checksum ^= b & 0xFF
    payload.append(checksum & 0xFF)
    return bytes(b & 0xFF for b in payload)


def generate_ms_token(length: int = 126, *, rng: random.Random | None = None) -> str:
    """生成指定长度的抖音 msToken 随机兜底串。"""
    n = max(16, int(length))
    source = rng if rng is not None else random.SystemRandom()
    return "".join(source.choice(_MS_TOKEN_CHARS) for _ in range(n))


def generate_verify_fp(
    *,
    timestamp_ms: int | None = None,
    rng: random.Random | None = None,
) -> str:
    """生成抖音 Web verifyFp / fp 随机兜底串（verify_{base36_ts}_{uuid_like}）。"""
    ts = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
    source = rng if rng is not None else random.SystemRandom()
    base36_ts = _to_base36(ts)
    chars: list[str] = []
    for i in range(36):
        if i in (8, 13, 18, 23):
            chars.append("_")
        elif i == 14:
            chars.append("4")
        elif i == 19:
            r = source.randrange(16)
            chars.append(_VERIFY_FP_CHARS[(r & 0x3) | 0x8])
        else:
            chars.append(_VERIFY_FP_CHARS[source.randrange(36)])
    return f"verify_{base36_ts}_{''.join(chars)}"


def generate_abogus(
    query_string: str,
    body: str = "",
    user_agent: str = DEFAULT_USER_AGENT,
    *,
    timestamp_ms: int | None = None,
    rng: random.Random | None = None,
    aid: int = DEFAULT_AID,
    page_id: int = DEFAULT_PAGE_ID,
    screen_fp: str = DEFAULT_SCREEN_FP,
    salt: str = DEFAULT_SALT,
) -> str:
    """为指定 query_string / body / User-Agent 生成抖音 Web a_bogus 签名参数。"""
    qs = str(query_string or "")
    bd = str(body or "")
    ua = str(user_agent or DEFAULT_USER_AGENT)
    source = rng if rng is not None else random.SystemRandom()

    start_ts = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
    end_ts = start_ts + source.randint(1, 5)

    # 双重 SM3 摘要（query + salt 与 body + salt）
    params_hash = sm3_digest(sm3_digest((qs + salt).encode("utf-8")))
    data_hash = sm3_digest(sm3_digest((bd + salt).encode("utf-8")))

    # UA 经 RC4([0, 1, 14]) + 自定义 Base64 后执行 SM3
    ua_rc4 = rc4_encrypt(bytes((0, 1, 14)), ua.encode("utf-8"))
    ua_b64 = custom_b64encode(ua_rc4, _ALPHABET_S3)
    ua_hash = sm3_digest(ua_b64.encode("utf-8"))

    raw_payload = _build_payload(
        params_hash=params_hash,
        data_hash=data_hash,
        ua_hash=ua_hash,
        start_ts=start_ts,
        end_ts=end_ts,
        aid=int(aid),
        page_id=int(page_id),
        screen_fp=str(screen_fp or DEFAULT_SCREEN_FP),
    )

    encrypted = rc4_encrypt(bytes((0xD3,)), raw_payload)
    p0, p1, p2, p3 = _mix_prefix_bytes(
        source.randrange(256),
        source.randrange(256),
        source.randrange(256),
    )
    framed = bytes((p0, p1, p2, p3)) + encrypted
    return custom_b64encode(framed, _ALPHABET_S4, pad="=")


__all__ = [
    "DEFAULT_AID",
    "DEFAULT_PAGE_ID",
    "DEFAULT_SALT",
    "DEFAULT_SCREEN_FP",
    "DEFAULT_USER_AGENT",
    "custom_b64encode",
    "generate_abogus",
    "generate_ms_token",
    "generate_verify_fp",
    "rc4_encrypt",
    "sm3_digest",
]
