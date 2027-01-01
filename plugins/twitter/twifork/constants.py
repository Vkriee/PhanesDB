"""Twitter / X twifork 协议常量、GraphQL/v1.1 端点与默认特性开关。"""

from __future__ import annotations

import json
from typing import Any

# 公开 Web 客户端 Bearer Token（所有账号通用，无需开发者 API Key）
TOKEN = "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"

DOMAIN = "x.com"
# 共享 Cookie 域列表，确保 .x.com 与 .twitter.com 请求都能正确携带鉴权 Cookie
COOKIE_DOMAINS: tuple[str, ...] = (f".{DOMAIN}", ".twitter.com")

DEFAULT_USER_AGENT = (
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)
IMPERSONATE_USER_AGENTS: dict[str, str] = {
  "chrome136": DEFAULT_USER_AGENT,
  "chrome131": (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
  ),
  "chrome124": (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
  ),
  "chrome120": (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
  ),
  "edge101": (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/101.0.4951.64 Safari/537.36 Edg/101.0.1210.53"
  ),
}
DEFAULT_LANGUAGE = "en-US"
DEFAULT_IMPERSONATE = "chrome136"
VALID_IMPERSONATES: tuple[str, ...] = ("", "chrome136", "chrome124", "chrome131", "chrome120", "edge101")
VALID_LANGUAGES: tuple[str, ...] = ("en-US", "ja-JP", "zh-CN", "zh-TW")


def resolve_user_agent(impersonate: str | None, user_agent: str | None = None) -> str:
  """按浏览器指纹伪装选项返回版本一致的 User-Agent。"""
  explicit = str(user_agent or "").strip()
  if explicit:
    return explicit
  key = str(impersonate or "").strip().lower()
  return IMPERSONATE_USER_AGENTS.get(key, DEFAULT_USER_AGENT)


DEFAULT_GQL_QUERY_IDS: dict[str, str] = {
  "UserByScreenName": "NimuplG1OB7Fd2btCLdBOw",
  "UserByRestId": "tD8zKvQzwY3kdx5yz6YmOw",
  "UserMedia": "2DC9TKrcUzwGC_QskSVl5w",
  "Likes": "BEthBswU1Bt209H5xptp4Q",
  "UserTweets": "eoJ5zbv51Z_KVl81v9PmLQ",
}


def build_gql_url(operation: str, query_id: str) -> str:
  """拼装 X GraphQL 操作请求地址。"""
  return f"https://{DOMAIN}/i/api/graphql/{query_id}/{operation}"


class GqlEndpoints:
  """对照 PawiX25/twifork v2.5.0 的 GraphQL 端点常量。"""

  @staticmethod
  def _url(path: str) -> str:
    return f"https://{DOMAIN}/i/api/graphql/{path}"

  # 保留 twifork 选用的仍返回完整 legacy 字段的文档 ID
  USER_BY_SCREEN_NAME = build_gql_url("UserByScreenName", DEFAULT_GQL_QUERY_IDS["UserByScreenName"])
  USER_BY_REST_ID = build_gql_url("UserByRestId", DEFAULT_GQL_QUERY_IDS["UserByRestId"])
  USER_MEDIA = build_gql_url("UserMedia", DEFAULT_GQL_QUERY_IDS["UserMedia"])
  USER_LIKES = build_gql_url("Likes", DEFAULT_GQL_QUERY_IDS["Likes"])
  USER_TWEETS = build_gql_url("UserTweets", DEFAULT_GQL_QUERY_IDS["UserTweets"])


class V11Endpoints:
  """对照 PawiX25/twifork v2.5.0 的 v1.1 与辅助端点常量。"""

  GUEST_ACTIVATE = f"https://api.{DOMAIN}/1.1/guest/activate.json"
  ONBOARDING_SSO_INIT = f"https://api.{DOMAIN}/1.1/onboarding/sso_init.json"
  ONBOARDING_TASK = f"https://api.{DOMAIN}/1.1/onboarding/task.json"
  SETTINGS = f"https://api.{DOMAIN}/1.1/account/settings.json"
  USER_STATE = f"https://api.{DOMAIN}/help-center/forms/api/prod/user_state.json"


FEATURES: dict[str, bool] = {
  "creator_subscriptions_tweet_preview_api_enabled": True,
  "c9s_tweet_anatomy_moderator_badge_enabled": True,
  "tweetypie_unmention_optimization_enabled": True,
  "responsive_web_edit_tweet_api_enabled": True,
  "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
  "view_counts_everywhere_api_enabled": True,
  "longform_notetweets_consumption_enabled": True,
  "responsive_web_twitter_article_tweet_consumption_enabled": True,
  "tweet_awards_web_tipping_enabled": False,
  "longform_notetweets_rich_text_read_enabled": True,
  "longform_notetweets_inline_media_enabled": True,
  "rweb_video_timestamps_enabled": True,
  "responsive_web_graphql_exclude_directive_enabled": True,
  "verified_phone_label_enabled": False,
  "freedom_of_speech_not_reach_fetch_enabled": True,
  "standardized_nudges_misinfo": True,
  "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
  "responsive_web_media_download_video_enabled": False,
  "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
  "responsive_web_graphql_timeline_navigation_enabled": True,
  "responsive_web_enhance_cards_enabled": False,
  "profile_label_improvements_pcf_label_in_post_enabled": True,
}

USER_FEATURES: dict[str, bool] = {
  "hidden_profile_likes_enabled": True,
  "hidden_profile_subscriptions_enabled": True,
  "responsive_web_graphql_exclude_directive_enabled": True,
  "verified_phone_label_enabled": False,
  "subscriptions_verification_info_is_identity_verified_enabled": True,
  "subscriptions_verification_info_verified_since_enabled": True,
  "highlights_tweets_tab_ui_enabled": True,
  "responsive_web_twitter_article_notes_tab_enabled": False,
  "creator_subscriptions_tweet_preview_api_enabled": True,
  "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
  "responsive_web_graphql_timeline_navigation_enabled": True,
  "profile_label_improvements_pcf_label_in_post_enabled": True,
}


def flatten_params(params: dict[str, Any]) -> dict[str, Any]:
  """将 GraphQL 查询参数中的 dict/list 字段压缩序列化为 JSON 字符串。"""
  return {
    key: json.dumps(value, separators=(",", ":")) if isinstance(value, (dict, list)) else value
    for key, value in params.items()
  }


def extract_user_result(payload: dict[str, Any] | None) -> dict[str, Any]:
  """从 GraphQL 用户响应体中安全提取 user result 节点。"""
  data = payload.get("data") if isinstance(payload, dict) else None
  if not isinstance(data, dict):
    return {}
  for key in ("user", "user_result_by_rest_id", "user_result_by_screen_name", "user_results"):
    node = data.get(key)
    if isinstance(node, dict) and isinstance(node.get("result"), dict):
      return node["result"]
  return {}


__all__ = [
  "COOKIE_DOMAINS",
  "DEFAULT_GQL_QUERY_IDS",
  "DEFAULT_IMPERSONATE",
  "DEFAULT_LANGUAGE",
  "DEFAULT_USER_AGENT",
  "DOMAIN",
  "FEATURES",
  "GqlEndpoints",
  "IMPERSONATE_USER_AGENTS",
  "TOKEN",
  "USER_FEATURES",
  "V11Endpoints",
  "VALID_IMPERSONATES",
  "VALID_LANGUAGES",
  "build_gql_url",
  "extract_user_result",
  "flatten_params",
  "resolve_user_agent",
]
