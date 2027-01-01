"""Twitter / X GraphQL queryId 动态发现与解析辅助（供 404 自愈复用）。"""

from __future__ import annotations

import re
from typing import Any, Awaitable, Callable, Collection
from urllib.parse import urljoin

from .constants import DOMAIN
from .transaction import (
  X_WEB_ENTRY_FALLBACK_REGEX,
  X_WEB_ENTRY_REGEX,
  X_WEB_STATIC_IMPORT_REGEX,
  page_headers,
)

_MAIN_JS_RE = re.compile(
  r"https://abs\.twimg\.com/responsive-web/client-web(?:-[a-z]+)?/main\.[A-Za-z0-9_-]+\.js"
)
_QID_BEFORE_OP_RE = re.compile(
  r'queryId\s*:\s*["\']([A-Za-z0-9_-]+)["\']\s*,\s*operationName\s*:\s*["\']([A-Za-z0-9_]+)["\']'
)
_OP_BEFORE_QID_RE = re.compile(
  r'operationName\s*:\s*["\']([A-Za-z0-9_]+)["\']\s*,\s*queryId\s*:\s*["\']([A-Za-z0-9_-]+)["\']'
)


def extract_query_ids_from_js(js_text: str, *, target_ops: Collection[str] | None = None) -> dict[str, str]:
  """从 X 前端脚本中提取 operationName -> queryId 映射（兼容两种字段顺序）。"""
  if not js_text:
    return {}
  allow = set(target_ops) if target_ops else None
  found: dict[str, str] = {}
  for qid, op in _QID_BEFORE_OP_RE.findall(js_text):
    if allow is None or op in allow:
      found[op] = qid
  for op, qid in _OP_BEFORE_QID_RE.findall(js_text):
    if (allow is None or op in allow) and op not in found:
      found[op] = qid
  return found


def _decode_text(response: Any) -> str:
  content = getattr(response, "content", None)
  if isinstance(content, (bytes, bytearray)):
    return content.decode("utf-8", errors="replace")
  return str(getattr(response, "text", "") or "")


def _find_script_candidates(html_text: str) -> tuple[list[str], str | None]:
  main_urls = list(dict.fromkeys(_MAIN_JS_RE.findall(html_text or "")))
  entry_match = X_WEB_ENTRY_REGEX.search(html_text or "") or X_WEB_ENTRY_FALLBACK_REGEX.search(html_text or "")
  entry_url = entry_match.group(1) if (entry_match and entry_match.lastindex) else (entry_match.group(0) if entry_match else None)
  return main_urls, entry_url


async def fetch_fresh_gql_query_ids(
  send_fn: Callable[..., Awaitable[Any]],
  headers: dict[str, str] | None,
  *,
  cached_home_html: str = "",
  target_ops: Collection[str] | None = None,
) -> dict[str, str]:
  """通过主页与主脚本动态提取最新 GraphQL queryId（复用调用方的 TLS 伪装与代理）。"""
  clean_headers = page_headers(headers)
  html_text = str(cached_home_html or "")
  main_urls, entry_url = _find_script_candidates(html_text)
  if not main_urls and not entry_url:
    resp = await send_fn("GET", f"https://{DOMAIN}/home", headers=clean_headers, follow_redirects=True)
    if getattr(resp, "status_code", 0) == 200:
      html_text = _decode_text(resp)
      main_urls, entry_url = _find_script_candidates(html_text)
      cached_home_html = ""

  found: dict[str, str] = {}
  want = set(target_ops) if target_ops else None

  async def _scan_candidates(m_urls: list[str], e_url: str | None) -> None:
    for js_url in m_urls[:3]:
      resp = await send_fn("GET", js_url, headers=clean_headers)
      if getattr(resp, "status_code", 0) != 200:
        continue
      found.update(extract_query_ids_from_js(_decode_text(resp), target_ops=want))
      if want and want.issubset(found.keys()):
        return

    if e_url and (not want or not want.issubset(found.keys())):
      resp = await send_fn("GET", e_url, headers=clean_headers)
      if getattr(resp, "status_code", 0) != 200:
        return
      entry_text = _decode_text(resp)
      found.update(extract_query_ids_from_js(entry_text, target_ops=want))
      if want and want.issubset(found.keys()):
        return
      imports = list(dict.fromkeys(X_WEB_STATIC_IMPORT_REGEX.findall(entry_text)))
      for rel_path in imports[:8]:
        chunk_resp = await send_fn("GET", urljoin(e_url, rel_path), headers=clean_headers)
        if getattr(chunk_resp, "status_code", 0) != 200:
          continue
        found.update(extract_query_ids_from_js(_decode_text(chunk_resp), target_ops=want))
        if want and want.issubset(found.keys()):
          return

  await _scan_candidates(main_urls, entry_url)
  if cached_home_html and (not found or (want and not want.issubset(found.keys()))):
    resp = await send_fn("GET", f"https://{DOMAIN}/home", headers=clean_headers, follow_redirects=True)
    if getattr(resp, "status_code", 0) == 200:
      fresh_main, fresh_entry = _find_script_candidates(_decode_text(resp))
      extra_main = [u for u in fresh_main if u not in main_urls]
      extra_entry = fresh_entry if fresh_entry != entry_url else None
      if extra_main or extra_entry:
        await _scan_candidates(extra_main, extra_entry)

  return found


__all__ = ["extract_query_ids_from_js", "fetch_fresh_gql_query_ids"]
