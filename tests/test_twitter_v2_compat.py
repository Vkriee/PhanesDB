"""Twitter/X 新版 SSR + Relay GraphQL V2 解析、SPA 导航引导与故障注入回归测试。"""

import asyncio
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TWITTER_DIR = os.path.join(ROOT, "plugins", "twitter")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if TWITTER_DIR not in sys.path:
    sys.path.insert(0, TWITTER_DIR)

from cdp_client import _USER_BY_SCREEN_NAME_RE
from graphql_models import _parse_twitter_created_at, _parse_user_profile_dict
from graphql_parser import _parsePocketDetail
from spider import LikesSpider, MediasSpider, TwitterSpider
from tab_cdp import _TabCDPMixin
from tab_dom import _TabDOMMixin
from tab_recovery import _ListeningConfig, _ListeningState, handle_no_packets_stall


class _FakeTab(_TabCDPMixin, _TabDOMMixin):
    """离线测试替身：隔离验证 SPA 引导、刷新恢复与 UserByScreenName 合并逻辑。"""

    def __init__(self, initial_url: str = "about:blank"):
        self.session_id = "sess-1"
        self._closed = False
        self._listening = True
        self._listen_epoch = 1
        self._patterns = []
        self._inflight_requests = {}
        self._matched_requests = {}
        self._fetching_bodies = {}
        self._profile_requests = set()
        self._extra_headers = {}
        self._packet_queue = asyncio.Queue()
        self._expected_screen_name = None
        self.profile_name = None
        self.profile_data = None
        self.profile_unavailable = False
        self.profile_rate_limited = None
        self.profile_ready = asyncio.Event()
        self._cur_url = initial_url
        self._last_target_url = ""
        self.cdp_calls = []
        self.eval_calls = []
        self.reloaded = 0
        self._cdp = SimpleNamespace(send=AsyncMock(side_effect=self._fake_cdp_send), is_closed=False)
        self._pool = SimpleNamespace(record_rate_limit=lambda *a, **kw: None)
        self._on_spa_push = None
        self._bootstrap_status = "ready"
        self._bootstrap_href = "https://x.com/home"

    async def _fake_cdp_send(self, method, params=None, session_id=None, timeout=10.0):
        self.cdp_calls.append((method, params or {}))
        if method == "Page.navigate":
            url = (params or {}).get("url", "")
            self._cur_url = self._bootstrap_href if url == "https://x.com/home" else url
            return {}
        if method == "Page.reload":
            self.reloaded += 1
            return {}
        return {}

    async def _eval_js(self, expression: str, timeout: float = 10.0):
        self.eval_calls.append(expression)
        if "location.href || ''" in expression:
            return self._cur_url
        if 'status: mounted ? "ready" : "loading"' in expression:
            return {"status": self._bootstrap_status, "href": self._bootstrap_href}
        if 'window.history.pushState({}, "", "/home")' in expression:
            self._cur_url = "https://x.com/home"
            return True
        if "new PopStateEvent('popstate')" in expression:
            if callable(self._on_spa_push):
                self._on_spa_push(expression)
            return True
        return None


class TestTwitterGraphQLV2Compat(unittest.TestCase):
    def test_regex_matches_new_and_legacy_endpoints(self):
        likes_v2 = "https://api.x.com/graphql/PG_OFjDQPrGcHjph0JBnPA/likesQuery?variables=%7B%7D"
        likes_v1 = "https://x.com/i/api/graphql/abc123/Likes?variables=%7B%7D"
        photo_v2 = "https://api.x.com/graphql/2pYYeC3MBq5qhG_Xl6PsZw/UserPhotoTimeline?variables=%7B%7D"
        prof_v2 = "https://api.x.com/graphql/xyz/UserByScreenName?variables=%7B%7D"

        self.assertTrue(any(__import__("re").search(p, likes_v2) for p in LikesSpider.target))
        self.assertTrue(any(__import__("re").search(p, likes_v1) for p in LikesSpider.target))
        self.assertTrue(any(__import__("re").search(p, likes_v2) for p in TwitterSpider.target))
        self.assertTrue(any(__import__("re").search(p, photo_v2) for p in MediasSpider.target))
        self.assertIsNotNone(_USER_BY_SCREEN_NAME_RE.search(prof_v2))

    def test_parse_likes_query_v2_photo_gif_video_and_cursors(self):
        payload = {
            "data": {
                "user_result_by_rest_id": {
                    "result": {
                        "__typename": "User",
                        "favorites_by_time_timeline_v2": {
                            "timeline": {
                                "instructions": [
                                    {
                                        "__typename": "TimelineAddEntries",
                                        "entries": [
                                            {
                                                "entry_id": "cursor-top-2135361496459247597",
                                                "content": {
                                                    "__typename": "TimelineTimelineCursor",
                                                    "cursor_type": "Top",
                                                    "value": "TOP_CUR",
                                                },
                                            },
                                            {
                                                "entry_id": "tweet-2135344428881789367",
                                                "content": {
                                                    "__typename": "TimelineTimelineItem",
                                                    "itemContent": {
                                                        "__typename": "TimelineTweet",
                                                        "tweet_results": {
                                                            "result": {
                                                                "__typename": "Tweet",
                                                                "rest_id": "2135344428881789367",
                                                                "core": {
                                                                    "user_results": {
                                                                        "result": {
                                                                            "__typename": "User",
                                                                            "rest_id": "1309824128724074497",
                                                                            "core": {
                                                                                "name": "Ameもち",
                                                                                "screen_name": "Ame_929",
                                                                            },
                                                                            "avatar": {
                                                                                "image_url": "https://pbs.twimg.com/profile_images/1/a_normal.jpg"
                                                                            },
                                                                        }
                                                                    }
                                                                },
                                                                "counts": {
                                                                    "bookmark_count": 12,
                                                                    "favorite_count": 345,
                                                                    "quote_count": 4,
                                                                    "reply_count": 5,
                                                                    "retweet_count": 67,
                                                                },
                                                                "details": {
                                                                    "created_at_ms": 1766400000000,
                                                                    "full_text": "hello #art https://t.co/xyz",
                                                                    "hashtag_entities": [{"text": "art"}],
                                                                },
                                                                "url_entities": [
                                                                    {
                                                                        "url": "https://t.co/xyz",
                                                                        "expanded_url": "https://example.com/work",
                                                                        "display_url": "example.com/work",
                                                                    }
                                                                ],
                                                                "legacy": {"lang": "ja", "possibly_sensitive": True},
                                                                "views": {"count": "9999"},
                                                                "media_entities2": [
                                                                    {
                                                                        "type": "photo",
                                                                        "media_url_https": "https://pbs.twimg.com/media/HaJEcHsagAEqR7o.jpg",
                                                                        "original_info": {"width": 1057, "height": 1141},
                                                                    },
                                                                    {
                                                                        "type": "animated_gif",
                                                                        "media_url_https": "https://pbs.twimg.com/tweet_video_thumb/abc.jpg",
                                                                        "original_info": {"width": 800, "height": 600},
                                                                        "video_info": {
                                                                            "variants": [
                                                                                {
                                                                                    "bitrate": 0,
                                                                                    "content_type": "video/mp4",
                                                                                    "url": "https://video.twimg.com/tweet_video/abc.mp4",
                                                                                }
                                                                            ]
                                                                        },
                                                                    },
                                                                ],
                                                            }
                                                        },
                                                    },
                                                },
                                            },
                                            {
                                                "entry_id": "cursor-bottom-2135361496459247590",
                                                "content": {
                                                    "__typename": "TimelineTimelineCursor",
                                                    "cursor_type": "Bottom",
                                                    "value": "BOT_CUR_V2",
                                                },
                                            },
                                        ],
                                    }
                                ]
                            }
                        },
                    }
                }
            }
        }

        res = _parsePocketDetail(payload)
        self.assertTrue(res.has_timeline)
        self.assertEqual(res.bottom_cursor, "BOT_CUR_V2")
        self.assertEqual(len(res.medias), 1)
        m = res.medias[0]
        self.assertEqual(m.entryId, "2135344428881789367")
        self.assertEqual(m.author_handle, "Ame_929")
        self.assertEqual(m.author_name, "Ameもち")
        self.assertIn("_400x400.", m.author_avatar_url)
        self.assertEqual(m.images, ["https://pbs.twimg.com/media/HaJEcHsagAEqR7o?format=jpg&name=orig"])
        self.assertEqual(m.videos, ["https://video.twimg.com/tweet_video/abc.mp4"])
        self.assertEqual(m.like_count, 345)
        self.assertEqual(m.retweet_count, 67)
        self.assertEqual(m.bookmark_count, 12)
        self.assertEqual(m.view_count, 9999)
        self.assertEqual(m.published_at, 1766400000)
        self.assertEqual(m.hashtags, ["art"])
        self.assertIn("https://example.com/work", m.content_text)
        self.assertTrue(m.is_sensitive)

    def test_parse_user_photo_timeline_v2_module_items_and_video_without_variants(self):
        payload = {
            "data": {
                "user_result_by_screen_name": {
                    "result": {
                        "__typename": "User",
                        "profile_user_photo_timeline": {
                            "timeline": {
                                "instructions": [
                                    {
                                        "__typename": "TimelineAddToModule",
                                        "module_items": [
                                            {
                                                "entry_id": "profile-photo-grid-0-tweet-2134709791477952657",
                                                "item": {
                                                    "__typename": "TimelineTimelineItem",
                                                    "itemContent": {
                                                        "__typename": "TimelineTweet",
                                                        "display_type": "MediaGrid",
                                                        "tweet_results": {
                                                            "result": {
                                                                "__typename": "Tweet",
                                                                "rest_id": "2134709791477952657",
                                                                "legacy": {},
                                                                "details": {"full_text": "Starship photo"},
                                                                "counts": {"favorite_count": 12875},
                                                                "media_entities2": [
                                                                    {
                                                                        "type": "photo",
                                                                        "media_url_https": "https://pbs.twimg.com/media/HaADJTbWMAAuiC4.jpg",
                                                                        "original_info": {"width": 1920, "height": 1080},
                                                                    }
                                                                ],
                                                            }
                                                        },
                                                    },
                                                },
                                            },
                                            {
                                                "entry_id": "profile-photo-grid-1-tweet-2134459230656864631",
                                                "item": {
                                                    "__typename": "TimelineTimelineItem",
                                                    "itemContent": {
                                                        "__typename": "TimelineTweet",
                                                        "tweet_results": {
                                                            "result": {
                                                                "__typename": "Tweet",
                                                                "rest_id": "2134459230656864631",
                                                                "legacy": {},
                                                                "media_entities2": [
                                                                    {
                                                                        "type": "video",
                                                                        "media_url_https": "https://pbs.twimg.com/amplify_video_thumb/1/img/thumb.jpg",
                                                                        "video_info": {"duration_millis": 8759},
                                                                    }
                                                                ],
                                                            }
                                                        },
                                                    },
                                                },
                                            },
                                        ],
                                    },
                                    {
                                        "__typename": "TimelineAddEntries",
                                        "entries": [
                                            {
                                                "entry_id": "cursor-bottom-2135361556324548606",
                                                "content": {
                                                    "__typename": "TimelineTimelineCursor",
                                                    "cursor_type": "Bottom",
                                                    "value": "PHOTO_BOT",
                                                },
                                            }
                                        ],
                                    },
                                ]
                            }
                        },
                    }
                }
            }
        }

        res = _parsePocketDetail(payload)
        self.assertTrue(res.has_timeline)
        self.assertEqual(res.bottom_cursor, "PHOTO_BOT")
        # 缺 variants 的视频缩略图不会误判为普通图片入库，也不崩溃
        self.assertEqual(len(res.medias), 1)
        self.assertEqual(res.medias[0].entryId, "2134709791477952657")
        self.assertEqual(res.medias[0].like_count, 12875)
        self.assertEqual(res.medias[0].content_text, "Starship photo")

    def test_parse_user_profile_v2_fields(self):
        user_res = {
            "__typename": "User",
            "rest_id": "34743251",
            "core": {"name": "SpaceX", "screen_name": "SpaceX", "created_at_ms": 1240523610000},
            "avatar": {"image_url": "https://pbs.twimg.com/profile_images/1/a_normal.jpg"},
            "banner": {"image_url": "https://pbs.twimg.com/profile_banners/34743251/1681251194"},
            "profile_bio": {
                "description": "Rockets https://t.co/abc",
                "entities": {
                    "description": {
                        "urls": [{"url": "https://t.co/abc", "expanded_url": "https://spacex.com", "display_url": "spacex.com"}]
                    }
                },
            },
            "relationship_counts": {"followers": 41887847, "following": 128},
            "tweet_counts": {"tweets": 12158, "media_tweets": 4905},
            "location": {"location": "Earth"},
            "legacy": {},
        }
        prof = _parse_user_profile_dict(user_res)
        self.assertIsNotNone(prof)
        self.assertEqual(prof["handle"], "SpaceX")
        self.assertEqual(prof["display_name"], "SpaceX")
        self.assertEqual(prof["banner_url"], "https://pbs.twimg.com/profile_banners/34743251/1681251194")
        self.assertEqual(prof["followers_count"], 41887847)
        self.assertEqual(prof["following_count"], 128)
        self.assertEqual(prof["raw_profile"]["statuses_count"], 12158)
        self.assertEqual(prof["raw_profile"]["media_count"], 4905)
        self.assertIn("https://spacex.com", prof["bio"])

    def test_fault_injection_unavailable_terminate_malformed_and_rate_limit(self):
        # 1. V2 UserUnavailable
        unavail = {"data": {"user_result_by_screen_name": {"result": {"__typename": "UserUnavailable"}}}}
        self.assertTrue(_parsePocketDetail(unavail).user_unavailable)

        # 2. V2 TimelineTerminateTimeline (via __typename without type)
        term = {
            "data": {
                "user_result_by_rest_id": {
                    "result": {
                        "favorites_by_time_timeline_v2": {
                            "timeline": {
                                "instructions": [{"__typename": "TimelineTerminateTimeline", "direction": "Bottom"}]
                            }
                        }
                    }
                }
            }
        }
        res_term = _parsePocketDetail(term)
        self.assertTrue(res_term.has_timeline)
        self.assertTrue(res_term.terminated)

        # 3. Malformed media_entities2 & missing legacy doesn't crash
        malformed = {
            "data": {
                "user_result_by_rest_id": {
                    "result": {
                        "favorites_by_time_timeline_v2": {
                            "timeline": {
                                "instructions": [
                                    {
                                        "__typename": "TimelineAddEntries",
                                        "entries": [
                                            {
                                                "entry_id": "tweet-1",
                                                "content": {
                                                    "itemContent": {
                                                        "tweet_results": {
                                                            "result": {
                                                                "rest_id": "1",
                                                                "media_entities2": [None, "bad", {"type": "photo"}],
                                                            }
                                                        }
                                                    }
                                                },
                                            }
                                        ],
                                    }
                                ]
                            }
                        }
                    }
                }
            }
        }
        res_bad = _parsePocketDetail(malformed)
        self.assertTrue(res_bad.has_timeline)
        self.assertEqual(res_bad.medias, [])

        # 4. GraphQL rate limit code 88
        rl = {"errors": [{"code": 88, "message": "Rate limit exceeded"}]}
        res_rl = _parsePocketDetail(rl)
        self.assertTrue(res_rl.rate_limited)
        self.assertFalse(res_rl.has_timeline)

        # 5. created_at_ms helper handles both ms and s
        self.assertEqual(_parse_twitter_created_at(1766400000000), 1766400000)
        self.assertEqual(_parse_twitter_created_at("1766400000000"), 1766400000)


class TestTwitterSPANavigationAndProfileMerge(unittest.IsolatedAsyncioTestCase):
    async def test_cold_tab_bootstraps_home_then_spa_pushes_likes(self):
        tab = _FakeTab(initial_url="about:blank")

        def _simulate_likes_fetch(_expr):
            tab._inflight_requests["req-likes"] = {"url": "https://api.x.com/graphql/abc/likesQuery", "started_at": 1.0}

        tab._on_spa_push = _simulate_likes_fetch
        await tab.get("https://x.com/example_user/likes", allow_spa=True)

        # 冷标签页先导航 x.com/home 建立 SPA 壳，然后通过 pushState 触发 likesQuery，不走冷 Page.navigate(/likes)
        nav_urls = [p.get("url") for m, p in tab.cdp_calls if m == "Page.navigate"]
        self.assertEqual(nav_urls, ["https://x.com/home"])
        self.assertTrue(any("/example_user/likes" in e for e in tab.eval_calls))

    async def test_cold_bootstrap_aborts_immediately_on_login_redirect(self):
        tab = _FakeTab(initial_url="about:blank")
        tab._bootstrap_status = "login"
        tab._bootstrap_href = "https://x.com/i/flow/login"

        await tab.get("https://x.com/example_user/likes", allow_spa=True)
        nav_urls = [p.get("url") for m, p in tab.cdp_calls if m == "Page.navigate"]
        self.assertEqual(nav_urls, ["https://x.com/home"])
        self.assertFalse(any("PopStateEvent" in e for e in tab.eval_calls))

    async def test_stall_recovery_prefers_spa_bounce_over_ssr_reload(self):
        tab = _FakeTab(initial_url="https://x.com/i/history/likes")
        tab._last_target_url = "https://x.com/example_user/likes"
        tab._inspect_page_state = AsyncMock(
            return_value={
                "innerWidth": 1200,
                "innerHeight": 900,
                "hidden": False,
                "hasSpinner": False,
                "hasRetry": False,
                "hasEmptyState": False,
                "cellCount": 8,
                "scrollHeight": 7000,
                "distanceToBottom": 6000,
            }
        )

        def _simulate_likes_fetch(_expr):
            tab._inflight_requests["req-likes-2"] = {"url": "https://api.x.com/graphql/abc/likesQuery", "started_at": 1.0}

        tab._on_spa_push = _simulate_likes_fetch

        cfg = _ListeningConfig(
            stall_timeout=10.0,
            end_confirm_timeout=5.0,
            inflight_timeout=15.0,
            page_load_timeout=15.0,
            base_scroll_delay=0.1,
            max_rl_wait=10.0,
            activate_on_stall=False,
            human_rest_every=0,
            human_rest_min=0.0,
            human_rest_max=0.0,
        )
        st = _ListeningState.create(cfg)
        st.last_packet_time -= 6.0  # 超过 reload_threshold

        should_stop = await handle_no_packets_stall(tab, cfg, st, owner="example_user")
        self.assertFalse(should_stop)
        self.assertTrue(st.reloaded_for_first_page)
        self.assertEqual(tab.reloaded, 0)  # SPA 轻跳即触发请求，无需冷 reload

    async def test_profile_merge_stub_does_not_overwrite_rich_profile(self):
        tab = _FakeTab(initial_url="https://x.com/SpaceX/media")
        tab._expected_screen_name = "SpaceX"

        rich_body = json.dumps(
            {
                "data": {
                    "user_result_by_screen_name": {
                        "result": {
                            "__typename": "User",
                            "rest_id": "34743251",
                            "core": {"name": "SpaceX Official", "screen_name": "SpaceX"},
                            "avatar": {"image_url": "https://pbs.twimg.com/profile_images/1/a_normal.jpg"},
                            "relationship_counts": {"followers": 1000, "following": 10},
                        }
                    }
                }
            }
        )
        stub_body = json.dumps(
            {
                "data": {
                    "user_result_by_screen_name": {
                        "result": {
                            "__typename": "User",
                            "rest_id": "34743251",
                            "core": {"screen_name": "SpaceX"},
                            "legacy": {},
                        }
                    }
                }
            }
        )

        bodies = {"req-rich": {"body": rich_body}, "req-stub": {"body": stub_body}}

        async def _send(method, params=None, session_id=None, timeout=10.0):
            if method == "Network.getResponseBody":
                return bodies[(params or {})["requestId"]]
            return {}

        tab._cdp.send = AsyncMock(side_effect=_send)

        # 先到的轻量 stub 保存兜底但不提前触发 profile_ready；随后到达的完整档案升级资料并触发 profile_ready
        await tab._fetch_profile_name("req-stub")
        self.assertFalse(tab.profile_ready.is_set())
        self.assertEqual(tab.profile_data["handle"], "SpaceX")

        await tab._fetch_profile_name("req-rich")
        self.assertTrue(tab.profile_ready.is_set())
        self.assertEqual(tab.profile_name, "SpaceX Official")
        self.assertEqual(tab.profile_data["followers_count"], 1000)

        # 后到的轻量 stub 不得覆盖已有完整档案与真实显示名
        await tab._fetch_profile_name("req-stub")
        self.assertEqual(tab.profile_name, "SpaceX Official")
        self.assertEqual(tab.profile_data["followers_count"], 1000)


if __name__ == "__main__":
    unittest.main()
