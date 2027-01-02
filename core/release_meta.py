"""PhanesDB 正式发布包元信息、校验与路径保护共享模块 (core/release_meta.py)。

纯 Python 标准库实现，供发布打包器、自检器、正式版更新检查器与独立更新执行器共用，
确保渠道识别、版本比较、GitHub HTTPS 白名单校验与用户数据保护规则只有单一真相源。
"""

from __future__ import annotations

import json
import os
import re
from typing import Any
from urllib.parse import urlparse

RELEASE_CHANNEL = "release"
RELEASE_INFO_FILE = "release.json"
RELEASE_MANIFEST_FILE = "release_manifest.json"
RELEASE_ASSET_META_FILE = "release-meta.json"
CHECKSUMS_FILE = "SHA256SUMS.txt"

ALLOWED_GITHUB_HOSTS: frozenset[str] = frozenset({
  "api.github.com",
  "github.com",
  "objects.githubusercontent.com",
  "release-assets.githubusercontent.com",
})

_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SEMVER_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.-]+)?$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

PROTECTED_REL_PREFIXES: tuple[str, ...] = (
  "data/",
  "PhanesDBDB/",
  "ui/node_modules/",
  "host/webview2_data/",
  ".修改记录/",
  ".superpowers/",
  "bak/",
  ".git/",
  ".venv/",
  "venv/",
)

PROTECTED_EXACT_RELS: frozenset[str] = frozenset({
  ".git",
  ".venv",
  "venv",
  "data",
  "PhanesDBDB",
  ".venv/pyvenv.cfg",
})

FORBIDDEN_FILE_SUFFIXES: tuple[str, ...] = (
  ".db",
  ".db-wal",
  ".db-shm",
  ".sqlite",
  ".sqlite3",
  ".log",
  ".pyc",
  ".pyo",
)

_PLUGIN_DATA_RE = re.compile(r"^plugins/[^/]+/data(?:/|$)")
_PLUGIN_CFG_RE = re.compile(r"^plugins/[^/]+/config\.json$")
_TEMP_HOST_RE = re.compile(r"^host/.+_PhanesDBHost\.exe$", re.IGNORECASE)


def normalize_rel_path(raw: str) -> str:
  """归一化相对路径为正斜杠形式（不解析 `..`，由安全校验函数显式拦截）。"""
  cleaned = str(raw or "").replace("\\", "/").strip()
  while cleaned.startswith("./"):
    cleaned = cleaned[2:]
  return cleaned


def is_safe_rel_path(raw: str) -> bool:
  """校验路径为安全的相对路径（禁止绝对路径、盘符、空段与 `..` 穿越）。"""
  text = str(raw or "")
  if not text or "\x00" in text:
    return False
  norm = text.replace("\\", "/")
  if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
    return False
  parts = norm.split("/")
  for part in parts:
    if part in ("", ".", ".."):
      return False
  return True


def is_protected_rel_path(raw: str) -> bool:
  """判断相对路径是否属于用户数据、插件配置/数据库、虚拟环境或 Git 元数据等严禁触碰路径。"""
  rel = normalize_rel_path(raw)
  if not rel:
    return True
  low = rel.lower()
  if rel in PROTECTED_EXACT_RELS or any(rel.startswith(p) for p in PROTECTED_REL_PREFIXES):
    return True
  if _PLUGIN_DATA_RE.match(rel) or _PLUGIN_CFG_RE.match(rel) or _TEMP_HOST_RE.match(rel):
    return True
  if low.endswith(FORBIDDEN_FILE_SUFFIXES):
    return True
  return False


def is_valid_github_repo(repo: str) -> bool:
  """严格校验 GitHub `owner/repo` 格式，防止注入非法 URL 路径。"""
  clean = str(repo or "").strip()
  if not _GITHUB_REPO_RE.match(clean):
    return False
  owner, name = clean.split("/", 1)
  return owner not in (".", "..") and name not in (".", "..")


def extract_github_repo_from_url(url: str) -> str | None:
  """从 GitHub HTTPS 或 SSH 远端地址中提取 `owner/repo`。"""
  raw = str(url or "").strip()
  if not raw:
    return None
  ssh_match = re.match(r"^git@github\.com:([^/\s]+/[^/\s]+?)(?:\.git)?/?$", raw, re.IGNORECASE)
  if ssh_match:
    cand = ssh_match.group(1)
    return cand if is_valid_github_repo(cand) else None
  parsed = urlparse(raw)
  if parsed.scheme in ("http", "https") and parsed.hostname and parsed.hostname.lower() == "github.com":
    path = parsed.path.strip("/")
    if path.endswith(".git"):
      path = path[:-4]
    return path if is_valid_github_repo(path) else None
  return None


def is_allowed_github_url(url: str) -> bool:
  """校验 URL 为 HTTPS 且主机位于 GitHub 正式发布域名白名单中。"""
  parsed = urlparse(str(url or "").strip())
  if parsed.scheme.lower() != "https" or not parsed.hostname:
    return False
  return parsed.hostname.lower() in ALLOWED_GITHUB_HOSTS


def normalize_version(tag_or_version: str) -> str:
  """去除版本前缀 `v`/`V` 并返回规范版本号字符串。"""
  text = str(tag_or_version or "").strip()
  if text.startswith(("v", "V")) and len(text) > 1 and text[1].isdigit():
    return text[1:]
  return text


def normalize_tag(tag_or_version: str) -> str:
  """确保版本标签以 `v` 开头（供 GitHub Release 标签与打包文件名使用）。"""
  ver = normalize_version(tag_or_version)
  if not ver:
    return ""
  return f"v{ver}" if ver[0].isdigit() else ver


def parse_semver(tag_or_version: str) -> tuple[int, int, int, str] | None:
  """解析语义化版本号 `(major, minor, patch, suffix)`；非标准格式返回 None。"""
  m = _SEMVER_RE.match(str(tag_or_version or "").strip())
  if not m:
    return None
  raw = str(tag_or_version).strip()
  suffix = ""
  core_end = m.end(3)
  if core_end < len(raw):
    suffix = raw[core_end:]
  return int(m.group(1)), int(m.group(2)), int(m.group(3)), suffix


def is_newer_version(remote_ver: str, local_ver: str) -> bool:
  """比较远端版本是否严格高于本地版本（支持 prerelease 劣于正式版规则）。"""
  r = parse_semver(remote_ver)
  l = parse_semver(local_ver)
  if r is not None and l is not None:
    if r[:3] != l[:3]:
      return r[:3] > l[:3]
    r_pre = r[3].startswith("-")
    l_pre = l[3].startswith("-")
    if r_pre != l_pre:
      return not r_pre
    return r[3] > l[3] if r_pre and l_pre else False
  rn = normalize_version(remote_ver)
  ln = normalize_version(local_ver)
  return bool(rn and rn != ln)


def parse_python_minor(ver: str) -> str:
  """将 Python 版本字符串规整为 `major.minor`（如 `3.14`）。"""
  parts = str(ver or "").strip().split(".")
  if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
    return f"{int(parts[0])}.{int(parts[1])}"
  return str(ver or "").strip()


def load_release_info(project_root: str) -> dict[str, Any] | None:
  """读取并校验项目根目录的 `release.json`；非正式发布安装目录返回 None。"""
  path = os.path.join(os.path.abspath(project_root), RELEASE_INFO_FILE)
  if not os.path.isfile(path):
    return None
  try:
    with open(path, "r", encoding="utf-8") as f:
      data = json.load(f)
  except (OSError, ValueError):
    return None
  if not isinstance(data, dict):
    return None
  if str(data.get("channel") or "").strip().lower() != RELEASE_CHANNEL:
    return None
  repo = str(data.get("repo") or "").strip()
  if not is_valid_github_repo(repo):
    return None
  version = normalize_version(str(data.get("version") or ""))
  tag = str(data.get("tag") or "").strip() or (normalize_tag(version) if version else "")
  return {
    **data,
    "channel": RELEASE_CHANNEL,
    "repo": repo,
    "version": version,
    "tag": tag,
    "python_version": parse_python_minor(str(data.get("python_version") or "")),
  }


def is_release_install(project_root: str) -> bool:
  """快速判断给定目录是否为脱离 Git 的正式发布版安装目录。"""
  return load_release_info(project_root) is not None


def load_release_manifest(project_root: str) -> list[str] | None:
  """读取 `release_manifest.json` 中的程序文件相对路径清单；缺失或损坏返回 None。"""
  path = os.path.join(os.path.abspath(project_root), RELEASE_MANIFEST_FILE)
  if not os.path.isfile(path):
    return None
  try:
    with open(path, "r", encoding="utf-8") as f:
      data = json.load(f)
  except (OSError, ValueError):
    return None
  raw_files = data.get("files") if isinstance(data, dict) else None
  if not isinstance(raw_files, list):
    return None
  out: list[str] = []
  seen: set[str] = set()
  for item in raw_files:
    if not isinstance(item, str):
      continue
    rel = normalize_rel_path(item)
    if is_safe_rel_path(rel) and not is_protected_rel_path(rel) and rel not in seen:
      seen.add(rel)
      out.append(rel)
  return out


def parse_sha256sums(text: str) -> dict[str, str]:
  """解析标准 `SHA256SUMS.txt` 内容，返回 `{文件名: 小写sha256}` 映射。"""
  sums: dict[str, str] = {}
  for raw in str(text or "").splitlines():
    line = raw.strip()
    if not line or line.startswith("#"):
      continue
    parts = line.split(None, 1)
    if len(parts) != 2:
      continue
    digest, raw_name = parts[0].strip(), parts[1].strip()
    if raw_name.startswith("*"):
      raw_name = raw_name[1:]
    if _SHA256_RE.match(digest) and raw_name:
      sums[os.path.basename(raw_name.replace("\\", "/"))] = digest.lower()
  return sums


def format_sha256sums(entries: list[tuple[str, str]]) -> str:
  """生成标准 LF 换行的 `SHA256SUMS.txt` 内容。"""
  lines = [f"{digest.lower()}  {name}" for name, digest in entries]
  return "\n".join(lines) + ("\n" if lines else "")
