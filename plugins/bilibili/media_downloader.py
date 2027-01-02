"""Bilibili 媒体下载器：UPOS CDN 优选、无 Cookie 流式续传、FFmpeg 无损封装与封面探测 (plugins/bilibili/media_downloader.py)。"""

from __future__ import annotations

import asyncio
import ipaddress
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlparse

import httpx
from PIL import Image

from core.plugin_sdk import atomic_promote_file, resolve_plugin_proxy_settings

DEFAULT_CHROME_UA = (
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)
DEFAULT_REFERER = "https://www.bilibili.com/"
UNHEALTHY_COOLDOWN_SEC = 60.0
_STRONG_ETAG_RE = re.compile(r'^"[^"]+"\Z')
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)\Z", re.IGNORECASE)
_COVER_EXT_MAP = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/webp": "webp"}
_MAX_COVER_BYTES = 16 * 1024 * 1024


def _is_loopback_host(host: str) -> bool:
  clean = str(host or "").strip().strip("[]").lower()
  if not clean:
    return False
  if clean == "localhost" or clean.endswith(".localhost"):
    return True
  try:
    return ipaddress.ip_address(clean).is_loopback
  except ValueError:
    return False


def _extract_host(url: str) -> str:
  return (urlparse(str(url or "")).hostname or "").strip().lower()


def is_regular_upos_url(url: str) -> bool:
  """判定是否为常规 Bilibili UPOS CDN 地址（排除 mcdn、pcdn 及第三方 302 节点）。"""
  parsed = urlparse(str(url or "").strip())
  host = (parsed.hostname or "").lower()
  if parsed.scheme.lower() not in ("http", "https") or not host:
    return False
  if host.endswith(".bilivideo.com"):
    prefix = host[: -len(".bilivideo.com")]
  elif host.endswith(".akamaized.net"):
    prefix = host[: -len(".akamaized.net")]
  else:
    return False
  if not (prefix.startswith("upos-") or prefix.startswith("proxy-tf-")):
    return False
  if "302" in prefix or "mcdn" in host or "pcdn" in host:
    return False
  qs = parse_qs(parsed.query, keep_blank_values=True)
  return not any(str(v).strip().lower() in ("mcdn", "pcdn") for v in (qs.get("os") or []))


def prioritize_cdn_urls(
  urls: list[str],
  *,
  unhealthy_hosts: dict[str, float] | None = None,
  now_mono: float | None = None,
) -> list[str]:
  """按常规 UPOS 优先排序去重，并跳过处于 60s 不健康冷却窗口内的节点。"""
  now = time.monotonic() if now_mono is None else float(now_mono)
  seen: set[str] = set()
  upos_urls: list[str] = []
  other_urls: list[str] = []
  for raw in urls or []:
    cand = str(raw or "").strip()
    if not cand or cand in seen:
      continue
    seen.add(cand)
    host = _extract_host(cand)
    if unhealthy_hosts and host and unhealthy_hosts.get(host, 0.0) > now:
      continue
    (upos_urls if is_regular_upos_url(cand) else other_urls).append(cand)
  return upos_urls + other_urls


def is_url_expired(url: str, *, now_ts: int | None = None, margin_sec: int = 60) -> bool:
  """检查直链或 `proxy-tf-all-ws` 嵌套 `url=` 参数中的 `deadline` 是否临近或已过期。"""
  now = int(time.time()) if now_ts is None else int(now_ts)
  current = str(url or "").strip()
  for _ in range(3):
    if not current:
      return False
    qs = parse_qs(urlparse(current).query, keep_blank_values=True)
    for raw_dl in qs.get("deadline") or []:
      text = str(raw_dl).strip()
      if text.isdigit():
        return int(text) <= now + int(margin_sec)
    nested = qs.get("url") or []
    if not nested:
      return False
    current = str(nested[0] or "").strip()
  return False


def is_strong_etag(etag: str | None) -> bool:
  """严格校验强 ETag（`"..."`），拒绝弱 ETag（`W/"..."`）与无引号字符串。"""
  return bool(etag is not None and _STRONG_ETAG_RE.match(str(etag).strip()))


def extract_stream_urls(stream: dict[str, Any] | None) -> list[str]:
  """从 DASH/durl 流对象提取主备 CDN URL 列表。"""
  if not isinstance(stream, dict):
    return []
  urls: list[str] = []
  primary = str(stream.get("baseUrl") or stream.get("base_url") or stream.get("url") or "").strip()
  if primary:
    urls.append(primary)
  backups = stream.get("backupUrl") or stream.get("backup_url") or []
  if isinstance(backups, list):
    urls.extend(str(item).strip() for item in backups if str(item or "").strip())
  return urls


def _header_get(headers: Any, name: str) -> str:
  target = name.lower()
  return next((str(v).strip() for k, v in (headers or {}).items() if str(k).lower() == target), "")


def _etag_meta_path(part_path: Path) -> Path:
  return Path(f"{part_path}.etag")


def _cleanup_file(path: Path) -> None:
  try:
    if path.exists():
      path.unlink()
  except OSError:
    pass


def _read_saved_strong_etag(part_path: Path) -> str:
  meta_path = _etag_meta_path(part_path)
  if not meta_path.is_file():
    return ""
  try:
    val = meta_path.read_text(encoding="utf-8").strip()
  except OSError:
    return ""
  return val if is_strong_etag(val) else ""


def _write_saved_etag(part_path: Path, etag: str) -> None:
  meta_path = _etag_meta_path(part_path)
  if not is_strong_etag(etag):
    _cleanup_file(meta_path)
    return
  tmp = Path(f"{meta_path}.tmp")
  try:
    tmp.write_text(etag.strip(), encoding="utf-8")
    os.replace(tmp, meta_path)
  except OSError:
    _cleanup_file(tmp)


def _detect_cover_ext(url: str, content_type: str) -> str:
  ctype = content_type.split(";", 1)[0].strip().lower()
  if ctype in _COVER_EXT_MAP:
    return _COVER_EXT_MAP[ctype]
  path_low = urlparse(url).path.lower()
  return "png" if path_low.endswith(".png") else ("webp" if path_low.endswith(".webp") else "jpg")


def _normalize_cover_url(url: str) -> str:
  raw = str(url or "").strip()
  if raw.startswith("//"):
    return f"https:{raw}"
  return f"https://{raw[7:]}" if raw.startswith("http://") else raw


def _probe_image_size(path: Path) -> tuple[int, int]:
  try:
    with Image.open(path) as im:
      return max(0, int(im.width)), max(0, int(im.height))
  except Exception:
    return 0, 0


class _CdnRefreshNeededError(RuntimeError):
  """CDN 返回 403/410 或链接临期需要刷新 playurl。"""


class BilibiliMediaDownloader:
  """无 Cookie CDN 流式下载器（支持强 ETag 续传、节点冷却熔断、FFmpeg 无损封装）。"""

  def __init__(
    self,
    config: dict[str, Any],
    client: Any,
    *,
    ffmpeg_bin: str = "ffmpeg",
    http_client: Any | None = None,
    now_mono: Callable[[], float] | None = None,
  ) -> None:
    self._config = dict(config or {})
    self._client = client
    self._ffmpeg_bin = str(ffmpeg_bin or "ffmpeg").strip() or "ffmpeg"
    self._external_http = http_client
    self._owned_http: httpx.AsyncClient | None = None
    self._loopback_http: httpx.AsyncClient | None = None
    self._now_mono = now_mono or time.monotonic
    dl = self._config.get("downloader") if isinstance(self._config.get("downloader"), dict) else {}
    self._dl_sem = asyncio.Semaphore(max(1, min(4, int(dl.get("concurrency") or 2))))
    self._mux_sem = asyncio.Semaphore(max(1, min(4, int(dl.get("mux_concurrency") or 2))))
    self._connect_timeout = float(dl.get("connect_timeout") or 10.0)
    self._read_timeout = float(dl.get("read_timeout") or 30.0)
    self._proxy, self._use_system_proxy = resolve_plugin_proxy_settings(self._config)
    self._unhealthy_hosts: dict[str, float] = {}

  async def aclose(self) -> None:
    for sess in (self._owned_http, self._loopback_http):
      if sess is not None:
        try:
          await sess.aclose()
        except Exception:
          pass
    self._owned_http = self._loopback_http = None

  def _get_http_client(self, url: str) -> Any:
    if self._external_http is not None:
      return self._external_http
    timeout = httpx.Timeout(connect=self._connect_timeout, read=self._read_timeout, write=10.0, pool=10.0)
    if _is_loopback_host(_extract_host(url)):
      if self._loopback_http is None:
        self._loopback_http = httpx.AsyncClient(follow_redirects=True, trust_env=False, timeout=timeout)
      return self._loopback_http
    if self._owned_http is None:
      kw: dict[str, Any] = {"follow_redirects": True, "trust_env": False if self._proxy else bool(self._use_system_proxy), "timeout": timeout}
      if self._proxy:
        kw["proxy"] = self._proxy
      self._owned_http = httpx.AsyncClient(**kw)
    return self._owned_http

  def _mark_unhealthy(self, *urls: str) -> None:
    deadline = self._now_mono() + UNHEALTHY_COOLDOWN_SEC
    for u in urls:
      if host := _extract_host(u):
        self._unhealthy_hosts[host] = deadline

  def _build_cdn_headers(self, bvid: str = "", *, offset: int = 0, strong_etag: str = "") -> dict[str, str]:
    headers = {"User-Agent": DEFAULT_CHROME_UA, "Accept": "*/*", "Referer": f"https://www.bilibili.com/video/{bvid}" if bvid else DEFAULT_REFERER}
    if offset > 0 and is_strong_etag(strong_etag):
      headers["Range"] = f"bytes={offset}-"
      headers["If-Range"] = strong_etag
    return headers

  async def download_stream(
    self,
    urls: list[str],
    part_path: Path,
    *,
    bvid: str = "",
    on_bytes: Callable[[int], None] | None = None,
    peer_host_url: str = "",
  ) -> Path:
    """下载单条音视频流至 `.part` 文件；仅强 ETag 且 206 匹配时续传，否则截断重下。"""
    candidates = prioritize_cdn_urls(urls, unhealthy_hosts=self._unhealthy_hosts, now_mono=self._now_mono())
    if not candidates:
      if any(is_url_expired(u) for u in urls):
        raise _CdnRefreshNeededError("所有 CDN 链接已过期")
      candidates = prioritize_cdn_urls(urls)
    if not candidates:
      raise RuntimeError("没有可用的 CDN 下载地址")

    part_path.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    saw_auth_expiry = False
    for url in candidates:
      if is_url_expired(url):
        saw_auth_expiry = True
        continue
      try:
        await self._download_single_url(url, part_path, bvid=bvid, on_bytes=on_bytes)
        _cleanup_file(_etag_meta_path(part_path))
        return part_path
      except _CdnRefreshNeededError as exc:
        saw_auth_expiry, last_err = True, exc
        self._mark_unhealthy(url, peer_host_url)
      except Exception as exc:
        last_err = exc
        self._mark_unhealthy(url, peer_host_url)
    if saw_auth_expiry:
      raise _CdnRefreshNeededError(str(last_err or "CDN 返回 403/410"))
    raise RuntimeError(f"CDN 流下载失败: {last_err}")

  async def _download_single_url(self, url: str, part_path: Path, *, bvid: str, on_bytes: Callable[[int], None] | None) -> None:
    client = self._get_http_client(url)
    restarted = False
    while True:
      offset = part_path.stat().st_size if part_path.is_file() else 0
      saved_etag = _read_saved_strong_etag(part_path) if offset > 0 else ""
      if offset > 0 and not saved_etag:
        _cleanup_file(part_path)
        _cleanup_file(_etag_meta_path(part_path))
        offset = 0

      async with client.stream("GET", url, headers=self._build_cdn_headers(bvid, offset=offset, strong_etag=saved_etag)) as resp:
        status = int(getattr(resp, "status_code", 0) or 0)
        if status in (403, 410):
          raise _CdnRefreshNeededError(f"CDN 返回 HTTP {status}")
        if status == 416 and offset > 0 and not restarted:
          _cleanup_file(part_path)
          _cleanup_file(_etag_meta_path(part_path))
          restarted = True
          continue
        if status not in (200, 206):
          raise RuntimeError(f"CDN HTTP 异常状态: {status}")

        resp_etag = _header_get(resp.headers, "etag")
        content_range = _header_get(resp.headers, "content-range")
        if offset > 0 and status == 206:
          cr_match = _CONTENT_RANGE_RE.match(content_range)
          cr_start = int(cr_match.group(1)) if cr_match else -1
          if not (is_strong_etag(resp_etag) and resp_etag == saved_etag) or (not cr_match or cr_start != offset):
            _cleanup_file(part_path)
            _cleanup_file(_etag_meta_path(part_path))
            if restarted:
              raise RuntimeError("CDN 断点续传校验持续失败")
            restarted = True
            continue
          mode = "ab"
        else:
          mode = "wb"
          _write_saved_etag(part_path, resp_etag)

        aiter = getattr(resp, "aiter_bytes", None) or getattr(resp, "aiter_content", None)
        if not callable(aiter):
          raise RuntimeError("HTTP 响应不支持流式读取")
        with open(part_path, mode) as fp:
          async for chunk in aiter():
            if chunk:
              fp.write(chunk)
              if on_bytes is not None:
                on_bytes(len(chunk))
        return

  async def remux_streams(self, video_path: Path, audio_path: Path | None, dst_path: Path) -> int:
    """使用 FFmpeg 无损拷贝封装为 faststart MP4，并原子晋升至目标路径。"""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    out_part = Path(f"{dst_path}.mux.part")
    _cleanup_file(out_part)
    cmd = [self._ffmpeg_bin, "-nostdin", "-y", "-probesize", "8M", "-analyzeduration", "10M", "-i", str(video_path)]
    if audio_path is not None:
      cmd.extend(["-i", str(audio_path)])
    cmd.extend(["-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(out_part)])

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    async with self._mux_sem:
      proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        creationflags=creationflags,
      )
      _, stderr_bytes = await proc.communicate()
      if proc.returncode != 0 or not out_part.is_file() or out_part.stat().st_size == 0:
        _cleanup_file(out_part)
        raise RuntimeError(f"FFmpeg 封装失败 (rc={proc.returncode}): {stderr_bytes.decode('utf-8', errors='replace')[-240:].strip()}")
      atomic_promote_file(str(out_part), str(dst_path))
    return int(dst_path.stat().st_size)

  async def download_part_video(
    self,
    bvid: str,
    cid: int,
    dst_path: Path,
    *,
    playurl_data: dict[str, Any],
    refresh_playurl: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    on_bytes: Callable[[int], None] | None = None,
  ) -> dict[str, Any]:
    """下载单个分 P（DASH 双流/静音单流或 durl），临期/403 仅刷新 1 次 playurl。"""
    del cid
    cur_data, refreshed = dict(playurl_data or {}), False
    v_part, a_part = Path(f"{dst_path}.video.part"), Path(f"{dst_path}.audio.part")
    try:
      while True:
        mode = str(cur_data.get("mode") or "dash").lower()
        try:
          if mode == "durl":
            durl_items = cur_data.get("durl") or []
            if not durl_items:
              raise RuntimeError("playurl 未返回可用 durl 地址")
            async with self._dl_sem:
              await self.download_stream(extract_stream_urls(durl_items[0]), v_part, bvid=bvid, on_bytes=on_bytes)
            size = await self.remux_streams(v_part, None, dst_path)
            return {"size": size, "qn": int(cur_data.get("qn") or 0), "mode": "durl"}

          v_urls = extract_stream_urls(cur_data.get("video"))
          a_urls = [] if cur_data.get("is_silent") else extract_stream_urls(cur_data.get("audio"))
          if not v_urls:
            raise RuntimeError("playurl 未返回可用视频流")
          async with self._dl_sem:
            if a_urls:
              v_task = asyncio.create_task(
                self.download_stream(v_urls, v_part, bvid=bvid, on_bytes=on_bytes, peer_host_url=a_urls[0])
              )
              a_task = asyncio.create_task(
                self.download_stream(a_urls, a_part, bvid=bvid, on_bytes=on_bytes, peer_host_url=v_urls[0])
              )
              try:
                await asyncio.gather(v_task, a_task)
              except BaseException:
                pending = [t for t in (v_task, a_task) if not t.done()]
                for t in pending:
                  t.cancel()
                if pending:
                  await asyncio.gather(*pending, return_exceptions=True)
                raise
            else:
              await self.download_stream(v_urls, v_part, bvid=bvid, on_bytes=on_bytes)
          size = await self.remux_streams(v_part, a_part if a_urls else None, dst_path)
          return {"size": size, "qn": int(cur_data.get("qn") or 0), "mode": "dash"}
        except _CdnRefreshNeededError:
          if refreshed or refresh_playurl is None:
            raise
          refreshed = True
          cur_data = dict(await refresh_playurl() or {})
    finally:
      for fp in (v_part, a_part, _etag_meta_path(v_part), _etag_meta_path(a_part)):
        _cleanup_file(fp)

  async def download_cover(self, cover_url: str, dst_dir: Path) -> dict[str, Any] | None:
    """无 Cookie 下载封面至 `.sidecars/{bvid}/cover.{ext}` 并探测宽高。"""
    norm_url = _normalize_cover_url(cover_url)
    if not norm_url:
      return None
    dst_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_dir / "cover.download.part"
    try:
      headers = {"User-Agent": DEFAULT_CHROME_UA, "Accept": "image/*,*/*;q=0.8", "Referer": DEFAULT_REFERER}
      async with self._get_http_client(norm_url).stream("GET", norm_url, headers=headers) as resp:
        if int(getattr(resp, "status_code", 0) or 0) != 200:
          return None
        raw_ctype = _header_get(resp.headers, "content-type")
        ctype = raw_ctype.split(";", 1)[0].strip().lower()
        if ctype and not ctype.startswith("image/") and ctype != "application/octet-stream":
          return None
        cl_raw = _header_get(resp.headers, "content-length")
        if cl_raw:
          try:
            if int(cl_raw) > _MAX_COVER_BYTES:
              return None
          except ValueError:
            pass
        ext = _detect_cover_ext(norm_url, raw_ctype)
        aiter = getattr(resp, "aiter_bytes", None) or getattr(resp, "aiter_content", None)
        if not callable(aiter):
          return None
        written = 0
        oversized = False
        with open(tmp_path, "wb") as fp:
          async for chunk in aiter():
            if not chunk:
              continue
            written += len(chunk)
            if written > _MAX_COVER_BYTES:
              oversized = True
              break
            fp.write(chunk)
        if oversized:
          _cleanup_file(tmp_path)
          return None
      if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
        _cleanup_file(tmp_path)
        return None
      width, height = _probe_image_size(tmp_path)
      if width <= 0 or height <= 0:
        _cleanup_file(tmp_path)
        return None
      final_path = dst_dir / f"cover.{ext}"
      atomic_promote_file(str(tmp_path), str(final_path))
      return {"path": str(final_path), "ext": ext, "width": width, "height": height, "file_size": int(final_path.stat().st_size)}
    except Exception:
      _cleanup_file(tmp_path)
      return None
