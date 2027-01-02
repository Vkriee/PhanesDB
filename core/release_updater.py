"""PhanesDB 正式发布版 GitHub Releases 检查更新模块 (core/release_updater.py)。

纯 Python 标准库实现：
- 仅面向脱离 Git 的正式发布安装目录（根目录含 `release.json` 且 `channel == "release"`）
- 严格校验 HTTPS 与 GitHub 官方域名白名单（含重定向每一跳），复用全局代理配置
- 支持 `If-None-Match` ETag 条件请求避免触发 GitHub 未认证频率限制
- 识别 `release-meta.json` 中的 Python 次版本兼容要求，不兼容时引导下载完整包
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any
import urllib.error
import urllib.request

from .proxy_env import load_global_network_proxy_settings
from .release_meta import (
  CHECKSUMS_FILE,
  RELEASE_ASSET_META_FILE,
  is_allowed_github_url,
  is_newer_version,
  load_release_info,
  normalize_tag,
  normalize_version,
  parse_python_minor,
)

_USER_AGENT = "PhanesDB-ReleaseUpdater/1.0"
_MAX_API_BYTES = 1024 * 1024
_MAX_META_BYTES = 64 * 1024


class _SafeGithubRedirectHandler(urllib.request.HTTPRedirectHandler):
  """拦截所有重定向并校验目标地址仍位于 HTTPS GitHub 官方白名单内。"""

  def redirect_request(
    self,
    req: urllib.request.Request,
    fp: Any,
    code: int,
    msg: str,
    headers: Any,
    newurl: str,
  ) -> urllib.request.Request | None:
    if not is_allowed_github_url(newurl):
      raise ValueError(f"已拦截非受信任的更新重定向地址: {newurl}")
    return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_github_opener(project_root: str) -> urllib.request.OpenerDirector:
  """构造遵循项目全局代理设置且强制校验 GitHub 重定向白名单的 HTTP Opener。"""
  proxy_url, use_system_proxy = load_global_network_proxy_settings(project_root)
  handlers: list[Any] = [_SafeGithubRedirectHandler()]
  if proxy_url:
    handlers.insert(0, urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
  elif not use_system_proxy:
    handlers.insert(0, urllib.request.ProxyHandler({}))
  return urllib.request.build_opener(*handlers)


def _format_http_error(ex: urllib.error.HTTPError) -> str:
  code = int(getattr(ex, "code", 0) or 0)
  remaining = ""
  try:
    remaining = str(ex.headers.get("X-RateLimit-Remaining") or "").strip() if ex.headers else ""
  except Exception:
    remaining = ""
  if code in (403, 429) and (remaining == "0" or code == 429):
    return "检查更新过于频繁，已被 GitHub 暂时限流，请稍后再试"
  if code == 404:
    return "尚未检测到已发布的正式版本"
  return f"检查更新失败 (HTTP {code})"


def _request_json(
  opener: urllib.request.OpenerDirector,
  url: str,
  *,
  timeout: float,
  etag: str = "",
  max_bytes: int = _MAX_API_BYTES,
) -> tuple[int, dict[str, Any] | None, str]:
  if not is_allowed_github_url(url):
    raise ValueError(f"已拒绝非受信任的更新地址: {url}")
  headers = {
    "Accept": "application/vnd.github+json",
    "User-Agent": _USER_AGENT,
    "X-GitHub-Api-Version": "2022-11-28",
  }
  if etag:
    headers["If-None-Match"] = etag
  req = urllib.request.Request(url, headers=headers, method="GET")
  with opener.open(req, timeout=max(3.0, float(timeout))) as resp:
    status = int(getattr(resp, "status", 200) or 200)
    if status == 304:
      return 304, None, etag
    raw = resp.read(max_bytes + 1)
    if len(raw) > max_bytes:
      raise ValueError("更新接口响应体超出预期大小")
    new_etag = str(resp.headers.get("ETag") or "").strip() if getattr(resp, "headers", None) else ""
    parsed = json.loads(raw.decode("utf-8", errors="replace"))
    if not isinstance(parsed, dict):
      raise ValueError("更新接口返回格式异常")
    return status, parsed, new_etag


def _extract_release_notes(body: str, fallback_name: str, remote_tag: str) -> tuple[str, list[str]]:
  lines: list[str] = []
  for raw in str(body or "").splitlines():
    ln = raw.strip()
    if ln:
      lines.append(ln)
  if lines:
    headline = lines[0][:120]
    return headline, lines[:12]
  clean_name = str(fallback_name or "").strip()
  if clean_name:
    return clean_name[:120], [clean_name]
  fallback = f"发现新版本 {remote_tag}"
  return fallback, []


def _select_release_assets(
  release_payload: dict[str, Any],
  meta_payload: dict[str, Any] | None,
) -> dict[str, Any]:
  raw_assets = release_payload.get("assets")
  by_name: dict[str, dict[str, Any]] = {}
  if isinstance(raw_assets, list):
    for item in raw_assets:
      if not isinstance(item, dict):
        continue
      name = str(item.get("name") or "").strip()
      url = str(item.get("browser_download_url") or "").strip()
      if name and url and is_allowed_github_url(url):
        by_name[name] = item

  meta_assets = meta_payload.get("assets") if isinstance(meta_payload, dict) and isinstance(meta_payload.get("assets"), dict) else {}

  def _pick(meta_key: str, suffix: str, exact: str = "") -> dict[str, Any] | None:
    if exact and exact in by_name:
      return by_name[exact]
    preferred = str(meta_assets.get(meta_key) or "").strip()
    if preferred and preferred in by_name:
      return by_name[preferred]
    for name, item in by_name.items():
      if suffix and name.lower().endswith(suffix.lower()):
        return item
    return None

  patch_item = _pick("patch", "-patch.zip")
  full_item = _pick("full", "-full.zip")
  checksums_item = _pick("checksums", "", exact=CHECKSUMS_FILE)
  meta_item = by_name.get(RELEASE_ASSET_META_FILE)
  return {
    "patch_name": str(patch_item.get("name") or "") if patch_item else "",
    "patch_url": str(patch_item.get("browser_download_url") or "") if patch_item else "",
    "patch_size_bytes": int(patch_item.get("size") or 0) if patch_item else 0,
    "full_name": str(full_item.get("name") or "") if full_item else "",
    "full_url": str(full_item.get("browser_download_url") or "") if full_item else "",
    "full_size_bytes": int(full_item.get("size") or 0) if full_item else 0,
    "checksums_name": str(checksums_item.get("name") or "") if checksums_item else "",
    "checksums_url": str(checksums_item.get("browser_download_url") or "") if checksums_item else "",
    "meta_url": str(meta_item.get("browser_download_url") or "") if meta_item else "",
  }


def _fetch_release_asset_meta(
  opener: urllib.request.OpenerDirector,
  release_payload: dict[str, Any],
  *,
  timeout: float,
) -> dict[str, Any] | None:
  selected = _select_release_assets(release_payload, None)
  meta_url = selected.get("meta_url") or ""
  if not meta_url:
    return None
  try:
    _, data, _ = _request_json(opener, meta_url, timeout=min(timeout, 8.0), max_bytes=_MAX_META_BYTES)
    return data
  except Exception:
    return None


def _base_release_status(release_info: dict[str, Any], *, now_ts: int) -> dict[str, Any]:
  local_ver = str(release_info.get("version") or "")
  local_tag = str(release_info.get("tag") or "") or normalize_tag(local_ver)
  local_commit = str(release_info.get("commit") or "")[:7]
  repo = str(release_info.get("repo") or "")
  return {
    "update_mode": "release",
    "can_update": True,
    "is_git_repo": False,
    "git_available": False,
    "branch": "release",
    "local_full_commit": str(release_info.get("commit") or ""),
    "local_commit": local_commit,
    "local_subject": f"正式版 {local_tag}" if local_tag else "正式版",
    "local_version": local_ver,
    "local_tag": local_tag,
    "remote_version": local_ver,
    "remote_tag": local_tag,
    "release_repo": repo,
    "release_url": f"https://github.com/{repo}/releases" if repo else "",
    "release_notes": [],
    "requires_full_package": False,
    "patch_size_bytes": 0,
    "dirty": False,
    "dirty_files": [],
    "has_update": False,
    "behind_count": 0,
    "remote_commit": "",
    "latest_subject": "",
    "commits": [],
    "checked_at": now_ts,
    "error": "",
  }


def fetch_latest_release_bundle(
  project_root: str,
  *,
  timeout: float = 10.0,
  etag: str = "",
) -> dict[str, Any]:
  """读取最新正式发布信息与精选资产列表（供检查更新与执行更新共用）。"""
  release_info = load_release_info(project_root)
  if release_info is None:
    raise RuntimeError("当前目录不是正式发布版安装目录，缺少有效的 release.json。")
  repo = str(release_info["repo"])
  api_url = f"https://api.github.com/repos/{repo}/releases/latest"
  opener = build_github_opener(project_root)
  status, payload, new_etag = _request_json(opener, api_url, timeout=timeout, etag=etag)
  if status == 304:
    return {"not_modified": True, "etag": new_etag, "release_info": release_info}
  assert payload is not None
  meta_payload = _fetch_release_asset_meta(opener, payload, timeout=timeout)
  assets = _select_release_assets(payload, meta_payload)
  remote_tag = str(payload.get("tag_name") or "").strip()
  remote_ver = normalize_version(remote_tag)
  html_url = str(payload.get("html_url") or "").strip()
  if not is_allowed_github_url(html_url):
    html_url = f"https://github.com/{repo}/releases/latest"
  headline, notes = _extract_release_notes(
    str(payload.get("body") or ""),
    str(payload.get("name") or ""),
    remote_tag or remote_ver,
  )
  local_py = parse_python_minor(str(release_info.get("python_version") or "")) or f"{sys.version_info.major}.{sys.version_info.minor}"
  remote_py = parse_python_minor(str((meta_payload or {}).get("python_version") or ""))
  requires_full = bool(remote_py and local_py and remote_py != local_py)
  return {
    "not_modified": False,
    "etag": new_etag,
    "release_info": release_info,
    "remote_tag": remote_tag or normalize_tag(remote_ver),
    "remote_version": remote_ver,
    "release_url": html_url,
    "headline": headline,
    "notes": notes,
    "assets": assets,
    "local_python_version": local_py,
    "remote_python_version": remote_py,
    "requires_full_package": requires_full,
  }


def check_release_update_sync(
  project_root: str,
  *,
  timeout: float = 10.0,
  etag_cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """同步检查公开分发仓最新正式版本（供线程池调用，零 Git 依赖）。"""
  now_ts = int(time.time())
  release_info = load_release_info(project_root)
  if release_info is None:
    return {
      "update_mode": "none",
      "can_update": False,
      "is_git_repo": False,
      "git_available": False,
      "branch": "",
      "local_commit": "",
      "local_subject": "",
      "dirty": False,
      "dirty_files": [],
      "has_update": False,
      "behind_count": 0,
      "remote_commit": "",
      "latest_subject": "",
      "commits": [],
      "checked_at": now_ts,
      "error": "缺少有效的 release.json",
    }

  base = _base_release_status(release_info, now_ts=now_ts)
  repo = str(release_info["repo"])
  cached_etag = ""
  cached_status: dict[str, Any] | None = None
  if isinstance(etag_cache, dict) and etag_cache.get("repo") == repo:
    cached_etag = str(etag_cache.get("etag") or "")
    raw_cached = etag_cache.get("status")
    if isinstance(raw_cached, dict):
      cached_status = raw_cached

  try:
    bundle = fetch_latest_release_bundle(project_root, timeout=timeout, etag=cached_etag)
    if bundle.get("not_modified") and cached_status is not None:
      return {**cached_status, "checked_at": now_ts, "error": ""}

    remote_ver = str(bundle.get("remote_version") or "")
    remote_tag = str(bundle.get("remote_tag") or "")
    local_ver = str(release_info.get("version") or "")
    has_update = bool(remote_ver and is_newer_version(remote_ver, local_ver))
    assets = bundle.get("assets") or {}
    notes: list[str] = list(bundle.get("notes") or [])
    requires_full = bool(bundle.get("requires_full_package"))
    has_patch = bool(assets.get("patch_url") and assets.get("checksums_url"))
    if has_update and not has_patch:
      requires_full = True

    result: dict[str, Any] = {
      **base,
      "remote_version": remote_ver or local_ver,
      "remote_tag": remote_tag or base["local_tag"],
      "remote_commit": remote_tag,
      "release_url": str(bundle.get("release_url") or base["release_url"]),
      "has_update": has_update,
      "behind_count": 1 if has_update else 0,
      "latest_subject": str(bundle.get("headline") or "") if has_update else "",
      "release_notes": notes if has_update else [],
      "commits": ([{"hash": remote_tag or remote_ver, "subject": ln} for ln in notes[:10]] if has_update else []),
      "requires_full_package": requires_full if has_update else False,
      "can_update": not (has_update and requires_full),
      "patch_size_bytes": int(assets.get("patch_size_bytes") or 0) if has_update else 0,
    }
    if isinstance(etag_cache, dict):
      etag_cache["repo"] = repo
      etag_cache["etag"] = str(bundle.get("etag") or "")
      etag_cache["status"] = dict(result)
    return result
  except urllib.error.HTTPError as ex:
    base["error"] = _format_http_error(ex)
    return base
  except (urllib.error.URLError, TimeoutError):
    base["error"] = "检查更新超时或网络不可达，请检查网络或代理设置"
    return base
  except Exception as ex:
    base["error"] = str(ex)[:200]
    return base


def get_local_release_status(project_root: str) -> dict[str, Any] | None:
  """无网络读取本地正式版状态（供应用启动初始化 `AppUpdater` 使用）。"""
  release_info = load_release_info(project_root)
  if release_info is None:
    return None
  return _base_release_status(release_info, now_ts=0)
