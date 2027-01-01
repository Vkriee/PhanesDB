"""Twitter / X ClientTransaction 握手与 X-Client-Transaction-Id 签名生成。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from html.parser import HTMLParser
import math
import random
import re
import time
from functools import reduce
from typing import Any
from urllib.parse import urljoin

from .constants import DOMAIN
from .errors import AccountLocked, ClientTransactionError, InvalidSession

ON_DEMAND_FILE_REGEX = re.compile(r""",(\d+):["']ondemand\.s["']""", flags=(re.VERBOSE | re.MULTILINE))
ON_DEMAND_HASH_PATTERN = r',{}:"([0-9a-f]+)"'
INDICES_REGEX = re.compile(r"\[(\d+)\],\s*16")
X_WEB_ENTRY_REGEX = re.compile(r"""entryHref\s*=\s*["'](https://abs\.twimg\.com/[^"']+\.js)["']""")
X_WEB_ENTRY_FALLBACK_REGEX = re.compile(r"""https://abs\.twimg\.com/[^"'\s]*/entry-client-[\w-]+\.js""")
X_WEB_STATIC_IMPORT_REGEX = re.compile(r"""(?:from|import)\s*["'](\.{1,2}/[\w./-]+\.js)["']""")
X_WEB_SIGNER_IMPORT_REGEX = re.compile(
  r"""import\([`"'](\.{1,2}/[\w./-]+\.js)[`"']\)\.then\(\(?\w+\)?=>\w+\.default\(\)"""
)
TRANSACTION_HEADER = "x-client-transaction-id"
FRAME_ID_REGEX = re.compile(r"loading-x-anim-\d+")
MIGRATION_REDIRECT_REGEX = re.compile(
  r"""(https?://(?:www\.)?(?:twitter|x)\.com(?:/x)?/migrate(?:[/?])?tok=[a-zA-Z0-9%\-_]+)+""",
  re.VERBOSE,
)

# API 专属请求头严禁带到 HTML 页面与 JS 资源抓取上，否则 x.com 会直接返回空 401/403
_API_ONLY_HEADERS = frozenset(
  {"authorization", "content-type", "x-csrf-token", "x-guest-token", "x-act-as-user-id", "x-client-transaction-id"}
)

# entry script URL -> (row_index, key_bytes_indices)；构建更新时 URL 会变，缓存不会陈旧
_x_web_indices_cache: dict[str, tuple[int, list[int]]] = {}


def page_headers(headers: dict[str, str] | None) -> dict[str, str]:
  """返回适合抓取 HTML 页面/JS 脚本的请求头副本（剥离 API 专属头）。"""
  return {
    k: v
    for k, v in (headers or {}).items()
    if k.lower() not in _API_ONLY_HEADERS and not k.lower().startswith("x-twitter-")
  }


def float_to_hex(x: float) -> str:
  """将非负浮点数转换为十六进制字符串（精确复刻 X 前端算法）。"""
  result: list[str] = []
  quotient = int(x)
  fraction = x - quotient

  while quotient > 0:
    quotient = int(x / 16)
    remainder = int(x - (float(quotient) * 16))
    result.insert(0, chr(remainder + 55) if remainder > 9 else str(remainder))
    x = float(quotient)

  if fraction == 0:
    return "".join(result)

  result.append(".")
  while fraction > 0:
    fraction *= 16
    integer = int(fraction)
    fraction -= float(integer)
    result.append(chr(integer + 55) if integer > 9 else str(integer))
  return "".join(result)


def is_odd(num: int | float) -> float:
  return -1.0 if (num % 2) else 0.0


def base64_encode(data: str | bytes | bytearray) -> str:
  raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
  return base64.b64encode(raw).decode("ascii")


def interpolate_num(from_val: float | bool, to_val: float | bool, f: float) -> float | bool:
  if isinstance(from_val, bool) and isinstance(to_val, bool):
    return from_val if f < 0.5 else to_val
  return float(from_val) * (1.0 - f) + float(to_val) * f


def interpolate(from_list: list[float], to_list: list[float], f: float) -> list[float]:
  if len(from_list) != len(to_list):
    raise ClientTransactionError(f"Mismatched interpolation arguments {len(from_list)} vs {len(to_list)}")
  return [float(interpolate_num(from_list[i], to_list[i], f)) for i in range(len(from_list))]


def convert_rotation_to_matrix(rotation: float) -> list[float]:
  rad = math.radians(rotation)
  return [math.cos(rad), -math.sin(rad), math.sin(rad), math.cos(rad)]


class Cubic:
  """三次贝塞尔缓动求解器。"""

  def __init__(self, curves: list[float]) -> None:
    self.curves = curves

  @staticmethod
  def calculate(a: float, b: float, m: float) -> float:
    return 3.0 * a * (1.0 - m) * (1.0 - m) * m + 3.0 * b * (1.0 - m) * m * m + m * m * m

  def get_value(self, target_time: float) -> float:
    start_gradient = 0.0
    end_gradient = 0.0
    start = 0.0
    mid = 0.0
    end = 1.0

    if target_time <= 0.0:
      if self.curves[0] > 0.0:
        start_gradient = self.curves[1] / self.curves[0]
      elif self.curves[1] == 0.0 and self.curves[2] > 0.0:
        start_gradient = self.curves[3] / self.curves[2]
      return start_gradient * target_time

    if target_time >= 1.0:
      if self.curves[2] < 1.0:
        end_gradient = (self.curves[3] - 1.0) / (self.curves[2] - 1.0)
      elif self.curves[2] == 1.0 and self.curves[0] < 1.0:
        end_gradient = (self.curves[1] - 1.0) / (self.curves[0] - 1.0)
      return 1.0 + end_gradient * (target_time - 1.0)

    while start < end:
      mid = (start + end) / 2.0
      x_est = self.calculate(self.curves[0], self.curves[2], mid)
      if abs(target_time - x_est) < 0.00001:
        return self.calculate(self.curves[1], self.curves[3], mid)
      if x_est < target_time:
        start = mid
      else:
        end = mid
    return self.calculate(self.curves[1], self.curves[3], mid)


class _HomePageHTMLParser(HTMLParser):
  """纯标准库 HTML 解析器，提取迁移跳转、site verification 与 loading-x-anim SVG 路径。"""

  _VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
  )

  def __init__(self) -> None:
    super().__init__(convert_charrefs=True)
    self.refresh_meta_content: str = ""
    self.site_verification: str = ""
    self.migration_form: dict[str, Any] | None = None
    self._in_migration_form: bool = False
    self._form_depth: int = 0
    self.anim_paths: list[tuple[str, str]] = []
    # 追踪当前处于哪个 loading-x-anim-\d+ 元素及直接子节点序号
    self._frame_stack: list[dict[str, Any]] = []

  def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
    low_tag = tag.lower()
    attr_map = {k.lower(): (v if v is not None else "") for k, v in attrs}

    if low_tag == "meta":
      if attr_map.get("http-equiv", "").lower() == "refresh" and not self.refresh_meta_content:
        self.refresh_meta_content = attr_map.get("content", "")
      if attr_map.get("name", "").lower() == "twitter-site-verification" and not self.site_verification:
        self.site_verification = attr_map.get("content", "")

    if low_tag == "form":
      name = attr_map.get("name", "")
      action = attr_map.get("action", "")
      if self.migration_form is None and (name == "f" or action == f"https://{DOMAIN}/x/migrate"):
        self._in_migration_form = True
        self._form_depth = 1
        self.migration_form = {
          "action": action or f"https://{DOMAIN}/x/migrate",
          "method": (attr_map.get("method") or "POST").upper(),
          "inputs": {},
        }
      elif self._in_migration_form:
        self._form_depth += 1
    elif low_tag == "input" and self._in_migration_form and self.migration_form is not None:
      inp_name = attr_map.get("name")
      if inp_name:
        self.migration_form["inputs"][inp_name] = attr_map.get("value", "")

    # 仅追踪 loading-x-anim-0..3 等数字帧，跳过 loading-x-anim-css / loading-x-anim-svgs
    elem_id = attr_map.get("id", "")
    if self._frame_stack:
      top = self._frame_stack[-1]
      rel_depth = top["depth"]
      if rel_depth == 1:
        top["l1_index"] += 1
        top["l2_index"] = -1
      elif rel_depth == 2 and top["l1_index"] == 0:
        top["l2_index"] += 1
        if top["l2_index"] == 1 and "d" in attr_map and not top["d"]:
          top["d"] = attr_map["d"]
      if low_tag not in self._VOID_TAGS:
        top["depth"] += 1
    elif elem_id and FRAME_ID_REGEX.fullmatch(elem_id):
      self._frame_stack.append({"id": elem_id, "depth": 1, "l1_index": -1, "l2_index": -1, "d": ""})

  def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
    self.handle_starttag(tag, attrs)
    low_tag = tag.lower()
    if low_tag not in self._VOID_TAGS:
      self.handle_endtag(tag)

  def handle_endtag(self, tag: str) -> None:
    low_tag = tag.lower()
    if low_tag in self._VOID_TAGS:
      return
    if self._in_migration_form and low_tag == "form":
      self._form_depth -= 1
      if self._form_depth <= 0:
        self._in_migration_form = False
    if self._frame_stack:
      top = self._frame_stack[-1]
      top["depth"] -= 1
      if top["depth"] <= 0:
        self._frame_stack.pop()
        self.anim_paths.append((top["id"], top["d"]))


class HomePageDocument:
  """已解析的 x.com 首页文档轻量封装。"""

  def __init__(self, raw_html: str) -> None:
    self.raw_html = raw_html or ""
    parser = _HomePageHTMLParser()
    parser.feed(self.raw_html)
    parser.close()
    self.refresh_meta_content = parser.refresh_meta_content
    self.site_verification = parser.site_verification
    self.migration_form = parser.migration_form
    self.anim_paths = parser.anim_paths


def _decode_response_html(response: Any) -> str:
  content = getattr(response, "content", None)
  if isinstance(content, (bytes, bytearray)):
    return content.decode("utf-8", errors="replace")
  return str(getattr(response, "text", "") or "")


async def fetch_home_page(session: Any, headers: dict[str, str] | None) -> tuple[HomePageDocument, Any]:
  """抓取 x.com 首页并处理 twitter.com -> x.com 的迁移跳转与表单。"""
  clean_headers = page_headers(headers)
  response = await session.request(method="GET", url=f"https://{DOMAIN}", headers=clean_headers, follow_redirects=True)
  html_text = _decode_response_html(response)
  doc = HomePageDocument(html_text)

  redirect_match = MIGRATION_REDIRECT_REGEX.search(doc.refresh_meta_content) or MIGRATION_REDIRECT_REGEX.search(
    html_text
  )
  if redirect_match:
    response = await session.request(method="GET", url=redirect_match.group(0), headers=clean_headers)
    html_text = _decode_response_html(response)
    doc = HomePageDocument(html_text)

  if doc.migration_form is not None:
    action = str(doc.migration_form.get("action") or f"https://{DOMAIN}/x/migrate")
    url = f"{action}/?mx=2"
    method = str(doc.migration_form.get("method") or "POST").upper()
    payload = dict(doc.migration_form.get("inputs") or {})
    response = await session.request(method=method, url=url, data=payload, headers=clean_headers)
    html_text = _decode_response_html(response)
    doc = HomePageDocument(html_text)

  return doc, response


class ClientTransaction:
  """完整复刻 twifork 的 X-Client-Transaction-Id 握手与动态签名生成器。"""

  ADDITIONAL_RANDOM_NUMBER = 3
  DEFAULT_KEYWORD = "obfiowerehiring"
  DEFAULT_ROW_INDEX: int | None = None
  DEFAULT_KEY_BYTES_INDICES: list[int] | None = None

  def __init__(self, logged_out: bool = False) -> None:
    self.logged_out = bool(logged_out)
    self.home_page_response: HomePageDocument | None = None
    self._inited: bool = False
    self._init_lock: asyncio.Lock | None = None
    self._generation: int = 0
    self.key: str | None = None
    self.key_bytes: list[int] | None = None
    self.animation_key: str | None = None

  def reset(self) -> None:
    """重置握手状态并递增代际号，使在途旧握手结果自动作废。"""
    self._inited = False
    self._generation += 1
    self.key = None
    self.key_bytes = None
    self.animation_key = None
    self.home_page_response = None

  def is_inited(self) -> bool:
    return self._inited

  def check_home_page_status(self, response: Any) -> None:
    status = getattr(response, "status_code", None)
    raw_body = getattr(response, "content", b"") or b""
    if isinstance(raw_body, str):
      raw_body = raw_body.encode("utf-8", errors="ignore")
    if status is None or status < 400 or len(raw_body) >= 1024:
      return
    if b"/account/access" in raw_body:
      return
    raise ClientTransactionError(
      f"x.com 拒绝了首页握手请求 (HTTP {status}, {len(raw_body)} bytes)，"
      "无法计算交易签名，请检查代理或网络环境（这通常不是 Cookies 过期）。"
    )

  async def init(self, session: Any, headers: dict[str, str] | None) -> None:
    clean_headers = page_headers(headers)
    if self._init_lock is None:
      self._init_lock = asyncio.Lock()
    async with self._init_lock:
      while not self._inited:
        generation = self._generation
        doc, response = await fetch_home_page(session, clean_headers)
        self.check_home_page_status(response)
        self.validate_response(doc)
        row_index, key_bytes_indices = await self.get_indices(doc, session, clean_headers)
        key = self.get_key(doc)
        key_bytes = self.get_key_bytes(key)
        animation_key = self.get_animation_key(key_bytes, doc, row_index=row_index, key_bytes_indices=key_bytes_indices)
        if generation != self._generation:
          continue
        self.DEFAULT_ROW_INDEX = row_index
        self.DEFAULT_KEY_BYTES_INDICES = key_bytes_indices
        self.home_page_response = doc
        self.key = key
        self.key_bytes = key_bytes
        self.animation_key = animation_key
        self._inited = True

  @staticmethod
  def find_x_web_entry(html_text: str) -> str | None:
    entry = X_WEB_ENTRY_REGEX.search(html_text)
    if entry:
      return entry.group(1)
    fallback = X_WEB_ENTRY_FALLBACK_REGEX.search(html_text)
    return fallback.group(0) if fallback else None

  async def get_x_web_indices(self, entry_url: str, session: Any,
    headers: dict[str, str]) -> tuple[int, list[int]]:
    cached = _x_web_indices_cache.get(entry_url)
    if cached is not None:
      return cached[0], list(cached[1])

    async def _get_text(url: str) -> str:
      resp = await session.request(method="GET", url=url, headers=headers)
      return _decode_response_html(resp)

    def _indices_of(text: str) -> list[int]:
      return [int(m.group(1)) for m in INDICES_REGEX.finditer(text)]

    entry_text = await _get_text(entry_url)
    chunks = [entry_url] + [urljoin(entry_url, path) for path in dict.fromkeys(X_WEB_STATIC_IMPORT_REGEX.findall(entry_text))]
    indices: list[int] | None = None
    for chunk_url in chunks:
      text = entry_text if chunk_url == entry_url else await _get_text(chunk_url)
      if TRANSACTION_HEADER not in text:
        continue
      for signer_path in X_WEB_SIGNER_IMPORT_REGEX.findall(text):
        found = _indices_of(await _get_text(urljoin(chunk_url, signer_path)))
        if len(found) >= 2:
          indices = found
          break
      if indices is not None:
        break
    if indices is None:
      raise ClientTransactionError(f"未能从 x-web 入口 {entry_url} 定位 X-Client-Transaction-Id 签名器")
    _x_web_indices_cache[entry_url] = (indices[0], indices[1:])
    return indices[0], list(indices[1:])

  async def get_indices(self, doc: HomePageDocument, session: Any,
    headers: dict[str, str]) -> tuple[int, list[int]]:
    self.validate_response(doc)
    html_text = doc.raw_html
    on_demand_file = ON_DEMAND_FILE_REGEX.search(html_text)
    if not on_demand_file:
      entry_url = self.find_x_web_entry(html_text)
      if entry_url and (self.logged_out or "entry-client-logged-out-" not in entry_url):
        return await self.get_x_web_indices(entry_url, session, headers)
      if self.logged_out:
        raise ClientTransactionError("x.com 未返回可用的 webpack 或 x-web 签名入口脚本")
      if "ondemand.s" not in html_text:
        if "/account/access" in html_text:
          raise AccountLocked(
            f"x.com 跳转到了 /account/access，账号可能被锁定或受限，请在浏览器打开 https://{DOMAIN}/account/access 查看"
          )
        raise InvalidSession("x.com 返回了未登录页面，Cookies 可能缺失、已过期或被拒绝，请重新同步 Cookies")
      raise ClientTransactionError("无法在页面源码中定位 ondemand.s chunk ID")

    chunk_id = on_demand_file.group(1)
    hash_match = re.search(ON_DEMAND_HASH_PATTERN.format(chunk_id), html_text)
    if not hash_match:
      raise ClientTransactionError(f"未找到 ondemand.s chunk {chunk_id} 对应的哈希")
    on_demand_url = f"https://abs.twimg.com/responsive-web/client-web/ondemand.s.{hash_match.group(1)}a.js"
    on_demand_resp = await session.request(method="GET", url=on_demand_url, headers=headers)
    found = [int(m.group(1)) for m in INDICES_REGEX.finditer(_decode_response_html(on_demand_resp))]
    if len(found) < 2:
      raise ClientTransactionError("无法从 ondemand.s 脚本解析 KEY_BYTE 索引")
    return found[0], found[1:]

  def validate_response(self, doc: HomePageDocument | None) -> HomePageDocument:
    if not isinstance(doc, HomePageDocument):
      raise ClientTransactionError("invalid home page response document")
    return doc

  def get_key(self, doc: HomePageDocument | None = None) -> str:
    target = self.validate_response(doc or self.home_page_response)
    if not target.site_verification:
      raise InvalidSession("页面缺少 twitter-site-verification 标记，x.com 未返回已登录页面，请刷新 Cookies")
    return target.site_verification

  def get_key_bytes(self, key: str) -> list[int]:
    return list(base64.b64decode(key.encode("utf-8")))

  def get_2d_array(self, key_bytes: list[int], doc: HomePageDocument | None = None) -> list[list[int]]:
    target = self.validate_response(doc or self.home_page_response)
    if not target.anim_paths:
      raise ClientTransactionError("页面缺少 loading-x-anim 动画帧节点")
    frame_idx = key_bytes[5] % 4
    if frame_idx >= len(target.anim_paths):
      raise ClientTransactionError(f"loading-x-anim 帧数量不足: 需要索引 {frame_idx}, 实际 {len(target.anim_paths)}")
    path_d = target.anim_paths[frame_idx][1]
    if len(path_d) < 10:
      raise ClientTransactionError("loading-x-anim SVG path d 属性缺失或过短")
    return [[int(x) for x in re.sub(r"[^\d]+", " ", seg).strip().split()] for seg in path_d[9:].split("C")]

  @staticmethod
  def solve(value: float, min_val: float, max_val: float, rounding: bool) -> float:
    result = value * (max_val - min_val) / 255.0 + min_val
    return math.floor(result) if rounding else round(result, 2)

  def animate(self, frames: list[int], target_time: float) -> str:
    from_color = [float(item) for item in [*frames[:3], 1.0]]
    to_color = [float(item) for item in [*frames[3:6], 1.0]]
    from_rotation = [0.0]
    to_rotation = [float(self.solve(float(frames[6]), 60.0, 360.0, True))]
    curves = [float(self.solve(float(item), is_odd(i), 1.0, False)) for i, item in enumerate(frames[7:])]
    val = Cubic(curves).get_value(target_time)
    color = [max(0.0, min(255.0, v)) for v in interpolate(from_color, to_color, val)]
    rotation = interpolate(from_rotation, to_rotation, val)
    matrix = convert_rotation_to_matrix(rotation[0])
    str_arr = [format(round(v), "x") for v in color[:-1]]
    for value in matrix:
      rounded = round(value, 2)
      if rounded < 0:
        rounded = -rounded
      hex_val = float_to_hex(rounded)
      str_arr.append(f"0{hex_val}".lower() if hex_val.startswith(".") else (hex_val if hex_val else "0"))
    str_arr.extend(["0", "0"])
    return re.sub(r"[.-]", "", "".join(str_arr))

  def get_animation_key(self, key_bytes: list[int], doc: HomePageDocument, *,
    row_index: int | None = None, key_bytes_indices: list[int] | None = None) -> str:
    total_time = 4096.0
    eff_row = self.DEFAULT_ROW_INDEX if row_index is None else row_index
    eff_indices = self.DEFAULT_KEY_BYTES_INDICES if key_bytes_indices is None else key_bytes_indices
    if eff_row is None or not eff_indices:
      raise ClientTransactionError("KEY_BYTE 索引未初始化")
    r_idx = key_bytes[eff_row] % 16
    frame_time = reduce(lambda a, b: a * b, [key_bytes[idx] % 16 for idx in eff_indices])
    # twifork 关键修复：对齐 X 前端的 frame_time 四舍五入到 10 的倍数，避免随机粘性 404
    frame_time = math.floor(frame_time / 10.0 + 0.5) * 10
    arr = self.get_2d_array(key_bytes, doc)
    return self.animate(arr[r_idx], float(frame_time) / total_time)

  def generate_transaction_id(self, method: str, path: str, doc: HomePageDocument | None = None,
    key: str | None = None, animation_key: str | None = None, time_now: int | None = None) -> str:
    if not self._inited and key is None and doc is None:
      raise ClientTransactionError("X-Client-Transaction-Id 握手尚未完成，请先调用 init()")
    ts = int(time_now) if time_now is not None else math.floor((time.time() * 1000.0 - 1682924400 * 1000.0) / 1000.0)
    time_now_bytes = [(ts >> (i * 8)) & 0xFF for i in range(4)]
    eff_key = key or self.key or self.get_key(doc)
    key_bytes = self.get_key_bytes(eff_key)
    eff_anim = animation_key or self.animation_key or self.get_animation_key(key_bytes, doc)
    digest = list(hashlib.sha256(f"{method}!{path}!{ts}{self.DEFAULT_KEYWORD}{eff_anim}".encode("utf-8")).digest())
    random_num = random.randint(0, 255)
    bytes_arr = [*key_bytes, *time_now_bytes, *digest[:16], self.ADDITIONAL_RANDOM_NUMBER]
    out = bytearray([random_num, *[item ^ random_num for item in bytes_arr]])
    return base64_encode(out).strip("=")


def clear_x_web_indices_cache() -> None:
  """清空模块级 x-web 签名器索引缓存（主要供离线测试隔离使用）。"""
  _x_web_indices_cache.clear()
