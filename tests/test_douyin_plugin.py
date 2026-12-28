"""抖音插件阶段三离线自动化测试套件 (tests/test_douyin_plugin.py)。

基于 tests/fixtures/douyin/*.json 脱敏样本，全面覆盖：
- 插件清单、默认配置、Schema 与 sec_user_id 归一化
- 4 类作品（video / images / live_images / text）解析与无水印原图过滤
- DASH 纯视频流过滤与 4 档画质（orig / 1080p / 720p / 540p）回退
- 伴随音频容器探测（URL / Content-Type / ftyp & ID3 魔数）与原子落盘
- 空收藏夹 aweme_list: null、is_top 置顶防误早停、严格忽略 aweme/favorite
- 待办取消在线收藏队列原子清空与防重爬跳过、黑名单过滤、本地库复用与多 CDN 回退
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from plugins.douyin import (
    chrome as dy_chrome,
    config as dy_config,
    library_index as dy_lib,
    media_pipeline as dy_pipe,
    parser as dy_parser,
    plugin_runner as dy_runner,
    spider as dy_spider,
    stream_selector as dy_stream,
    tab_controller as dy_tab,
)

FIXTURES_DIR = os.path.join(PROJECT_ROOT, "tests", "fixtures", "douyin")


def _load_fixture(name: str) -> dict:
    with open(os.path.join(FIXTURES_DIR, name), "r", encoding="utf-8") as f:
        return json.load(f)


class _DummySpider:
    def __init__(self) -> None:
        self.name = "DummyDouyinSpider"
        self._queued: set[str] = set()
        self.requests: list = []
        self.front_flags: list[bool] = []
        self.blacklisted_ids: set[str] = set()
        self.stats: dict[str, int] = {
            "tweets": 0,
            "tags": 0,
            "queued": 0,
            "downloaded": 0,
            "copied": 0,
            "skipped": 0,
            "failed": 0,
            "bytes": 0,
            "stubbed_images": 0,
        }

    def enqueue_request(self, req, *, front: bool = False) -> None:
        self.requests.append(req)
        self.front_flags.append(bool(front))

    async def resolve_original_play(self, request, response) -> None:
        pass

    async def save_media(self, request, response) -> None:
        pass

    async def on_download_error(self, request, exc) -> None:
        pass


class _DummyCDP:
    def __init__(self) -> None:
        self.handlers: dict = {}

    def register_session(self, sid: str, fn) -> None:
        self.handlers[sid] = fn

    def unregister_session(self, sid: str) -> None:
        self.handlers.pop(sid, None)


class TestDouyinPluginConfigAndManifest(unittest.TestCase):
    def test_manifest_default_config_and_schema(self) -> None:
        pdir = os.path.join(PROJECT_ROOT, "plugins", "douyin")
        with open(os.path.join(pdir, "manifest.json"), "r", encoding="utf-8") as f:
            mf = json.load(f)
        with open(os.path.join(pdir, "default_config.json"), "r", encoding="utf-8") as f:
            dcfg = json.load(f)
        with open(os.path.join(pdir, "config_schema.json"), "r", encoding="utf-8") as f:
            schema = json.load(f)

        self.assertEqual(mf["id"], "douyin")
        self.assertEqual(mf["source"], "douyin")
        self.assertEqual(mf["badge"], "DY")
        self.assertEqual(mf["db_file"], "data/douyin.db")
        self.assertEqual(mf["default_library_dir"], "PhanesDBDB/douyin")
        self.assertTrue(mf["supports_single_creator_crawl"])
        self.assertTrue(mf["supports_browser_probe"])
        self.assertTrue(bool(mf.get("supports_cookie_sync")))
        self.assertTrue(mf["supports_collects_sync"])
        self.assertIn("douyin.com", mf.get("cookie_domains") or [])
        self.assertTrue(mf["supports_online_unfavorite"])
        self.assertEqual([m["id"] for m in mf["modes"]], ["update", "traverse"])

        self.assertIn("cookies", dcfg["auth"])
        self.assertEqual(dcfg["crawler"]["crawl_mode"], "browser")
        self.assertEqual(dcfg["crawler"]["video_quality"], "orig")
        self.assertTrue(dcfg["crawler"]["allow_quality_downgrade"])
        self.assertIsNone(dcfg["browser"]["stub_browser_images"])
        self.assertIsNone(dcfg["browser"]["block_browser_videos"])
        from core.plugin_sdk import apply_global_plugin_fallback

        resolved_dcfg = apply_global_plugin_fallback(dcfg)
        self.assertTrue(resolved_dcfg["browser"]["stub_browser_images"])
        self.assertTrue(resolved_dcfg["browser"]["block_browser_videos"])
        self.assertEqual([p["title"] for p in schema["pages"]], ["目标列表", "收藏夹", "核心配置", "网络配置"])
        core_page = next(p for p in schema["pages"] if p["id"] == "core")
        self.assertEqual(core_page["sections"][0]["id"], "collects_sync")
        self.assertEqual(core_page["sections"][0]["env_widgets"], ["collects_sync"])
        auth_sec = next(s for s in core_page["sections"] if s["id"] == "auth")
        cookies_field = next(f for f in auth_sec["fields"] if f["key"] == "auth.cookies")
        self.assertTrue(bool(cookies_field.get("mask_in_response")))
        storage_sec = next(s for s in core_page["sections"] if s["id"] == "storage")
        storage_keys = [f["key"] for f in storage_sec["fields"]]
        self.assertIn("crawler.allow_quality_downgrade", storage_keys)
        dq_field = next(f for f in storage_sec["fields"] if f["key"] == "crawler.allow_quality_downgrade")
        self.assertEqual(dq_field["type"], "boolean")
        self.assertEqual(dq_field["label"], "允许画质降级")

    def test_sec_user_id_normalization_and_dedup(self) -> None:
        raw_items = [
            "https://www.douyin.com/user/MS4wLjABAAAA_abc1234567890_XYZ?from_tab_name=main",
            "https://m.douyin.com/share/user/MS4wLjABAAAA_abc1234567890_XYZ",
            "MS4wLjABAAAA_second_creator_999999",
            "https://www.douyin.com/user/self?showTab=favorite_collection",
            "分享创作者 https://www.douyin.com/user/MS4wLjABAAAA_third_creator_777777 复制打开",
            "  ",
        ]
        result = dy_config.normalize_creator_targets(raw_items)
        self.assertEqual(
            result,
            [
                "MS4wLjABAAAA_abc1234567890_XYZ",
                "MS4wLjABAAAA_second_creator_999999",
                "MS4wLjABAAAA_third_creator_777777",
            ],
        )

    def test_pending_unfavorite_queue_atomic_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            qpath = os.path.join(td, "pending_unfavorite.json")
            dy_config.enqueue_pending_unfavorite("7400001", 0, path=qpath)
            dy_config.enqueue_pending_unfavorite("7400001", 68, path=qpath)  # 去重
            dy_config.enqueue_pending_unfavorite("7400002", 68, path=qpath)
            loaded = dy_config.load_pending_unfavorites(qpath)
            self.assertEqual([x["aweme_id"] for x in loaded], ["7400001", "7400002"])
            self.assertEqual(loaded[0]["aweme_type"], 0)
            self.assertEqual(loaded[1]["aweme_type"], 68)

            # 损坏 JSON 文件容错
            with open(qpath, "w", encoding="utf-8") as f:
                f.write("{broken json")
            self.assertEqual(dy_config.load_pending_unfavorites(qpath), [])

    def test_chrome_no_longer_exposes_cookie_sync(self) -> None:
        self.assertFalse(hasattr(dy_chrome, "inspect_douyin_cookies_local"))
        self.assertFalse(hasattr(dy_chrome.chrome, "sync_cookies_from_cdp"))


class TestDouyinProtocolParser(unittest.TestCase):
    def test_parse_profiles_and_collects_list(self) -> None:
        self_prof = dy_parser.parse_self_profile(_load_fixture("user_profile_self.json"))
        assert self_prof is not None
        self.assertEqual(self_prof.uid, "100000000000001")
        self.assertEqual(self_prof.nickname, "MockSelfUser")
        self.assertEqual(self_prof.collect_count, 42)

        other_prof = dy_parser.parse_other_profile(_load_fixture("user_profile_other.json"))
        assert other_prof is not None
        self.assertEqual(other_prof.sec_uid, "MS4wLjABAAAA_mock_creator_sec_uid_000000000000000000000001")
        self.assertEqual(other_prof.followers_count, 128000)

        cols, has_more, cursor = dy_parser.parse_collects_list(_load_fixture("collects_list.json"))
        self.assertFalse(has_more)
        self.assertEqual(cursor, 2)
        self.assertEqual([(c.collects_id, c.name, c.total_number) for c in cols], [
            ("7400000000000000101", "灵感参考", 24),
            ("7400000000000000102", "摄影构图", 8),
        ])

    def test_parse_four_post_types_from_collects_video_list(self) -> None:
        page = dy_parser.parse_aweme_list_response(_load_fixture("collects_video_list.json"), video_quality="orig")
        self.assertTrue(page.ok)
        self.assertTrue(page.has_more)
        self.assertEqual(page.cursor, 10)
        self.assertEqual(len(page.works), 4)

        w_video, w_images, w_live, w_text = page.works

        # 1. 常规 4K 视频（原画 302 端点置顶，4K bit_rate 作为首选回退，无伴随音频）
        self.assertEqual(w_video.post_type, "video")
        self.assertIsNone(w_video.audio)
        self.assertEqual(w_video.source_url, "https://www.douyin.com/video/7400000000000001001")
        self.assertEqual(w_video.tags, ["摄影", "风景"])
        self.assertEqual(len(w_video.media_items), 1)
        self.assertEqual(
            w_video.media_items[0].urls[0],
            "https://aweme.snssdk.com/aweme/v1/play/?video_id=v0200fg10000mock1001&ratio=default&line=0",
        )
        self.assertIn("mock_1001_4k", w_video.media_items[0].urls[1])
        self.assertIn("mime_type=video_mp4", w_video.media_items[0].urls[1])
        self.assertEqual(w_video.media_items[0].width, 2160)

        # 2. 静态多图（严格排除 tplv-dy-water-v2 水印地址 + 有伴随音频 .mp3）
        self.assertEqual(w_images.post_type, "images")
        self.assertEqual(w_images.title, "静态图文标题")
        self.assertEqual(w_images.source_url, "https://www.douyin.com/note/7400000000000001002")
        self.assertEqual(len(w_images.media_items), 2)
        for m in w_images.media_items:
            self.assertEqual(m.media_type, "image")
            for u in m.urls:
                self.assertNotIn("water", u.lower())
        assert w_images.audio is not None
        self.assertEqual(w_images.audio.title, "Evening Piano Loop")
        self.assertEqual(w_images.audio.duration_ms, 42000)
        self.assertEqual(w_images.audio.ext_hint, "mp3")

        # 3. 图文视频混合（video, image, video + 无后缀伴随音频；含 vid 的实况切片同样优先原画端点）
        self.assertEqual(w_live.post_type, "live_images")
        self.assertEqual([m.media_type for m in w_live.media_items], ["video", "image", "video"])
        self.assertEqual([m.ext for m in w_live.media_items], ["mp4", "webp", "mp4"])
        self.assertEqual(
            w_live.media_items[0].urls[0],
            "https://aweme.snssdk.com/aweme/v1/play/?video_id=v0200fg10000mocklive0&ratio=default&line=0",
        )
        self.assertIn("mock_live_clip_0", w_live.media_items[0].urls[1])
        assert w_live.audio is not None
        self.assertEqual(w_live.audio.ext_hint, "")
        self.assertEqual(w_live.audio.duration_ms, 155000)

        # 4. 纯文字卡片作品（服务端 cover 渲染图 + 伴随音频）
        self.assertEqual(w_text.post_type, "text")
        self.assertEqual(w_text.source_url, "https://www.douyin.com/note/7400000000000001004")
        self.assertEqual(len(w_text.media_items), 1)
        self.assertEqual(w_text.media_items[0].media_type, "image")
        self.assertEqual(w_text.media_items[0].ext, "jpg")
        assert w_text.audio is not None
        self.assertEqual(w_text.audio.duration_ms, 192000)

    def test_video_quality_tiers_and_dash_filter(self) -> None:
        # 1. DASH 与 MP4 混合流：必须过滤 format == "dash"
        coll = dy_parser.parse_aweme_list_response(_load_fixture("aweme_listcollection.json"), video_quality="orig")
        self.assertEqual(len(coll.works), 1)
        chosen_url = coll.works[0].media_items[0].urls[0]
        self.assertIn("mock_2001_1080_mp4", chosen_url)
        self.assertNotIn("dash", chosen_url.split("mock_2001_")[1])

        # 2. 四档画质精准筛选（orig -> 原画端点+4K回退, 1080p/720p/540p -> 对应档位且不走原画端点）
        raw_v = _load_fixture("collects_video_list.json")["aweme_list"][0]["video"]
        orig_urls = dy_parser.select_video_stream(raw_v, "orig")["urls"]
        self.assertEqual(
            orig_urls[0],
            "https://aweme.snssdk.com/aweme/v1/play/?video_id=v0200fg10000mock1001&ratio=default&line=0",
        )
        self.assertIn("mock_1001_4k", orig_urls[1])
        u1080 = dy_parser.select_video_stream(raw_v, "1080p")["urls"][0]
        u720 = dy_parser.select_video_stream(raw_v, "720p")["urls"][0]
        u540 = dy_parser.select_video_stream(raw_v, "540p")["urls"][0]
        self.assertIn("mock_1001_1080p", u1080)
        self.assertIn("mock_1001_720p", u720)
        self.assertIn("mock_1001_540p", u540)
        for u in (u1080, u720, u540):
            self.assertNotIn("aweme.snssdk.com", u)
            self.assertIn("mime_type=video_mp4", u)

        # 3. 创作者作品：置顶标识、60fps vs H.264 排序、缺少 1080p 回退至 720p、仅提取 type==1 标签
        post_orig = dy_parser.parse_aweme_list_response(_load_fixture("aweme_post.json"), video_quality="orig")
        w_top, w_fb = post_orig.works
        self.assertTrue(w_top.is_top)
        self.assertFalse(w_fb.is_top)
        # orig 在同 1080p 下优先 60fps
        self.assertIn("mock_3001_1080p60", w_top.media_items[0].urls[0])
        # 1080p 档位在同 1080p 下优先 H.264 兼容流，且仅含 720p/540p 的作品回退至 720p
        post_1080 = dy_parser.parse_aweme_list_response(_load_fixture("aweme_post.json"), video_quality="1080p")
        self.assertIn("mock_3001_1080p/", post_1080.works[0].media_items[0].urls[0])
        self.assertIn("mock_3002_720p", post_1080.works[1].media_items[0].urls[0])
        # text_extra 排除 type=0 (@用户)，仅保留 type=1 话题标签
        self.assertEqual(w_fb.tags, ["测试"])

    def test_empty_collection_and_watermark_rejection(self) -> None:
        empty_page = dy_parser.parse_aweme_list_response(_load_fixture("collects_video_list_empty.json"))
        self.assertTrue(empty_page.ok)
        self.assertEqual(empty_page.works, [])
        self.assertFalse(empty_page.has_more)

        watermarked_only = {
            "url_list": [],
            "download_url_list": [
                "https://p3-pc-sign.douyinpic.com/img~tplv-dy-water-v2:YWJj:1080:1440.webp"
            ],
        }
        self.assertEqual(dy_parser.extract_image_urls(watermarked_only), [])

    def test_original_video_id_mime_type_and_playwm_helpers(self) -> None:
        # 1. vid 提取优先级与音频 URL / TOS 路径过滤
        self.assertEqual(
            dy_stream.extract_video_id({"play_addr": {"uri": "v0300fg10000abc"}}),
            "v0300fg10000abc",
        )
        self.assertEqual(
            dy_stream.extract_video_id(
                {
                    "play_addr": {
                        "uri": "https://sf6-cdn-tos.douyinstatic.com/obj/ies-music/123.mp3",
                        "url_list": [
                            "https://www.douyin.com/aweme/v1/play/?video_id=v0d00fg10000fromurl&line=0"
                        ],
                    }
                }
            ),
            "v0d00fg10000fromurl",
        )
        self.assertEqual(
            dy_stream.extract_video_id({"play_addr": {"uri": "tos-cn-i-0813c001/not-a-vid"}}),
            "",
        )

        # 2. ensure_video_mime_type 保持签名顺序且不重复追加，保留 fragment
        signed = "https://v26-web.douyinvod.com/abc/video/?z=1&a=2&sig=X%2FY#frag"
        self.assertEqual(
            dy_stream.ensure_video_mime_type(signed),
            "https://v26-web.douyinvod.com/abc/video/?z=1&a=2&sig=X%2FY&mime_type=video_mp4#frag",
        )
        already = "https://v26-web.douyinvod.com/abc/video/?mime_type=video_mp4&sig=1"
        self.assertEqual(dy_stream.ensure_video_mime_type(already), already)
        no_qs = "https://v26-web.douyinvod.com/abc/video/"
        self.assertEqual(dy_stream.ensure_video_mime_type(no_qs), f"{no_qs}?mime_type=video_mp4")

        # 3. playwm -> play 与 http -> https
        self.assertEqual(
            dy_stream.normalize_video_url("http://v26-web.douyinvod.com/playwm/test/?a=1"),
            "https://v26-web.douyinvod.com/play/test/?a=1&mime_type=video_mp4",
        )

        # 4. 仅含 play_addr.uri 无 bit_rate 时 orig 仍可构造原画端点
        only_vid = dy_stream.select_video_stream({"width": 1080, "height": 1920, "play_addr": {"uri": "v0200only"}}, "orig")
        assert only_vid is not None
        self.assertEqual(
            only_vid["urls"],
            ["https://aweme.snssdk.com/aweme/v1/play/?video_id=v0200only&ratio=default&line=0"],
        )

    def test_audio_container_detection(self) -> None:
        self.assertEqual(
            dy_parser.detect_audio_ext(url="https://sf6.douyinstatic.com/obj/ies-music/123.mp3"),
            "mp3",
        )
        self.assertEqual(
            dy_parser.detect_audio_ext(
                url="https://sf6.douyinstatic.com/obj/tos-cn-ve-2774/noext",
                content_type="audio/mp4",
            ),
            "m4a",
        )
        self.assertEqual(
            dy_parser.detect_audio_ext(
                url="https://sf6.douyinstatic.com/obj/tos-cn-ve-2774/noext",
                head_bytes=b"\x00\x00\x00\x1cftypM4A \x00\x00\x00\x00",
            ),
            "m4a",
        )
        self.assertEqual(
            dy_parser.detect_audio_ext(
                url="https://sf6.douyinstatic.com/obj/tos-cn-ve-2774/noext",
                head_bytes=b"ID3\x04\x00\x00\x00\x00\x00\x00",
            ),
            "mp3",
        )


class TestDouyinPipelineTabAndSpider(unittest.IsolatedAsyncioTestCase):
    async def test_tab_strictly_ignores_aweme_favorite_endpoint(self) -> None:
        cdp = _DummyCDP()
        handle = dy_tab._TabHandle(target_id="t1", session_id="s1")
        tab = dy_tab.DouyinTab(cdp, handle)
        await tab.start_listening([dy_tab.RE_LIST_COLLECTION, dy_tab.RE_AWEME_POST])

        # 模拟页面发起了「喜欢列表」请求：必须被严格忽略，不进入 inflight/matched
        tab._on_cdp_event(
            "Network.requestWillBeSent",
            {
                "requestId": "fav1",
                "request": {"url": "https://www.douyin.com/aweme/v1/web/aweme/favorite/?sec_user_id=abc", "method": "GET"},
            },
        )
        tab._on_cdp_event(
            "Network.responseReceived",
            {
                "requestId": "fav1",
                "response": {
                    "url": "https://www.douyin.com/aweme/v1/web/aweme/favorite/?sec_user_id=abc",
                    "status": 200,
                    "headers": {},
                },
            },
        )
        self.assertNotIn("fav1", tab._inflight)
        self.assertNotIn("fav1", tab._matched)
        await tab.cleanup()

    async def test_cdn_headers_never_include_cookie(self) -> None:
        headers = dy_pipe.build_cdn_headers()
        self.assertEqual(headers["Referer"], "https://www.douyin.com/")
        self.assertTrue(headers["User-Agent"])
        self.assertNotIn("cookie", {k.lower() for k in headers})

    async def test_process_batch_audio_magic_fallback_blacklist_and_is_top(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dy_lib.Library.load(td, force=True)
            subpath = os.path.join(td, "收藏夹", "灵感参考")
            os.makedirs(subpath, exist_ok=True)
            dy_lib.Library.register_dir(subpath, handle="favorites_7400000000000000101")

            page = dy_parser.parse_aweme_list_response(_load_fixture("collects_video_list.json"), video_quality="orig")
            spider = _DummySpider()
            # 将纯文字作品加入黑名单，验证被跳过
            spider.blacklisted_ids = {"7400000000000001004"}
            events: list[tuple[str, dict]] = []

            res = await dy_pipe.process_works_batch(
                spider,
                page.works,
                creator_handle="favorites_7400000000000000101",
                creator_display_name="灵感参考",
                subpath=subpath,
                folder_rel_path="收藏夹/灵感参考",
                library_root=td,
                emit_fn=lambda t, d: events.append((t, d)),
                creator_group_name="收藏夹",
                creator_group_type="favorites",
                creator_favcat_name="灵感参考",
            )
            self.assertEqual(res["processed"], 3)  # 4 条中 1 条在黑名单
            self.assertEqual(res["non_top_total"], 3)
            self.assertEqual(res["non_top_with_new"], 3)

            # 未落盘作品不得提前发射 works_batch（防止假入库），黑名单作品也不会入队
            wb_events = [d for t, d in events if t == "works_batch"]
            self.assertEqual(len(wb_events), 0)
            self.assertNotIn("7400000000000001004", {r.meta.get("work_id") for r in spider.requests})

            # 模拟无后缀伴随音频先于视觉媒体下载完成并按 ftypM4A 魔数落盘为 .m4a
            audio_reqs = [r for r in spider.requests if r.meta.get("is_audio") and r.meta.get("work_id") == "7400000000000001003"]
            self.assertEqual(len(audio_reqs), 1)
            areq = audio_reqs[0]
            staging_path = areq.meta["save_path"]
            m4a_bytes = b"\x00\x00\x00\x1cftypM4A \x00\x00\x00\x00mock_aac_payload"
            with open(staging_path, "wb") as f:
                f.write(m4a_bytes)
            fake_resp = SimpleNamespace(
                meta=areq.meta,
                saved_path=staging_path,
                bytes_written=len(m4a_bytes),
                response=SimpleNamespace(status_code=200, url=str(areq.request.url), headers={"content-type": "audio/mp4"}),
            )
            await dy_pipe.save_media_response(spider, areq, fake_resp, lambda t, d: events.append((t, d)))
            final_m4a = os.path.join(subpath, "7400000000000001003-audio.m4a")
            self.assertTrue(os.path.isfile(final_m4a))
            self.assertFalse(os.path.exists(staging_path))
            # 视觉媒体尚未落盘，伴随音频先暂存而不提前建空作品
            self.assertEqual([d for t, d in events if t == "works_batch"], [])

            # 模拟该作品第一张静态图落盘 -> 随媒体一起发射 works_batch（并带上已落盘的 .m4a 路径与字节数）
            img_req = next(
                r for r in spider.requests
                if not r.meta.get("is_audio")
                and r.meta.get("work_id") == "7400000000000001003"
                and r.meta.get("media_type") == "image"
            )
            img_bytes = b"RIFF\x10\x00\x00\x00WEBPVP8 "
            with open(img_req.meta["save_path"], "wb") as f:
                f.write(img_bytes)
            img_resp = SimpleNamespace(
                meta=img_req.meta,
                saved_path=img_req.meta["save_path"],
                bytes_written=len(img_bytes),
                response=SimpleNamespace(status_code=200, url=str(img_req.request.url), headers={"content-type": "image/webp"}),
            )
            await dy_pipe.save_media_response(spider, img_req, img_resp, lambda t, d: events.append((t, d)))
            wb_list = [d for t, d in events if t == "works_batch"]
            self.assertEqual(len(wb_list), 1)
            last_wb = wb_list[-1]["items"][0]
            self.assertEqual(last_wb["source"], "douyin")
            self.assertEqual(len(last_wb["media_files"]), 1)
            self.assertEqual(last_wb["media_files"][0]["file_size"], len(img_bytes))
            self.assertEqual(last_wb["extra_metadata"]["audio"]["rel_path"], "收藏夹/灵感参考/7400000000000001003-audio.m4a")
            self.assertEqual(last_wb["extra_metadata"]["audio"]["file_size"], len(m4a_bytes))

            # 模拟原画 302 解析（带 http:// 重定向 -> 升 https 保留原始签名查询串，队首优先入队下载）
            vid_req = next(r for r in spider.requests if not r.meta.get("is_audio") and r.meta.get("work_id") == "7400000000000001001")
            self.assertEqual(vid_req.callback, spider.resolve_original_play)
            self.assertFalse(vid_req.follow_redirects)
            self.assertIsNone(vid_req.save_path)
            self.assertNotIn("referer", {k.lower() for k in vid_req.request.headers})

            before_cnt = len(spider.requests)
            redirect_resp = SimpleNamespace(
                meta=vid_req.meta,
                response=SimpleNamespace(
                    status_code=302,
                    url=str(vid_req.request.url),
                    headers={"location": "http://v26-web.douyinvod.com/orig/6b23bc92/video/tos/cn/orig_1001/?sig=A%2BB"},
                ),
            )
            await dy_pipe.resolve_original_play_response(spider, vid_req, redirect_resp)
            self.assertEqual(len(spider.requests), before_cnt + 1)
            dl_req = spider.requests[-1]
            self.assertTrue(spider.front_flags[-1])
            self.assertEqual(dl_req.callback, spider.save_media)
            self.assertEqual(
                str(dl_req.request.url),
                "https://v26-web.douyinvod.com/orig/6b23bc92/video/tos/cn/orig_1001/?sig=A%2BB",
            )
            self.assertEqual(dl_req.request.headers.get("referer"), "https://www.douyin.com/")
            self.assertTrue(dl_req.meta.get("is_original_cdn"))

            # 模拟原画直链返回 HTTP 403 -> 先队首尝试无 Referer 重试一次
            orig_403_resp = SimpleNamespace(
                meta=dl_req.meta,
                saved_path=None,
                bytes_written=0,
                response=SimpleNamespace(status_code=403, url=str(dl_req.request.url), headers={}),
            )
            await dy_pipe.save_media_response(spider, dl_req, orig_403_resp, lambda t, d: events.append((t, d)))
            no_ref_req = spider.requests[-1]
            self.assertTrue(spider.front_flags[-1])
            self.assertEqual(str(no_ref_req.request.url), str(dl_req.request.url))
            self.assertNotIn("referer", {k.lower() for k in no_ref_req.request.headers})
            self.assertTrue(no_ref_req.meta.get("tried_no_referer"))

            # 模拟原画直链返回非视频 Content-Type (text/html) -> 先删除并补齐 mime_type=video_mp4 重试，再次异常则回退至 4K 主节点 (v26-web)
            bad_path = no_ref_req.meta["save_path"]
            with open(bad_path, "wb") as f:
                f.write(b"<html>blocked</html>")
            bad_ct_resp = SimpleNamespace(
                meta=no_ref_req.meta,
                saved_path=bad_path,
                bytes_written=20,
                response=SimpleNamespace(
                    status_code=200,
                    url=str(no_ref_req.request.url),
                    headers={"content-type": "text/html; charset=utf-8"},
                ),
            )
            await dy_pipe.save_media_response(spider, no_ref_req, bad_ct_resp, lambda t, d: events.append((t, d)))
            self.assertFalse(os.path.exists(bad_path))
            mime_retry_req = spider.requests[-1]
            self.assertTrue(spider.front_flags[-1])
            self.assertEqual(
                str(mime_retry_req.request.url),
                "https://v26-web.douyinvod.com/orig/6b23bc92/video/tos/cn/orig_1001/?sig=A%2BB&mime_type=video_mp4",
            )
            self.assertNotIn("referer", {k.lower() for k in mime_retry_req.request.headers})

            with open(bad_path, "wb") as f:
                f.write(b"<html>still blocked</html>")
            bad_ct_resp2 = SimpleNamespace(
                meta=mime_retry_req.meta,
                saved_path=bad_path,
                bytes_written=26,
                response=SimpleNamespace(
                    status_code=200,
                    url=str(mime_retry_req.request.url),
                    headers={"content-type": "text/html; charset=utf-8"},
                ),
            )
            await dy_pipe.save_media_response(spider, mime_retry_req, bad_ct_resp2, lambda t, d: events.append((t, d)))
            self.assertFalse(os.path.exists(bad_path))
            # 原画 line=0 多次异常 -> 先队首切换同 vid 的 line=1 原画线路
            alt_line_req = spider.requests[-1]
            self.assertTrue(spider.front_flags[-1])
            self.assertEqual(alt_line_req.callback, spider.resolve_original_play)
            self.assertIn("line=1", str(alt_line_req.request.url))
            self.assertTrue(alt_line_req.meta.get("tried_alt_line"))

            # 模拟 line=1 也返回 403 -> 回退至 4K 主节点 (v26-web)
            fail_line1_resp = SimpleNamespace(
                meta=alt_line_req.meta,
                response=SimpleNamespace(status_code=403, url=str(alt_line_req.request.url), headers={}),
            )
            await dy_pipe.resolve_original_play_response(spider, alt_line_req, fail_line1_resp)
            fb1_req = spider.requests[-1]
            self.assertTrue(spider.front_flags[-1])
            self.assertIn("v26-web.douyinvod.com", str(fb1_req.request.url))
            self.assertIn("mock_1001_4k", str(fb1_req.request.url))
            self.assertFalse(fb1_req.meta.get("is_original_cdn"))

            # 模拟 4K 主 CDN 返回 403 -> 自动切换备用节点 (v11-weba) 入队
            before_cnt2 = len(spider.requests)
            fail_resp = SimpleNamespace(
                meta=fb1_req.meta,
                saved_path=None,
                bytes_written=0,
                response=SimpleNamespace(status_code=403, url=str(fb1_req.request.url), headers={}),
            )
            await dy_pipe.save_media_response(spider, fb1_req, fail_resp, lambda t, d: events.append((t, d)))
            self.assertEqual(len(spider.requests), before_cnt2 + 1)
            self.assertIn("v11-weba.douyinvod.com", str(spider.requests[-1].request.url))

            # 模拟原画端点 line=0 302 失败 (HTTP 403) -> 先切 line=1，line=1 再失败回退至 4K 备用节点
            before_cnt3 = len(spider.requests)
            fail_302_resp = SimpleNamespace(
                meta=vid_req.meta,
                response=SimpleNamespace(status_code=403, url=str(vid_req.request.url), headers={}),
            )
            await dy_pipe.resolve_original_play_response(spider, vid_req, fail_302_resp)
            self.assertEqual(len(spider.requests), before_cnt3 + 1)
            line1_req_2 = spider.requests[-1]
            self.assertIn("line=1", str(line1_req_2.request.url))
            fail_302_resp2 = SimpleNamespace(
                meta=line1_req_2.meta,
                response=SimpleNamespace(status_code=403, url=str(line1_req_2.request.url), headers={}),
            )
            await dy_pipe.resolve_original_play_response(spider, line1_req_2, fail_302_resp2)
            self.assertIn("mock_1001_4k", str(spider.requests[-1].request.url))

            # 模拟多跳 302（play 端点 -> 下一跳 play 端点 -> 达 3 跳上限仍未出 CDN 时平滑回退 4K）
            hop1_resp = SimpleNamespace(
                meta=dict(vid_req.meta, redirect_hops=0),
                response=SimpleNamespace(
                    status_code=302,
                    url=str(vid_req.request.url),
                    headers={"location": "https://www.douyin.com/aweme/v1/play/?video_id=v0200fg10000mock1001&line=1"},
                ),
            )
            await dy_pipe.resolve_original_play_response(spider, vid_req, hop1_resp)
            hop1_req = spider.requests[-1]
            self.assertEqual(hop1_req.callback, spider.resolve_original_play)
            self.assertEqual(hop1_req.meta.get("redirect_hops"), 1)

            hop_limit_resp = SimpleNamespace(
                meta=dict(vid_req.meta, redirect_hops=2),
                response=SimpleNamespace(
                    status_code=302,
                    url=str(hop1_req.request.url),
                    headers={"location": "https://aweme.snssdk.com/aweme/v1/play/?video_id=v0200fg10000mock1001&line=2"},
                ),
            )
            await dy_pipe.resolve_original_play_response(spider, hop1_req, hop_limit_resp)
            self.assertEqual(spider.requests[-1].callback, spider.save_media)
            self.assertIn("mock_1001_4k", str(spider.requests[-1].request.url))

            # 验证置顶作品仅计数在总作品中，不干扰非置顶新增统计
            post_page = dy_parser.parse_aweme_list_response(_load_fixture("aweme_post.json"))
            top_only = [post_page.works[0]]
            spider2 = _DummySpider()
            res_top = await dy_pipe.process_works_batch(
                spider2,
                top_only,
                creator_handle="MS4wLjABAAAA_mock_creator_sec_uid_000000000000000000000001",
                creator_display_name="MockCreatorAlpha",
                subpath=os.path.join(td, "MockCreatorAlpha(MS4wLjABAAAA_mock_creator_sec_uid_000000000000000000000001)"),
                folder_rel_path="MockCreatorAlpha(MS4wLjABAAAA_mock_creator_sec_uid_000000000000000000000001)",
                library_root=td,
                emit_fn=lambda t, d: None,
            )
            self.assertEqual(res_top["non_top_total"], 0)

    async def test_flush_pending_unfavorites_partial_success_and_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            qpath = os.path.join(td, "pending_unfavorite.json")
            dy_config.save_pending_unfavorites(
                [
                    {"aweme_id": "7400000000000001001", "aweme_type": 0, "created_at": 100},
                    {"aweme_id": "7400000000000001002", "aweme_type": 68, "created_at": 101},
                ],
                path=qpath,
            )

            async def _fake_uncollect(_tab, aweme_id, *, aweme_type=0, uid=""):
                if aweme_id == "7400000000000001001":
                    return True, 0, ""
                return False, 2154, "mock_rate_limited"

            failed = await dy_spider.flush_pending_unfavorites(
                None,  # type: ignore[arg-type]
                uid="100000000000001",
                queue_path=qpath,
                delay_sec=0.0,
                uncollect_fn=_fake_uncollect,
            )
            self.assertEqual(failed, {"7400000000000001002"})
            # 成功的已原子移出，失败的保留在待办队列中
            remaining = dy_config.load_pending_unfavorites(qpath)
            self.assertEqual([it["aweme_id"] for it in remaining], ["7400000000000001002"])

    async def test_runner_build_spiders_modes_and_single_creator(self) -> None:
        orig_fav = dy_config.crawl_favorites
        orig_skip = dy_config.traverse_skip_favorites
        orig_creators = list(dy_config.creators)
        try:
            dy_config.crawl_favorites = True
            dy_config.traverse_skip_favorites = True
            dy_config.creators = ["MS4wLjABAAAA_creator_test_0001"]

            # traverse 模式下开启 traverse_skip_favorites 跳过收藏夹，首个创作者承担待办清空
            sp_tr = dy_runner.build_spiders(
                argparse.Namespace(mode="traverse", single_creator=None, max_pages=None),
                "traverse",
            )
            self.assertEqual(len(sp_tr), 1)
            self.assertIsInstance(sp_tr[0], dy_spider.CreatorSpider)
            self.assertTrue(sp_tr[0].flush_pending_first)

            # 单收藏夹指定抓取
            sp_col = dy_runner.build_spiders(
                argparse.Namespace(mode="update", single_creator="favorites_7400000000000000101", max_pages=2),
                "update",
            )
            self.assertEqual(len(sp_col), 1)
            self.assertIsInstance(sp_col[0], dy_spider.FavoritesSpider)
            self.assertEqual(sp_col[0].only_collects_id, "7400000000000000101")
        finally:
            dy_config.crawl_favorites = orig_fav
            dy_config.traverse_skip_favorites = orig_skip
            dy_config.creators = orig_creators


class TestCreeperResumeAndPriorityQueue(unittest.IsolatedAsyncioTestCase):
    def test_base_spider_enqueue_front_jumps_queue(self) -> None:
        from core.creeper import BaseSpider, Request

        BaseSpider.clear_waitings()
        sp = BaseSpider()
        noop = lambda *a, **kw: None
        r1 = Request("GET", "https://example.com/1", callback=noop)
        r2 = Request("GET", "https://example.com/2", callback=noop)
        r_prio = Request("GET", "https://example.com/prio", callback=noop)
        sp.enqueue_request(r1)
        sp.enqueue_request(r2)
        sp.enqueue_request(r_prio, front=True)

        _, out1 = BaseSpider.dequeue_request()
        _, out2 = BaseSpider.dequeue_request()
        _, out3 = BaseSpider.dequeue_request()
        BaseSpider.clear_waitings()
        self.assertIs(out1, r_prio)
        self.assertIs(out2, r1)
        self.assertIs(out3, r2)

    async def test_downloader_range_resume_on_remote_protocol_error(self) -> None:
        import httpx
        from core.creeper import Downloader, settings as creeper_settings

        payload = b"0123456789" * 100  # 1000 bytes
        calls: list[dict[str, str]] = []

        class _InterruptingStream(httpx.AsyncByteStream):
            def __init__(self, data: bytes, fail_after: bool) -> None:
                self._data = data
                self._fail_after = fail_after

            async def __aiter__(self):
                if self._data:
                    yield self._data
                if self._fail_after:
                    raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")

            async def aclose(self) -> None:
                pass

        def _handler(request: httpx.Request) -> httpx.Response:
            rng = request.headers.get("range", "")
            if_rng = request.headers.get("if-range", "")
            calls.append({"range": rng, "if_range": if_rng})
            idx = len(calls)
            if idx == 1:
                return httpx.Response(
                    200,
                    headers={
                        "content-length": str(len(payload)),
                        "etag": '"etag-v1"',
                        "content-type": "video/mp4",
                    },
                    stream=_InterruptingStream(payload[:300], fail_after=True),
                    request=request,
                )
            if idx == 2:
                return httpx.Response(
                    206,
                    headers={
                        "content-range": f"bytes 300-999/{len(payload)}",
                        "content-length": "700",
                        "etag": '"etag-v1"',
                        "content-type": "video/mp4",
                    },
                    stream=_InterruptingStream(payload[300:750], fail_after=True),
                    request=request,
                )
            return httpx.Response(
                206,
                headers={
                    "content-range": f"bytes 750-999/{len(payload)}",
                    "content-length": "250",
                    "etag": '"etag-v1"',
                    "content-type": "video/mp4",
                },
                stream=_InterruptingStream(payload[750:], fail_after=False),
                request=request,
            )

        orig_retry = creeper_settings.retry_times
        orig_backoff = creeper_settings.retry_backoff
        creeper_settings.retry_times = 2
        creeper_settings.retry_backoff = 0.01
        try:
            transport = httpx.MockTransport(_handler)
            async with Downloader(transport=transport, http2=False) as dl:
                with tempfile.TemporaryDirectory() as td:
                    target = os.path.join(td, "resumed.mp4")
                    req = dl.build_request("GET", "https://v6-cold-y.douyinvod.com/video/test.mp4")
                    resp, written = await dl.download_to_file(req, target)
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(written, len(payload))
                    with open(target, "rb") as f:
                        self.assertEqual(f.read(), payload)
                    self.assertEqual([fn for fn in os.listdir(td) if fn.endswith(".part")], [])
            self.assertEqual(calls[0]["range"], "")
            self.assertEqual(calls[1]["range"], "bytes=300-")
            self.assertEqual(calls[1]["if_range"], '"etag-v1"')
            self.assertEqual(calls[2]["range"], "bytes=750-")
        finally:
            creeper_settings.retry_times = orig_retry
            creeper_settings.retry_backoff = orig_backoff

    async def test_downloader_fallback_when_server_ignores_range_and_zero_retry_cleans_part(self) -> None:
        import httpx
        from core.creeper import Downloader, settings as creeper_settings

        payload = b"ABCDEFGH" * 50  # 400 bytes
        calls = 0

        class _PartialThenOkStream(httpx.AsyncByteStream):
            def __init__(self, data: bytes, fail: bool) -> None:
                self._data = data
                self._fail = fail

            async def __aiter__(self):
                yield self._data
                if self._fail:
                    raise httpx.RemoteProtocolError("cut")

            async def aclose(self) -> None:
                pass

        def _handler_ignore_range(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(
                    200,
                    headers={"content-length": str(len(payload))},
                    stream=_PartialThenOkStream(payload[:120], fail=True),
                    request=request,
                )
            # 服务端忽略 Range 返回完整 200
            return httpx.Response(
                200,
                headers={"content-length": str(len(payload))},
                stream=_PartialThenOkStream(payload, fail=False),
                request=request,
            )

        orig_retry = creeper_settings.retry_times
        orig_backoff = creeper_settings.retry_backoff
        try:
            creeper_settings.retry_times = 2
            creeper_settings.retry_backoff = 0.01
            async with Downloader(transport=httpx.MockTransport(_handler_ignore_range), http2=False) as dl:
                with tempfile.TemporaryDirectory() as td:
                    target = os.path.join(td, "full200.mp4")
                    req = dl.build_request("GET", "https://v26-web.douyinvod.com/full.mp4")
                    resp, written = await dl.download_to_file(req, target)
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(written, len(payload))
                    with open(target, "rb") as f:
                        self.assertEqual(f.read(), payload)

            # retry_times=0 时中断不重试且立即清理 .part
            creeper_settings.retry_times = 0
            def _always_cut(request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    headers={"content-length": str(len(payload))},
                    stream=_PartialThenOkStream(payload[:50], fail=True),
                    request=request,
                )
            async with Downloader(transport=httpx.MockTransport(_always_cut), http2=False) as dl:
                with tempfile.TemporaryDirectory() as td:
                    target = os.path.join(td, "noretry.mp4")
                    req = dl.build_request("GET", "https://v6-cold-y.douyinvod.com/cut.mp4")
                    with self.assertRaises(httpx.RemoteProtocolError):
                        await dl.download_to_file(req, target)
                    self.assertFalse(os.path.exists(target))
                    self.assertEqual([fn for fn in os.listdir(td) if fn.endswith(".part")], [])
        finally:
            creeper_settings.retry_times = orig_retry
            creeper_settings.retry_backoff = orig_backoff

    async def test_downloader_custom_timeout_preserved_and_connect_retry_fast_fail(self) -> None:
        import httpx
        from core.creeper import Downloader, settings as creeper_settings

        attempts = 0

        def _connect_timeout_handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            raise httpx.ConnectTimeout("timed out")

        orig_retry = creeper_settings.retry_times
        orig_backoff = creeper_settings.retry_backoff
        try:
            creeper_settings.retry_times = 3
            creeper_settings.retry_backoff = 0.01
            custom_to = httpx.Timeout(connect=4.0, read=15.0, write=10.0, pool=30.0)
            async with Downloader(
                transport=httpx.MockTransport(_connect_timeout_handler),
                http2=False,
                timeout=custom_to,
                connect_retry_times=1,
            ) as dl:
                self.assertEqual(dl.timeout.connect, 4.0)
                self.assertEqual(dl.timeout.read, 15.0)
                with tempfile.TemporaryDirectory() as td:
                    target = os.path.join(td, "dead.mp4")
                    req = dl.build_request("GET", "https://v5-se-bd-daily-cold.douyinvod.com/dead.mp4")
                    with self.assertRaises(httpx.ConnectTimeout):
                        await dl.download_to_file(req, target)
                # 确认实例超时未被 _sync_timeout 覆写回全局值
                self.assertEqual(dl.timeout.connect, 4.0)
                self.assertEqual(dl.timeout.read, 15.0)
            # 初次 + 最多 1 次建连重试 = 2 次（不再死磕 4 次）
            self.assertEqual(attempts, 2)
        finally:
            creeper_settings.retry_times = orig_retry
            creeper_settings.retry_backoff = orig_backoff

    async def test_douyin_bad_host_circuit_breaker_and_line1_switch(self) -> None:
        import httpx
        from plugins.douyin import media_routing as dy_route

        dy_route.reset_host_health()
        try:
            bad_url = "https://v5-se-bd-daily-cold.douyinvod.com/abc/6b23ec79/video/bad.mp4"
            good_url = "https://v26-web.douyinvod.com/abc/6b23ec79/video/good.mp4"
            orig_line0 = "https://aweme.snssdk.com/aweme/v1/play/?video_id=v0200mock999&ratio=default&line=0"

            # 60s 内累计 2 次建连失败触发 120s 熔断
            t0 = 1000.0
            self.assertFalse(dy_route.record_host_connect_failure(bad_url, exc=httpx.ConnectTimeout("t"), now=t0))
            self.assertFalse(dy_route.is_host_unhealthy(bad_url, now=t0 + 1.0))
            self.assertTrue(dy_route.record_host_connect_failure(bad_url, exc=httpx.ConnectError("e"), now=t0 + 5.0))
            self.assertTrue(dy_route.is_host_unhealthy(bad_url, now=t0 + 10.0))
            self.assertFalse(dy_route.is_host_unhealthy(bad_url, now=t0 + 126.0))

            # 重新触发当前时刻熔断，验证 302 命中坏域名时 0s 跳过并切 line=1 -> 再命中坏域名则选健康备用节点
            dy_route.reset_host_health()
            dy_route.record_host_connect_failure(bad_url, exc=httpx.ConnectTimeout("t"))
            dy_route.record_host_connect_failure(bad_url, exc=httpx.ConnectError("e"))
            self.assertTrue(dy_route.is_host_unhealthy(bad_url))

            spider = _DummySpider()
            base_meta = {
                "filename": "999-0.mp4",
                "work_id": "999",
                "save_path": "999-0.mp4",
                "orig_play_url": orig_line0,
                "fallback_urls": [bad_url, good_url],
            }
            req0 = SimpleNamespace(request=SimpleNamespace(url=orig_line0), meta=dict(base_meta))
            resp0 = SimpleNamespace(
                meta=dict(base_meta),
                response=SimpleNamespace(status_code=302, url=orig_line0, headers={"location": bad_url}),
            )
            await dy_route.resolve_original_play_response(spider, req0, resp0)
            req_line1 = spider.requests[-1]
            self.assertTrue(spider.front_flags[-1])
            self.assertIn("line=1", str(req_line1.request.url))

            # line=1 又跳到同一个坏域名 -> 跳过坏 fallback，直接挑健康备用 good_url
            resp1 = SimpleNamespace(
                meta=dict(req_line1.meta),
                response=SimpleNamespace(status_code=302, url=str(req_line1.request.url), headers={"location": bad_url}),
            )
            await dy_route.resolve_original_play_response(spider, req_line1, resp1)
            req_fb = spider.requests[-1]
            self.assertEqual(str(req_fb.request.url), good_url)

            # 保底兜底：若没有 line=1 且没有任何备用节点，即使命中冷却节点也仍放行下载防误杀
            solo_meta = {
                "filename": "998-0.mp4",
                "work_id": "998",
                "save_path": "998-0.mp4",
                "orig_play_url": orig_line0,
                "tried_alt_line": True,
                "fallback_urls": [],
            }
            resp_solo = SimpleNamespace(
                meta=solo_meta,
                response=SimpleNamespace(status_code=302, url=orig_line0, headers={"location": bad_url}),
            )
            await dy_route.resolve_original_play_response(spider, req0, resp_solo)
            self.assertEqual(str(spider.requests[-1].request.url), bad_url)

            # 成功响应立即解除冷却
            dy_route.record_host_success(bad_url)
            self.assertFalse(dy_route.is_host_unhealthy(bad_url))
        finally:
            dy_route.reset_host_health()

    async def test_douyin_queue_backpressure_hysteresis_and_cancel(self) -> None:
        from core.creeper import BaseSpider, Request
        from plugins.douyin.spider_common import (
            BACKPRESSURE_HIGH_WATER,
            BACKPRESSURE_LOW_WATER,
            _BaseDouyinSpider,
        )

        BaseSpider.clear_waitings()
        try:
            spider = _BaseDouyinSpider("bp_test")

            async def _noop_cb(req, resp):
                return None

            # 恰好等于高水位 (40) 不触发暂停
            for i in range(BACKPRESSURE_HIGH_WATER):
                spider.enqueue_request(Request("GET", f"https://example.com/{i}.mp4", callback=_noop_cb))
            self.assertFalse(await spider.wait_queue_backpressure(poll_interval=0.01))

            # 超过高水位 (41 > 40) 触发背压暂停，降至 20 仍保持暂停，降至 19 (< 20) 恢复
            spider.enqueue_request(Request("GET", "https://example.com/overflow.mp4", callback=_noop_cb))
            self.assertEqual(spider.pending_download_count(), BACKPRESSURE_HIGH_WATER + 1)

            wait_task = asyncio.create_task(spider.wait_queue_backpressure(poll_interval=0.01))
            await asyncio.sleep(0.03)
            self.assertFalse(wait_task.done())

            # 消费到恰好等于低水位 (20)，迟滞区间内不应提前恢复
            while spider.pending_download_count() > BACKPRESSURE_LOW_WATER:
                BaseSpider.dequeue_request()
            self.assertEqual(spider.pending_download_count(), BACKPRESSURE_LOW_WATER)
            await asyncio.sleep(0.03)
            self.assertFalse(wait_task.done())

            # 再消费 1 条降至 19 (< 20)，立即恢复翻页
            BaseSpider.dequeue_request()
            self.assertEqual(spider.pending_download_count(), BACKPRESSURE_LOW_WATER - 1)
            paused = await asyncio.wait_for(wait_task, timeout=1.0)
            self.assertTrue(paused)

            # 验证 STOP / 取消指令可立即中断背压等待
            for i in range(BACKPRESSURE_HIGH_WATER + 5):
                spider.enqueue_request(Request("GET", f"https://example.com/c{i}.mp4", callback=_noop_cb))
            cancel_task = asyncio.create_task(spider.wait_queue_backpressure(poll_interval=0.5))
            await asyncio.sleep(0.02)
            cancel_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cancel_task
        finally:
            BaseSpider.clear_waitings()

    async def test_douyin_listening_loop_backpressure_resets_stall_timer(self) -> None:
        from unittest import mock
        from plugins.douyin import tab_listener as dy_listener
        from plugins.douyin.tab_controller import CapturedPacket

        def _make_page_body(aweme_id: str, has_more: int) -> dict:
            return {
                "status_code": 0,
                "has_more": has_more,
                "max_cursor": int(aweme_id),
                "aweme_list": [
                    {
                        "aweme_id": aweme_id,
                        "desc": f"work-{aweme_id}",
                        "create_time": 1700000000,
                        "aweme_type": 0,
                        "author": {"uid": "100", "sec_uid": "MS4wLjABAAAA_test", "nickname": "Tester"},
                        "video": {
                            "play_addr": {
                                "uri": f"v0200_{aweme_id}",
                                "url_list": [f"https://v26-web.douyinvod.com/{aweme_id}.mp4"],
                            }
                        },
                    }
                ],
            }

        class _FakeTab:
            def __init__(self) -> None:
                self.broken = False
                self.has_packets = False
                self.has_inflight_request = False
                self.scroll_calls = 0
                self._wait_calls = 0
                self._next_batches = [
                    [CapturedPacket(url="https://www.douyin.com/aweme/v1/web/aweme/post/", status=200, body=_make_page_body("1001", 1))],
                    [],  # 滚动后首个 wait_step 暂未回包，用于验证 last_packet_time 已刷新不会误判 stall
                    [CapturedPacket(url="https://www.douyin.com/aweme/v1/web/aweme/post/", status=200, body=_make_page_body("1002", 0))],
                ]

            async def wait_packets(self, timeout: float) -> list[CapturedPacket]:
                idx = self._wait_calls
                self._wait_calls += 1
                if idx < len(self._next_batches):
                    return self._next_batches[idx]
                return []

            async def scroll_human_step(self) -> tuple[int, int]:
                self.scroll_calls += 1
                return (self.scroll_calls * 500, self.scroll_calls * 1000)

        fake_clock = [100.0]
        bp_calls = 0

        async def _fake_backpressure() -> None:
            nonlocal bp_calls
            bp_calls += 1
            # 模拟背压暂停 60s（远超默认 stall_timeout=28s）
            fake_clock[0] += 60.0

        async def _fast_sleep(_sec: float) -> None:
            fake_clock[0] += 1.0

        tab = _FakeTab()
        received_ids: list[str] = []
        with (
            mock.patch.object(dy_listener.time, "monotonic", side_effect=lambda: fake_clock[0]),
            mock.patch.object(dy_listener.asyncio, "sleep", side_effect=_fast_sleep),
        ):
            async for fresh, _page in dy_listener.run_listening_loop(
                tab,
                owner="TestBP",
                before_next_page=_fake_backpressure,
            ):
                received_ids.extend(w.aweme_id for w in fresh)

        self.assertEqual(received_ids, ["1001", "1002"])
        # 仅在有下一页时触发 1 次背压；尾页 has_more=0 直接结束不触发
        self.assertEqual(bp_calls, 1)
        self.assertGreaterEqual(tab.scroll_calls, 1)

    async def test_douyin_listening_loop_does_not_early_stop_on_8s_same_height_when_has_more(self) -> None:
        from unittest import mock
        from plugins.douyin import tab_listener as dy_listener
        from plugins.douyin.tab_controller import CapturedPacket

        def _make_body(aweme_id: str, has_more: int) -> dict:
            return {
                "status_code": 0,
                "has_more": has_more,
                "max_cursor": int(aweme_id),
                "aweme_list": [
                    {
                        "aweme_id": aweme_id,
                        "desc": f"w-{aweme_id}",
                        "create_time": 1700000000,
                        "aweme_type": 0,
                        "author": {"uid": "100", "sec_uid": "MS4wLjABAAAA_t", "nickname": "T"},
                        "video": {"play_addr": {"uri": f"v_{aweme_id}", "url_list": [f"https://v26-web.douyinvod.com/{aweme_id}.mp4"]}},
                    }
                ],
            }

        # 场景 1：has_more=1 且未触底时，连续 6 次（12s）高度未变绝不能早停，必须等到后续包
        class _UnbottomedTab:
            def __init__(self) -> None:
                self.broken = False
                self.has_packets = False
                self.has_inflight_request = False
                self.last_scroll_at_bottom = False
                self.scroll_calls = 0
                self.retry_calls = 0
                self._wait_calls = 0

            async def wait_packets(self, _timeout: float) -> list[CapturedPacket]:
                self._wait_calls += 1
                if self._wait_calls == 1:
                    return [CapturedPacket(url="post", status=200, body=_make_body("2001", 1))]
                if self._wait_calls == 8:
                    return [CapturedPacket(url="post", status=200, body=_make_body("2002", 0))]
                return []

            async def scroll_human_step(self) -> tuple[int, int]:
                self.scroll_calls += 1
                self.last_scroll_at_bottom = False
                return (self.scroll_calls * 600, 5000)

            async def scroll_to_bottom_retry(self) -> tuple[int, int]:
                self.retry_calls += 1
                return (4900, 5000)

        clock1 = [0.0]

        async def _tick_sleep(_sec: float) -> None:
            clock1[0] += 0.5

        def _fake_wait_clock(tab_obj, clock_ref):
            orig = tab_obj.wait_packets

            async def _wrapped(timeout: float):
                res = await orig(timeout)
                if not res:
                    clock_ref[0] += 2.0
                return res

            tab_obj.wait_packets = _wrapped

        tab1 = _UnbottomedTab()
        _fake_wait_clock(tab1, clock1)
        ids1: list[str] = []
        with (
            mock.patch.object(dy_listener.time, "monotonic", side_effect=lambda: clock1[0]),
            mock.patch.object(dy_listener.asyncio, "sleep", side_effect=_tick_sleep),
        ):
            async for fresh, _page in dy_listener.run_listening_loop(tab1, owner="TestNoEarlyStop"):
                ids1.extend(w.aweme_id for w in fresh)
        self.assertEqual(ids1, ["2001", "2002"])
        self.assertEqual(tab1.retry_calls, 0)

        # 场景 2：has_more=1 且已触底时，超过 8s 仍触发触底重试并在第 20s 接到下一页后继续完成
        class _BottomRetryTab:
            def __init__(self) -> None:
                self.broken = False
                self.has_packets = False
                self.has_inflight_request = False
                self.last_scroll_at_bottom = True
                self.retry_calls = 0
                self._wait_calls = 0

            async def wait_packets(self, _timeout: float) -> list[CapturedPacket]:
                self._wait_calls += 1
                if self._wait_calls == 1:
                    return [CapturedPacket(url="post", status=200, body=_make_body("3001", 1))]
                if self._wait_calls == 10:
                    return [CapturedPacket(url="post", status=200, body=_make_body("3002", 0))]
                return []

            async def scroll_human_step(self) -> tuple[int, int]:
                self.last_scroll_at_bottom = True
                return (4200, 5000)

            async def scroll_to_bottom_retry(self) -> tuple[int, int]:
                self.retry_calls += 1
                self.last_scroll_at_bottom = True
                return (4200, 5000)

        clock2 = [0.0]
        tab2 = _BottomRetryTab()
        _fake_wait_clock(tab2, clock2)
        ids2: list[str] = []
        with (
            mock.patch.object(dy_listener.time, "monotonic", side_effect=lambda: clock2[0]),
            mock.patch.object(dy_listener.asyncio, "sleep", side_effect=lambda _s: None),
        ):
            async for fresh, _page in dy_listener.run_listening_loop(tab2, owner="TestBottomRetry"):
                ids2.extend(w.aweme_id for w in fresh)
        self.assertEqual(ids2, ["3001", "3002"])
        self.assertGreaterEqual(tab2.retry_calls, 1)

    async def test_scroll_human_step_tracks_at_bottom_with_instant_scroll(self) -> None:
        cdp = _DummyCDP()
        captured_evals: list[dict] = []

        async def _fake_send(_method: str, params=None, **_kw):
            captured_evals.append(dict(params or {}))
            return {"result": {"value": {"top": 4200, "height": 5000, "atBottom": True, "scrolled": 850}}}

        cdp.send = _fake_send  # type: ignore[attr-defined]
        tab = dy_tab.DouyinTab(cdp, dy_tab._TabHandle(target_id="ts1", session_id="ss1"))
        pos = await tab.scroll_human_step()
        self.assertEqual(pos, (4200, 5000))
        self.assertTrue(tab.last_scroll_at_bottom)
        self.assertEqual(tab.last_scroll_delta, 850)
        self.assertTrue(captured_evals[0]["awaitPromise"])
        self.assertIn("behavior: 'instant'", captured_evals[0]["expression"])
        self.assertNotIn("behavior: 'smooth'", captured_evals[0]["expression"])
        await tab.cleanup()

    async def test_scoped_recycle_bin_does_not_block_creator_backfill_while_blacklist_blocks(self) -> None:
        from unittest import mock
        from core.db import MediaDatabase, SourceCapabilities

        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "douyin.db")
            lib_root = os.path.join(td, "lib")
            os.makedirs(lib_root, exist_ok=True)
            dy_lib.Library.load(lib_root, force=True)
            caps = SourceCapabilities(
                work_noun="作品",
                supports_sidecar_audio=True,
                match_favorites_by_folder=True,
                favorites_subdir_name="收藏夹",
                unfavorite_cascades_favorite_folders=True,
            )
            db = MediaDatabase(db_path, library_root=lib_root, capabilities=caps)
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "douyin",
                            "work_id": "7400000000000001001",
                            "creator_handle": "favorites_1",
                            "creator_display_name": "Fav1",
                            "creator_group_name": "收藏夹",
                            "creator_group_type": "favorites",
                            "folder_rel_path": "收藏夹/Fav1",
                            "media_files": [{"media_index": 0, "rel_path": "收藏夹/Fav1/1001-0.mp4", "media_type": "video"}],
                        },
                        {
                            "source": "douyin",
                            "work_id": "7400000000000001002",
                            "creator_handle": "favorites_1",
                            "creator_display_name": "Fav1",
                            "creator_group_name": "收藏夹",
                            "creator_group_type": "favorites",
                            "folder_rel_path": "收藏夹/Fav1",
                            "media_files": [{"media_index": 0, "rel_path": "收藏夹/Fav1/1002-0.jpg", "media_type": "image"}],
                        },
                        {
                            "source": "douyin",
                            "work_id": "7400000000000001003",
                            "creator_handle": "sec_creator",
                            "creator_display_name": "Creator",
                            "folder_rel_path": "Creator(sec_creator)",
                            "media_files": [{"media_index": 0, "rel_path": "Creator(sec_creator)/1003-0.jpg", "media_type": "image"}],
                        },
                        {
                            "source": "douyin",
                            "work_id": "7400000000000001004",
                            "creator_handle": "favorites_1",
                            "creator_display_name": "Fav1",
                            "creator_group_name": "收藏夹",
                            "creator_group_type": "favorites",
                            "folder_rel_path": "收藏夹/Fav1",
                            "media_files": [{"media_index": 0, "rel_path": "收藏夹/Fav1/1004-0.jpg", "media_type": "image"}],
                        },
                    ]
                )
                id_map = {
                    str(r["work_id"]): int(r["id"])
                    for r in db._get_conn().execute("SELECT id, work_id FROM works").fetchall()
                }
                # 1001 在收藏夹普通软删、1002 在收藏夹取消收藏、1003 在创作者目录自身软删、1004 拉黑
                db.move_works_to_trash([id_map["7400000000000001001"]], action_type="delete")
                db.move_works_to_trash([id_map["7400000000000001002"]], action_type="unfavorite")
                db.move_works_to_trash([id_map["7400000000000001003"]], action_type="delete")
                db.move_works_to_trash([id_map["7400000000000001004"]], action_type="blacklist")
            finally:
                db.close_all()

            page = dy_parser.parse_aweme_list_response(_load_fixture("collects_video_list.json"), video_quality="orig")

            class _ScopedSpider(_DummySpider):
                def __init__(self) -> None:
                    super().__init__()
                    self.blacklisted_ids = None  # type: ignore[assignment]
                    self.blacklist_db_path = db_path

            with mock.patch.object(dy_config, "DB_PATH", db_path):
                # 创作者目录补齐：1001 & 1002（仅收藏夹软删/取消收藏）放行；1003（自身软删）和 1004（全局拉黑）拦截
                sp_creator = _ScopedSpider()
                res_c = await dy_pipe.process_works_batch(
                    sp_creator,
                    page.works,
                    creator_handle="sec_creator",
                    creator_display_name="Creator",
                    subpath=os.path.join(lib_root, "Creator(sec_creator)"),
                    folder_rel_path="Creator(sec_creator)",
                    library_root=lib_root,
                    emit_fn=lambda _t, _d: None,
                )
                queued_c = {r.meta.get("work_id") for r in sp_creator.requests}
                self.assertEqual(res_c["processed"], 2)
                self.assertEqual(queued_c, {"7400000000000001001", "7400000000000001002"})

                # 收藏夹采集：1001 / 1002（收藏夹侧软删/取消收藏）和 1004（全局拉黑）全部拦截
                sp_fav = _ScopedSpider()
                res_f = await dy_pipe.process_works_batch(
                    sp_fav,
                    page.works,
                    creator_handle="favorites_2",
                    creator_display_name="Fav2",
                    subpath=os.path.join(lib_root, "收藏夹", "Fav2"),
                    folder_rel_path="收藏夹/Fav2",
                    library_root=lib_root,
                    emit_fn=lambda _t, _d: None,
                    creator_group_name="收藏夹",
                    creator_group_type="favorites",
                    creator_favcat_name="Fav2",
                )
                queued_f = {r.meta.get("work_id") for r in sp_fav.requests}
                self.assertEqual(res_f["processed"], 1)
                self.assertEqual(queued_f, {"7400000000000001003"})

    async def test_allow_quality_downgrade_disabled_behavior(self) -> None:
        # 1. config.reload 正确读取 allow_quality_downgrade=False
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "default_config.json"), "w", encoding="utf-8") as f:
                json.dump({"crawler": {"video_quality": "orig", "allow_quality_downgrade": True}}, f)
            with open(os.path.join(td, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"crawler": {"allow_quality_downgrade": False}}, f)
            try:
                dy_config.reload(td)
                self.assertFalse(dy_config.allow_quality_downgrade)
            finally:
                dy_config.reload()

        # 2. orig 模式禁用画质降级：仅保留原画 302 端点，不含 bit_rate/play_addr 回退链
        raw_v = _load_fixture("collects_video_list.json")["aweme_list"][0]["video"]
        strict_orig = dy_stream.select_video_stream(raw_v, "orig", allow_downgrade=False)
        assert strict_orig is not None
        self.assertEqual(
            strict_orig["urls"],
            ["https://aweme.snssdk.com/aweme/v1/play/?video_id=v0200fg10000mock1001&ratio=default&line=0"],
        )

        # 3. orig 禁降级下载流程：line=0 失败仍切同画质 line=1；line=1 再失败直接报错不回退 4K 压缩流
        class _DummySpider:
            name = "TestStrictOrig"

            def __init__(self) -> None:
                self.requests: list[Any] = []
                self.front_flags: list[bool] = []
                self.stats: dict[str, int] = {"failed": 0}
                self._pending_works: dict[Any, Any] = {}

            def enqueue_request(self, req: Any, *, front: bool = False) -> None:
                self.requests.append(req)
                self.front_flags.append(front)

            async def resolve_original_play(self, *_a: Any, **_kw: Any) -> None:
                pass

            async def save_media(self, *_a: Any, **_kw: Any) -> None:
                pass

            async def on_download_error(self, *_a: Any, **_kw: Any) -> None:
                pass

        spider = _DummySpider()
        meta0 = {
            "url": strict_orig["urls"][0],
            "orig_play_url": strict_orig["urls"][0],
            "fallback_urls": list(strict_orig["urls"][1:]),
            "save_path": "dummy.mp4",
            "filename": "7400000000000001001-0.mp4",
            "work_id": "7400000000000001001",
            "is_audio": False,
        }
        req0 = SimpleNamespace(request=SimpleNamespace(url=strict_orig["urls"][0]), meta=meta0)
        resp0 = SimpleNamespace(meta=meta0, response=SimpleNamespace(status_code=403, url=strict_orig["urls"][0], headers={}))
        await dy_pipe.resolve_original_play_response(spider, req0, resp0)
        self.assertEqual(len(spider.requests), 1)
        self.assertIn("line=1", str(spider.requests[0].request.url))

        line1_req = spider.requests[0]
        resp1 = SimpleNamespace(
            meta=line1_req.meta,
            response=SimpleNamespace(status_code=403, url=str(line1_req.request.url), headers={}),
        )
        await dy_pipe.resolve_original_play_response(spider, line1_req, resp1)
        # line=1 失败后不入队任何压缩流备用节点，直接记 failed
        self.assertEqual(len(spider.requests), 1)
        self.assertEqual(spider.stats["failed"], 1)

        # 4. 指定档位禁降级：缺少 1080p 且仅有 720p/540p 时不降级返回 None；仅有更高档位时选最接近高档位
        post_strict_1080 = dy_parser.parse_aweme_list_response(
            _load_fixture("aweme_post.json"),
            video_quality="1080p",
            allow_quality_downgrade=False,
        )
        # aweme_post.json 第 1 条有 1080p（保留），第 2 条最高仅 720p（禁止降级被过滤）
        self.assertEqual(len(post_strict_1080.works), 1)
        self.assertIn("mock_3001_1080p/", post_strict_1080.works[0].media_items[0].urls[0])

        only_high_video = {
            "width": 2160,
            "height": 3840,
            "duration": 10000,
            "bit_rate": [
                {
                    "format": "mp4",
                    "FPS": 60,
                    "bit_rate": 8000000,
                    "is_h265": 1,
                    "play_addr": {"width": 2160, "height": 3840, "url_list": ["https://v26-web.douyinvod.com/mock_4k/"]},
                },
                {
                    "format": "mp4",
                    "FPS": 30,
                    "bit_rate": 1500000,
                    "is_h265": 0,
                    "play_addr": {"width": 720, "height": 1280, "url_list": ["https://v26-web.douyinvod.com/mock_720/"]},
                },
            ],
        }
        # 允许降级时目标 1080p 选 720p；禁止降级时目标 1080p 选最接近的更高档位 4K
        self.assertIn("mock_720", dy_stream.select_video_stream(only_high_video, "1080p", allow_downgrade=True)["urls"][0])
        self.assertIn("mock_4k", dy_stream.select_video_stream(only_high_video, "1080p", allow_downgrade=False)["urls"][0])

    async def test_douyin_tab_scroll_uses_inner_container_probe(self) -> None:
        cdp = _DummyCDP()
        sent_calls: list[tuple[str, dict]] = []

        async def _fake_send(method: str, params=None, **_kw):
            sent_calls.append((method, dict(params or {})))
            if method == "Runtime.evaluate":
                return {
                    "result": {
                        "value": {
                            "top": 900,
                            "height": 2800,
                            "atBottom": False,
                            "scrolled": 900,
                            "scrollable": True,
                            "container": "div.route-scroll-container",
                            "wheelX": 600,
                            "wheelY": 580,
                        }
                    }
                }
            return {}

        cdp.send = _fake_send  # type: ignore[attr-defined]
        tab = dy_tab.DouyinTab(cdp, dy_tab._TabHandle(target_id="ti1", session_id="si1"))
        pos = await tab.scroll_human_step()
        self.assertEqual(pos, (900, 2800))
        self.assertEqual(tab.last_scroll_container, "div.route-scroll-container")
        self.assertTrue(tab.last_scroll_scrollable)
        self.assertEqual(tab.last_scroll_delta, 900)
        self.assertFalse(tab.last_scroll_used_wheel)
        expr = sent_calls[0][1]["expression"]
        self.assertIn(".route-scroll-container", expr)
        self.assertIn("#douyin-right-container", expr)
        self.assertIn("overflowY", expr)
        self.assertIn("#douyin-navigation", expr)
        self.assertFalse(any(m == "Input.dispatchMouseEvent" for m, _ in sent_calls))
        await tab.cleanup()

    async def test_douyin_tab_scroll_zero_delta_triggers_mouse_wheel_fallback(self) -> None:
        cdp = _DummyCDP()
        sent_calls: list[tuple[str, dict]] = []
        eval_idx = 0

        async def _fake_send(method: str, params=None, **_kw):
            nonlocal eval_idx
            sent_calls.append((method, dict(params or {})))
            if method == "Runtime.evaluate":
                eval_idx += 1
                if eval_idx == 1:
                    return {
                        "result": {
                            "value": {
                                "scrolled": 0,
                                "scrollable": False,
                                "atBottom": False,
                                "top": 0,
                                "height": 1154,
                                "container": "window",
                                "wheelX": 600,
                                "wheelY": 580,
                            }
                        }
                    }
                return {
                    "result": {
                        "value": {
                            "top": 600,
                            "height": 1828,
                            "scrollable": True,
                            "atBottom": False,
                            "container": "div.route-scroll-container",
                            "wheelX": 600,
                            "wheelY": 580,
                        }
                    }
                }
            return {}

        cdp.send = _fake_send  # type: ignore[attr-defined]
        tab = dy_tab.DouyinTab(cdp, dy_tab._TabHandle(target_id="tw1", session_id="sw1"))
        pos = await tab.scroll_human_step()
        self.assertEqual(pos, (600, 1828))
        self.assertTrue(tab.last_scroll_used_wheel)
        wheel_calls = [p for m, p in sent_calls if m == "Input.dispatchMouseEvent"]
        self.assertEqual(len(wheel_calls), 1)
        self.assertEqual(wheel_calls[0]["type"], "mouseWheel")
        self.assertEqual(wheel_calls[0]["x"], 600)
        self.assertEqual(wheel_calls[0]["y"], 580)
        self.assertGreater(wheel_calls[0]["deltaY"], 0)
        await tab.cleanup()

    async def test_douyin_listener_stall_activates_tab_and_recovers_on_page2(self) -> None:
        from unittest import mock
        from plugins.douyin import tab_listener as dy_listener
        from plugins.douyin.tab_controller import CapturedPacket

        def _make_body(aweme_id: str, has_more: int) -> dict:
            return {
                "status_code": 0,
                "has_more": has_more,
                "max_cursor": int(aweme_id),
                "aweme_list": [
                    {
                        "aweme_id": aweme_id,
                        "desc": f"stall-{aweme_id}",
                        "create_time": 1700000000,
                        "aweme_type": 0,
                        "author": {"uid": "100", "sec_uid": "MS4wLjABAAAA_s", "nickname": "S"},
                        "video": {
                            "play_addr": {
                                "uri": f"v_{aweme_id}",
                                "url_list": [f"https://v26-web.douyinvod.com/{aweme_id}.mp4"],
                            }
                        },
                    }
                ],
            }

        class _StallTab:
            def __init__(self) -> None:
                self.broken = False
                self.has_packets = False
                self.has_inflight_request = False
                self.last_scroll_delta = 0
                self.last_scroll_scrollable = False
                self.last_scroll_at_bottom = False
                self.last_scroll_container = "window"
                self.front_calls = 0
                self.retry_calls = 0
                self._wait_calls = 0

            async def wait_packets(self, _timeout: float) -> list[CapturedPacket]:
                self._wait_calls += 1
                if self._wait_calls == 1:
                    return [CapturedPacket(url="post", status=200, body=_make_body("4001", 1))]
                if self._wait_calls == 5:
                    return [CapturedPacket(url="post", status=200, body=_make_body("4002", 0))]
                return []

            async def scroll_human_step(self) -> tuple[int, int]:
                self.last_scroll_delta = 0
                self.last_scroll_scrollable = False
                self.last_scroll_at_bottom = False
                return (0, 1154)

            async def scroll_to_bottom_retry(self) -> tuple[int, int]:
                self.retry_calls += 1
                self.last_scroll_delta = 0
                self.last_scroll_scrollable = False
                self.last_scroll_at_bottom = False
                return (0, 1154)

            async def bring_to_front(self) -> bool:
                self.front_calls += 1
                return True

        async def _run_case(activate_flag: bool) -> tuple[list[str], _StallTab]:
            clock = [0.0]
            tab = _StallTab()
            orig_wait = tab.wait_packets

            async def _wrapped(timeout: float):
                res = await orig_wait(timeout)
                if not res:
                    clock[0] += 2.0
                return res

            tab.wait_packets = _wrapped
            ids: list[str] = []
            with (
                mock.patch.object(dy_listener.config, "activate_tab_on_stall", activate_flag, create=True),
                mock.patch.object(dy_listener.time, "monotonic", side_effect=lambda: clock[0]),
                mock.patch.object(dy_listener.asyncio, "sleep", side_effect=lambda _s: None),
            ):
                async for fresh, _page in dy_listener.run_listening_loop(tab, owner="TestStallActivate"):
                    ids.extend(w.aweme_id for w in fresh)
            return ids, tab

        ids_on, tab_on = await _run_case(True)
        self.assertEqual(ids_on, ["4001", "4002"])
        self.assertEqual(tab_on.front_calls, 1)
        self.assertGreaterEqual(tab_on.retry_calls, 1)

        ids_off, tab_off = await _run_case(False)
        self.assertEqual(ids_off, ["4001", "4002"])
        self.assertEqual(tab_off.front_calls, 0)
        self.assertGreaterEqual(tab_off.retry_calls, 1)


class TestChromeLazyTabAndActiveUncollect(unittest.IsolatedAsyncioTestCase):
    async def test_douyin_chrome_lazy_tab_creation_and_broken_release(self) -> None:
        from unittest import mock
        from plugins.douyin import chrome as dy_chrome_mod, config as dy_cfg

        class _FakeCDP:
            def __init__(self) -> None:
                self.ws_url = "ws://127.0.0.1:9222/devtools/browser/fake-douyin"
                self.is_closed = False
                self.calls: list[tuple[str, dict, str | None]] = []
                self._seq = 0

            def register_session(self, sid, handler) -> None:
                pass

            def unregister_session(self, sid) -> None:
                pass

            async def send(self, method: str, params=None, *, session_id=None, timeout=30.0):
                self.calls.append((method, dict(params or {}), session_id))
                if method == "Target.createTarget":
                    self._seq += 1
                    return {"targetId": f"t{self._seq}"}
                if method == "Target.attachToTarget":
                    return {"sessionId": f"s_{params['targetId']}"}
                if method == "Runtime.evaluate":
                    return {"result": {"value": 1}}
                return {}

            async def aclose(self) -> None:
                self.is_closed = True

        fake_cdp = _FakeCDP()
        mgr = dy_chrome_mod._DouyinChrome()
        with (
            mock.patch.object(dy_cfg, "chrome_max_tabs", 2),
            mock.patch.object(dy_cfg, "tab_switch_delay", 0.0),
            mock.patch.object(dy_cfg, "chrome_profile", ""),
            mock.patch.object(dy_chrome_mod.CDPClient, "connect", new=mock.AsyncMock(return_value=fake_cdp)),
        ):
            await mgr.connect()
            created = [c for c in fake_cdp.calls if c[0] == "Target.createTarget"]
            self.assertEqual(len(created), 0, "connect() 不应预创建 about:blank 标签页")

            tab1 = await mgr.get_tab()
            created = [c for c in fake_cdp.calls if c[0] == "Target.createTarget"]
            self.assertEqual(len(created), 1, "首次 get_tab() 仅应按需创建 1 个标签页")

            await mgr.release_tab(tab1)
            tab1_again = await mgr.get_tab()
            created = [c for c in fake_cdp.calls if c[0] == "Target.createTarget"]
            self.assertEqual(len(created), 1, "复用空闲标签页不应创建新标签页")
            self.assertEqual(tab1_again.handle.target_id, tab1.handle.target_id)

            tab1_again.broken = True
            await mgr.release_tab(tab1_again)
            closed = [c for c in fake_cdp.calls if c[0] == "Target.closeTarget"]
            created = [c for c in fake_cdp.calls if c[0] == "Target.createTarget"]
            self.assertEqual(len(closed), 1)
            self.assertEqual(len(created), 1, "broken 释放不应立即预补 about:blank 标签页")
            await mgr.close_all()

    async def test_twitter_chrome_lazy_tab_creation_and_broken_release(self) -> None:
        from unittest import mock
        import importlib
        import sys

        tw_dir = os.path.join(PROJECT_ROOT, "plugins", "twitter")
        if tw_dir not in sys.path:
            sys.path.insert(0, tw_dir)
        tw_chrome_mod = importlib.import_module("plugins.twitter.chrome")

        class _FakeCDP:
            def __init__(self) -> None:
                self.ws_url = "ws://127.0.0.1:9222/devtools/browser/fake-twitter"
                self.is_closed = False
                self.calls: list[tuple[str, dict, str | None]] = []
                self._seq = 0

            def register_session(self, sid, handler) -> None:
                pass

            def unregister_session(self, sid) -> None:
                pass

            async def send(self, method: str, params=None, *, session_id=None, timeout=30.0):
                self.calls.append((method, dict(params or {}), session_id))
                if method == "Target.createTarget":
                    self._seq += 1
                    return {"targetId": f"tw{self._seq}"}
                if method == "Target.attachToTarget":
                    return {"sessionId": f"s_{params['targetId']}"}
                if method == "Runtime.evaluate":
                    return {"result": {"value": 1}}
                return {}

            async def aclose(self) -> None:
                self.is_closed = True

        fake_cdp = _FakeCDP()
        mgr = tw_chrome_mod._Chrome()
        with (
            mock.patch.object(tw_chrome_mod.config, "chrome_max_tabs", 2),
            mock.patch.object(tw_chrome_mod.config, "tab_switch_delay", 0.0),
            mock.patch.object(tw_chrome_mod.config, "chrome_profile", ""),
            mock.patch.object(tw_chrome_mod.CDPClient, "connect", new=mock.AsyncMock(return_value=fake_cdp)),
        ):
            await mgr.connect()
            created = [c for c in fake_cdp.calls if c[0] == "Target.createTarget"]
            self.assertEqual(len(created), 0, "Twitter connect() 不应预创建 about:blank 标签页")

            xtab = await mgr.get_tab()
            created = [c for c in fake_cdp.calls if c[0] == "Target.createTarget"]
            self.assertEqual(len(created), 1)

            xtab._broken = True
            await xtab.close()
            navs = [c for c in fake_cdp.calls if c[0] == "Page.navigate" and c[1].get("url") == "about:blank"]
            closed = [c for c in fake_cdp.calls if c[0] == "Target.closeTarget"]
            created = [c for c in fake_cdp.calls if c[0] == "Target.createTarget"]
            self.assertEqual(len(navs), 0, "关闭受损标签页前不应冗余跳转 about:blank")
            self.assertEqual(len(closed), 1)
            self.assertEqual(len(created), 1, "Twitter broken 释放不应立即预补 about:blank 标签页")
            await mgr.close_all()

    async def test_douyin_uncollect_via_active_cdp_reuses_managed_session(self) -> None:
        from unittest import mock
        from plugins.douyin import chrome as dy_chrome_mod
        from plugins.douyin.cdp_client import _TabHandle

        class _FakeCDP:
            def __init__(self) -> None:
                self.is_closed = False
                self.calls: list[tuple[str, dict, str | None]] = []

            async def send(self, method: str, params=None, *, session_id=None, timeout=30.0):
                self.calls.append((method, dict(params or {}), session_id))
                if method == "Runtime.evaluate":
                    expr = str((params or {}).get("expression") or "")
                    if "location.hostname" in expr:
                        return {"result": {"value": True}}
                    return {
                        "result": {
                            "value": {
                                "status": 200,
                                "text": json.dumps({"status_code": 0, "status_msg": "ok"}),
                                "error": "",
                            }
                        }
                    }
                return {}

            async def aclose(self) -> None:
                self.is_closed = True

        mgr = dy_chrome_mod._DouyinChrome()
        mgr._ensure_loop_primitives()
        fake_cdp = _FakeCDP()
        mgr._cdp = fake_cdp
        mgr._managed_tabs = [_TabHandle("t_active", "s_active")]

        with mock.patch.object(dy_chrome_mod.CDPClient, "connect", side_effect=AssertionError("不应重新建连 CDP")):
            ok, sc, msg = await mgr.uncollect_via_active_cdp("7300001001", aweme_type=0, uid="99")

        self.assertTrue(ok)
        self.assertEqual(sc, 0)
        self.assertEqual(msg, "")
        self.assertFalse(any(c[0] == "Target.createTarget" for c in fake_cdp.calls))


if __name__ == "__main__":
    unittest.main()
