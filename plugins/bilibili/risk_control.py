"""Bilibili API 异常分类、v_voucher 递归探测、按端点 LRU 风控冷却与退避策略 (plugins/bilibili/risk_control.py)。"""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import random
import re
import time
from typing import Any, Mapping

RISK_HTTP_STATUSES: frozenset[int] = frozenset({412, 429})
RISK_API_CODES: frozenset[int] = frozenset({-352, -412, -509, -799})
AUTH_API_CODES: frozenset[int] = frozenset({-101, -111, -400})
_INT_CODE_RE = re.compile(r"^-?\d+\Z")


def parse_api_code(raw_code: Any) -> int | None:
  """安全解析 Bilibili 接口返回码，拒绝布尔值与非法字符串（如 `--352`）。"""
  if isinstance(raw_code, int) and not isinstance(raw_code, bool):
    return raw_code
  if isinstance(raw_code, str):
    text = raw_code.strip()
    if _INT_CODE_RE.match(text):
      return int(text)
  return None


class BilibiliApiError(Exception):
  """Bilibili 接口业务或 HTTP 错误基类。"""

  def __init__(self, code: int, message: str = "", *, http_status: int = 200) -> None:
    self.code = int(code)
    self.message = str(message or "")
    self.http_status = int(http_status)
    super().__init__(f"[{self.http_status}/{self.code}] {self.message}".strip())


class BilibiliAuthError(BilibiliApiError):
  """登录态或 CSRF 凭证失效（-101 / -111 / -400 / 401 / 403）。"""


class VerificationRequiredError(BilibiliApiError):
  """触发人机验证或风控挑战（v_voucher / -352 / -412 / -509 / -799 / 412 / 429）。"""

  def __init__(
    self,
    code: int,
    message: str = "",
    *,
    http_status: int = 200,
    voucher: str = "",
  ) -> None:
    self.voucher = str(voucher or "")
    super().__init__(code, message, http_status=http_status)


class RiskCooldownError(BilibiliApiError):
  """命中端点级风控冷却熔断窗口，在冷却到期前拒绝发包。"""

  def __init__(
    self,
    code: int = 429,
    message: str = "",
    *,
    http_status: int = 429,
    wait_sec: float = 30.0,
    host: str = "",
    path: str = "",
  ) -> None:
    self.wait_sec = float(wait_sec)
    self.host = str(host or "")
    self.path = str(path or "")
    super().__init__(code, message, http_status=http_status)


def parse_retry_after(val: str | None, default: float = 30.0) -> float:
  """解析 HTTP Retry-After（整型秒或 HTTP-date），缺失或非法时回退 default。"""
  if val is None:
    return float(default)
  text = str(val).strip()
  if not text:
    return float(default)
  try:
    sec = float(text)
    if math.isfinite(sec) and sec >= 0.0:
      return sec
    return float(default)
  except ValueError:
    pass

  try:
    dt = parsedate_to_datetime(text)
    if dt.tzinfo is None:
      dt = dt.replace(tzinfo=timezone.utc)
    delta = (dt - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, float(delta))
  except (TypeError, ValueError, OverflowError):
    return float(default)


def find_v_voucher(obj: Any, *, _depth: int = 0, _seen: set[int] | None = None) -> str:
  """递归检索根字典、data、result 及嵌套结构中的非空字符串 `v_voucher`。"""
  if _depth > 16 or obj is None:
    return ""
  if _seen is None:
    _seen = set()

  if isinstance(obj, dict):
    oid = id(obj)
    if oid in _seen:
      return ""
    _seen.add(oid)

    direct = obj.get("v_voucher")
    if isinstance(direct, str) and direct.strip():
      return direct.strip()

    for priority_key in ("data", "result"):
      if priority_key in obj:
        found = find_v_voucher(obj[priority_key], _depth=_depth + 1, _seen=_seen)
        if found:
          return found

    for k, v in obj.items():
      if k in ("v_voucher", "data", "result"):
        continue
      found = find_v_voucher(v, _depth=_depth + 1, _seen=_seen)
      if found:
        return found
  elif isinstance(obj, (list, tuple)):
    oid = id(obj)
    if oid in _seen:
      return ""
    _seen.add(oid)
    for item in obj:
      found = find_v_voucher(item, _depth=_depth + 1, _seen=_seen)
      if found:
        return found
  return ""


def _lookup_retry_after(headers: Mapping[str, Any] | None) -> str | None:
  if not headers:
    return None
  for k, v in headers.items():
    if str(k).lower() == "retry-after":
      return str(v) if v is not None else None
  return None


def compute_backoff_delay(attempt: int) -> float:
  """计算瞬态网络错误或 5xx GET 重试的指数退避加抖动时长（秒）。"""
  idx = max(0, int(attempt))
  return 0.2 * (2 ** idx) + random.uniform(0.0, 0.1)


class ApiRiskControl:
  """按 `(host, path)` 维护 LRU 风控冷却窗口并统一分类 Bilibili 响应。"""

  def __init__(self, max_entries: int = 128) -> None:
    self._max_entries = max(1, int(max_entries))
    self._cooldowns: OrderedDict[tuple[str, str], float] = OrderedDict()

  @staticmethod
  def _normalize_key(host: str, path: str) -> tuple[str, str]:
    return (str(host or "").strip().lower(), str(path or "").strip())

  def record_cooldown(self, host: str, path: str, wait_sec: float) -> float:
    """记录或续期 `(host, path)` 的风控冷却截止时间，超限时淘汰最久未用端点。"""
    key = self._normalize_key(host, path)
    sec = max(0.0, float(wait_sec))
    deadline = time.monotonic() + sec
    if key in self._cooldowns:
      self._cooldowns.move_to_end(key)
    self._cooldowns[key] = deadline
    while len(self._cooldowns) > self._max_entries:
      self._cooldowns.popitem(last=False)
    return sec

  def check_cooldown(self, host: str, path: str) -> None:
    """若端点仍在冷却窗口内，抛出 `RiskCooldownError`。"""
    key = self._normalize_key(host, path)
    deadline = self._cooldowns.get(key)
    if deadline is None:
      return
    remaining = deadline - time.monotonic()
    if remaining > 0.0:
      self._cooldowns.move_to_end(key)
      raise RiskCooldownError(
        429,
        f"端点 {key[0]}{key[1]} 处于风控冷却中（剩余 {remaining:.1f}s）",
        http_status=429,
        wait_sec=remaining,
        host=key[0],
        path=key[1],
      )
    del self._cooldowns[key]

  def classify_response(
    self,
    http_status: int,
    payload: Any,
    headers: Mapping[str, Any] | None = None,
    *,
    host: str,
    path: str,
    allow_guest_101: bool = False,
  ) -> None:
    """统一分类 HTTP 状态码与业务返回体，触发风控时自动记录端点冷却并抛异常。"""
    status = int(http_status)
    code: int | None = None
    message = ""
    if isinstance(payload, dict):
      code = parse_api_code(payload.get("code"))
      message = str(payload.get("message") or payload.get("msg") or "").strip()

    voucher = find_v_voucher(payload)
    if voucher:
      wait_sec = parse_retry_after(_lookup_retry_after(headers))
      self.record_cooldown(host, path, wait_sec)
      raise VerificationRequiredError(
        code if code is not None else -352,
        message or "接口返回人机验证凭证 (v_voucher)",
        http_status=status,
        voucher=voucher,
      )

    if status in RISK_HTTP_STATUSES or (code is not None and code in RISK_API_CODES):
      wait_sec = parse_retry_after(_lookup_retry_after(headers))
      self.record_cooldown(host, path, wait_sec)
      raise VerificationRequiredError(
        code if code is not None else status,
        message or f"触发风控或限流 ({status}/{code})",
        http_status=status,
      )

    if status in (401, 403) or (code is not None and code in AUTH_API_CODES):
      if code == -101 and allow_guest_101 and status < 400:
        return
      raise BilibiliAuthError(
        code if code is not None else status,
        message or "登录态已失效或无访问权限",
        http_status=status,
      )

    if status >= 400:
      raise BilibiliApiError(
        code if code is not None else status,
        message or f"HTTP 请求失败 ({status})",
        http_status=status,
      )

    if code is not None and code != 0:
      raise BilibiliApiError(code, message or f"Bilibili API 业务错误 ({code})", http_status=status)
