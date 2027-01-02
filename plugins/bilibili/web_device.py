"""Bilibili 独立持久化 Web 设备身份管理（与账号 Cookies 严格解耦）(plugins/bilibili/web_device.py)。"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Awaitable, Callable
import uuid

SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"
EXCLIMB_URL = "https://api.bilibili.com/x/internal/gaia-gateway/ExClimbWuzhi"

_BUVID_RE = re.compile(r"^[A-Za-z0-9_+/.=-]{1,200}\Z")
_BNUT_RE = re.compile(r"^[0-9]{1,12}\Z")


@dataclass(frozen=True)
class WebDeviceIdentity:
  """持久化 Web 设备身份（buvid3 / buvid4 / b_nut），独立于账号登录 Cookies。"""

  buvid3: str
  buvid4: str
  b_nut: str
  updated_at: int

  def to_cookies(self) -> dict[str, str]:
    """返回可直接合并进请求 Cookie 头的设备身份字典。"""
    return {
      "buvid3": self.buvid3,
      "buvid4": self.buvid4,
      "b_nut": self.b_nut,
    }


def is_valid_web_device(dev: WebDeviceIdentity | dict[str, Any] | None) -> bool:
  """校验 Web 设备身份三元组是否格式合法且非空。"""
  if dev is None:
    return False
  if isinstance(dev, WebDeviceIdentity):
    buvid3 = dev.buvid3
    buvid4 = dev.buvid4
    b_nut = dev.b_nut
  elif isinstance(dev, dict):
    buvid3 = str(dev.get("buvid3") or "")
    buvid4 = str(dev.get("buvid4") or "")
    b_nut = str(dev.get("b_nut") or "")
  else:
    return False
  return bool(
    _BUVID_RE.match(buvid3)
    and _BUVID_RE.match(buvid4)
    and _BNUT_RE.match(b_nut)
  )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
  try:
    with open(tmp_path, "w", encoding="utf-8") as f:
      json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)
  except BaseException:
    try:
      if tmp_path.exists():
        tmp_path.unlink()
    except OSError:
      pass
    raise


class WebDeviceManager:
  """单飞管理 `web_device.json` 的读取、SPI 申请、ExClimbWuzhi 激活与原子落盘。"""

  def __init__(self, data_dir: str | os.PathLike[str]) -> None:
    self.data_dir = Path(data_dir)
    self.device_path = self.data_dir / "web_device.json"
    self._cached: WebDeviceIdentity | None = None
    self._lock = asyncio.Lock()

  def load(self) -> WebDeviceIdentity | None:
    """从磁盘读取并校验设备身份；文件缺失或损坏时安全返回 None。"""
    if self._cached is not None and is_valid_web_device(self._cached):
      return self._cached
    if not self.device_path.is_file():
      return None
    try:
      raw = json.loads(self.device_path.read_text(encoding="utf-8"))
    except Exception:
      return None
    if not isinstance(raw, dict) or not is_valid_web_device(raw):
      return None
    try:
      updated_at = int(raw.get("updated_at") or 0)
    except (TypeError, ValueError):
      updated_at = 0
    dev = WebDeviceIdentity(
      buvid3=str(raw["buvid3"]).strip(),
      buvid4=str(raw["buvid4"]).strip(),
      b_nut=str(raw["b_nut"]).strip(),
      updated_at=updated_at,
    )
    self._cached = dev
    return dev

  def save(self, dev: WebDeviceIdentity) -> None:
    """原子持久化设备身份至 `web_device.json`（不触碰 config.json 或账号 Cookies）。"""
    if not is_valid_web_device(dev):
      raise ValueError("WebDeviceIdentity 格式非法，拒绝落盘")
    _atomic_write_json(self.device_path, asdict(dev))
    self._cached = dev

  def invalidate(self) -> None:
    """清除内存缓存，下次调用将重新校验磁盘或刷新设备身份。"""
    self._cached = None

  async def ensure_device(
    self,
    fetcher: Callable[..., Awaitable[dict[str, Any]]],
  ) -> WebDeviceIdentity:
    """单飞获取有效 Web 设备身份：先查缓存/磁盘，缺失或失效时顺序执行 SPI 与 ExClimbWuzhi。"""
    existing = self.load()
    if existing is not None:
      return existing

    async with self._lock:
      existing = self.load()
      if existing is not None:
        return existing

      spi_resp = await fetcher("GET", SPI_URL)
      data = spi_resp.get("data") if isinstance(spi_resp, dict) else None
      if not isinstance(data, dict):
        data = spi_resp if isinstance(spi_resp, dict) else {}

      now_sec = int(time.time())
      buvid3 = str(data.get("b_3") or "").strip()
      buvid4 = str(data.get("b_4") or "").strip()
      b_nut = str(now_sec)

      dev = WebDeviceIdentity(
        buvid3=buvid3,
        buvid4=buvid4,
        b_nut=b_nut,
        updated_at=now_sec,
      )
      if not is_valid_web_device(dev):
        raise ValueError("SPI 接口未返回合法的 buvid3/buvid4 设备指纹")

      fp_payload = json.dumps(
        {
          "3064": 1,
          "39c8": "333.1007.fp.risk",
          "3c43": {"adca": "windows"},
        },
        separators=(",", ":"),
        ensure_ascii=False,
      )
      await fetcher(
        "POST",
        EXCLIMB_URL,
        json={"payload": fp_payload},
        cookies=dev.to_cookies(),
      )
      self.save(dev)
      return dev
