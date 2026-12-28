"""阶段四离线自动化测试：抖音主后端集成、混合取消收藏、伴随音频流式直出与扫盘对账。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.db import MediaDatabase, MultiSourceDatabaseHub, load_manifest_capabilities
from core.plugin_manager import ManagedPlugin, PluginManager
from core.plugin_manager.hook_loader import OnlineActionError, load_plugin_hooks_by_id
from core.routes import RequestContext
from core.routes.library import handle_library_routes
from core.routes.plugins import handle_plugin_routes
from core.routes.work_actions import resolve_creator_folder_capabilities
from core.server import PhanesDBCoreServer
from core.thumbs import ThumbnailService
from plugins.douyin.collects_sync import parse_douyin_collects_page
from plugins.douyin.core_hooks import (
    extract_douyin_short_urls,
    load_douyin_pending_unfavorites,
    normalize_douyin_target_list as _normalize_douyin_target_list,
    resolve_douyin_target_input,
    unfavorite_douyin_work,
)


class _FakePlugin:
    def __init__(self, manifest: dict, config: dict, plugin_dir: str = ""):
        self.id = str(manifest.get("id") or "")
        self.manifest = manifest
        self._config = config
        self.plugin_dir = plugin_dir

    def load_config(self) -> dict:
        return self._config

    def get_hooks(self):
        return load_plugin_hooks_by_id(self.id)


class _FakePluginManager:
    def __init__(self, plugins: dict[str, _FakePlugin]):
        self._plugins = plugins

    def get_plugin(self, plugin_id: str) -> _FakePlugin:
        if plugin_id not in self._plugins:
            raise KeyError(plugin_id)
        return self._plugins[plugin_id]


class _FakeServer:
    def __init__(self, hub: MultiSourceDatabaseHub, plugins: dict[str, _FakePlugin]):
        self.db = hub
        self.plugin_manager = _FakePluginManager(plugins)
        self.broadcasts: list[dict] = []
        self.responses: list[tuple[int, dict]] = []

    def broadcast_sync(self, msg: dict) -> None:
        self.broadcasts.append(msg)

    async def _send_json(self, writer, payload, *, status=200, keep_alive=True, cors_origin=None):
        self.responses.append((status, payload))


def _make_ctx(srv: _FakeServer, method: str, path: str, body: dict | None = None, qs: dict | None = None) -> RequestContext:
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
    return RequestContext(
        server=srv,  # type: ignore[arg-type]
        method=method,
        path=path,
        qs=qs or {},
        headers={},
        body_bytes=raw,
        writer=SimpleNamespace(is_closing=lambda: False),  # type: ignore[arg-type]
        keep_alive=True,
    )


class TestDouyinCoreIntegration(unittest.TestCase):
    def test_01_parse_douyin_collects_page(self):
        raw = {
            "status_code": 0,
            "has_more": 1,
            "cursor": 10,
            "collects_list": [
                {
                    "collects_id_str": "7401",
                    "collects_name": "灵感参考",
                    "total_number": 18,
                    "collects_cover": {"url_list": ["https://example.com/c1.jpg"]},
                },
                {
                    "collects_id": 7401,
                    "collects_name": "重复应去重",
                    "total_number": 99,
                },
                {
                    "collects_id_str": "7402",
                    "collects_name": "摄影构图",
                    "total_number": 5,
                },
            ],
        }
        items, has_more, cursor = parse_douyin_collects_page(raw)
        self.assertTrue(has_more)
        self.assertEqual(cursor, 10)
        self.assertEqual(
            items,
            [
                {"id": "7401", "name": "灵感参考", "total_number": 18, "cover_url": "https://example.com/c1.jpg"},
                {"id": "7402", "name": "摄影构图", "total_number": 5, "cover_url": ""},
            ],
        )

        empty, hm2, cur2 = parse_douyin_collects_page({"status_code": 8, "collects_list": []})
        self.assertEqual(empty, [])
        self.assertFalse(hm2)
        self.assertEqual(cur2, 0)

    def test_02_plugin_manager_normalization_and_collects_sync(self):
        self.assertEqual(load_manifest_capabilities("douyin").sort_order, 4)

        raw = [
            "https://www.douyin.com/user/MS4wLjABAAAAalpha1234567890?from_tab_name=main",
            "复制打开抖音 https://www.douyin.com/user/MS4wLjABAAAAbeta_9876543210 看看作品",
            "https://www.douyin.com/share/user/MS4wLjABAAAAalpha1234567890",
            "https://www.douyin.com/user/self?showTab=favorite_collection",
            "https://example.com/?sec_user_id=MS4wLjABAAAAgamma1122334455",
            "MS4wLjABAAAAdeltaAABBCCDD00",
            "# comment line",
        ]
        norm = _normalize_douyin_target_list(raw)
        self.assertEqual(
            norm,
            [
                "MS4wLjABAAAAalpha1234567890",
                "MS4wLjABAAAAbeta_9876543210",
                "MS4wLjABAAAAgamma1122334455",
                "MS4wLjABAAAAdeltaAABBCCDD00",
            ],
        )

        with tempfile.TemporaryDirectory() as td:
            pdir = os.path.join(td, "plugins", "douyin")
            os.makedirs(pdir, exist_ok=True)
            manifest = {
                "id": "douyin",
                "source": "douyin",
                "name": "Douyin",
                "supports_collects_sync": True,
                "supports_online_unfavorite": True,
                "modes": [{"id": "update", "title": "增量"}],
            }
            default_cfg = {
                "run_mode": "update",
                "paths": {"library_path": ""},
                "targets": {"creators": []},
                "auth": {
                    "uid": "",
                    "sec_uid": "",
                    "account_name": "",
                    "account_status": "未登录",
                },
                "browser": {"chrome_debug_addr": "127.0.0.1:9222"},
                "crawler": {"disabled_collects_ids": [], "known_collects": []},
                "downloader": {"proxy": None},
            }
            schema = {
                "plugin_id": "douyin",
                "pages": [
                    {
                        "id": "core",
                        "sections": [
                            {
                                "id": "auth",
                                "fields": [
                                    {"key": "auth.cookies", "type": "secret_textarea", "mask_in_response": True}
                                ],
                            }
                        ],
                    }
                ],
            }
            with open(os.path.join(pdir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(manifest, f)
            with open(os.path.join(pdir, "default_config.json"), "w", encoding="utf-8") as f:
                json.dump(default_cfg, f)
            with open(os.path.join(pdir, "config_schema.json"), "w", encoding="utf-8") as f:
                json.dump(schema, f)
            with open(os.path.join(pdir, "core_hooks.py"), "w", encoding="utf-8") as f:
                f.write("from plugins.douyin.core_hooks import *\n")

            mp = ManagedPlugin(pdir, manifest, project_root=td)
            saved = mp.save_config(
                {
                    "targets": {
                        "creators": [
                            "https://www.douyin.com/user/MS4wLjABAAAAxyz1234567890",
                            "MS4wLjABAAAAxyz1234567890",
                        ]
                    },
                    "auth": {"cookies": "sessionid=preserved_api_cookie"},
                }
            )
            self.assertEqual(saved["targets"]["creators"], ["MS4wLjABAAAAxyz1234567890"])
            self.assertEqual(saved["auth"]["cookies"], "sessionid=preserved_api_cookie")
            serialized = mp.serialize(probe_env=False)
            self.assertEqual(serialized["config"]["auth"]["cookies"], "••••••••")

            hub = MultiSourceDatabaseHub()
            thumbs = ThumbnailService(os.path.join(td, "t"), os.path.join(td, "a"))
            broadcasts: list[dict] = []
            pm = PluginManager(os.path.join(td, "plugins"), hub, thumbs, broadcast_cb=broadcasts.append)

            async def _run_sync():
                # 抖音不再支持 sync_plugin_cookies
                with self.assertRaises(ValueError):
                    await pm.sync_plugin_cookies("douyin")

                mock_cols = [
                    {"id": "7401", "name": "灵感参考", "total_number": 12, "cover_url": ""},
                    {"id": "7402", "name": "摄影构图", "total_number": 5, "cover_url": ""},
                ]
                with patch(
                    "plugins.douyin.core_hooks.fetch_douyin_collects_via_cdp",
                    new=AsyncMock(return_value=mock_cols),
                ):
                    res = await pm.sync_plugin_collects("douyin")

                # 校验插件事件 collects_synced 触发 WS plugin_updated
                dy_plugin = pm.get_plugin("douyin")
                await pm._handle_plugin_event(
                    dy_plugin,
                    dy_plugin.get_instance(),
                    {"type": "collects_synced", "data": {"count": 2, "status_text": "已同步 2 个收藏夹分组"}},
                )

                # 校验 REST 路由 POST /api/plugins/douyin/sync-collects
                route_srv = SimpleNamespace(
                    db=hub,
                    plugin_manager=pm,
                    broadcasts=[],
                    responses=[],
                )
                route_srv.broadcast_sync = route_srv.broadcasts.append

                async def _send_json(_writer, payload, *, status=200, keep_alive=True, cors_origin=None):
                    route_srv.responses.append((status, payload))

                route_srv._send_json = _send_json
                with patch(
                    "plugins.douyin.core_hooks.fetch_douyin_collects_via_cdp",
                    new=AsyncMock(return_value=mock_cols),
                ):
                    handled = await handle_plugin_routes(
                        _make_ctx(route_srv, "POST", "/api/plugins/douyin/sync-collects", body={})  # type: ignore[arg-type]
                    )
                self.assertTrue(handled)
                self.assertEqual(route_srv.responses[-1][0], 200)
                self.assertEqual(route_srv.responses[-1][1]["count"], 2)
                self.assertTrue(any(m.get("type") == "plugin_updated" for m in route_srv.broadcasts))
                return res

            sync_out = asyncio.run(_run_sync())
            self.assertTrue(sync_out["ok"])
            self.assertEqual(sync_out["count"], 2)
            reloaded = pm.get_plugin("douyin").load_config()
            self.assertEqual([c["id"] for c in reloaded["crawler"]["known_collects"]], ["7401", "7402"])
            self.assertTrue(any(m.get("type") == "plugin_updated" for m in broadcasts))
            hub.close_all()
            thumbs.close()

    def test_03_douyin_hybrid_unfavorite_instant_and_queued(self):
        with tempfile.TemporaryDirectory() as td:
            queue_path = os.path.join(td, "pending_unfavorite.json")

            async def _run():
                # 1. 非法 ID 报错
                with self.assertRaises(OnlineActionError):
                    await unfavorite_douyin_work("not-a-number", pending_queue_path=queue_path)

                # 2. 调试 Chrome 在线 -> 即时执行，不入队
                async def _ok_exec(aid, *, aweme_type=0, uid=""):
                    self.assertEqual(aid, "7412345678901234567")
                    self.assertEqual(aweme_type, 68)
                    return True, 0, ""

                res_ok = await unfavorite_douyin_work(
                    "7412345678901234567",
                    aweme_type=68,
                    pending_queue_path=queue_path,
                    cdp_executor=_ok_exec,
                )
                self.assertTrue(res_ok["ok"])
                self.assertEqual(res_ok["mode"], "instant")
                self.assertFalse(res_ok["queued"])
                self.assertEqual(res_ok["results"]["collect"], "removed")
                self.assertFalse(os.path.exists(queue_path))

                # 3. 未运行抖音爬虫（未传 cdp_executor）-> 严禁探测/连接调试浏览器，直接原子写入待办队列并去重
                with patch(
                    "core.plugin_manager.helpers.probe_chrome_port_passive",
                    side_effect=AssertionError("未运行抖音爬虫时严禁探测调试浏览器端口"),
                ), patch(
                    "core.cookie_sync.resolve_browser_ws_url_sync",
                    side_effect=AssertionError("未运行抖音爬虫时严禁连接调试浏览器"),
                ):
                    res_q1 = await unfavorite_douyin_work(
                        "7412345678901234568",
                        aweme_type=68,
                        pending_queue_path=queue_path,
                    )
                    res_q2 = await unfavorite_douyin_work(
                        "7412345678901234568",
                        aweme_type=68,
                        pending_queue_path=queue_path,
                    )
                self.assertTrue(res_q1["ok"])
                self.assertEqual(res_q1["mode"], "queued")
                self.assertTrue(res_q1["queued"])
                self.assertEqual(res_q1["results"]["collect"], "queued")
                self.assertIn("未连接调试浏览器", res_q1["message"])
                self.assertEqual(res_q2["pending_count"], 1)

            asyncio.run(_run())
            queued = load_douyin_pending_unfavorites(queue_path)
            self.assertEqual(len(queued), 1)
            self.assertEqual(queued[0]["aweme_id"], "7412345678901234568")
            self.assertEqual(queued[0]["aweme_type"], 68)

    def test_04_folder_capabilities_and_online_unfav_routes(self):
        with tempfile.TemporaryDirectory() as td:
            lib_root = os.path.join(td, "douyin_lib")
            pdir = os.path.join(td, "plugins", "douyin")
            os.makedirs(os.path.join(lib_root, "收藏夹", "美食"), exist_ok=True)
            db = MediaDatabase(os.path.join(td, "douyin.db"), library_root=lib_root)
            hub = MultiSourceDatabaseHub({"douyin": db})

            for wid_s in ("7500000001", "7500000002"):
                with open(os.path.join(lib_root, "收藏夹", "美食", f"{wid_s}-0.jpg"), "wb") as f:
                    f.write(b"\xff\xd8\xff\xe0fakejpg")
                with open(os.path.join(lib_root, "收藏夹", "美食", f"{wid_s}-audio.mp3"), "wb") as f:
                    f.write(b"ID3fakemp3audio")

            db.upsert_crawled_works_batch(
                [
                    {
                        "source": "douyin",
                        "work_id": "7500000001",
                        "creator_handle": "favorites_col1",
                        "creator_display_name": "美食",
                        "creator_group_name": "收藏夹",
                        "creator_group_type": "favorites",
                        "folder_rel_path": "收藏夹/美食",
                        "library_root": lib_root,
                        "extra_metadata": {
                            "post_type": "images",
                            "aweme_type": 68,
                            "audio": {"rel_path": "收藏夹/美食/7500000001-audio.mp3", "title": "BGM1"},
                        },
                        "media_files": [
                            {
                                "media_index": 0,
                                "rel_path": "收藏夹/美食/7500000001-0.jpg",
                                "media_type": "image",
                                "width": 800,
                                "height": 1000,
                            }
                        ],
                    },
                    {
                        "source": "douyin",
                        "work_id": "7500000002",
                        "creator_handle": "favorites_col1",
                        "creator_display_name": "美食",
                        "creator_group_name": "收藏夹",
                        "creator_group_type": "favorites",
                        "folder_rel_path": "收藏夹/美食",
                        "library_root": lib_root,
                        "extra_metadata": {
                            "post_type": "images",
                            "aweme_type": 68,
                            "audio": {"rel_path": "收藏夹/美食/7500000002-audio.mp3", "title": "BGM2"},
                        },
                        "media_files": [
                            {
                                "media_index": 0,
                                "rel_path": "收藏夹/美食/7500000002-0.jpg",
                                "media_type": "image",
                                "width": 800,
                                "height": 1000,
                            }
                        ],
                    },
                ]
            )
            rows = db._get_conn().execute("SELECT id, work_id FROM works ORDER BY work_id ASC").fetchall()
            row_id_1, row_id_2 = int(rows[0]["id"]), int(rows[1]["id"])

            fake_plugin = _FakePlugin(
                {"id": "douyin", "supports_online_unfavorite": True},
                {"auth": {"uid": "999"}, "browser": {"chrome_debug_addr": "127.0.0.1:9222"}},
                plugin_dir=pdir,
            )
            srv = _FakeServer(hub, {"douyin": fake_plugin})

            # 1. 文件夹角色判定
            caps_fav = resolve_creator_folder_capabilities(
                srv,  # type: ignore[arg-type]
                {"source": "douyin", "handle": "favorites_col1", "group_type": "favorites", "folder_rel_path": "收藏夹/美食"},
            )
            self.assertTrue(caps_fav["is_likes_folder"])
            self.assertTrue(caps_fav["supports_online_unfavorite"])

            caps_creator = resolve_creator_folder_capabilities(
                srv,  # type: ignore[arg-type]
                {"source": "douyin", "handle": "MS4wLjABAAAAabc123456", "group_type": "", "folder_rel_path": "创作者(MS4wLjABAAAAabc123456)"},
            )
            self.assertFalse(caps_creator["is_likes_folder"])
            self.assertTrue(caps_creator["supports_online_unfavorite"])

            # 2. 单条与批量取消收藏（未运行抖音爬虫 -> 严禁探测/连接调试浏览器，直接原子入队 + 同步删本地含伴随音频）
            async def _run_routes():
                with patch(
                    "core.plugin_manager.helpers.probe_chrome_port_passive",
                    side_effect=AssertionError("未运行抖音爬虫时严禁探测调试浏览器端口"),
                ), patch(
                    "core.cookie_sync.resolve_browser_ws_url_sync",
                    side_effect=AssertionError("未运行抖音爬虫时严禁连接调试浏览器"),
                ):
                    ctx1 = _make_ctx(
                        srv,
                        "POST",
                        f"/api/works/{row_id_1}/online-unfavorite",
                        body={"source": "douyin", "also_delete_local": True},
                    )
                    self.assertTrue(await handle_library_routes(ctx1))

                    ctx2 = _make_ctx(
                        srv,
                        "POST",
                        "/api/works/batch-online-unfavorite",
                        body={"source": "douyin", "ids": [row_id_2], "also_delete_local": False, "throttle_sec": 0},
                    )
                    self.assertTrue(await handle_library_routes(ctx2))

            asyncio.run(_run_routes())

            st1, body1 = srv.responses[0]
            self.assertEqual(st1, 200)
            self.assertTrue(body1["ok"])
            self.assertTrue(body1["queued"])
            self.assertTrue(body1["deleted_local"])
            self.assertEqual(body1["removed_disk_files"], 2)  # 图片 + 伴随音频均被清理
            self.assertFalse(os.path.exists(os.path.join(lib_root, "收藏夹", "美食", "7500000001-0.jpg")))
            self.assertFalse(os.path.exists(os.path.join(lib_root, "收藏夹", "美食", "7500000001-audio.mp3")))

            st2, body2 = srv.responses[1]
            self.assertEqual(st2, 200)
            self.assertTrue(body2["ok"])
            self.assertEqual(len(body2["succeeded"]), 1)
            self.assertTrue(body2["succeeded"][0]["queued"])

            det2 = db.get_work_detail(row_id_2)
            self.assertIsNotNone(det2)
            self.assertIn("online_unfavorited", det2["extra_metadata"])

            q_items = load_douyin_pending_unfavorites(os.path.join(pdir, "data", "pending_unfavorite.json"))
            self.assertEqual([it["aweme_id"] for it in q_items], ["7500000001", "7500000002"])
            hub.close_all()

    def test_05_audio_streaming_206_range_and_head(self):
        with tempfile.TemporaryDirectory() as td:
            lib_root = os.path.join(td, "douyin_lib")
            creator_dir = os.path.join(lib_root, "测试作者(MS4wLjABAAAAauthor01)")
            os.makedirs(creator_dir, exist_ok=True)
            mp3_bytes = b"ID3" + b"0123456789ABCDEF" * 4
            m4a_bytes = b"\x00\x00\x00\x1cftypM4A " + b"AUDIO_PAYLOAD_M4A" * 3
            with open(os.path.join(creator_dir, "7600000001-0.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff\xe0img")
            with open(os.path.join(creator_dir, "7600000001-audio.mp3"), "wb") as f:
                f.write(mp3_bytes)
            with open(os.path.join(creator_dir, "7600000002-0.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff\xe0img2")
            with open(os.path.join(creator_dir, "7600000002-audio.m4a"), "wb") as f:
                f.write(m4a_bytes)
            with open(os.path.join(creator_dir, "7600000003-0.mp4"), "wb") as f:
                f.write(b"fake_video")

            srv = PhanesDBCoreServer(host="127.0.0.1", http_port=0, ws_port=0, auto_scan_on_start=False)
            dy_db = MediaDatabase(os.path.join(td, "douyin.db"), library_root=lib_root)
            srv.db.register_db("douyin", dy_db, library_root=lib_root)
            dy_db.upsert_crawled_works_batch(
                [
                    {
                        "source": "douyin",
                        "work_id": "7600000001",
                        "creator_handle": "MS4wLjABAAAAauthor01",
                        "creator_display_name": "测试作者",
                        "folder_rel_path": "测试作者(MS4wLjABAAAAauthor01)",
                        "library_root": lib_root,
                        "extra_metadata": {
                            "post_type": "images",
                            "audio": {"rel_path": "测试作者(MS4wLjABAAAAauthor01)/7600000001-audio.mp3"},
                        },
                        "media_files": [
                            {"media_index": 0, "rel_path": "测试作者(MS4wLjABAAAAauthor01)/7600000001-0.jpg", "media_type": "image", "width": 600, "height": 800}
                        ],
                    },
                    {
                        "source": "douyin",
                        "work_id": "7600000002",
                        "creator_handle": "MS4wLjABAAAAauthor01",
                        "creator_display_name": "测试作者",
                        "folder_rel_path": "测试作者(MS4wLjABAAAAauthor01)",
                        "library_root": lib_root,
                        "extra_metadata": {
                            "post_type": "live_images",
                            "audio": {"rel_path": "测试作者(MS4wLjABAAAAauthor01)/7600000002-audio.m4a"},
                        },
                        "media_files": [
                            {"media_index": 0, "rel_path": "测试作者(MS4wLjABAAAAauthor01)/7600000002-0.jpg", "media_type": "image", "width": 600, "height": 800}
                        ],
                    },
                    {
                        "source": "douyin",
                        "work_id": "7600000003",
                        "creator_handle": "MS4wLjABAAAAauthor01",
                        "creator_display_name": "测试作者",
                        "folder_rel_path": "测试作者(MS4wLjABAAAAauthor01)",
                        "library_root": lib_root,
                        "extra_metadata": {"post_type": "video"},
                        "media_files": [
                            {"media_index": 0, "rel_path": "测试作者(MS4wLjABAAAAauthor01)/7600000003-0.mp4", "media_type": "video", "width": 1080, "height": 1920}
                        ],
                    },
                ]
            )
            w_map = {
                r["work_id"]: int(r["id"])
                for r in dy_db._get_conn().execute("SELECT id, work_id FROM works").fetchall()
            }

            async def _run_http():
                await srv.start()
                try:
                    async with httpx.AsyncClient(base_url=srv.base_url, trust_env=False) as client:
                        # 1. GET 全量 MP3
                        r_mp3 = await client.get(f"/api/audio/{w_map['7600000001']}?source=douyin")
                        self.assertEqual(r_mp3.status_code, 200)
                        self.assertEqual(r_mp3.headers.get("content-type"), "audio/mpeg")
                        self.assertEqual(r_mp3.headers.get("accept-ranges"), "bytes")
                        self.assertEqual(r_mp3.content, mp3_bytes)

                        # 2. HTTP 206 Partial Content Range
                        r_range = await client.get(
                            f"/api/audio/{w_map['7600000001']}?source=douyin",
                            headers={"Range": "bytes=0-9"},
                        )
                        self.assertEqual(r_range.status_code, 206)
                        self.assertEqual(r_range.headers.get("content-range"), f"bytes 0-9/{len(mp3_bytes)}")
                        self.assertEqual(r_range.content, mp3_bytes[:10])

                        # 3. HEAD M4A
                        r_head = await client.head(f"/api/audio/{w_map['7600000002']}?source=douyin")
                        self.assertEqual(r_head.status_code, 200)
                        self.assertEqual(r_head.headers.get("content-type"), "audio/mp4")
                        self.assertEqual(int(r_head.headers.get("content-length") or 0), len(m4a_bytes))
                        self.assertEqual(r_head.content, b"")

                        # 4. 无伴随音频的作品返回 404
                        r_404 = await client.get(f"/api/audio/{w_map['7600000003']}?source=douyin")
                        self.assertEqual(r_404.status_code, 404)
                finally:
                    await srv.stop()

            asyncio.run(_run_http())

    def test_06_scanner_nested_favorites_audio_reconcile_and_has_audio(self):
        with tempfile.TemporaryDirectory() as td:
            lib_root = os.path.join(td, "douyin_lib")
            fav_dir = os.path.join(lib_root, "收藏夹", "国风壁纸")
            creator_dir = os.path.join(lib_root, "画师甲(MS4wLjABAAAAartist001)")
            os.makedirs(fav_dir, exist_ok=True)
            os.makedirs(creator_dir, exist_ok=True)

            # 收藏夹图文 + mp3
            with open(os.path.join(fav_dir, "7700000001-0.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff\xe0favimg")
            with open(os.path.join(fav_dir, "7700000001-audio.mp3"), "wb") as f:
                f.write(b"ID3favbgm")

            # 创作者目录同作品副本（验证删除单边不误删跨文件夹副本）+ 常规无伴随音频视频
            with open(os.path.join(creator_dir, "7700000001-0.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff\xe0creatorimg")
            with open(os.path.join(creator_dir, "7700000001-audio.mp3"), "wb") as f:
                f.write(b"ID3creatorbgm")
            with open(os.path.join(creator_dir, "7700000002-0.mp4"), "wb") as f:
                f.write(b"0000ftypmp42video")

            db = MediaDatabase(os.path.join(td, "douyin.db"), library_root=lib_root)
            # 先预置一条爬虫创建的 favorites_9988 收藏夹记录，验证扫盘按 folder_rel_path 复用而不重复建行
            db.upsert_creator_profile(
                {
                    "source": "douyin",
                    "handle": "favorites_9988",
                    "display_name": "国风壁纸",
                    "folder_rel_path": "收藏夹/国风壁纸",
                    "group_name": "收藏夹",
                    "group_type": "favorites",
                    "favcat_name": "国风壁纸",
                    "library_root": lib_root,
                }
            )

            res = db.scan_library_folder("douyin", lib_root, probe_dimensions=False)
            self.assertTrue(res["ok"])

            creators = db._get_conn().execute("SELECT id, handle, folder_rel_path, group_type FROM creators ORDER BY id").fetchall()
            self.assertEqual(len(creators), 2)
            handles = {r["handle"]: dict(r) for r in creators}
            self.assertIn("favorites_9988", handles)
            self.assertIn("MS4wLjABAAAAartist001", handles)

            # 检查列表轻量 has_audio 与 source_url 回填
            stream_fav = db.query_works_stream(creator_id=handles["favorites_9988"]["id"], source="douyin")
            self.assertEqual(stream_fav["total"], 1)
            self.assertTrue(stream_fav["items"][0]["has_audio"])
            det_fav = db.get_work_detail(stream_fav["items"][0]["id"])
            self.assertTrue(det_fav["has_audio"])
            self.assertEqual(det_fav["source_url"], "https://www.douyin.com/note/7700000001")
            self.assertEqual(det_fav["extra_metadata"]["audio"]["rel_path"], "收藏夹/国风壁纸/7700000001-audio.mp3")

            stream_art = db.query_works_stream(creator_id=handles["MS4wLjABAAAAartist001"]["id"], source="douyin")
            by_wid = {it["work_id"]: it for it in stream_art["items"]}
            self.assertTrue(by_wid["7700000001"]["has_audio"])
            self.assertFalse(by_wid["7700000002"]["has_audio"])
            det_vid = db.get_work_detail(by_wid["7700000002"]["id"])
            self.assertEqual(det_vid["source_url"], "https://www.douyin.com/video/7700000002")

            # 验证全局流（creator_id=None）也正确返回 has_audio
            stream_all = db.query_works_stream(source="douyin")
            all_by_wid = {it["work_id"]: it for it in stream_all["items"]}
            self.assertTrue(all_by_wid["7700000001"]["has_audio"])
            self.assertFalse(all_by_wid["7700000002"]["has_audio"])

            # 验证删除收藏夹内作品只删收藏夹音频，不误删创作者目录的音频副本
            del_res = db.delete_work(stream_fav["items"][0]["id"], delete_disk_files=True)
            self.assertEqual(del_res["removed_disk_files"], 2)
            self.assertFalse(os.path.exists(os.path.join(fav_dir, "7700000001-audio.mp3")))
            self.assertTrue(os.path.exists(os.path.join(creator_dir, "7700000001-audio.mp3")))

            # 验证手动删掉创作者目录音频后再扫盘，自动清理 extra_metadata.audio 且 has_audio 变为 False
            os.remove(os.path.join(creator_dir, "7700000001-audio.mp3"))
            db.scan_library_folder("douyin", lib_root, probe_dimensions=False)
            det_after = db.get_work_detail(by_wid["7700000001"]["id"])
            self.assertFalse(det_after["has_audio"])
            self.assertNotIn("audio", det_after["extra_metadata"])

            # 验证 blacklist_works 同样清理伴随音频
            with open(os.path.join(creator_dir, "7700000001-audio.m4a"), "wb") as f:
                f.write(b"\x00\x00\x00\x1cftypM4A ")
            db.scan_library_folder("douyin", lib_root, probe_dimensions=False)
            bl_res = db.blacklist_works([by_wid["7700000001"]["id"]], delete_disk_files=True, reason="test")
            self.assertEqual(bl_res["removed_disk_files"], 2)
            self.assertFalse(os.path.exists(os.path.join(creator_dir, "7700000001-0.jpg")))
            self.assertFalse(os.path.exists(os.path.join(creator_dir, "7700000001-audio.m4a")))
            self.assertTrue(db.is_work_blacklisted("douyin", "7700000001"))

            db.close_all()

    def test_07_ingest_preserves_extra_metadata_and_sibling_audio_paths(self):
        with tempfile.TemporaryDirectory() as td:
            lib_root = os.path.join(td, "douyin_lib")
            db = MediaDatabase(os.path.join(td, "douyin.db"), library_root=lib_root)

            # 同一作品先入库收藏夹（带收藏夹音频路径），并打上 online_unfavorited 标记
            db.upsert_crawled_works_batch(
                [
                    {
                        "source": "douyin",
                        "work_id": "7800000001",
                        "creator_handle": "favorites_1",
                        "folder_rel_path": "收藏夹/精选",
                        "library_root": lib_root,
                        "extra_metadata": {
                            "post_type": "images",
                            "audio": {"rel_path": "收藏夹/精选/7800000001-audio.mp3", "title": "SongA"},
                        },
                        "media_files": [
                            {"media_index": 0, "rel_path": "收藏夹/精选/7800000001-0.jpg", "media_type": "image", "width": 500, "height": 500}
                        ],
                    }
                ]
            )
            fav_wid = int(db._get_conn().execute("SELECT id FROM works WHERE work_id = '7800000001'").fetchone()["id"])
            db.patch_work_extra_metadata(fav_wid, {"online_unfavorited": {"at": 1700000000, "results": {"collect": "removed"}}})

            # 随后同一作品在创作者目录入库，不能覆盖收藏夹行的 audio.rel_path 和 online_unfavorited
            db.upsert_crawled_works_batch(
                [
                    {
                        "source": "douyin",
                        "work_id": "7800000001",
                        "creator_handle": "MS4wLjABAAAAcreator99",
                        "folder_rel_path": "创作者(MS4wLjABAAAAcreator99)",
                        "library_root": lib_root,
                        "extra_metadata": {
                            "post_type": "images",
                            "audio": {"rel_path": "创作者(MS4wLjABAAAAcreator99)/7800000001-audio.mp3", "title": "SongA"},
                        },
                        "media_files": [
                            {"media_index": 0, "rel_path": "创作者(MS4wLjABAAAAcreator99)/7800000001-0.jpg", "media_type": "image", "width": 500, "height": 500}
                        ],
                    }
                ]
            )

            det_fav = db.get_work_detail(fav_wid)
            self.assertEqual(det_fav["extra_metadata"]["audio"]["rel_path"], "收藏夹/精选/7800000001-audio.mp3")
            self.assertIn("online_unfavorited", det_fav["extra_metadata"])
            db.close_all()

    def test_08_douyin_media_type_filter_four_post_types_and_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            lib_root = os.path.join(td, "douyin_lib")
            db = MediaDatabase(os.path.join(td, "douyin.db"), library_root=lib_root)

            batch = [
                # 1. 纯静态图 (images)
                {
                    "source": "douyin",
                    "work_id": "7900000001",
                    "creator_handle": "favorites_filter",
                    "folder_rel_path": "收藏夹/筛选测试",
                    "library_root": lib_root,
                    "extra_metadata": {
                        "post_type": "images",
                        "audio": {"rel_path": "收藏夹/筛选测试/7900000001-audio.mp3"},
                    },
                    "media_files": [
                        {"media_index": 0, "rel_path": "收藏夹/筛选测试/7900000001-0.jpg", "media_type": "image", "width": 500, "height": 500}
                    ],
                },
                # 2. 常规视频 (video)
                {
                    "source": "douyin",
                    "work_id": "7900000002",
                    "creator_handle": "favorites_filter",
                    "folder_rel_path": "收藏夹/筛选测试",
                    "library_root": lib_root,
                    "extra_metadata": {"post_type": "video"},
                    "media_files": [
                        {"media_index": 0, "rel_path": "收藏夹/筛选测试/7900000002-0.mp4", "media_type": "video", "width": 720, "height": 1280}
                    ],
                },
                # 3. 图文视频 / 实况 (live_images)
                {
                    "source": "douyin",
                    "work_id": "7900000003",
                    "creator_handle": "favorites_filter",
                    "folder_rel_path": "收藏夹/筛选测试",
                    "library_root": lib_root,
                    "extra_metadata": {
                        "post_type": "live_images",
                        "audio": {"rel_path": "收藏夹/筛选测试/7900000003-audio.mp3"},
                    },
                    "media_files": [
                        {"media_index": 0, "rel_path": "收藏夹/筛选测试/7900000003-0.jpg", "media_type": "image", "width": 600, "height": 800},
                        {"media_index": 1, "rel_path": "收藏夹/筛选测试/7900000003-1.mp4", "media_type": "video", "width": 600, "height": 800},
                    ],
                },
                # 4. 纯文字 (text)
                {
                    "source": "douyin",
                    "work_id": "7900000004",
                    "creator_handle": "favorites_filter",
                    "folder_rel_path": "收藏夹/筛选测试",
                    "library_root": lib_root,
                    "extra_metadata": {
                        "post_type": "text",
                        "audio": {"rel_path": "收藏夹/筛选测试/7900000004-audio.mp3"},
                    },
                    "media_files": [
                        {"media_index": 0, "rel_path": "收藏夹/筛选测试/7900000004-0.jpg", "media_type": "image", "width": 500, "height": 700}
                    ],
                },
                # 5. 无 post_type 的历史扫盘图片（应兜底归入 image）
                {
                    "source": "douyin",
                    "work_id": "7900000005",
                    "creator_handle": "favorites_filter",
                    "folder_rel_path": "收藏夹/筛选测试",
                    "library_root": lib_root,
                    "extra_metadata": {},
                    "media_files": [
                        {"media_index": 0, "rel_path": "收藏夹/筛选测试/7900000005-0.jpg", "media_type": "image", "width": 500, "height": 500}
                    ],
                },
                # 6. 无 post_type 的历史扫盘常规视频（无伴随音频，应兜底归入 video）
                {
                    "source": "douyin",
                    "work_id": "7900000006",
                    "creator_handle": "favorites_filter",
                    "folder_rel_path": "收藏夹/筛选测试",
                    "library_root": lib_root,
                    "extra_metadata": {},
                    "media_files": [
                        {"media_index": 0, "rel_path": "收藏夹/筛选测试/7900000006-0.mp4", "media_type": "video", "width": 720, "height": 1280}
                    ],
                },
                # 7. 无 post_type 的历史扫盘实况图文（有视频+有伴随音频，应兜底归入 live_images）
                {
                    "source": "douyin",
                    "work_id": "7900000007",
                    "creator_handle": "favorites_filter",
                    "folder_rel_path": "收藏夹/筛选测试",
                    "library_root": lib_root,
                    "extra_metadata": {
                        "audio": {"rel_path": "收藏夹/筛选测试/7900000007-audio.mp3"},
                    },
                    "media_files": [
                        {"media_index": 0, "rel_path": "收藏夹/筛选测试/7900000007-0.mp4", "media_type": "video", "width": 720, "height": 1280}
                    ],
                },
            ]
            db.upsert_crawled_works_batch(batch)
            creator_id = int(db._get_conn().execute("SELECT id FROM creators WHERE handle = 'favorites_filter'").fetchone()["id"])

            def _ids(mtype: str, src: str | None = "douyin") -> set[str]:
                res = db.query_works_stream(creator_id=creator_id, source=src, media_type=mtype)
                return {it["work_id"] for it in res["items"]}

            self.assertEqual(len(_ids("all")), 7)
            self.assertEqual(_ids("image"), {"7900000001", "7900000005"})
            self.assertEqual(_ids("video"), {"7900000002", "7900000006"})
            self.assertEqual(_ids("live_images"), {"7900000003", "7900000007"})
            self.assertEqual(_ids("text"), {"7900000004"})

            # 跨源全局流（source=None）保持通用 has_video 过滤语义
            self.assertEqual(_ids("image", src=None), {"7900000001", "7900000004", "7900000005"})
            self.assertEqual(_ids("video", src=None), {"7900000002", "7900000003", "7900000006", "7900000007"})
            db.close_all()


class TestDouyinRunningCrawlerUnfavReuse(unittest.IsolatedAsyncioTestCase):
    async def test_plugin_manager_request_douyin_unfavorite_rpc_and_exit_cleanup(self) -> None:
        from core.plugin_manager import PluginManager

        with tempfile.TemporaryDirectory() as td:
            db = MultiSourceDatabaseHub()
            db.register_db("douyin", os.path.join(td, "douyin.db"), library_root=os.path.join(td, "lib"))
            thumbs = ThumbnailService(os.path.join(td, "thumbs"), os.path.join(td, "avatars"))
            try:
                pm = PluginManager(os.path.join(PROJECT_ROOT, "plugins"), db, thumbs)

                plugin = pm.get_plugin("douyin")
                inst = plugin.get_instance("default", create=True)
                written: list[bytes] = []

                class _FakeStdin:
                    def write(self, data: bytes) -> None:
                        written.append(data)

                    async def drain(self) -> None:
                        pass

                class _FakeProc:
                    def __init__(self) -> None:
                        self.returncode = None
                        self.stdin = _FakeStdin()
                        self.stdout = None
                        self.stderr = None

                    async def wait(self) -> int:
                        self.returncode = 0
                        return 0

                proc = _FakeProc()
                inst.process = proc
                self.assertTrue(pm.has_running_instance("douyin"))

                # 1. 发送 UNFAVORITE 并通过 douyin_unfavorite_result 事件完成
                rpc_task = asyncio.create_task(
                    pm.request_plugin_rpc(
                        "douyin",
                        "UNFAVORITE",
                        {"aweme_id": "7300001001", "aweme_type": 68, "uid": "10086"},
                        "douyin_unfavorite_result",
                    )
                )
                await asyncio.sleep(0.02)
                self.assertEqual(len(written), 1)
                cmd_line = written[0].decode("utf-8").strip()
                self.assertTrue(cmd_line.startswith("UNFAVORITE "))
                payload = json.loads(cmd_line[len("UNFAVORITE ") :])
                self.assertEqual(payload["aweme_id"], "7300001001")
                self.assertEqual(payload["aweme_type"], 68)
                self.assertEqual(payload["uid"], "10086")

                await pm._handle_plugin_event(
                    plugin,
                    inst,
                    {
                        "type": "douyin_unfavorite_result",
                        "data": {
                            "req_id": payload["req_id"],
                            "aweme_id": "7300001001",
                            "ok": True,
                            "status_code": 0,
                            "message": "",
                        },
                    },
                )
                rpc_res = await asyncio.wait_for(rpc_task, timeout=1.0)
                self.assertTrue(rpc_res["ok"])
                self.assertEqual(rpc_res["status_code"], 0)
                self.assertEqual(rpc_res["message"], "")

                # 2. 子进程中途退出时，未完成的 RPC Future 立即结算为 crawler_exited
                class _EOFStdout:
                    async def readline(self) -> bytes:
                        return b""

                proc.stdout = _EOFStdout()
                rpc_task2 = asyncio.create_task(
                    pm.request_plugin_rpc(
                        "douyin",
                        "UNFAVORITE",
                        {"aweme_id": "7300001002", "aweme_type": 0, "uid": ""},
                        "douyin_unfavorite_result",
                        timeout=10.0,
                    )
                )
                await asyncio.sleep(0.02)
                await pm._read_stdout_loop(plugin, inst, proc)
                rpc_res2 = await asyncio.wait_for(rpc_task2, timeout=1.0)
                self.assertFalse(rpc_res2["ok"])
                self.assertEqual(rpc_res2["status_code"], -1)
                self.assertEqual(rpc_res2["message"], "crawler_exited")
            finally:
                db.close_all()

    async def test_single_and_batch_routes_reuse_running_douyin_crawler(self) -> None:
        from unittest import mock
        from core.routes import RequestContext
        from core.routes.library import handle_library_routes
        from core.routes.work_actions import handle_batch_online_unfavorite

        with tempfile.TemporaryDirectory() as td:
            lib_root = os.path.join(td, "douyin_lib")
            os.makedirs(os.path.join(lib_root, "收藏夹", "默认收藏"), exist_ok=True)
            for aid in ("7990001001", "7990001002", "7990001003"):
                with open(os.path.join(lib_root, "收藏夹", "默认收藏", f"{aid}-0.jpg"), "wb") as f:
                    f.write(b"img")

            db = MultiSourceDatabaseHub()
            db.register_db("douyin", os.path.join(td, "douyin.db"), library_root=lib_root)
            db.upsert_crawled_works_batch(
                [
                    {
                        "source": "douyin",
                        "work_id": aid,
                        "creator_handle": "favorites",
                        "folder_rel_path": "收藏夹/默认收藏",
                        "library_root": lib_root,
                        "extra_metadata": {"aweme_type": 68, "post_type": "images"},
                        "media_files": [
                            {"media_index": 0, "rel_path": f"收藏夹/默认收藏/{aid}-0.jpg", "media_type": "image", "width": 100, "height": 100}
                        ],
                    }
                    for aid in ("7990001001", "7990001002", "7990001003")
                ]
            )
            dy_db = db.get_db("douyin")
            rows = dy_db._get_conn().execute("SELECT id, work_id FROM works ORDER BY work_id").fetchall()
            id_map = {str(r["work_id"]): int(r["id"]) for r in rows}

            plugin_dir = os.path.join(td, "dy_plugin")
            os.makedirs(os.path.join(plugin_dir, "data"), exist_ok=True)
            rpc_calls: list[tuple[str, int, str]] = []
            rpc_ok_flag = True

            class _FakePlugin:
                def __init__(self) -> None:
                    self.id = "douyin"
                    self.plugin_dir = plugin_dir
                    self.manifest = {"id": "douyin", "supports_online_unfavorite": True}

                def load_config(self) -> dict:
                    return {"auth": {"uid": "7788"}, "browser": {"chrome_debug_addr": "127.0.0.1:9222"}, "paths": {}}

                def get_hooks(self):
                    return load_plugin_hooks_by_id("douyin")

            class _FakePM:
                def get_plugin(self, source: str):
                    return _FakePlugin()

                def has_running_instance(self, plugin_id: str) -> bool:
                    return plugin_id == "douyin"

                async def request_plugin_rpc(
                    self,
                    plugin_id: str,
                    command: str,
                    payload: dict,
                    result_event: str,
                    *,
                    timeout: float = 20.0,
                ) -> dict:
                    rpc_calls.append(
                        (
                            str(payload.get("aweme_id") or ""),
                            int(payload.get("aweme_type") or 0),
                            str(payload.get("uid") or ""),
                        )
                    )
                    if rpc_ok_flag:
                        return {"ok": True, "status_code": 0, "message": ""}
                    return {"ok": False, "status_code": -1, "message": "crawler_exited"}

            class _FakeServer:
                def __init__(self) -> None:
                    self.db = db
                    self.plugin_manager = _FakePM()
                    self.broadcasts: list[dict] = []
                    self.sent: list[tuple[int, dict]] = []

                def broadcast_sync(self, msg: dict) -> None:
                    self.broadcasts.append(msg)

                async def _send_json(self, _writer, data, *, status=200, keep_alive=False, cors_origin=None) -> None:
                    self.sent.append((status, data))

            srv = _FakeServer()

            def _make_ctx(method: str, path: str, body: dict):
                srv.sent.clear()
                ctx = RequestContext(
                    server=srv,
                    method=method,
                    path=path,
                    qs={},
                    headers={},
                    body_bytes=json.dumps(body).encode("utf-8"),
                    writer=None,
                    keep_alive=False,
                )
                return ctx, srv.sent

            try:
                with mock.patch(
                    "core.plugin_manager.helpers.probe_chrome_port_passive",
                    side_effect=AssertionError("主后端严禁探测调试浏览器端口"),
                ), mock.patch(
                    "core.cookie_sync.resolve_browser_ws_url_sync",
                    side_effect=AssertionError("主后端严禁直连调试浏览器"),
                ):
                    # 1. 单作品在线取消收藏 -> 复用爬虫 RPC 即时成功
                    ctx1, sent1 = _make_ctx(
                        "POST",
                        f"/api/works/{id_map['7990001001']}/online-unfavorite",
                        {"source": "douyin", "also_delete_local": False},
                    )
                    handled = await handle_library_routes(ctx1)
                    self.assertTrue(handled)
                    self.assertEqual(sent1[0][0], 200)
                    self.assertEqual(sent1[0][1]["mode"], "instant")

                    # 2. 批量在线取消收藏 -> 复用爬虫 RPC 即时成功，不连接 dy_session
                    ctx2, sent2 = _make_ctx(
                        "POST",
                        "/api/works/batch-online-unfavorite",
                        {
                            "source": "douyin",
                            "ids": [id_map["7990001002"]],
                            "also_delete_local": False,
                            "throttle_sec": 0,
                        },
                    )
                    await handle_batch_online_unfavorite(ctx2)
                    self.assertEqual(sent2[0][0], 200)
                    self.assertFalse(sent2[0][1]["succeeded"][0]["queued"])
                    self.assertEqual(sent2[0][1]["succeeded"][0]["results"], {"collect": "removed"})

                    # 3. 即使运行中 RPC 失败，也不得另起 CDP 弹窗，而是自动降级入待办队列
                    rpc_ok_flag = False
                    ctx3, sent3 = _make_ctx(
                        "POST",
                        "/api/works/batch-online-unfavorite",
                        {
                            "source": "douyin",
                            "ids": [id_map["7990001003"]],
                            "also_delete_local": False,
                            "throttle_sec": 0,
                        },
                    )
                    await handle_batch_online_unfavorite(ctx3)
                    self.assertEqual(sent3[0][0], 200)
                    self.assertTrue(sent3[0][1]["succeeded"][0]["queued"])
                    self.assertEqual(sent3[0][1]["succeeded"][0]["results"], {"collect": "queued"})

                self.assertEqual(
                    rpc_calls,
                    [
                        ("7990001001", 68, "7788"),
                        ("7990001002", 68, "7788"),
                        ("7990001003", 68, "7788"),
                    ],
                )
                q_items = load_douyin_pending_unfavorites(os.path.join(plugin_dir, "data", "pending_unfavorite.json"))
                self.assertEqual([it["aweme_id"] for it in q_items], ["7990001003"])
            finally:
                db.close_all()

    def test_12_douyin_short_link_extract_and_resolve(self):
        """抖音分享口令短链提取、单/多跳 302 解析、路由集成及故障注入测试。"""
        share_text = (
            "9- 长按复制此条消息，打开抖音搜索，查看TA的更多作品。 "
            "https://v.douyin.com/DemoShort01/ 1@1.com :0pm"
        )
        self.assertEqual(extract_douyin_short_urls(share_text), ["https://v.douyin.com/DemoShort01/"])
        self.assertEqual(
            extract_douyin_short_urls(
                "https://v.douyin.com/user/MS4wLjABAAAAalpha1234567890 "
                "https://v.douyin.com/AbCd1234/。 v.douyin.com/AbCd1234"
            ),
            ["https://v.douyin.com/AbCd1234/"],
        )

        sec_uid_1 = "MS4wLjABAAAAExampleCreator00001111222233334444555566667777888899990000"
        sec_uid_2 = "MS4wLjABAAAAmultiHopCreator99887766"
        direct_uid = "MS4wLjABAAAAdirectUser11223344"

        def _mock_handler(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            if u == "https://v.douyin.com/DemoShort01/":
                return httpx.Response(
                    302,
                    headers={
                        "Location": (
                            f"https://www.iesdouyin.com/share/user/{sec_uid_1}"
                            f"?sec_uid={sec_uid_1}&from_ssr=1"
                        )
                    },
                )
            if u == "https://v.douyin.com/multiHop1/":
                return httpx.Response(302, headers={"Location": "https://m.douyin.com/redirect/step2"})
            if u == "https://m.douyin.com/redirect/step2":
                return httpx.Response(302, headers={"Location": f"https://www.douyin.com/user/{sec_uid_2}"})
            if u == "https://v.douyin.com/videoOnly1/":
                return httpx.Response(
                    302,
                    headers={"Location": "https://www.iesdouyin.com/share/video/7400001122334455667/"},
                )
            if u == "https://v.douyin.com/timeout01/":
                raise httpx.ConnectTimeout("connect timed out")
            if u == "https://v.douyin.com/evilRedir/":
                return httpx.Response(302, headers={"Location": "https://evil.example.com/user/MS4wLjABAAAAfake"})
            if u == "https://v.douyin.com/loop00001/":
                return httpx.Response(302, headers={"Location": "https://m.douyin.com/loop"})
            if u == "https://m.douyin.com/loop":
                return httpx.Response(302, headers={"Location": "https://m.douyin.com/loop"})
            return httpx.Response(404)

        async def _run_cases():
            transport = httpx.MockTransport(_mock_handler)
            async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
                # 1. 完整分享口令正常解析
                res1 = await resolve_douyin_target_input(share_text, client=client)
                self.assertEqual(res1["targets"], [sec_uid_1])
                self.assertEqual(res1["failed"], [])

                # 2. 混合直出 sec_user_id + 多跳短链 + 故障注入（视频短链 / 超时 / 跨站重定向 / 重定向循环）
                mixed_text = "\n".join(
                    [
                        f"https://www.douyin.com/user/{direct_uid}",
                        share_text,
                        "https://v.douyin.com/multiHop1/",
                        "https://v.douyin.com/videoOnly1/",
                        "https://v.douyin.com/timeout01/",
                        "https://v.douyin.com/evilRedir/",
                        "https://v.douyin.com/loop00001/",
                    ]
                )
                res2 = await resolve_douyin_target_input(mixed_text, client=client)
                self.assertEqual(res2["targets"], [direct_uid, sec_uid_1, sec_uid_2])
                failed_by_url = {it["url"]: it["reason"] for it in res2["failed"]}
                self.assertEqual(failed_by_url["https://v.douyin.com/videoOnly1/"], "not_creator_link")
                self.assertEqual(failed_by_url["https://v.douyin.com/timeout01/"], "timeout")
                self.assertEqual(failed_by_url["https://v.douyin.com/evilRedir/"], "untrusted_redirect")
                self.assertEqual(failed_by_url["https://v.douyin.com/loop00001/"], "unrecognized")

            # 3. 路由 POST /api/plugins/douyin/resolve-targets 集成验证
            fake_plugin = _FakePlugin(
                manifest={"id": "douyin", "source": "douyin"},
                config={"downloader": {"proxy": "http://127.0.0.1:7890"}},
            )
            fake_plugin.id = "douyin"
            fake_srv = SimpleNamespace(
                plugin_manager=SimpleNamespace(get_plugin=lambda pid: fake_plugin),
            )
            sent: list[tuple[int, dict]] = []

            async def _send_json(payload: dict, status: int = 200):
                sent.append((status, payload))

            ctx = SimpleNamespace(
                server=fake_srv,
                path="/api/plugins/douyin/resolve-targets",
                method="POST",
                json_body=lambda: {"text": share_text},
                send_json=_send_json,
            )
            with patch(
                "plugins.douyin.core_hooks.resolve_douyin_target_input",
                new=AsyncMock(
                    return_value={
                        "targets": [sec_uid_1],
                        "resolved": [{"url": "https://v.douyin.com/DemoShort01/", "sec_user_id": sec_uid_1}],
                        "failed": [],
                    }
                ),
            ) as mock_resolve:
                handled = await handle_plugin_routes(ctx)
                self.assertTrue(handled)
                mock_resolve.assert_awaited_once_with(
                    share_text,
                    proxy="http://127.0.0.1:7890",
                    use_system_proxy=True,
                )
            self.assertEqual(sent[0][0], 200)
            self.assertEqual(sent[0][1]["targets"], [sec_uid_1])

        asyncio.run(_run_cases())

    def test_hook_loader_exports_move_favorite_context(self):
        from core.plugin_manager import hook_loader

        self.assertIn("MoveFavoriteContext", hook_loader.__all__)

    def test_sync_collects_log_follows_browser_probe_capability(self):
        with tempfile.TemporaryDirectory() as td:
            plugins_root = os.path.join(td, "plugins")

            # 非浏览器插件（supports_browser_probe: false）
            api_dir = os.path.join(plugins_root, "api_collects")
            os.makedirs(api_dir, exist_ok=True)
            with open(os.path.join(api_dir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "id": "api_collects",
                        "source": "api_collects",
                        "name": "ApiCollects",
                        "supports_collects_sync": True,
                        "supports_browser_probe": False,
                        "modes": [{"id": "update", "title": "增量"}],
                    },
                    f,
                )
            with open(os.path.join(api_dir, "default_config.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "run_mode": "update",
                        "paths": {"library_path": ""},
                        "crawler": {"known_collects": []},
                    },
                    f,
                )
            with open(os.path.join(api_dir, "core_hooks.py"), "w", encoding="utf-8") as f:
                f.write(
                    "async def sync_collects(cfg, plugin_dir, **kwargs):\n"
                    "    return {'collects': [{'id': 'c1', 'name': '默认分组'}]}\n"
                )

            # 抖音插件（supports_browser_probe: true）
            dy_dir = os.path.join(plugins_root, "douyin")
            os.makedirs(dy_dir, exist_ok=True)
            with open(os.path.join(dy_dir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "id": "douyin",
                        "source": "douyin",
                        "name": "Douyin",
                        "supports_collects_sync": True,
                        "supports_browser_probe": True,
                        "modes": [{"id": "update", "title": "增量"}],
                    },
                    f,
                )
            with open(os.path.join(dy_dir, "default_config.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "run_mode": "update",
                        "paths": {"library_path": ""},
                        "browser": {"chrome_debug_addr": "127.0.0.1:9333"},
                        "crawler": {"known_collects": []},
                    },
                    f,
                )
            with open(os.path.join(dy_dir, "core_hooks.py"), "w", encoding="utf-8") as f:
                f.write("from plugins.douyin.core_hooks import *\n")

            hub = MultiSourceDatabaseHub()
            try:
                thumbs = ThumbnailService(os.path.join(td, "t"), os.path.join(td, "a"))
                pm = PluginManager(plugins_root, hub, thumbs, broadcast_cb=lambda _msg: None)
                logged: list[tuple[str, str]] = []
                orig_append = pm._append_log

                def _capture_log(plugin, level, msg, instance=None):
                    logged.append((plugin.id, msg))
                    return orig_append(plugin, level, msg, instance=instance)

                async def _run():
                    with (
                        patch.object(pm, "_append_log", side_effect=_capture_log),
                        patch(
                            "plugins.douyin.core_hooks.fetch_douyin_collects_via_cdp",
                            new=AsyncMock(return_value=[{"id": "7401", "name": "灵感参考", "total_number": 3}]),
                        ),
                    ):
                        await pm.sync_plugin_collects("api_collects")
                        await pm.sync_plugin_collects("douyin")

                asyncio.run(_run())
            finally:
                hub.close_all()
            api_info_logs = [m for pid, m in logged if pid == "api_collects" and "正在" in m]
            dy_info_logs = [m for pid, m in logged if pid == "douyin" and "正在" in m]
            self.assertEqual(len(api_info_logs), 1)
            self.assertNotIn("Chrome", api_info_logs[0])
            self.assertIn("正在同步 ApiCollects 收藏夹分组列表...", api_info_logs[0])
            self.assertEqual(len(dy_info_logs), 1)
            self.assertIn("Chrome (127.0.0.1:9333", dy_info_logs[0])


if __name__ == "__main__":
    unittest.main()
