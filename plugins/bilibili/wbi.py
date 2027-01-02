"""Bilibili WBI 动态签名器与 MixinKey 派生器 (plugins/bilibili/wbi.py)。"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode, urlparse

MIXIN_KEY_ENC_TAB: list[int] = [
  46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
  27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
  37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
  22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

_FILTER_CHARS_RE = re.compile(r"[!'()*]")


def _extract_wbi_stem(url: str) -> str:
  path = urlparse(str(url or "").strip()).path or str(url or "").strip()
  filename = path.rsplit("/", 1)[-1]
  return filename.split(".", 1)[0]


def derive_mixin_key(img_url: str, sub_url: str) -> str:
  """从 `nav` 返回的 `img_url` 与 `sub_url` 主干按标准 64 位重排表派生 32 位 `mixinKey`。"""
  orig = _extract_wbi_stem(img_url) + _extract_wbi_stem(sub_url)
  if len(orig) < 64:
    raise ValueError(f"WBI key 素材长度不足 64 位: {len(orig)}")
  return "".join(orig[idx] for idx in MIXIN_KEY_ENC_TAB)[:32]


class WbiSigner:
  """带单飞缓存与主动失效机制的 WBI 参数签名器。"""

  def __init__(self, ttl_sec: float = 3600.0) -> None:
    self._ttl_sec = max(1.0, float(ttl_sec))
    self._mixin_key: str = ""
    self._fetched_at: float = 0.0
    self._lock = asyncio.Lock()

  def invalidate(self) -> None:
    """清空缓存的 `mixinKey`，触发下次请求重新拉取。"""
    self._mixin_key = ""
    self._fetched_at = 0.0

  async def get_mixin_key(self, nav_fetcher: Callable[[], Awaitable[dict[str, Any]]]) -> str:
    """单飞获取并在 TTL 内复用 `mixinKey`。"""
    now = time.monotonic()
    if self._mixin_key and (now - self._fetched_at) < self._ttl_sec:
      return self._mixin_key

    async with self._lock:
      now = time.monotonic()
      if self._mixin_key and (now - self._fetched_at) < self._ttl_sec:
        return self._mixin_key

      payload = await nav_fetcher()
      wbi_img: dict[str, Any] = {}
      if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict) and isinstance(data.get("wbi_img"), dict):
          wbi_img = data["wbi_img"]
        elif isinstance(payload.get("wbi_img"), dict):
          wbi_img = payload["wbi_img"]
        elif "img_url" in payload and "sub_url" in payload:
          wbi_img = payload

      img_url = str(wbi_img.get("img_url") or "").strip()
      sub_url = str(wbi_img.get("sub_url") or "").strip()
      if not img_url or not sub_url:
        raise ValueError("nav 响应缺少有效的 wbi_img.{img_url, sub_url}")

      mixin_key = derive_mixin_key(img_url, sub_url)
      self._mixin_key = mixin_key
      self._fetched_at = time.monotonic()
      return mixin_key

  def sign_params(
    self,
    params: dict[str, Any],
    mixin_key: str,
    *,
    now_ts: int | None = None,
  ) -> dict[str, str]:
    """注入 `wts`、过滤 `[!'()*]`、按 ASCII 键序编码并附加 MD5 `w_rid`。"""
    ts = int(time.time()) if now_ts is None else int(now_ts)
    cleaned: dict[str, str] = {}
    for k, v in (params or {}).items():
      if v is None:
        continue
      key = str(k)
      cleaned[key] = _FILTER_CHARS_RE.sub("", str(v))
    cleaned["wts"] = str(ts)

    sorted_items = sorted(cleaned.items(), key=lambda kv: kv[0])
    query = urlencode(sorted_items)
    w_rid = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()

    signed = dict(sorted_items)
    signed["w_rid"] = w_rid
    return signed
