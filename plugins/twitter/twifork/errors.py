"""Twitter / X twifork 异常体系、速率限制解析与凭据脱敏辅助。"""

from __future__ import annotations

import re
import time
from typing import Any, Iterable

_BEARER_SCRUB_RE = re.compile(r"Bearer\s+[A-Za-z0-9%._-]+", re.IGNORECASE)
_SECRET_KV_SCRUB_RE = re.compile(
  r"(auth_token|ct0|cookie|password|totp_secret|set-cookie)\s*[:=]\s*[^\s;,\"']+",
  re.IGNORECASE,
)


def lowercase_headers(headers: Any) -> dict[str, str]:
  """将任意响应头映射归一化为小写键字典。"""
  if not headers:
    return {}
  try:
    return {str(k).lower(): str(v) for k, v in headers.items()}
  except Exception:
    return {}


def compute_rate_limit_wait_sec(headers: dict[str, str], default_sec: float = 60.0) -> float:
  """根据 x-rate-limit-reset 响应头计算安全的等待秒数（夹紧在 5~900s）。"""
  raw = headers.get("x-rate-limit-reset")
  if raw:
    try:
      wait = float(raw) - time.time() + 3.0
      if wait > 0:
        return min(900.0, max(5.0, wait))
    except (TypeError, ValueError):
      pass
  return float(default_sec)


def sanitize_error_text(text: str, *, secrets: Iterable[str] = ()) -> str:
  """脱敏错误文本，确保 Cookie、auth_token、ct0、密码、TOTP 密钥与 Bearer 永不外泄。"""
  out = _BEARER_SCRUB_RE.sub("Bearer [REDACTED]", str(text or ""))
  out = _SECRET_KV_SCRUB_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", out)
  for secret in secrets:
    val = str(secret or "")
    if len(val) >= 4:
      out = out.replace(val, "[REDACTED]")
  return out


class TwiforkError(RuntimeError):
  """twifork 协议层基础异常，保留响应头用于诊断与限流计算。"""

  def __init__(self, message: str = "", *, headers: dict[str, Any] | None = None) -> None:
    super().__init__(str(message or ""))
    self.headers: dict[str, str] = lowercase_headers(headers)


class BadRequest(TwiforkError):
  """HTTP 400 请求参数无效。"""


class Unauthorized(TwiforkError):
  """HTTP 401 或鉴权失败（登录态失效 / 账号密码校验失败）。"""


class Forbidden(TwiforkError):
  """HTTP 403 访问被拒绝。"""


class NotFound(TwiforkError):
  """HTTP 404 资源未找到（可能源于陈旧的交易签名键）。"""


class RequestTimeout(TwiforkError):
  """HTTP 408 请求超时。"""


class ServerError(TwiforkError):
  """HTTP 5xx 服务端异常。"""


class TooManyRequests(TwiforkError):
  """HTTP 429 触发速率限制，附带 reset 时间戳与推荐等待秒数。"""

  def __init__(self, message: str = "", *, headers: dict[str, Any] | None = None,
    default_wait_sec: float = 60.0) -> None:
    super().__init__(message, headers=headers)
    raw_reset = self.headers.get("x-rate-limit-reset")
    self.rate_limit_reset: int | None = None
    if raw_reset:
      try:
        self.rate_limit_reset = int(float(raw_reset))
      except (TypeError, ValueError):
        self.rate_limit_reset = None
    self.wait_sec: float = compute_rate_limit_wait_sec(self.headers, default_sec=default_wait_sec)


class UserNotFound(TwiforkError):
  """目标用户不存在。"""


class UserUnavailable(TwiforkError):
  """目标用户不可用（已注销、封禁或受保护）。"""


class AccountSuspended(TwiforkError):
  """当前账号已被封禁。"""


class AccountLocked(TwiforkError):
  """当前账号被锁定或触发安全验证（code 326 / /account/access）。"""


class ClientTransactionError(TwiforkError):
  """X-Client-Transaction-Id 握手或签名计算失败。"""


class InvalidSession(ClientTransactionError):
  """x.com 返回了未登录壳页面，Cookies 缺失、过期或已被拒绝。"""


class LoginRetired(TwiforkError):
  """X 已停用旧版账号密码 LoginFlow（code 366），请改用 Cookies 登录。"""


class TwiforkVerificationRequiredError(TwiforkError):
  """触发人工验证挑战且无法自动等待恢复时抛出（严禁自动绕过）。"""

  def __init__(self, url: str, reason: str, message: str, *,
    headers: dict[str, Any] | None = None) -> None:
    super().__init__(message, headers=headers)
    self.url = str(url or "").strip()
    self.reason = str(reason or "").strip()
    self.message = str(message or "").strip()


AUTH_FATAL_ERRORS = (Unauthorized, InvalidSession, AccountSuspended, LoginRetired)

__all__ = [
  "AUTH_FATAL_ERRORS",
  "AccountLocked",
  "AccountSuspended",
  "BadRequest",
  "ClientTransactionError",
  "Forbidden",
  "InvalidSession",
  "LoginRetired",
  "NotFound",
  "RequestTimeout",
  "ServerError",
  "TooManyRequests",
  "TwiforkError",
  "TwiforkVerificationRequiredError",
  "Unauthorized",
  "UserNotFound",
  "UserUnavailable",
  "compute_rate_limit_wait_sec",
  "lowercase_headers",
  "sanitize_error_text",
]
