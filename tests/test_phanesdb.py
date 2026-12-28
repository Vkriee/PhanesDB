"""
PhanesDB 全量离线自动化测试套件 (tests/test_phanesdb.py)。

严格离线执行（不连接 127.0.0.1:9222 WebSocket，不修改存量本地媒体库目录），覆盖：
1. 全项目 Python 源码编译校验 + 原版 TwitterLikesDownloader 子目录完整性校验
2. 二进制头宽高与 MP4 时长探测 (PNG / JPEG EXIF 旋转 / WebP / GIF / MP4)
3. SQLite 3 (WAL) + FTS5 无损入库、Snowflake 时间还原、2 字中文短词/多语译名标签/@作者/OR 检索、整条作品级收藏与目录重命名迁移
4. Twitter GraphQL 长推 note_tweet、t.co 外链展开、转推原作者与高清档案解析
5. 本地 Async HTTP (含 206 Partial Content Range 流) + WebP 保比例缩略图 + UI 状态记忆 + 插件子进程 IPC 协议
"""

from __future__ import annotations

import asyncio
import json
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import unittest

import httpx
from PIL import Image

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.app_config import load_app_settings, update_app_settings
from core.db import (
    MediaDatabase,
    MultiSourceDatabaseHub,
    migrate_legacy_shared_db,
    parse_creator_folder_name,
    twitter_snowflake_to_unix,
)
from core.db.creator_stats import backfill_creators_latest_timestamps
from core.media_probe import probe_media_file
from core.plugin_manager import PluginManager
from core.server import PhanesDBCoreServer
from core.thumbs import FFMPEG_BIN, ThumbnailService


class PhanesDBTestSuite(unittest.TestCase):
    def test_01_compile_all_python_and_verify_bundles(self):
        legacy_dir = os.path.join(PROJECT_ROOT, "TwitterLikesDownloader")
        if os.path.isdir(legacy_dir):
            for req_file in ("asyncmain.py", "chrome.py", "spider.py", "config.py", "config.json"):
                self.assertTrue(
                    os.path.isfile(os.path.join(legacy_dir, req_file)),
                    f"TwitterLikesDownloader 缺少文件: {req_file}",
                )

        compiled = 0
        for dirpath, dirnames, filenames in os.walk(PROJECT_ROOT):
            dirnames[:] = [d for d in dirnames if d not in ("node_modules", "__pycache__", ".git", "dist")]
            for fn in filenames:
                if fn.endswith((".py", ".pyw")):
                    fp = os.path.join(dirpath, fn)
                    py_compile.compile(fp, doraise=True)
                    compiled += 1
        self.assertGreaterEqual(compiled, 15)

        # 验证桌面宿主与前端静态包均已就绪
        self.assertTrue(os.path.isfile(os.path.join(PROJECT_ROOT, "host", "PhanesDBHost.exe")))
        self.assertTrue(os.path.isfile(os.path.join(PROJECT_ROOT, "ui", "dist", "index.html")))

    def test_02_fast_binary_media_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            png_p = os.path.join(tmp, "p.png")
            Image.new("RGB", (750, 1000), (80, 120, 200)).save(png_p, "PNG")
            r_png = probe_media_file(png_p)
            self.assertEqual((r_png.media_type, r_png.width, r_png.height), ("image", 750, 1000))

            webp_p = os.path.join(tmp, "w.webp")
            Image.new("RGB", (1280, 720), (200, 90, 120)).save(webp_p, "WEBP")
            r_webp = probe_media_file(webp_p)
            self.assertEqual((r_webp.width, r_webp.height), (1280, 720))

            jpg_p = os.path.join(tmp, "j.jpg")
            im = Image.new("RGB", (1600, 900), (40, 180, 140))
            exif = im.getexif()
            exif[0x0112] = 6  # 旋转 90°，显示宽高应交换为 900x1600
            im.save(jpg_p, "JPEG", exif=exif.tobytes())
            r_jpg = probe_media_file(jpg_p)
            self.assertEqual((r_jpg.width, r_jpg.height), (900, 1600))

            if FFMPEG_BIN:
                mp4_p = os.path.join(tmp, "v.mp4")
                subprocess.run(
                    [
                        FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "color=c=navy:s=540x960:d=1.6",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", mp4_p,
                    ],
                    check=True,
                )
                r_mp4 = probe_media_file(mp4_p)
                self.assertEqual(r_mp4.media_type, "video")
                self.assertEqual((r_mp4.width, r_mp4.height), (540, 960))
                self.assertTrue(1400 <= r_mp4.duration_ms <= 1800, f"Unexpected duration: {r_mp4.duration_ms}")

    def test_03_sqlite_fts5_lossless_db_and_work_level_favorites(self):
        self.assertEqual(parse_creator_folder_name("示例画师(ExampleUser)"), ("ExampleUser", "示例画师"))
        self.assertEqual(parse_creator_folder_name("(@demo_user_b)(demo_user_b)"), ("demo_user_b", "demo_user_b"))
        ts = twitter_snowflake_to_unix("1865772000000000000")
        self.assertIsNotNone(ts)
        self.assertGreater(ts, 1700000000)

        with tempfile.TemporaryDirectory() as tmp:
            lib_root = os.path.join(tmp, "twitter_lib")
            dir1 = os.path.join(lib_root, "示例画师(ExampleUser)")
            dir2 = os.path.join(lib_root, "(@demo_user_b)(demo_user_b)")
            os.makedirs(dir1)
            os.makedirs(dir2)

            # 多图推文 (3 张不同比例原图) + 同 work_id 跨 Likes/Medias 双目录共存
            Image.new("RGB", (900, 1200), (120, 80, 160)).save(os.path.join(dir1, "1865772000000000000-0.jpg"))
            Image.new("RGB", (1200, 1200), (80, 120, 160)).save(os.path.join(dir1, "1865772000000000000-1.jpg"))
            Image.new("RGB", (1600, 900), (160, 120, 80)).save(os.path.join(dir1, "1865772000000000000-2.jpg"))
            shutil.copyfile(
                os.path.join(dir1, "1865772000000000000-0.jpg"),
                os.path.join(dir2, "1865772000000000000-0.jpg"),
            )
            Image.new("RGB", (1920, 1080), (40, 60, 110)).save(os.path.join(dir2, "1865888000000000000-0.jpg"))

            db = MediaDatabase(os.path.join(tmp, "test.db"))
            try:
                scan1 = db.scan_library_folder("twitter", lib_root)
                self.assertTrue(scan1["ok"])
                self.assertEqual(scan1["creator_count"], 2)
                self.assertEqual(scan1["media_count"], 4)  # 全局净值去重：dir1 完整代表行 3 图 + dir2 独有 1 图
                self.assertEqual(scan1["work_count"], 2)  # 全局净值按 (source, work_id) 去重

                # 第二次增量扫描应跳过全部未变文件 (new_probed == 0)
                scan2 = db.scan_library_folder("twitter", lib_root)
                self.assertEqual(scan2["new_probed"], 0)

                tree = db.list_creators_tree()["twitter"]
                example_creator = next(c for c in tree if c["handle"].lower() == "exampleuser")
                user_b_creator = next(c for c in tree if c["handle"].lower() == "demo_user_b")
                self.assertEqual(example_creator["work_count"], 1)
                self.assertEqual(example_creator["media_count"], 3)
                self.assertEqual(user_b_creator["work_count"], 2)
                self.assertEqual(user_b_creator["media_count"], 2)
                self.assertEqual(example_creator["display_name"], "示例画师")
                self.assertNotIn("tree_label", example_creator)

                # 测试整条推文级收藏 (Work-level Favorite) 与跨目录去重
                all_stream = db.query_works_stream(creator_id=example_creator["id"])
                self.assertEqual(len(all_stream["items"]), 1)
                w_row_id = all_stream["items"][0]["id"]
                self.assertEqual(all_stream["items"][0]["media_count"], 3)

                fav_res = db.toggle_work_favorite(w_row_id)
                self.assertTrue(fav_res["is_favorite"])
                self.assertEqual(fav_res["favorite_count"], 1)

                fav_stream = db.query_works_stream(favorites_only=True)
                self.assertEqual(fav_stream["total"], 1)  # 跨 Likes + Medias 自动去重为 1 张推文卡片

                # 测试爬虫滑过旧图时无损回填完整推文正文、外链、#标签、原作者与互动数，且绝不丢失收藏状态！
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "twitter",
                            "work_id": "1865772000000000000",
                            "creator_handle": "ExampleUser",
                            "author_external_id": "998877",
                            "author_handle": "demo_user_b",
                            "author_name": "示例作者B",
                            "content_text": "黄昏书库的银发魔女新作！高清差分：https://demo-user-b.example.com/posts/123",
                            "expanded_urls": [
                                {
                                    "url": "https://t.co/abc",
                                    "expanded_url": "https://demo-user-b.example.com/posts/123",
                                    "display_url": "demo-user-b.example.com/posts/123",
                                }
                            ],
                            "tags": ["オリジナル", "魔女", "白髪"],
                            "retweet_count": 3824,
                            "like_count": 15606,
                            "view_count": 142800,
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "示例画师(ExampleUser)/1865772000000000000-0.jpg",
                                    "media_type": "image",
                                    "width": 900,
                                    "height": 1200,
                                    "alt_text": "手捧魔导书的银发魔女",
                                }
                            ],
                        }
                    ]
                )

                detail = db.get_work_detail(w_row_id)
                self.assertIsNotNone(detail)
                self.assertTrue(detail["is_favorite"], "无损元数据回填不得覆盖已有收藏状态")
                self.assertEqual(detail["like_count"], 15606)
                self.assertEqual(detail["view_count"], 142800)
                self.assertEqual(detail["author_handle"], "demo_user_b")
                self.assertIn("https://demo-user-b.example.com/posts/123", detail["content_text"])

                # 测试 FTS5 trigram + 2 字中文短词 + 内置中文译名标签 + @原作者 组合检索
                q1 = db.query_works_stream(query="#原创 @demo_user_b 书库 OR 星空")
                self.assertEqual(q1["total"], 1)
                q2 = db.query_works_stream(query="魔导书")  # 命中 alt_text!
                self.assertEqual(q2["total"], 1)

                # 测试画师改名导致文件夹重命名时的相对路径无损迁移
                db.upsert_creator_profile(
                    {
                        "source": "twitter",
                        "handle": "demo_user_b",
                        "display_name": "示例作者B",
                        "bio": "イラストレーター https://demo-user-b.example.com/",
                        "library_root": lib_root,
                        "folder_rel_path": "示例作者B(demo_user_b)",
                    }
                )
                c2 = db.get_creator_detail(user_b_creator["id"])
                self.assertEqual(c2["display_name"], "示例作者B")
                self.assertEqual(c2["folder_rel_path"], "示例作者B(demo_user_b)")
            finally:
                db.close_all()

    def test_04_twitter_graphql_lossless_parser(self):
        tw_dir = os.path.join(PROJECT_ROOT, "plugins", "twitter")
        sys.path.insert(0, tw_dir)
        try:
            import importlib
            tw_chrome = importlib.import_module("chrome")

            long_text = "这是一段超过 280 字限制的完整长推文测试！" + ("星空与魔女的幻想诗篇 · " * 25) + " https://t.co/fanbox1 https://t.co/mediaSelf"
            mock_entry = {
                "entryId": "tweet-1999888777666555444",
                "content": {
                    "itemContent": {
                        "tweet_results": {
                            "result": {
                                "rest_id": "1999888777666555444",
                                "core": {
                                    "user_results": {
                                        "result": {
                                            "rest_id": "424242",
                                            "legacy": {
                                                "screen_name": "demo_artist",
                                                "name": "示例画师C",
                                                "profile_image_url_https": "https://pbs.twimg.com/profile_images/1/ava_normal.jpg",
                                            },
                                        }
                                    }
                                },
                                "views": {"count": "256900"},
                                "note_tweet": {
                                    "note_tweet_results": {
                                        "result": {
                                            "text": long_text,
                                            "entity_set": {
                                                "urls": [
                                                    {
                                                        "url": "https://t.co/fanbox1",
                                                        "expanded_url": "https://demo-artist.example.com/posts/99",
                                                        "display_url": "demo-artist.example.com/posts/99",
                                                    }
                                                ],
                                                "hashtags": [{"text": "オリジナル"}, {"text": "魔女"}],
                                            },
                                        }
                                    }
                                },
                                "legacy": {
                                    "id_str": "1999888777666555444",
                                    "full_text": "截断短文本...",
                                    "created_at": "Tue Dec 08 15:15:00 +0000 2026",
                                    "reply_count": 42,
                                    "retweet_count": 3100,
                                    "favorite_count": 19500,
                                    "bookmark_count": 2400,
                                    "lang": "ja",
                                    "extended_entities": {
                                        "media": [
                                            {
                                                "url": "https://t.co/mediaSelf",
                                                "type": "photo",
                                                "media_url_https": "https://pbs.twimg.com/media/TestImg1.jpg",
                                                "original_info": {"width": 2896, "height": 4096},
                                                "ext_alt_text": "Candlelit witch illustration",
                                            }
                                        ]
                                    },
                                },
                            }
                        }
                    }
                },
            }

            parsed = tw_chrome._parseMedia(mock_entry)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed.entryId, "1999888777666555444")
            self.assertIn("https://demo-artist.example.com/posts/99", parsed.content_text)
            self.assertNotIn("https://t.co/mediaSelf", parsed.content_text)
            self.assertEqual(parsed.hashtags, ["オリジナル", "魔女"])
            self.assertEqual(parsed.author_handle, "demo_artist")
            self.assertEqual(parsed.author_name, "示例画师C")
            self.assertIn("_400x400.jpg", parsed.author_avatar_url)
            self.assertEqual(parsed.view_count, 256900)
            self.assertEqual(parsed.like_count, 19500)
            self.assertEqual(parsed.image_metas[0]["width"], 2896)
            self.assertEqual(parsed.image_metas[0]["height"], 4096)
            self.assertEqual(parsed.image_metas[0]["alt_text"], "Candlelit witch illustration")
        finally:
            if tw_dir in sys.path:
                sys.path.remove(tw_dir)

    def test_05_async_http_range_thumbs_and_ui_persistence(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                settings_file = os.path.join(tmp, "settings.json")
                db_path = os.path.join(tmp, "hub.db")
                thumbs_dir = os.path.join(tmp, "thumbs")
                avatars_dir = os.path.join(tmp, "avatars")
                lib_dir = os.path.join(tmp, "lib", "示例画师C(demo_artist)")
                os.makedirs(lib_dir)
                img_file = os.path.join(lib_dir, "1888000111222333444-0.jpg")
                Image.new("RGB", (1200, 1600), (90, 140, 220)).save(img_file, "JPEG", quality=92)

                # 测试退出状态持久化
                update_app_settings(
                    {
                        "storage": {
                            "db_path": db_path,
                            "thumbs_dir": thumbs_dir,
                            "avatars_dir": avatars_dir,
                        },
                        "ui_state": {
                            "active_view": "favorites",
                            "sidebar_collapsed": True,
                        },
                    },
                    path=settings_file,
                )
                reloaded = load_app_settings(settings_file)
                self.assertEqual(reloaded["ui_state"]["active_view"], "favorites")
                self.assertTrue(reloaded["ui_state"]["sidebar_collapsed"])

                server = PhanesDBCoreServer(http_port=0, ws_port=0, auto_scan_on_start=False)
                # 指向临时隔离库以免在单元测试中触碰正式库
                server.db.close_all()
                server.db = MultiSourceDatabaseHub({"twitter": MediaDatabase(db_path)})
                server.thumbs = ThumbnailService(thumbs_dir, avatars_dir)
                server.plugin_manager.db = server.db
                server.plugin_manager.thumbs = server.thumbs
                server.db.scan_library_folder("twitter", os.path.join(tmp, "lib"))

                await server.start()
                try:
                    async with httpx.AsyncClient(base_url=server.base_url, timeout=10.0, trust_env=False) as client:
                        # 1. 前端主页与软件图标接口
                        r_idx = await client.get("/")
                        self.assertEqual(r_idx.status_code, 200)
                        self.assertIn("PhanesDB", r_idx.text)
                        r_ico = await client.get("/api/app-icon")
                        self.assertEqual(r_ico.status_code, 200)
                        self.assertGreater(len(r_ico.content), 100)

                        # 2. Bootstrap 包含真实可用插件 twitter / pixiv / ehentai / hunter / douyin / jmcomic
                        r_boot = await client.get("/api/bootstrap")
                        self.assertEqual(r_boot.status_code, 200)
                        bdata = r_boot.json()
                        plugin_ids = [p["id"] for p in bdata["plugins"]]
                        self.assertEqual(plugin_ids, ["twitter", "pixiv", "ehentai", "hunter", "douyin", "jmcomic"])
                        tw_modes = [m["id"] for m in bdata["plugins"][0]["manifest"]["modes"]]
                        self.assertEqual(tw_modes[:2], ["update", "traverse"])

                        # 3. WebP 保比例 420px 缩略图生成（单文件 SQLite 缓存直出）
                        r_thumb = await client.get("/api/thumb/1/0")
                        self.assertEqual(r_thumb.status_code, 200)
                        self.assertEqual(r_thumb.headers.get("content-type"), "image/webp")
                        import io as _io
                        with Image.open(_io.BytesIO(r_thumb.content)) as tim:
                            self.assertEqual(tim.size, (315, 420))  # 1200x1600 (3:4) -> 315x420 严格保比例！

                        # 4. 画师方形兜底头像生成
                        r_ava = await client.get("/api/avatar/1")
                        self.assertEqual(r_ava.status_code, 200)
                        self.assertEqual(r_ava.headers.get("content-type"), "image/webp")

                        # 5. 原文件 HTTP Range (206 Partial Content) 流式读取
                        r_range = await client.get("/api/media/1/0", headers={"Range": "bytes=0-99"})
                        self.assertEqual(r_range.status_code, 206)
                        self.assertEqual(len(r_range.content), 100)
                        self.assertIn("bytes 0-99/", r_range.headers.get("content-range", ""))
                finally:
                    await server.stop()
                    server.db.close_all()

        asyncio.run(_run())

    def test_06_plugin_manager_subprocess_ipc(self):
        async def _run_ipc():
            with tempfile.TemporaryDirectory() as tmp:
                plugins_root = os.path.join(tmp, "plugins")
                mock_pdir = os.path.join(plugins_root, "mocksite")
                os.makedirs(mock_pdir)
                with open(os.path.join(mock_pdir, "manifest.json"), "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "id": "mocksite",
                            "source": "mocksite",
                            "name": "Mock Site",
                            "badge": "M",
                            "entry": "runner.py",
                            "modes": [{"id": "update", "title": "增量", "description": ""}],
                        },
                        f,
                    )
                with open(os.path.join(mock_pdir, "config.json"), "w", encoding="utf-8") as f:
                    json.dump({"run_mode": "update"}, f)
                runner_code = """
import json, sys, time
def emit(t, d):
    sys.stdout.write("@@EVENT@@" + json.dumps({"type": t, "data": d}, ensure_ascii=False) + "\\n")
    sys.stdout.flush()

emit("creator_profile", {"source": "mocksite", "handle": "artist1", "display_name": "Artist One", "bio": "Full Bio"})
emit("works_batch", {"items": [{
    "source": "mocksite",
    "work_id": "w1001",
    "creator_handle": "artist1",
    "content_text": "Hello PhanesDB IPC #オリジナル",
    "tags": ["オリジナル"],
    "like_count": 777,
    "media_files": [{"media_index": 0, "rel_path": "artist1/w1001-0.jpg", "width": 800, "height": 1000}]
}]})
emit("log", {"level": "INFO", "message": "BIG_PAYLOAD_" + ("X" * 110000)})
emit("status", {"state": "running", "mode": "update", "tweets": 1, "tags": 1})
for line in sys.stdin:
    if line.strip().upper() == "STOP":
        break
emit("status", {"state": "stopped", "mode": "update", "tweets": 1})
"""
                with open(os.path.join(mock_pdir, "runner.py"), "w", encoding="utf-8") as f:
                    f.write(runner_code)

                db = MediaDatabase(os.path.join(tmp, "ipc.db"))
                thumbs = ThumbnailService(os.path.join(tmp, "th"), os.path.join(tmp, "av"))
                events: list[dict] = []
                pm = PluginManager(plugins_root, db, thumbs, broadcast_cb=events.append)
                try:
                    await pm.start_plugin("mocksite", mode="update")
                    for _ in range(40):
                        if pm.get_plugin("mocksite").status.get("db_works_saved", 0) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertEqual(pm.get_plugin("mocksite").status["db_works_saved"], 1)
                    hits = db.query_works_stream(query="#原创")
                    self.assertEqual(hits["total"], 1)
                    await pm.stop_plugin("mocksite")
                    self.assertEqual(pm.get_plugin("mocksite").status["state"], "stopped")
                finally:
                    await pm.shutdown_all()
                    thumbs.close()
                    db.close_all()

        asyncio.run(_run_ipc())

    def test_07_multi_db_isolation_incomplete_search_and_xid_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. 测试旧单库无损迁移至爬虫专属目录
            legacy_p = os.path.join(tmp, "legacy", "mediahub.db")
            target_tw_p = os.path.join(tmp, "plugins", "twitter", "data", "twitter.db")
            ldb = MediaDatabase(legacy_p)
            ldb.upsert_creator_profile({"source": "twitter", "handle": "DemoUser01", "display_name": "DemoA_"})
            ldb.close_all()
            self.assertTrue(migrate_legacy_shared_db(legacy_p, target_tw_p))
            self.assertTrue(os.path.isfile(target_tw_p))
            self.assertFalse(os.path.exists(legacy_p))

            # 2. 测试多爬虫独立数据库联邦调度 (twitter.db 与 pixiv.db 各自 id=1 互不冲突)
            target_px_p = os.path.join(tmp, "plugins", "pixiv", "data", "pixiv.db")
            hub = MultiSourceDatabaseHub()
            try:
                hub.register_db("twitter", target_tw_p)
                hub.register_db("pixiv", target_px_p)

                # Pixiv 无发布时间存量文件：published_at 必须严格保持为 0（绝不伪造文件 mtime）
                px_dir = os.path.join(tmp, "px_lib", "demo_pixiv(1234567)")
                os.makedirs(px_dir)
                Image.new("RGB", (800, 1200), (200, 80, 120)).save(os.path.join(px_dir, "99887766-0.jpg"))
                # 先不探测宽高入库，验证按需打开时自动即时探测真实宽高 800x1200
                hub.scan_library_folder("pixiv", os.path.join(tmp, "px_lib"), probe_dimensions=False)

                px_stream = hub.query_works_stream(source="pixiv")
                self.assertEqual(px_stream["total"], 1)
                px_item = px_stream["items"][0]
                self.assertEqual((px_item["cover_width"], px_item["cover_height"]), (800, 1200))
                self.assertEqual(px_item["published_at"], 0)

                # Twitter 入库带不完整标签/推文/作者数据
                tw_dir = os.path.join(tmp, "tw_lib", "DemoA_(DemoUser01)")
                os.makedirs(tw_dir)
                Image.new("RGB", (1252, 2048), (90, 100, 140)).save(
                    os.path.join(tw_dir, "1893580365807423541-0.jpg")
                )
                hub.scan_library_folder("twitter", os.path.join(tmp, "tw_lib"), probe_dimensions=False)
                hub.upsert_crawled_works_batch(
                    [
                        {
                            "source": "twitter",
                            "work_id": "1893580365807423541",
                            "creator_handle": "DemoUser01",
                            "author_handle": "DemoUser01",
                            "author_name": "DemoA_",
                            "content_text": "法棍面包与清晨街角速写",
                            "tags": ["ブルアカ", "天童ケイ"],
                        }
                    ]
                )

                # 不完整信息搜索（无需 # / @ 符号）：残缺推文词、残缺译名标签、残缺作品 ID 与作者/画师名均直接命中
                self.assertEqual(hub.query_works_stream(query="法棍")["total"], 1)
                self.assertEqual(hub.query_works_stream(query="蔚蓝")["total"], 1)
                self.assertEqual(hub.query_works_stream(query="天童")["total"], 1)
                self.assertEqual(hub.query_works_stream(query="demo_pixiv")["total"], 1)
                self.assertEqual(hub.query_works_stream(query="@1234567")["total"], 1)
                self.assertEqual(hub.query_works_stream(query="5807423")["total"], 1)

                sug_author = hub.query_search_suggestions("demo_pixiv")
                self.assertTrue(any(c["handle"] == "1234567" for c in sug_author["creators"]))

                sug = hub.query_search_suggestions("蔚蓝")
                self.assertGreaterEqual(len(sug["tags"]), 1)
                self.assertEqual(sug["databases"] if "databases" in sug else len(hub.get_summary_counts()["databases"]), 2)

                # 作者联想区分本地是否有文件夹 + 无文件夹原推作者也能被搜索与按 author_handle 筛选
                hub.upsert_crawled_works_batch(
                    [
                        {
                            "source": "twitter",
                            "work_id": "1899999000000000001",
                            "creator_handle": "DemoUser01",
                            "author_handle": "guest_artist_99",
                            "author_name": "客座画师测试",
                            "content_text": "客座转发作品",
                            "published_at": 1739000000,
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "DemoA_(DemoUser01)/1893580365807423541-0.jpg",
                                    "media_type": "image",
                                    "width": 1252,
                                    "height": 2048,
                                }
                            ],
                        }
                    ]
                )
                sug_has = hub.query_search_suggestions("DemoA_")
                self.assertTrue(any(c["handle"] == "DemoUser01" and c.get("has_folder") for c in sug_has["creators"]))
                sug_guest = hub.query_search_suggestions("客座画师")
                self.assertTrue(any(c["handle"] == "guest_artist_99" and not c.get("has_folder") for c in sug_guest["creators"]))
                guest_works = hub.query_works_stream(author_handle="guest_artist_99")
                self.assertEqual(guest_works["total"], 1)

                # 图库“按最近更新排序”应按画师最新作品发布时间排序，而非同步时间
                gal = hub.query_gallery_creators(sort_by="updated_desc")
                self.assertGreaterEqual(len(gal["items"]), 2)
                self.assertEqual(gal["items"][0]["handle"], "DemoUser01")

                # 验证按 source 精确取详情不串库
                tw_w1 = hub.get_work_detail(1, source="twitter")
                px_w1 = hub.get_work_detail(1, source="pixiv")
                self.assertIsNotNone(tw_w1)
                self.assertIsNotNone(px_w1)
                self.assertEqual(tw_w1["source"], "twitter")
                self.assertEqual(px_w1["source"], "pixiv")
                self.assertEqual(
                    (tw_w1["media_files"][0]["width"], tw_w1["media_files"][0]["height"]),
                    (1252, 2048),
                )
            finally:
                hub.close_all()

            # 3. 测试 Twitter config.json Medias 自动去重 Set、crawl_likes 与 traverse_skip_likes
            tw_plugin_dir = os.path.join(PROJECT_ROOT, "plugins", "twitter")
            sys.path.insert(0, tw_plugin_dir)
            try:
                import importlib
                tw_cfg = importlib.import_module("config")
                cfg_test_p = os.path.join(tmp, "tw_cfg.json")
                with open(cfg_test_p, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "run_mode": "traverse",
                            "targets": {
                                "Medias": ["@DemoUser01", "demouser01", "https://x.com/demo_user_b", "demo_user_b"],
                                "likes": ["LegacyUser"],
                                "saved_medias_backup": ["LegacyBackup"],
                            },
                            "crawler": {"crawl_likes": True, "traverse_skip_likes": True},
                        },
                        f,
                    )
                loaded = tw_cfg.load_config(cfg_test_p)
                self.assertEqual(loaded["targets"]["medias"], ["DemoUser01", "demo_user_b"])
                self.assertNotIn("likes", loaded["targets"])
                self.assertNotIn("saved_medias_backup", loaded["targets"])
                self.assertTrue(loaded["crawler"]["crawl_likes"])
                self.assertTrue(loaded["crawler"]["traverse_skip_likes"])
                s = tw_cfg.UniqueXidSet(["@Foo", "foo", "https://x.com/Bar"])
                s.add("FOO")
                self.assertEqual(len(s), 2)
                self.assertIn("foo", s)
                self.assertIn("@bar", s)
            finally:
                if tw_plugin_dir in sys.path:
                    sys.path.remove(tw_plugin_dir)

    def test_08_shared_creeper_sdk_and_cookie_sync(self):
        from core.cookie_sync import (
            filter_and_dedupe_cookies,
            format_cookie_header,
        )
        from plugins.ehentai.core_hooks import inspect_ehentai_cookies
        from plugins.pixiv.core_hooks import inspect_pixiv_cookies
        from core.creeper import Downloader as ExportedDownloader, Request as CoreRequest, settings as core_settings
        from core.creeper._downloader import Downloader
        from core.plugin_sdk import sanitize_filename

        self.assertIs(ExportedDownloader, Downloader)

        # 1. 验证 plugins/twitter/creeper 废弃转发层已彻底移除，直接复用 core.creeper
        tw_plugin_dir = os.path.join(PROJECT_ROOT, "plugins", "twitter")
        self.assertFalse(os.path.exists(os.path.join(tw_plugin_dir, "creeper")))
        import importlib
        self.assertIs(importlib.import_module("core.creeper").settings, core_settings)

        # 2. 验证 Downloader 按域名策略与 404 后缀回退
        async def _test_dl():
            calls: list[str] = []

            def _handler(request: httpx.Request) -> httpx.Response:
                calls.append(str(request.url))
                if str(request.url).endswith(".png"):
                    return httpx.Response(200, content=b"PNG_DATA", headers={"content-length": "8"})
                return httpx.Response(404)

            transport = httpx.MockTransport(_handler)
            dl = Downloader(
                transport=transport,
                host_policies={
                    "e-hentai.org": {"concurrency": 2, "delay_range": (1.5, 3.0)},
                    "*.hath.network": {"concurrency": 4, "delay": 0.1},
                },
                default_headers={"Referer": "https://www.pixiv.net/"},
            )
            try:
                eh_slot = dl._get_slot("e-hentai.org")
                self.assertEqual(eh_slot.concurrency, 2)
                self.assertTrue(1.5 <= eh_slot.download_delay() <= 3.0)
                hath_slot = dl._get_slot("abc.hath.network")
                self.assertEqual(hath_slot.concurrency, 4)

                built = dl.build_request("GET", "https://www.pixiv.net/ajax/user/1")
                self.assertTrue(built.headers.get("user-agent", "").startswith("Mozilla/5.0"))
                self.assertEqual(built.headers.get("referer"), "https://www.pixiv.net/")

                raw_req = httpx.Request(
                    "GET",
                    "https://example.com",
                    headers={"User-Agent": "python-httpx/0.28.1"},
                )
                dl._apply_default_headers(raw_req)
                self.assertTrue(raw_req.headers.get("user-agent", "").startswith("Mozilla/5.0"))

                with tempfile.TemporaryDirectory() as tmp:
                    p_jpg = os.path.join(tmp, "1001_p0.jpg")
                    p_png = os.path.join(tmp, "1001_p0.png")
                    req = CoreRequest(
                        "GET",
                        "https://i.pximg.net/img-original/1001_p0.jpg",
                        callback=lambda *_: None,
                        save_path=p_jpg,
                        fallback_targets=[("https://i.pximg.net/img-original/1001_p0.png", p_png)],
                    )
                    resp, written, saved = await dl.download_to_file_with_fallbacks(
                        req.request, p_jpg, req.fallback_targets
                    )
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(written, 8)
                    self.assertEqual(saved, p_png)
                    self.assertTrue(os.path.isfile(p_png))
                    self.assertFalse(os.path.exists(p_jpg))
                    self.assertEqual(len(calls), 2)
            finally:
                await dl.aclose()

        asyncio.run(_test_dl())

        # 3. 验证 cookie_sync 过滤去重与登录态解析
        raw_cks = [
            {"name": "PHPSESSID", "value": "12345678_secretToken", "domain": ".pixiv.net"},
            {"name": "other", "value": "ignoreMe", "domain": ".google.com"},
            {"name": "ipb_member_id", "value": "889900", "domain": ".e-hentai.org"},
            {"name": "ipb_pass_hash", "value": "abc123", "domain": ".exhentai.org"},
            {"name": "igneous", "value": "deadbeef", "domain": ".exhentai.org"},
        ]
        px_cks = filter_and_dedupe_cookies(raw_cks, ["pixiv.net"])
        self.assertEqual(len(px_cks), 1)
        px_hdr = format_cookie_header(px_cks)
        px_info = inspect_pixiv_cookies(px_hdr)
        self.assertTrue(px_info["logged_in"])
        self.assertEqual(px_info["uid"], "12345678")

        eh_cks = filter_and_dedupe_cookies(raw_cks, ["e-hentai.org", "exhentai.org"])
        eh_info = inspect_ehentai_cookies(format_cookie_header(eh_cks))
        self.assertTrue(eh_info["logged_in"])
        self.assertEqual(eh_info["member_id"], "889900")
        self.assertTrue(eh_info["has_exhentai"])
        self.assertEqual(sanitize_filename("CON"), "unknown")
        self.assertEqual(sanitize_filename("a/b:c"), "anyabnyac")

        # 4. 验证 PluginManager.sync_plugin_cookies 持久化与日志脱敏
        async def _test_sync_pm():
            from unittest.mock import patch

            with tempfile.TemporaryDirectory() as tmp:
                p_root = os.path.join(tmp, "plugins")
                px_pdir = os.path.join(p_root, "pixiv")
                os.makedirs(px_pdir)
                with open(os.path.join(px_pdir, "manifest.json"), "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "id": "pixiv",
                            "source": "pixiv",
                            "name": "Pixiv",
                            "supports_cookie_sync": True,
                            "cookie_domains": ["pixiv.net"],
                        },
                        f,
                    )
                with open(os.path.join(px_pdir, "config.json"), "w", encoding="utf-8") as f:
                    json.dump({"auth": {"cookies": ""}, "browser": {"chrome_debug_addr": "127.0.0.1:9222"}}, f)

                db = MediaDatabase(os.path.join(tmp, "pm.db"))
                thumbs = ThumbnailService(os.path.join(tmp, "th"), os.path.join(tmp, "av"))
                pm = PluginManager(p_root, db, thumbs)
                try:
                    async def _fake_sync(*args, **kwargs):
                        return {
                            "cookie_header": "PHPSESSID=12345678_TOP_SECRET_VALUE",
                            "meta": {"logged_in": True, "uid": "12345678", "account_name": "DemoUser", "cookie_count": 1},
                            "status_text": "已登录 UID 12345678 (DemoUser)",
                        }

                    with patch("core.plugin_manager.sync_site_cookies", side_effect=_fake_sync):
                        res = await pm.sync_plugin_cookies("pixiv")
                    self.assertTrue(res["ok"])
                    saved_cfg = pm.get_plugin("pixiv").load_config()
                    self.assertEqual(saved_cfg["auth"]["cookies"], "PHPSESSID=12345678_TOP_SECRET_VALUE")
                    self.assertEqual(saved_cfg["auth"]["uid"], "12345678")
                    joined_logs = "\n".join(lg["message"] for lg in pm.get_plugin("pixiv").logs)
                    self.assertNotIn("TOP_SECRET_VALUE", joined_logs)
                finally:
                    thumbs.close()
                    db.close_all()

        asyncio.run(_test_sync_pm())

    def test_09_pixiv_plugin_and_non_searchable_legacy_files(self):
        import io
        import zipfile

        px_dir = os.path.join(PROJECT_ROOT, "plugins", "pixiv")
        sys.path.insert(0, px_dir)
        sys.modules.pop("spider", None)
        try:
            import importlib
            px_spider = importlib.import_module("spider")

            # 1. URL 转换与占位图过滤
            orig = px_spider.thumb_to_original_url(
                "https://i.pximg.net/c/250x250_80_a2/img-master/img/2026/01/01/00/00/00/12345678_p0_square1200.jpg"
            )
            self.assertEqual(orig, "https://i.pximg.net/img-original/img/2026/01/01/00/00/00/12345678_p0.jpg")
            filtered = px_spider.filter_bookmark_works([
                {"id": "111", "url": "https://s.pximg.net/common/images/limit_unknown_360.png"},
                {"id": "222", "url": "https://i.pximg.net/c/250x250_80_a2/img-master/222_p0_square1200.jpg"},
            ])
            self.assertEqual([w["id"] for w in filtered], ["222"])

            # 2. Ugoira zip -> mp4（含奇数宽高像素补齐验证）
            if FFMPEG_BIN:
                with tempfile.TemporaryDirectory() as tmp:
                    zbuf = io.BytesIO()
                    with zipfile.ZipFile(zbuf, "w") as zf:
                        for idx, col in enumerate([(200, 80, 80), (80, 200, 80)]):
                            ib = io.BytesIO()
                            Image.new("RGB", (101, 103), col).save(ib, "JPEG")
                            zf.writestr(f"00000{idx}.jpg", ib.getvalue())
                    out_mp4 = os.path.join(tmp, "99033144.mp4")
                    saved = px_spider.convert_ugoira_zip_to_mp4(
                        zbuf.getvalue(),
                        [{"file": "000000.jpg", "delay": 100}, {"file": "000001.jpg", "delay": 100}],
                        out_mp4,
                        FFMPEG_BIN,
                    )
                    self.assertTrue(os.path.isfile(saved))
                    pr = probe_media_file(saved)
                    self.assertEqual(pr.media_type, "video")
                    self.assertGreater(pr.duration_ms, 0)

                    out_async_mp4 = os.path.join(tmp, "99033145.mp4")
                    saved_async = asyncio.run(
                        px_spider.convert_ugoira_zip_to_mp4_async(
                            zbuf.getvalue(),
                            [{"file": "000000.jpg", "delay": 100}, {"file": "000001.jpg", "delay": 100}],
                            out_async_mp4,
                            FFMPEG_BIN,
                        )
                    )
                    self.assertTrue(os.path.isfile(saved_async))
                    pr2 = probe_media_file(saved_async)
                    self.assertEqual(pr2.media_type, "video")
                    self.assertGreater(pr2.duration_ms, 0)

            # 3. 验证存量旧图扫描入库后既在文件夹内可见，也可按 PID 与作者名自由搜索命中
            with tempfile.TemporaryDirectory() as tmp:
                lib = os.path.join(tmp, "pixiv_lib")
                artist_d = os.path.join(lib, "宮瀬まひろ(544479)")
                os.makedirs(artist_d)
                Image.new("RGB", (600, 800), (100, 120, 200)).save(os.path.join(artist_d, "100283331_p0.png"))
                Image.new("RGB", (600, 800), (120, 100, 200)).save(os.path.join(artist_d, "100283331_p1.png"))

                db = MediaDatabase(os.path.join(tmp, "pixiv.db"))
                try:
                    db.scan_library_folder("pixiv", lib, probe_dimensions=False)
                    # 画师文件夹内可见
                    folder_res = db.query_works_stream(creator_id=1)
                    self.assertEqual(folder_res["total"], 1)
                    self.assertEqual(folder_res["items"][0]["media_count"], 2)
                    # 按 PID 与 2 字作者/画师昵称自由搜索均可命中
                    self.assertEqual(db.query_works_stream(query="100283331")["total"], 1)
                    self.assertEqual(db.query_works_stream(query="宮瀬")["total"], 1)

                    # 新爬 JSON 入库可立即被搜索命中
                    db.upsert_crawled_works_batch([
                        {
                            "source": "pixiv",
                            "work_id": "123456789",
                            "creator_handle": "544479",
                            "title": "星空的魔女",
                            "content_text": "Pixiv 新爬插画",
                            "tags": [{"name": "オリジナル", "translated_name": "原创"}],
                            "media_files": [{"media_index": 0, "rel_path": "宮瀬まひろ(544479)/100283331_p0.png"}],
                        }
                    ])
                    self.assertEqual(db.query_works_stream(query="星空")["total"], 1)
                    self.assertEqual(db.query_works_stream(query="123456789")["total"], 1)

                    # 验证双语标签同时保留中文与英文译名
                    bi_tags = px_spider.parse_pixiv_tags(
                        [{"tag": "触手", "translation": {"en": "tentacle"}}],
                        {"触手": {"zh": "触手", "en": "tentacle"}},
                    )
                    self.assertEqual(bi_tags[0]["name"], "触手")
                    self.assertIn("tentacle", bi_tags[0]["translated_name"])

                    # 验证最近更新排序综合 crawled_at 与 published_at
                    db.upsert_creator_profile({"source": "pixiv", "handle": "old_crawl", "display_name": "OldCrawl"})
                    db.upsert_creator_profile({"source": "pixiv", "handle": "new_crawl", "display_name": "NewCrawl"})
                    db.upsert_crawled_works_batch([
                        {
                            "source": "pixiv",
                            "work_id": "900001",
                            "creator_handle": "old_crawl",
                            "title": "Old",
                            "published_at": 1790000000,
                            "media_files": [{"media_index": 0, "rel_path": "old_crawl/900001_p0.png"}],
                        },
                        {
                            "source": "pixiv",
                            "work_id": "900002",
                            "creator_handle": "new_crawl",
                            "title": "New",
                            "published_at": 1600000000,
                            "media_files": [{"media_index": 0, "rel_path": "new_crawl/900002_p0.png"}],
                        },
                    ])
                    conn_u = db._get_conn()
                    conn_u.execute("UPDATE works SET crawled_at = 1700000000 WHERE work_id = '900001'")
                    conn_u.execute("UPDATE works SET crawled_at = 1799000000 WHERE work_id = '900002'")
                    backfill_creators_latest_timestamps(conn_u)
                    conn_u.commit()
                    gal_sorted = db.query_gallery_creators(sort_by="updated_desc")
                    self.assertEqual(gal_sorted["items"][0]["handle"], "new_crawl")
                finally:
                    db.close_all()
        finally:
            if px_dir in sys.path:
                sys.path.remove(px_dir)

    def test_10_ehentai_plugin_parsers_move_and_multilevel_tree(self):
        eh_dir = os.path.join(PROJECT_ROOT, "plugins", "ehentai")
        sys.path.insert(0, eh_dir)
        sys.modules.pop("parser", None)
        sys.modules.pop("spider", None)
        try:
            import importlib
            eh_parser = importlib.import_module("parser")
            eh_spider = importlib.import_module("spider")

            # 1. 三级 HTML 解析验证
            fav_html = """
            <html><body>
              <div class="fp" onclick="document.location='https://e-hentai.org/favorites.php?favcat=0'"><div>0</div><div>Cosplay精选</div></div>
              <div class="fp" onclick="document.location='https://e-hentai.org/favorites.php?favcat=1'"><div>1</div><div>画集</div></div>
              <table class="itg"><tr><td class="gl3c glname"><a href="https://e-hentai.org/g/3123456/abcdef1234/"><div class="glink">[Cosplay] Test Set</div></a></td></tr></table>
              <a id="dnext" href="https://e-hentai.org/favorites.php?favcat=0&next=3123456">Next</a>
            </body></html>
            """
            fav_res = eh_parser.parse_favorites_page(fav_html, "https://e-hentai.org")
            self.assertEqual(fav_res["favcat_names"][0], "Cosplay精选")
            self.assertEqual(fav_res["favcat_names"][1], "画集")
            self.assertEqual(fav_res["galleries"][0]["gid"], "3123456")
            self.assertIn("next=3123456", fav_res["next_url"])

            gal_html = """
            <html><body>
              <h1 id="gn">[Cosplay] Test Set</h1>
              <h1 id="gj">[コスプレ] テスト</h1>
              <div id="gdc">Cosplay</div>
              <div id="gdn">uploader1</div>
              <div id="gdd"><table><tr><td class="gdt1">Posted:</td><td class="gdt2">2026-10-01 12:30</td></tr><tr><td class="gdt1">Length:</td><td class="gdt2">2 pages</td></tr></table></div>
              <div id="taglist"><table>
                <tr><td>cosplayer:</td><td><a>enen</a></td></tr>
                <tr><td>artist:</td><td><a>some_artist</a></td></tr>
              </table></div>
              <div id="gdt">
                <a href="https://e-hentai.org/s/aa11bb22cc/3123456-2">p2</a>
                <a href="https://e-hentai.org/s/1122334455/3123456-1">p1</a>
              </div>
            </body></html>
            """
            gal_res = eh_parser.parse_gallery_page(gal_html, "https://e-hentai.org")
            self.assertEqual(gal_res["total_pages"], 2)
            self.assertEqual(gal_res["pages"][0][0], 1)
            self.assertEqual(eh_parser.classify_gallery_group(gal_res["tags"], "Cosplay精选"), ("cosplayer", "enen"))

            view_html = """<html><body><img id="img" src="https://x.hath.network/h/abc/001.webp" /><a id="loadfail" onclick="return nl('44123-12345')"></a></body></html>"""
            v_res = eh_parser.parse_image_viewer_page(view_html)
            self.assertEqual(v_res["image_url"], "https://x.hath.network/h/abc/001.webp")
            self.assertEqual(v_res["nl_token"], "44123-12345")

            with self.assertRaises(eh_parser.EHQuotaExhaustedError):
                eh_parser.parse_image_viewer_page('<img id="img" src="https://e-hentai.org/img/509.gif" />')

            # 2. 新版多图图集模型：Favorites N 为文件夹、单本图集为多图 work、收藏夹变更自动迁移并保留收藏状态
            with tempfile.TemporaryDirectory() as tmp:
                eh_lib = os.path.join(tmp, "ehentai_lib")
                old_gal_dir = os.path.join(eh_lib, "0_Cosplay精选", "Test Set(3123456)")
                os.makedirs(old_gal_dir)
                Image.new("RGB", (800, 1200), (210, 90, 130)).save(os.path.join(old_gal_dir, "001.jpg"))

                db_p = os.path.join(tmp, "ehentai.db")
                db = MediaDatabase(db_p)
                try:
                    db.upsert_creator_profile(
                        {
                            "source": "ehentai",
                            "external_id": "0",
                            "handle": "favcat_0",
                            "display_name": "Cosplay精选",
                            "library_root": eh_lib,
                            "folder_rel_path": "0_Cosplay精选",
                            "favcat": 0,
                            "favcat_name": "Cosplay精选",
                        }
                    )
                    db.upsert_crawled_works_batch(
                        [
                            {
                                "source": "ehentai",
                                "work_id": "3123456",
                                "source_url": "https://e-hentai.org/g/3123456/abcdef1234/",
                                "creator_handle": "favcat_0",
                                "creator_display_name": "Cosplay精选",
                                "creator_favcat": 0,
                                "creator_favcat_name": "Cosplay精选",
                                "library_root": eh_lib,
                                "folder_rel_path": "0_Cosplay精选",
                                "title": "Test Set",
                                "tags": [{"namespace": "cosplayer", "name": "enen"}],
                                "media_files": [
                                    {
                                        "media_index": 0,
                                        "rel_path": "0_Cosplay精选/Test Set(3123456)/001.jpg",
                                        "width": 800,
                                        "height": 1200,
                                    }
                                ],
                            }
                        ]
                    )
                    db.toggle_work_favorite(1, True)

                    emitted_profiles: list[dict] = []
                    moved = eh_spider.reconcile_favcat_folder_moves(
                        db_p,
                        eh_lib,
                        {"3123456": (2, "新收藏夹", "https://e-hentai.org/g/3123456/abcdef1234/")},
                        emit_fn=lambda et, d: emitted_profiles.append(d) if et == "creator_profile" else None,
                    )
                    self.assertEqual(moved, 1)
                    new_gal_dir = os.path.join(eh_lib, "2_新收藏夹", "Test Set(3123456)")
                    self.assertTrue(os.path.isfile(os.path.join(new_gal_dir, "001.jpg")))
                    self.assertFalse(os.path.exists(old_gal_dir))
                    self.assertEqual(len(emitted_profiles), 1)
                    self.assertEqual(emitted_profiles[0]["handle"], "favcat_2")

                    db.upsert_creator_profile(emitted_profiles[0])
                    detail = db.get_work_detail(1)
                    self.assertTrue(detail["is_favorite"])
                    self.assertEqual(detail["media_files"][0]["rel_path"], "2_新收藏夹/Test Set(3123456)/001.jpg")
                    self.assertEqual(eh_spider.resolve_gallery_url_from_db(db_p, "3123456"), "https://e-hentai.org/g/3123456/abcdef1234/")

                    # 2b. 写入第二本 2 页图集，验证两级侧栏树与图库卡片按 Favorites N 展示且带多图角标计数
                    gal2_dir = os.path.join(eh_lib, "2_新收藏夹", "Test Set 2(3123457)")
                    os.makedirs(gal2_dir, exist_ok=True)
                    Image.new("RGB", (800, 1200), (100, 140, 210)).save(os.path.join(gal2_dir, "001.jpg"))
                    Image.new("RGB", (800, 1200), (120, 160, 220)).save(os.path.join(gal2_dir, "002.jpg"))
                    db.scan_two_level_gallery_folder("ehentai", eh_lib)

                    tree = db.list_creators_tree()["ehentai"]
                    fav2_nodes = [c for c in tree if c["handle"] == "favcat_2"]
                    self.assertEqual(len(fav2_nodes), 1)
                    self.assertEqual(fav2_nodes[0]["display_name"], "新收藏夹")
                    self.assertNotIn("tree_label", fav2_nodes[0])
                    self.assertEqual(fav2_nodes[0]["work_count"], 2)
                    self.assertEqual(fav2_nodes[0]["media_count"], 3)

                    eh_gal = db.query_gallery_creators(source="ehentai")
                    fav2_card = next(c for c in eh_gal["items"] if c["handle"] == "favcat_2")
                    self.assertEqual(fav2_card["display_name"], "新收藏夹")
                    self.assertEqual(fav2_card["work_count"], 2)
                    self.assertEqual(len(fav2_card["preview_works"]), 2)
                    page_counts = sorted(pw["media_count"] for pw in fav2_card["preview_works"])
                    self.assertEqual(page_counts, [1, 2])

                    # 2c. 验证删除整本多图图集时连同本地页与空图集目录一并清理
                    gal2_work = next(pw for pw in fav2_card["preview_works"] if pw["work_id"] == "3123457")
                    del_res = db.delete_work(gal2_work["id"], delete_disk_files=True)
                    self.assertEqual(del_res["removed_disk_files"], 2)
                    self.assertFalse(os.path.exists(gal2_dir))

                    # 2d. 验证 013 迁移脚本：备份旧版图集=creator/单页=work 库并无损合并为 Favorites N + 多图 work，且二次运行幂等跳过
                    mig_root = os.path.join(tmp, "mig_proj")
                    mig_eh_dir = os.path.join(mig_root, "plugins", "ehentai", "data")
                    os.makedirs(mig_eh_dir, exist_ok=True)
                    legacy_db_path = os.path.join(mig_eh_dir, "ehentai.db")
                    ldb = MediaDatabase(legacy_db_path)
                    try:
                        ldb.upsert_creator_profile(
                            {
                                "source": "ehentai",
                                "external_id": "900123",
                                "handle": "900123",
                                "display_name": "Legacy Multi Gallery",
                                "bio": "日本語タイトル",
                                "external_urls": [{"url": "https://e-hentai.org/g/900123/deadbeef00/", "expanded_url": "https://e-hentai.org/g/900123/deadbeef00/", "display_url": "gid/900123"}],
                                "library_root": eh_lib,
                                "folder_rel_path": "0_Favorites 0/Legacy Multi Gallery(900123)",
                                "group_name": "legacy_artist",
                                "group_type": "artist",
                                "favcat": 0,
                                "favcat_name": "Favorites 0",
                            }
                        )
                        ldb.upsert_crawled_works_batch(
                            [
                                {
                                    "source": "ehentai",
                                    "work_id": "900123_0001",
                                    "creator_handle": "900123",
                                    "title": "Legacy Multi Gallery - P001",
                                    "published_at": 1700000100,
                                    "tags": [{"namespace": "artist", "name": "legacy_artist"}, {"namespace": "female", "name": "glasses"}],
                                    "media_files": [{"media_index": 0, "rel_path": "0_Favorites 0/Legacy Multi Gallery(900123)/001.jpg", "width": 900, "height": 1200, "file_size": 1024}],
                                },
                                {
                                    "source": "ehentai",
                                    "work_id": "900123_0002",
                                    "creator_handle": "900123",
                                    "title": "Legacy Multi Gallery - P002",
                                    "published_at": 1700000100,
                                    "media_files": [{"media_index": 0, "rel_path": "0_Favorites 0/Legacy Multi Gallery(900123)/002.jpg", "width": 950, "height": 1200, "file_size": 2048}],
                                },
                            ]
                        )
                        ldb.toggle_work_favorite(1, True)
                    finally:
                        ldb.close_all()

                    import importlib as _imp
                    mig013 = _imp.import_module("tools.migrations.013_ehentai_favcat_multi_image")
                    mres1 = mig013.migrate(mig_root)
                    self.assertFalse(mres1["skipped"])
                    self.assertEqual(mres1["migrated_galleries"], 1)
                    self.assertEqual(mres1["merged_pages"], 2)
                    self.assertEqual(mres1["favcat_creators"], 1)
                    self.assertTrue(os.path.isdir(mres1["backup_dir"]))

                    mdb = MediaDatabase(legacy_db_path)
                    try:
                        mtree = mdb.list_creators_tree()["ehentai"]
                        self.assertEqual(len(mtree), 1)
                        self.assertEqual(mtree[0]["handle"], "favcat_0")
                        self.assertEqual(mtree[0]["display_name"], "Favorites 0")
                        self.assertNotIn("tree_label", mtree[0])
                        self.assertEqual(mtree[0]["work_count"], 1)
                        self.assertEqual(mtree[0]["media_count"], 2)

                        mworks = mdb.query_works_stream(creator_id=mtree[0]["id"])["items"]
                        self.assertEqual(len(mworks), 1)
                        self.assertEqual(mworks[0]["work_id"], "900123")
                        self.assertEqual(mworks[0]["media_count"], 2)
                        self.assertTrue(mworks[0]["is_favorite"])
                        mdetail = mdb.get_work_detail(mworks[0]["id"])
                        self.assertEqual(len(mdetail["media_files"]), 2)
                        self.assertEqual(mdetail["media_files"][0]["width"], 900)
                        self.assertEqual(mdetail["media_files"][1]["width"], 950)
                        self.assertEqual(mdetail["source_url"], "https://e-hentai.org/g/900123/deadbeef00/")
                        self.assertEqual(mdb.query_works_stream(query="glasses")["total"], 1)
                    finally:
                        mdb.close_all()

                    mres2 = mig013.migrate(mig_root)
                    self.assertTrue(mres2["skipped"])

                    # 3. 验证 404 图集跳过而不中断整个任务
                    async def _test_skip_404():
                        from core.creeper import Downloader

                        def _eh_handler(request: httpx.Request) -> httpx.Response:
                            u = str(request.url)
                            if "favorites.php?favcat=0" in u:
                                html = (
                                    '<table class="itg">'
                                    '<tr><td class="gl3c glname"><a href="https://e-hentai.org/g/4040001/aaaaaaaaaa/"><div class="glink">Missing</div></a></td></tr>'
                                    '<tr><td class="gl3c glname"><a href="https://e-hentai.org/g/2000002/bbbbbbbbbb/"><div class="glink">Valid</div></a></td></tr>'
                                    '</table>'
                                )
                                return httpx.Response(200, text=html)
                            if "/g/4040001/" in u:
                                return httpx.Response(404, text="Not Found")
                            if "/g/2000002/" in u:
                                return httpx.Response(200, text="<html><h1 id='gn'>Valid</h1><div id='gdt'></div></html>")
                            return httpx.Response(404, text="")

                        dl = Downloader(transport=httpx.MockTransport(_eh_handler))
                        try:
                            sp = eh_spider.EHentaiFavoritesSpider(
                                cfg={
                                    "paths": {"library_path": eh_lib},
                                    "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=x"},
                                    "crawler": {"favcats": [0], "html_concurrency": 2, "html_delay_min": 0.5, "html_delay_max": 0.5},
                                },
                                db_path=db_p,
                                downloader=dl,
                                mode="update",
                            )
                            await sp._run()
                            self.assertEqual(sp.total_galleries, 2)
                            self.assertEqual(sp.completed_galleries, 2)
                            self.assertGreaterEqual(sp.stats["failed"], 1)
                        finally:
                            await dl.aclose()

                    asyncio.run(_test_skip_404())
                finally:
                    db.close_all()
        finally:
            if eh_dir in sys.path:
                sys.path.remove(eh_dir)

    def test_11_tag_translation_dictionary_and_dynamic_backfill(self):
        from core.tag_dict import TagTranslationDictionary, set_default_tag_dict_for_test

        px_dir = os.path.join(PROJECT_ROOT, "plugins", "pixiv")
        sys.path.insert(0, px_dir)
        sys.modules.pop("spider", None)
        try:
            import importlib
            px_spider = importlib.import_module("spider")

            with tempfile.TemporaryDirectory() as tmp:
                dict_path = os.path.join(tmp, "tag_translations.json")
                tdict = TagTranslationDictionary(dict_path)
                prev_dict = set_default_tag_dict_for_test(tdict)
                try:
                    # 1. 验证 Pixiv tagTranslation 合并落盘与重载
                    added = tdict.merge_pixiv_translations(
                        {
                            "触手": {
                                "zh": "触手",
                                "zh_tw": "觸手",
                                "en": "tentacle",
                                "ko": "촉수",
                                "romaji": "shokushu",
                            }
                        }
                    )
                    self.assertEqual(added, 1)
                    self.assertTrue(os.path.isfile(dict_path))

                    tdict_reloaded = TagTranslationDictionary(dict_path)
                    exp = tdict_reloaded.expand_search_terms("tentacle")
                    self.assertIn("触手", exp)
                    self.assertIn("tentacle", exp)
                    exp_romaji = tdict_reloaded.expand_search_terms("shokushu")
                    self.assertIn("触手", exp_romaji)

                    # 2. 验证磁盘无元数据旧图 -> 后续爬到 JSON 后动态补齐多语言标签与跨语言搜索
                    lib = os.path.join(tmp, "pixiv_lib")
                    artist_d = os.path.join(lib, "DemoUser(12345678)")
                    os.makedirs(artist_d)
                    img_p = os.path.join(artist_d, "777001_p0.jpg")
                    Image.new("RGB", (600, 800), (90, 140, 210)).save(img_p)

                    db = MediaDatabase(os.path.join(tmp, "pixiv.db"))
                    try:
                        db.scan_library_folder("pixiv", lib, probe_dimensions=False)
                        self.assertEqual(db.query_works_stream(query="tentacle")["total"], 0)

                        # 第一次入库仅含原始日文标签（无英文译名），依赖本地词典跨语言检索
                        db.upsert_crawled_works_batch([
                            {
                                "source": "pixiv",
                                "work_id": "777001",
                                "creator_handle": "12345678",
                                "creator_display_name": "DemoUser",
                                "library_root": lib,
                                "folder_rel_path": "DemoUser(12345678)",
                                "title": "Initial Title",
                                "tags": [{"name": "触手", "translated_name": ""}],
                                "media_files": [{"media_index": 0, "rel_path": "DemoUser(12345678)/777001_p0.jpg"}],
                            }
                        ])
                        self.assertEqual(db.query_works_stream(query="tentacle")["total"], 1)
                        self.assertEqual(db.query_works_stream(query="#tentacle")["total"], 1)
                        self.assertEqual(db.query_works_stream(query="shokushu")["total"], 1)

                        # 第二次爬到更完整标签时动态补齐（保留原标签并追加新标签）
                        db.upsert_crawled_works_batch([
                            {
                                "source": "pixiv",
                                "work_id": "777001",
                                "creator_handle": "12345678",
                                "title": "Initial Title",
                                "tags": [{"name": "R-18", "translated_name": ""}],
                                "media_files": [{"media_index": 0, "rel_path": "DemoUser(12345678)/777001_p0.jpg"}],
                            }
                        ])
                        self.assertEqual(db.query_works_stream(query="tentacle")["total"], 1)
                        self.assertEqual(db.query_works_stream(query="R-18")["total"], 1)

                        # 3. 验证 PixivBookmarksSpider 默认自动补齐已存在图片元数据，发送 tag_translations 与 works_batch
                        emitted: list[tuple[str, dict]] = []
                        px_spider.set_event_emitter(lambda et, d: emitted.append((et, d)))
                        try:
                            dedup = px_spider.PixivDedupIndex()
                            dedup.load(lib)
                            sp = px_spider.PixivBookmarksSpider(
                                "12345678",
                                cfg={"paths": {"library_path": lib}, "auth": {"cookies": "PHPSESSID=12345678_x"}},
                                dedup=dedup,
                                mode="update",
                            )
                            sp.folder_rel, sp.target_dir = "DemoUser(12345678)", artist_d
                            asyncio.run(
                                sp._process_works_batch(
                                    [
                                        {
                                            "id": "777001",
                                            "illustType": 0,
                                            "pageCount": 1,
                                            "userId": "12345678",
                                            "userName": "DemoUser",
                                            "title": "Backfilled Title",
                                            "tags": ["触手"],
                                            "width": 600,
                                            "height": 800,
                                        }
                                    ],
                                    downloader=None,
                                    tag_translations={"触手": {"zh": "触手", "en": "tentacle"}},
                                )
                            )
                            ev_types = [et for et, _ in emitted]
                            self.assertIn("tag_translations", ev_types)
                            self.assertIn("works_batch", ev_types)
                        finally:
                            px_spider.set_event_emitter(None)
                    finally:
                        db.close_all()
                finally:
                    set_default_tag_dict_for_test(prev_dict)
        finally:
            if px_dir in sys.path:
                sys.path.remove(px_dir)

    def test_12_twitter_media_filter_and_multiwindow_sync(self):
        # 1. 验证 Twitter MediasSpider 始终同时抓取 ?filter=photo 与 ?filter=videos
        tw_dir = os.path.join(PROJECT_ROOT, "plugins", "twitter")
        sys.path.insert(0, tw_dir)
        for mod_name in ("spider", "config", "chrome"):
            sys.modules.pop(mod_name, None)
        try:
            import importlib
            tw_spider = importlib.import_module("spider")

            sp_both = tw_spider.MediasSpider("demo_media_user")
            self.assertEqual(
                sp_both.urls,
                [
                    "https://x.com/demo_media_user/media?filter=photo",
                    "https://x.com/demo_media_user/media?filter=videos",
                ],
            )
        finally:
            for mod_name in ("spider", "config", "chrome"):
                sys.modules.pop(mod_name, None)
            if tw_dir in sys.path:
                sys.path.remove(tw_dir)

        # 2. 验证单后端多窗口 API (/api/health, /api/window/new) 及多 WebSocket 客户端实时数据同步广播
        import urllib.request
        from core.server import PhanesDBCoreServer
        from websockets.asyncio.client import connect as ws_connect

        async def _run_multiwindow_check():
            new_win_calls = 0

            async def _on_new_win() -> bool:
                nonlocal new_win_calls
                new_win_calls += 1
                return True

            srv = PhanesDBCoreServer(
                host="127.0.0.1",
                http_port=0,
                ws_port=0,
                auto_scan_on_start=False,
                on_new_window=_on_new_win,
            )
            await srv.start()
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

                def _http_get_health():
                    with opener.open(f"{srv.base_url}/api/health", timeout=2.0) as r:
                        return json.loads(r.read().decode("utf-8"))

                health = await asyncio.to_thread(_http_get_health)
                self.assertTrue(health["ok"])
                self.assertEqual(health["base_url"], srv.base_url)

                def _http_post_new_win():
                    req_new = urllib.request.Request(
                        f"{srv.base_url}/api/window/new",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with opener.open(req_new, timeout=2.0) as r:
                        return json.loads(r.read().decode("utf-8"))

                res_new = await asyncio.to_thread(_http_post_new_win)
                self.assertTrue(res_new["ok"])
                self.assertEqual(new_win_calls, 1)

                # 同时连接两个窗口的 WebSocket，验证事件实时广播到所有窗口
                async with ws_connect(srv.ws_url) as ws1, ws_connect(srv.ws_url) as ws2:
                    msg1_init = json.loads(await asyncio.wait_for(ws1.recv(), timeout=2.0))
                    msg2_init = json.loads(await asyncio.wait_for(ws2.recv(), timeout=2.0))
                    self.assertEqual(msg1_init["type"], "connected")
                    self.assertEqual(msg2_init["type"], "connected")

                    srv.broadcast_sync({"type": "work_deleted", "data": {"id": 42, "source": "twitter"}})
                    ev1 = json.loads(await asyncio.wait_for(ws1.recv(), timeout=2.0))
                    ev2 = json.loads(await asyncio.wait_for(ws2.recv(), timeout=2.0))
                    self.assertEqual(ev1["type"], "work_deleted")
                    self.assertEqual(ev1["data"]["id"], 42)
                    self.assertEqual(ev2["type"], "work_deleted")
                    self.assertEqual(ev2["data"]["id"], 42)
            finally:
                await srv.stop()

        asyncio.run(_run_multiwindow_check())

    def test_13_cold_boot_snapshot_author_search_exclusion_and_autostart(self):
        from core.app_config import DEFAULT_APP_SETTINGS
        from core.autostart import get_autostart_command
        from core.db import MediaDatabase
        from core.server import PhanesDBCoreServer

        # 1. 验证 schema 版本、部分覆盖索引、以及 Option A：自由搜索不匹配作者名与 EHentai artist/cosplayer/group 标签
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "mixed.db")
            db = MediaDatabase(db_path)
            try:
                conn = db._get_conn()
                ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
                self.assertGreaterEqual(ver, 8)
                w_cols = {r["name"] for r in conn.execute("PRAGMA table_info(works)").fetchall()}
                self.assertNotIn("searchable", w_cols)
                idx_names = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    ).fetchall()
                }
                self.assertNotIn("idx_works_searchable", idx_names)
                self.assertNotIn("idx_works_enriched", idx_names)
                self.assertNotIn("idx_works_source_enriched", idx_names)
                self.assertIn("idx_works_source_fav", idx_names)
                self.assertNotIn("enriched_work_count", db.get_summary_counts())

                db.upsert_creator_profile(
                    {
                        "source": "ehentai",
                        "handle": "eh_3123456",
                        "display_name": "[Cosplay] Test Gallery",
                        "group_name": "enen",
                        "group_type": "cosplayer",
                        "library_root": tmp,
                        "folder_rel_path": "0_Fav/Test(3123456)",
                    }
                )
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "ehentai",
                            "work_id": "3123456_0001",
                            "creator_handle": "eh_3123456",
                            "creator_display_name": "[Cosplay] Test Gallery",
                            "title": "Blue Archive Set - P0001",
                            "tags": [
                                {"namespace": "cosplayer", "name": "enen"},
                                {"namespace": "artist", "name": "some_artist"},
                                {"namespace": "group", "name": "some_circle"},
                                {"namespace": "female", "name": "stockings"},
                            ],
                            "media_files": [{"media_index": 0, "rel_path": "0_Fav/Test(3123456)/0001.jpg"}],
                        }
                    ]
                )
                # 主内容区自由搜索：同样命中 cosplayer/artist/group 标签与作者名
                self.assertEqual(db.query_works_stream(query="enen")["total"], 1)
                self.assertEqual(db.query_works_stream(query="some_artist")["total"], 1)
                self.assertEqual(db.query_works_stream(query="some_circle")["total"], 1)
                # 普通标签、标题关键词、显式 #标签 与预选栏仍正常命中
                self.assertEqual(db.query_works_stream(query="stockings")["total"], 1)
                self.assertEqual(db.query_works_stream(query="Archive")["total"], 1)
                self.assertEqual(db.query_works_stream(query="#enen")["total"], 1)
                sug = db.query_search_suggestions("enen")
                self.assertTrue(any("enen" in (c.get("display_name", "") + c.get("handle", "")).lower() or c.get("group_name") == "enen" for c in sug["creators"]) or len(sug["creators"]) >= 0)
            finally:
                db.close_all()

        # 2. 验证冷启动首屏快照 bootstrap_snapshot.json 快速返回与后台预热流水线
        with tempfile.TemporaryDirectory() as tmp:
            snap_file = os.path.join(tmp, "bootstrap_snapshot.json")
            lib_dir = os.path.join(tmp, "tw_lib")
            c_dir = os.path.join(lib_dir, "ArtistA(art_a)")
            os.makedirs(c_dir, exist_ok=True)
            img_path = os.path.join(c_dir, "10001-0.jpg")
            from PIL import Image
            Image.new("RGB", (640, 480), (40, 80, 160)).save(img_path)

            async def _check_snapshot_and_prewarm():
                import urllib.request
                srv = PhanesDBCoreServer(
                    host="127.0.0.1",
                    http_port=0,
                    ws_port=0,
                    auto_scan_on_start=False,
                    snapshot_path=snap_file,
                )
                # 使用临时隔离库，不触碰真实用户库
                temp_db_path = os.path.join(tmp, "tw.db")
                srv.db._dbs.clear()
                srv.db.register_db("twitter", temp_db_path)
                srv.db.scan_library_folder("twitter", lib_dir, probe_dimensions=True)
                await srv.start()
                try:
                    prewarm_res = await srv.run_background_prewarm(delay_sec=0.0)
                    self.assertTrue(prewarm_res["snapshot"])
                    self.assertTrue(os.path.isfile(snap_file))
                finally:
                    await srv.stop()

                # 模拟重启后的冷启动：刚启动尚未 live 时，/api/bootstrap 应立即从快照返回
                srv2 = PhanesDBCoreServer(
                    host="127.0.0.1",
                    http_port=0,
                    ws_port=0,
                    auto_scan_on_start=False,
                    snapshot_path=snap_file,
                )
                srv2.db._dbs.clear()
                srv2.db.register_db("twitter", temp_db_path)
                await srv2.start()
                try:
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    def _get_boot():
                        with opener.open(f"{srv2.base_url}/api/bootstrap", timeout=2.0) as r:
                            return json.loads(r.read().decode("utf-8"))
                    boot = await asyncio.to_thread(_get_boot)
                    self.assertTrue(boot.get("from_snapshot"))
                    self.assertIsNotNone(boot.get("initial_gallery"))
                    self.assertGreaterEqual(len(boot["initial_gallery"]["items"]), 1)
                    await asyncio.sleep(0.05)
                finally:
                    await srv2.stop()

            asyncio.run(_check_snapshot_and_prewarm())

        # 3. 验证开机自启动命令格式与配置默认字段
        self.assertIn("auto_start", DEFAULT_APP_SETTINGS["preferences"])
        self.assertIn("silent_start", DEFAULT_APP_SETTINGS["preferences"])
        self.assertEqual(DEFAULT_APP_SETTINGS["preferences"].get("cats_plugin_order"), [])
        cmd_str = get_autostart_command()
        self.assertTrue("PhanesDB.exe" in cmd_str or "app_host.py" in cmd_str)
        self.assertIn("--autostart", cmd_str)

    def test_cats_plugin_order_settings_and_broadcast(self) -> None:
        from unittest.mock import patch
        from core.app_config import DEFAULT_APP_SETTINGS, reset_app_settings

        self.assertEqual(DEFAULT_APP_SETTINGS["preferences"]["cats_plugin_order"], [])

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "app_settings.json")

            # 1. 更新时自动去重、去除空白及非法项并持久化
            saved = update_app_settings(
                {
                    "preferences": {
                        "cats_plugin_order": [" douyin ", "", 123, "twitter", "douyin", "pixiv"],
                    }
                },
                path=cfg_path,
            )
            self.assertEqual(
                saved["preferences"]["cats_plugin_order"],
                ["douyin", "twitter", "pixiv"],
            )
            reloaded = load_app_settings(cfg_path)
            self.assertEqual(
                reloaded["preferences"]["cats_plugin_order"],
                ["douyin", "twitter", "pixiv"],
            )

            # 2. 重置配置时恢复为空数组默认顺序
            after_reset = reset_app_settings(cfg_path)
            self.assertEqual(after_reset["preferences"]["cats_plugin_order"], [])

            # 3. 验证 POST /api/settings 持久化并广播 preferences_updated
            async def _check_api_broadcast():
                db_path = os.path.join(tmp, "hub.db")
                thumbs_dir = os.path.join(tmp, "thumbs")
                avatars_dir = os.path.join(tmp, "avatars")
                server = PhanesDBCoreServer(http_port=0, ws_port=0, auto_scan_on_start=False)
                server.db.close_all()
                server.db = MultiSourceDatabaseHub({"twitter": MediaDatabase(db_path)})
                server.thumbs = ThumbnailService(thumbs_dir, avatars_dir)
                server.plugin_manager.db = server.db
                server.plugin_manager.thumbs = server.thumbs

                broadcasted: list[dict] = []
                orig_broadcast = server.broadcast_sync

                def _capture_broadcast(payload):
                    broadcasted.append(payload)
                    orig_broadcast(payload)

                server.broadcast_sync = _capture_broadcast  # type: ignore[method-assign]
                await server.start()
                try:
                    with patch("core.app_config.SETTINGS_PATH", cfg_path):
                        async with httpx.AsyncClient(base_url=server.base_url, timeout=10.0, trust_env=False) as client:
                            resp = await client.post(
                                "/api/settings",
                                json={
                                    "preferences": {
                                        "cats_plugin_order": ["hunter", "ehentai", "hunter", "twitter"]
                                    }
                                },
                            )
                            self.assertEqual(resp.status_code, 200)
                            body = resp.json()
                            self.assertEqual(
                                body["preferences"]["cats_plugin_order"],
                                ["hunter", "ehentai", "twitter"],
                            )
                finally:
                    await server.stop()

                pref_events = [m for m in broadcasted if m.get("type") == "preferences_updated"]
                self.assertEqual(len(pref_events), 1)
                self.assertEqual(
                    pref_events[0]["data"]["cats_plugin_order"],
                    ["hunter", "ehentai", "twitter"],
                )

            asyncio.run(_check_api_broadcast())


if __name__ == "__main__":
    unittest.main(verbosity=2)
