"""Twitter / X 插件核心协议 Hook (plugins/twitter/core_hooks.py)。

父进程通过 `plugins.twitter.core_hooks` 惰性加载，子进程通过 `import core_hooks` 复用 Cookie 校验；
严禁在此模块中修改 `sys.path` 或导入子进程全局状态模块 `config.py`。
"""

from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import unquote

import httpx

from core.plugin_manager.hook_loader import OnlineActionError, UnfavoriteContext

try:
  from .twifork.auth import extract_uid_from_cookies, format_cookie_header_from_map, parse_cookies_input
  from .twifork.constants import DEFAULT_IMPERSONATE, DEFAULT_LANGUAGE, VALID_IMPERSONATES, VALID_LANGUAGES
except ImportError:
  from twifork.auth import extract_uid_from_cookies, format_cookie_header_from_map, parse_cookies_input
  from twifork.constants import DEFAULT_IMPERSONATE, DEFAULT_LANGUAGE, VALID_IMPERSONATES, VALID_LANGUAGES

_DEFAULT_UA = (
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) " "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36")

# X Web 客户端公开固定 Bearer Token
_X_PUBLIC_BEARER = (
  "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs" "%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA")

_X_URL_RE = re.compile(r"(?:https?://)?(?:(?:www|mobile)\.)?(?:x|twitter)\.com/@?([A-Za-z0-9_]{1,15})(?:[/?#]|$)",
  re.IGNORECASE)
_X_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_X_RESERVED_PATHS = frozenset(
  {"home", "explore", "i", "search", "notifications", "messages", "settings", "intent", "hashtag", "compose", "login",
    "signup", "tos", "privacy"}
)
_X_MAIN_JS_RE = re.compile(r"https://abs\.twimg\.com/responsive-web/client-web(?:-[a-z]+)?/main\.[A-Za-z0-9_-]+\.js")
_X_QID_OP_RE = re.compile(
  r'queryId\s*:\s*["\']([A-Za-z0-9_-]+)["\']\s*,\s*operationName\s*:\s*["\'](UnfavoriteTweet|DeleteBookmark)["\']'
)

_X_QUERY_IDS: dict[str, str] = {"UnfavoriteTweet": "ZYKSe-w7KEslx3JhSIk5LA", "DeleteBookmark": "Wlmlj2-xzyS1GN3a6cj-mQ"}

def normalize_target_list(items: Any) -> list[str]:
  tokens: list[str] = []
  if isinstance(items, str):
    tokens = [t.strip() for t in re.split(r"[\r\n,;，；\s]+", items) if t.strip()]
  elif isinstance(items, list):
    tokens = [str(t).strip() for t in items if str(t).strip()]

  out: list[str] = []
  seen: set[str] = set()
  for tok in tokens:
    if tok.startswith("#"):
      continue
    m = _X_URL_RE.search(tok)
    if m:
      tok = m.group(1)
    elif re.match(r"^https?://", tok, re.IGNORECASE) or "/" in tok:
      continue
    else:
      tok = tok.lstrip("@").strip()
      if not _X_HANDLE_RE.match(tok):
        continue
    if not tok or tok.lower() in _X_RESERVED_PATHS:
      continue
    if tok.lower() not in seen:
      seen.add(tok.lower())
      out.append(tok)
  return out

def _normalize_handle(raw: Any) -> str:
  s = str(raw or "").strip().rstrip("/")
  if not s:
    return ""
  if "/" in s:
    parts = [p for p in s.split("/") if p]
    if parts and parts[-1].lower() in ("likes", "media", "with_replies"):
      parts = parts[:-1]
    s = parts[-1] if parts else ""
  return s.lstrip("@").strip().lower()

def inspect_twitter_cookies(cookie_str: str) -> dict[str, Any]:
  parsed = parse_cookies_input(cookie_str)
  auth_token = parsed.get("auth_token", "").strip()
  ct0 = parsed.get("ct0", "").strip()
  uid = extract_uid_from_cookies(parsed)
  logged_in = bool(auth_token and ct0)
  return {"logged_in": logged_in, "uid": uid, "account_name": "", "has_auth_token": bool(auth_token),
    "has_ct0": bool(ct0), "cookie_count": len(parsed)}

def inspect_cookies(cookie_str: str) -> dict[str, Any]:
  return inspect_twitter_cookies(cookie_str)

async def verify_twitter_login(cookie_str: str, proxy: str | None = None, *,
  use_system_proxy: bool = True) -> dict[str, Any]:
  """携带已提取的 Twitter/X Cookies 请求 account/settings.json 校验登录态并解析当前账号 screen_name。"""
  info = inspect_twitter_cookies(cookie_str)
  if not info.get("logged_in"):
    return {**info, "verified": False}

  parsed = parse_cookies_input(cookie_str)
  ct0 = parsed.get("ct0", "").strip()
  cookie_header = format_cookie_header_from_map(parsed)
  headers = {"User-Agent": _DEFAULT_UA, "Authorization": f"Bearer {_X_PUBLIC_BEARER}", "x-csrf-token": ct0,
    "x-twitter-auth-type": "OAuth2Session", "x-twitter-active-user": "yes", "Accept": "application/json",
    "Referer": "https://x.com/home", "Cookie": cookie_header}
  kwargs = _build_client_kwargs(proxy=proxy, use_system_proxy=use_system_proxy, timeout=8.0)

  try:
    async with httpx.AsyncClient(**kwargs) as client:
      for endpoint in ("https://x.com/i/api/1.1/account/settings.json", "https://api.x.com/1.1/account/settings.json"):
        try:
          r = await client.get(endpoint, headers=headers)
        except Exception:
          continue
        if r.status_code == 200:
          payload = r.json()
          if isinstance(payload, dict):
            screen_name = str(payload.get("screen_name") or "").strip().lstrip("@")
            if screen_name:
              return {**info, "logged_in": True, "verified": True, "account_name": screen_name}
        elif r.status_code in (401, 403):
          return {**info, "logged_in": False, "verified": True}
  except Exception:
    pass
  return {**info, "verified": False}

def format_cookie_status(meta: dict[str, Any]) -> str:
  if meta.get("logged_in"):
    acct = str(meta.get("account_name") or "").strip().lstrip("@")
    uid_part = f" (@{acct})" if acct else (f" UID {meta['uid']}" if meta.get("uid") else "")
    return f"已登录 Twitter / X{uid_part}"
  return "未检测到有效 auth_token / ct0 登录态"

async def verify_cookies_online(cookie_str: str, proxy: str | None = None, meta: dict[str, Any] | None = None, *,
  use_system_proxy: bool = True) -> dict[str, Any]:
  info = dict(meta) if isinstance(meta, dict) else inspect_twitter_cookies(cookie_str)
  if info.get("logged_in"):
    info = await verify_twitter_login(cookie_str, proxy=proxy, use_system_proxy=use_system_proxy)
  info["status_text"] = format_cookie_status(info)
  return info

def apply_synced_cookies(cfg: dict[str, Any], cookie_str: str, meta: dict[str, Any]) -> dict[str, Any]:
  status_text = str(meta.get("status_text") or format_cookie_status(meta))
  auth_patch: dict[str, Any] = {"cookies": cookie_str, "cookie_updated_at": int(time.time()),
    "account_status": status_text}
  if meta.get("uid"):
    auth_patch["uid"] = str(meta["uid"])
  if meta.get("account_name"):
    auth_patch["account_name"] = str(meta["account_name"])
  return {"auth": auth_patch}

def _normalize_media_types(raw_map: Any, valid_medias: list[str]) -> dict[str, str]:
  if not isinstance(raw_map, dict):
    return {}
  valid_set = {m.lower() for m in valid_medias if m}
  if not valid_set:
    return {}
  out: dict[str, str] = {}
  for k, v in raw_map.items():
    norm_list = normalize_target_list([str(k)])
    if not norm_list:
      continue
    low = norm_list[0].lower()
    if low not in valid_set:
      continue
    val = str(v or "").strip().lower()
    if val in ("image", "video"):
      out[low] = val
    elif val == "all":
      out.pop(low, None)
  return out

def normalize_config(merged: dict[str, Any], default_cfg: dict[str, Any]) -> dict[str, Any]:
  if isinstance(merged.get("targets"), dict):
    if "Medias" in merged["targets"] and "medias" not in merged["targets"]:
      merged["targets"]["medias"] = merged["targets"].pop("Medias")
    elif "Medias" in merged["targets"] and "medias" in merged["targets"]:
      merged["targets"]["medias"] = list(merged["targets"].get("medias") or []) + list(
        merged["targets"].pop("Medias") or [])
    if "medias" in merged["targets"]:
      merged["targets"]["medias"] = normalize_target_list(merged["targets"]["medias"])
    if "media_types" in merged["targets"] or "medias" in merged["targets"]:
      valid_medias = merged["targets"].get("medias") or []
      if not isinstance(valid_medias, list):
        valid_medias = []
      merged["targets"]["media_types"] = _normalize_media_types(merged["targets"].get("media_types"), valid_medias)
    merged["targets"].pop("likes", None)
    merged["targets"].pop("saved_medias_backup", None)

  if isinstance(merged.get("crawler"), dict):
    raw_crawl_mode = str(merged["crawler"].get("crawl_mode") or "browser").strip().lower()
    merged["crawler"]["crawl_mode"] = raw_crawl_mode if raw_crawl_mode in ("browser", "api") else "browser"
    raw_imp = str(
      merged["crawler"].get("api_impersonate")
      if merged["crawler"].get("api_impersonate") is not None
      else DEFAULT_IMPERSONATE
    ).strip()
    merged["crawler"]["api_impersonate"] = raw_imp if raw_imp in VALID_IMPERSONATES else DEFAULT_IMPERSONATE

  if isinstance(merged.get("auth"), dict):
    auth_cfg = merged["auth"]
    if "auth_info_1" in auth_cfg:
      auth_cfg["auth_info_1"] = str(auth_cfg.get("auth_info_1") or "").strip()
    if "auth_info_2" in auth_cfg:
      auth_cfg["auth_info_2"] = str(auth_cfg.get("auth_info_2") or "").strip()
    if "password" in auth_cfg:
      auth_cfg["password"] = str(auth_cfg.get("password") if auth_cfg.get("password") is not None else "")
    if "totp_secret" in auth_cfg:
      auth_cfg["totp_secret"] = str(auth_cfg.get("totp_secret") or "").strip()
    if "language" in auth_cfg:
      raw_lang = str(auth_cfg.get("language") or DEFAULT_LANGUAGE).strip()
      auth_cfg["language"] = raw_lang if raw_lang in VALID_LANGUAGES else DEFAULT_LANGUAGE

    cookie_val = str(auth_cfg.get("cookies") or "").strip()
    info = inspect_twitter_cookies(cookie_val) if cookie_val else {"logged_in": False, "uid": "", "has_auth_token": False}
    if info.get("uid"):
      auth_cfg["uid"] = info["uid"]
    has_creds = bool(str(auth_cfg.get("auth_info_1") or "").strip() and str(auth_cfg.get("password") or ""))
    if info.get("logged_in") or info.get("has_auth_token"):
      if not auth_cfg.get("account_status") or auth_cfg.get("account_status") in ("未登录", "已配置账号密码（待接口登录）"):
        acct = str(auth_cfg.get("account_name") or "").strip().lstrip("@")
        suffix = f" (@{acct})" if acct else (f" UID {info['uid']}" if info.get("uid") else "")
        auth_cfg["account_status"] = f"已登录 Twitter / X{suffix}"
    elif has_creds:
      if not auth_cfg.get("account_status") or auth_cfg.get("account_status") == "未登录":
        auth_cfg["account_status"] = "已配置账号密码（待接口登录）"
    elif not auth_cfg.get("account_status"):
      auth_cfg["account_status"] = "未登录"
  return merged

async def resolve_targets(raw_text: str, config: dict[str, Any]) -> dict[str, Any]:
  return {"targets": normalize_target_list(raw_text), "resolved": [], "failed": []}

def resolve_folder_role(creator_detail: dict[str, Any], config: dict[str, Any]) -> dict[str, bool]:
  auth = config.get("auth") or {}
  my_handle = _normalize_handle(auth.get("account_name"))
  my_uid = str(auth.get("uid") or "").strip()
  handle = _normalize_handle(creator_detail.get("handle"))
  ext_id = str(creator_detail.get("external_id") or "").strip()
  is_likes = bool((my_handle and handle and handle == my_handle) or (my_uid and ext_id and ext_id == my_uid))
  return {"is_likes_folder": is_likes}

def _build_client_kwargs(proxy: str | None = None, timeout: float = 15.0, *,
  use_system_proxy: bool = True) -> dict[str, Any]:
  from core.plugin_sdk import build_httpx_proxy_kwargs

  return {"timeout": timeout, "follow_redirects": True, **build_httpx_proxy_kwargs(proxy, use_system_proxy)}

async def _refresh_x_query_ids(client: httpx.AsyncClient, cookie_str: str) -> bool:
  """从 x.com 主脚本动态提取最新的 GraphQL queryId（覆盖读操作与写操作）。"""
  r_home = await client.get("https://x.com/home", headers={"User-Agent": _DEFAULT_UA, "Cookie": cookie_str})
  if r_home.status_code != 200:
    return False
  m_js = _X_MAIN_JS_RE.search(r_home.text or "")
  if not m_js:
    return False
  r_js = await client.get(m_js.group(0), headers={"User-Agent": _DEFAULT_UA})
  if r_js.status_code != 200:
    return False
  found = False
  for qid, op in _X_QID_OP_RE.findall(r_js.text or ""):
    _X_QUERY_IDS[op] = qid
    found = True
  return found

async def _call_x_graphql_mutation(client: httpx.AsyncClient, *, operation: str, tweet_id: str, cookie_str: str,
  ct0: str) -> str:
  """调用单个 X GraphQL Mutation，返回 'removed' 或 'not_found'。"""
  headers = {"User-Agent": _DEFAULT_UA, "Authorization": f"Bearer {_X_PUBLIC_BEARER}", "x-csrf-token": ct0,
    "x-twitter-auth-type": "OAuth2Session", "x-twitter-active-user": "yes", "x-twitter-client-language": "zh-cn",
    "Origin": "https://x.com", "Referer": f"https://x.com/i/web/status/{tweet_id}", "Content-Type": "application/json",
    "Cookie": cookie_str}

  for attempt in range(2):
    qid = _X_QUERY_IDS[operation]
    url = f"https://x.com/i/api/graphql/{qid}/{operation}"
    body = {"variables": {"tweet_id": tweet_id}, "queryId": qid}
    resp = await client.post(url, headers=headers, json=body)

    if resp.status_code == 404 and attempt == 0:
      if await _refresh_x_query_ids(client, cookie_str):
        continue

    if resp.status_code in (401, 403):
      raise OnlineActionError("Twitter 登录态已失效，请前往 Cats → Twitter 重新点击「更新 Cookies」")
    if resp.status_code == 429:
      raise OnlineActionError("Twitter 接口触发频率限制 (HTTP 429)，请稍后再试")
    if resp.status_code != 200:
      raise OnlineActionError(f"Twitter {operation} 请求失败 (HTTP {resp.status_code})")

    data = resp.json() if resp.content else {}
    return _classify_mutation_result(operation, data)

  raise OnlineActionError(f"Twitter {operation} 接口已变更，刷新 queryId 后仍失败")

def _classify_mutation_result(operation: str, data: dict[str, Any]) -> str:
  errors = data.get("errors") if isinstance(data, dict) else None
  if isinstance(errors, list) and errors:
    codes = {int(e.get("code") or 0) for e in errors if isinstance(e, dict)}
    msgs = " ".join(str(e.get("message") or "") for e in errors if isinstance(e, dict)).lower()
    if (
      144 in codes
      or 139 in codes
      or "not found" in msgs
      or "not been favorited" in msgs
      or "not bookmarked" in msgs
      or "no status found" in msgs
    ):
      return "not_found"
    if 32 in codes or 64 in codes or 239 in codes or 353 in codes:
      raise OnlineActionError("Twitter 登录态或 CSRF 校验失败，请重新点击「更新 Cookies」")
    first_msg = (str(errors[0].get("message") or "接口返回错误") if isinstance(errors[0], dict) else "接口返回错误")
    raise OnlineActionError(f"Twitter {operation} 失败: {first_msg}")
  return "removed"

async def _call_x_graphql_mutation_via_twifork(api: Any, *, operation: str, tweet_id: str) -> str:
  try:
    from .twifork.errors import (
      AUTH_FATAL_ERRORS, AccountLocked, Forbidden, NotFound, TooManyRequests, TwiforkError,
      TwiforkVerificationRequiredError,
    )
  except ImportError:
    from twifork.errors import (
      AUTH_FATAL_ERRORS, AccountLocked, Forbidden, NotFound, TooManyRequests, TwiforkError,
      TwiforkVerificationRequiredError,
    )
  try:
    data, _ = await api.graphql_mutation(
      operation,
      {"tweet_id": tweet_id},
      default_query_id=_X_QUERY_IDS[operation],
      referer=f"https://x.com/i/web/status/{tweet_id}",
    )
  except (*AUTH_FATAL_ERRORS, Forbidden, AccountLocked, TwiforkVerificationRequiredError):
    raise OnlineActionError("Twitter 登录态已失效或触发安全校验，请前往 Cats → Twitter 重新点击「更新 Cookies」")
  except TooManyRequests:
    raise OnlineActionError("Twitter 接口触发频率限制 (HTTP 429)，请稍后再试")
  except NotFound:
    raise OnlineActionError(f"Twitter {operation} 接口已变更，刷新 queryId 后仍失败")
  except TwiforkError as exc:
    raise OnlineActionError(f"Twitter {operation} 请求失败: {exc}")
  fresh_qid = api._gql_query_ids.get(operation)
  if fresh_qid:
    _X_QUERY_IDS[operation] = fresh_qid
  return _classify_mutation_result(operation, data)

async def unfavorite_twitter_work(work_id: str, *, cookie_str: str, actions: list[str] | None = None,
  proxy: str | None = None, use_system_proxy: bool = True, client: httpx.AsyncClient | None = None,
  impersonate: str | None = DEFAULT_IMPERSONATE) -> dict[str, Any]:
  """取消单条 Twitter 推文的在线喜欢 (Like) 与/或书签 (Bookmark)。"""
  tid = str(work_id or "").strip()
  if not tid.isdigit():
    raise OnlineActionError(f"无效的 Twitter 推文 ID: {tid}")

  cookie_clean = (cookie_str or "").strip()
  ck_info = inspect_twitter_cookies(cookie_clean)
  if not cookie_clean or not ck_info.get("logged_in"):
    raise OnlineActionError("未配置有效的 Twitter Cookies，请先前往 Cats → Twitter 点击「更新 Cookies」")

  parsed = parse_cookies_input(cookie_clean)
  ct0 = parsed.get("ct0", "").strip()
  cookie_header = format_cookie_header_from_map(parsed)
  if not ct0:
    raise OnlineActionError("Twitter Cookies 缺少 ct0 令牌，请重新点击「更新 Cookies」")

  req_actions = [a.strip().lower() for a in (actions or ["like", "bookmark"]) if a and a.strip()]
  valid_actions = [a for a in req_actions if a in ("like", "bookmark")]
  if not valid_actions:
    raise OnlineActionError("请至少选择一项要取消的在线操作（喜欢或书签）")

  results: dict[str, str] = {}
  if client is not None:
    if "like" in valid_actions:
      results["like"] = await _call_x_graphql_mutation(client, operation="UnfavoriteTweet", tweet_id=tid,
        cookie_str=cookie_header, ct0=ct0)
    if "bookmark" in valid_actions:
      results["bookmark"] = await _call_x_graphql_mutation(client, operation="DeleteBookmark", tweet_id=tid,
        cookie_str=cookie_header, ct0=ct0)
  else:
    try:
      from .twifork.client import TwiforkClient
    except ImportError:
      from twifork.client import TwiforkClient
    async with TwiforkClient(cookie_clean, impersonate=impersonate or None, proxy=proxy,
      use_system_proxy=use_system_proxy, timeout=15.0) as api:
      if "like" in valid_actions:
        results["like"] = await _call_x_graphql_mutation_via_twifork(api, operation="UnfavoriteTweet", tweet_id=tid)
      if "bookmark" in valid_actions:
        results["bookmark"] = await _call_x_graphql_mutation_via_twifork(api, operation="DeleteBookmark", tweet_id=tid)

  parts: list[str] = []
  if "like" in results:
    parts.append("已取消喜欢" if results["like"] == "removed" else "线上未喜欢")
  if "bookmark" in results:
    parts.append("已取消书签" if results["bookmark"] == "removed" else "线上未加入书签")

  return {"ok": True, "source": "twitter", "work_id": tid, "results": results,
    "message": "Twitter 在线操作完成：" + "，".join(parts)}

async def unfavorite_work(work_detail: dict[str, Any], config: dict[str, Any],
  ctx: UnfavoriteContext) -> dict[str, Any]:
  from core.plugin_sdk import resolve_plugin_proxy_settings

  cookie_str = str((config.get("auth") or {}).get("cookies") or "")
  impersonate = str((config.get("crawler") or {}).get("api_impersonate", DEFAULT_IMPERSONATE) or "").strip()
  proxy, use_system_proxy = resolve_plugin_proxy_settings(config)
  actions = ctx.actions if ctx.actions else ["like", "bookmark"]
  return await unfavorite_twitter_work(str(work_detail.get("work_id") or "").strip(), cookie_str=cookie_str,
    actions=actions, proxy=proxy, use_system_proxy=use_system_proxy, impersonate=impersonate)

def inspect_crawl_readiness(config: dict[str, Any], *, cdp_connected: bool = False, chrome_probed: bool = False,
  target_kind: str = "") -> dict[str, Any]:
  del target_kind
  crawler_cfg = (config or {}).get("crawler") if isinstance(config, dict) else None
  crawl_mode = str((crawler_cfg or {}).get("crawl_mode") or "browser").strip().lower()
  auth_cfg = (config or {}).get("auth") if isinstance(config, dict) else None
  cookie_str = str((auth_cfg or {}).get("cookies") or "").strip()
  if crawl_mode == "api":
    info = inspect_twitter_cookies(cookie_str) if cookie_str else {}
    if info.get("logged_in") or info.get("has_auth_token"):
      return {"ready": True, "auth_kind": "cookies", "reason": "已检测到有效 Twitter / X Cookies，可直接以接口模式抓取"}
    has_creds = bool(
      str((auth_cfg or {}).get("auth_info_1") or "").strip()
      and str((auth_cfg or {}).get("password") or "")
    )
    if has_creds:
      return {"ready": True, "auth_kind": "credentials", "reason": "已配置 Twitter / X 登录账号与密码，启动接口模式时将自动登录"}
    return {"ready": False, "auth_kind": "none", "reason": "接口模式请先同步/粘贴 Cookies（含 auth_token），或在核心配置页填写登录账号与密码"}
  if cdp_connected:
    return {"ready": True, "auth_kind": "browser", "reason": "已连接到调试浏览器"}
  if chrome_probed:
    return {"ready": True, "auth_kind": "browser", "reason": "检测到调试浏览器端口在线"}
  info = inspect_cookies(cookie_str) if cookie_str else {}
  if info.get("logged_in"):
    return {"ready": False, "auth_kind": "browser", "reason": "Twitter 抓取依赖调试浏览器，请先打开并连接调试浏览器"}
  return {"ready": False, "auth_kind": "browser", "reason": "请先打开并连接调试浏览器，并确认已在浏览器内登录 X"}

def resolve_single_crawl_target(config: dict[str, Any], target_ref: dict[str, Any], *,
  creator_row: dict[str, Any] | None = None) -> dict[str, Any] | None:
  del config
  raw = str(
    target_ref.get("value") or (creator_row.get("handle") if isinstance(creator_row, dict) else "") or "").strip()
  if not raw:
    return None
  normalized = normalize_target_list([raw])
  if not normalized:
    return None
  handle = normalized[0]
  display_name = (
    str(target_ref.get("label") or "").strip()
    or (str(creator_row.get("display_name") or "").strip() if isinstance(creator_row, dict) else "")
    or f"@{handle}"
  )
  return {"cli_token": handle, "dedup_key": f"creator:{handle.lower()}", "display_label": display_name,
    "target_kind": "creator"}

def _match_twitter_media_link(creator_info: dict[str, Any], config: dict[str, Any]) -> tuple[str, str, bool]:
  cfg = config if isinstance(config, dict) else {}
  targets = cfg.get("targets") if isinstance(cfg.get("targets"), dict) else {}
  crawler = cfg.get("crawler") if isinstance(cfg.get("crawler"), dict) else {}
  handle_norm = _normalize_handle(creator_info.get("handle"))
  medias = [str(m).strip() for m in (targets.get("medias") or []) if str(m).strip()]
  media_types = targets.get("media_types") if isinstance(targets.get("media_types"), dict) else {}
  matched_entry = ""
  matched_type = ""
  for m in medias:
    if _normalize_handle(m) == handle_norm and handle_norm:
      matched_entry = m
      for mk, mv in media_types.items():
        if _normalize_handle(mk) == handle_norm:
          matched_type = str(mv or "")
          break
      break
  is_likes = bool(resolve_folder_role(creator_info, cfg).get("is_likes_folder"))
  likes_linked = is_likes and bool(crawler.get("crawl_likes", True))
  return matched_entry, matched_type, likes_linked

def inspect_folder_config_link(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
  matched_entry, _, likes_linked = _match_twitter_media_link(creator_info, config)
  parts: list[str] = []
  if matched_entry:
    parts.append(f"监控列表 @{matched_entry.lstrip('@')}")
  if likes_linked:
    parts.append("喜欢(Likes)自动同步")
  kind = "media_and_likes" if (matched_entry and likes_linked) else ("likes" if likes_linked else ("media" if matched_entry else "none"))
  return {"in_target_list": bool(parts), "summary": "、".join(parts), "kind": kind}

def unlink_folder_from_config(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
  cfg = config if isinstance(config, dict) else {}
  targets = cfg.get("targets") if isinstance(cfg.get("targets"), dict) else {}
  handle_norm = _normalize_handle(creator_info.get("handle"))
  matched_entry, matched_type, likes_linked = _match_twitter_media_link(creator_info, cfg)
  patch: dict[str, Any] = {}
  restore: dict[str, Any] = {}
  summaries: list[str] = []

  if matched_entry:
    new_medias = [str(m).strip() for m in (targets.get("medias") or []) if _normalize_handle(m) != handle_norm]
    patch.setdefault("targets", {})["medias"] = new_medias
    restore["kind"] = "media"
    restore["removed_media"] = matched_entry
    if matched_type:
      restore["saved_media_type"] = matched_type
    summaries.append(f"已从监控列表移除 @{matched_entry.lstrip('@')}")

  if likes_linked:
    patch.setdefault("crawler", {})["crawl_likes"] = False
    restore["disabled_crawl_likes"] = True
    restore.setdefault("kind", "likes")
    summaries.append("已关闭喜欢(Likes)自动同步")

  return {"changed": bool(patch), "config_patch": patch, "restore_payload": restore, "summary": "；".join(summaries)}

def relink_folder_to_config(restore_payload: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
  rp = restore_payload if isinstance(restore_payload, dict) else {}
  cfg = config if isinstance(config, dict) else {}
  targets = cfg.get("targets") if isinstance(cfg.get("targets"), dict) else {}
  crawler = cfg.get("crawler") if isinstance(cfg.get("crawler"), dict) else {}
  patch: dict[str, Any] = {}
  summaries: list[str] = []

  raw_media = str(rp.get("removed_media") or rp.get("handle") or "").strip().lstrip("@")
  if raw_media:
    cur_medias = [str(m).strip() for m in (targets.get("medias") or []) if str(m).strip()]
    if _normalize_handle(raw_media) not in {_normalize_handle(m) for m in cur_medias}:
      cur_medias.append(raw_media)
      patch.setdefault("targets", {})["medias"] = cur_medias
      saved_mt = str(rp.get("saved_media_type") or "").strip()
      if saved_mt:
        cur_mt = dict(targets.get("media_types") or {}) if isinstance(targets.get("media_types"), dict) else {}
        cur_mt[raw_media.lower()] = saved_mt
        patch.setdefault("targets", {})["media_types"] = cur_mt
      summaries.append(f"已重新加入监控列表 @{raw_media}")

  if rp.get("disabled_crawl_likes") and not bool(crawler.get("crawl_likes", False)):
    patch.setdefault("crawler", {})["crawl_likes"] = True
    summaries.append("已重新开启喜欢(Likes)自动同步")

  return {"changed": bool(patch), "config_patch": patch, "summary": "；".join(summaries)}

def link_folder_to_config(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
  """将现存 Twitter / X 文件夹幂等加入监控列表或开启 Likes 同步。"""
  def _res(ok: bool, *, changed: bool = False, already: bool = False, patch: dict[str, Any] | None = None, summary: str = "", reason: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {"ok": ok, "changed": changed, "already_linked": already, "config_patch": patch or {}, "summary": summary}
    if not ok:
      out["reason"] = reason
    return out

  cfg = config if isinstance(config, dict) else {}
  matched_entry, _, likes_linked = _match_twitter_media_link(creator_info, cfg)
  if matched_entry:
    return _res(True, already=True, summary=f"已在监控列表 @{matched_entry.lstrip('@')}")
  if bool(resolve_folder_role(creator_info, cfg).get("is_likes_folder")):
    if likes_linked:
      return _res(True, already=True, summary="喜欢(Likes)已开启自动同步")
    rl = relink_folder_to_config({"disabled_crawl_likes": True}, cfg)
    ch = bool(rl.get("changed"))
    return _res(True, changed=ch, already=not ch, patch=rl.get("config_patch"), summary="已开启喜欢(Likes)自动同步")
  raw_handle = str(creator_info.get("handle") or "").strip().lstrip("@")
  norm_handle = _normalize_handle(raw_handle)
  if not norm_handle or not _X_HANDLE_RE.fullmatch(norm_handle) or norm_handle in _X_RESERVED_PATHS:
    return _res(False, reason="缺少有效的 Twitter 用户名 (handle)，无法加入监控列表")
  rl = relink_folder_to_config({"removed_media": raw_handle}, cfg)
  if not rl.get("changed"):
    return _res(True, already=True, summary=f"已在监控列表 @{raw_handle}")
  return _res(True, changed=True, patch=rl.get("config_patch"), summary=f"已加入监控列表 @{raw_handle}")
