"""实时入库广播、手动停止防丢事件、抖音收藏夹目录复用与媒体缓存失效测试。"""

from __future__ import annotations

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

from core.db import MediaDatabase, MultiSourceDatabaseHub
from core.plugin_manager import PluginManager
from core.plugin_manager import event_processor as ep_mod
from core.plugin_manager.helpers import DEFAULT_INSTANCE_ID
from core.thumbs import ThumbnailService


def _create_dummy_plugin(plugins_root: str, pid: str = "douyin") -> str:
    pdir = os.path.join(plugins_root, pid)
    os.makedirs(pdir, exist_ok=True)
    with open(os.path.join(pdir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "id": pid,
                "source": pid,
                "name": "Douyin",
                "short_name": "Douyin",
                "badge": "DY",
                "entry": "plugin_runner.py",
                "config_file": "config.json",
                "schema_file": "config_schema.json",
                "db_file": f"data/{pid}.db",
                "library_path_key": "paths.library_path",
                "default_library_dir": f"PhanesDBDB/{pid}",
            },
            f,
            ensure_ascii=False,
        )
    with open(os.path.join(pdir, "default_config.json"), "w", encoding="utf-8") as f:
        json.dump({"paths": {"library_path": ""}}, f, ensure_ascii=False)
    with open(os.path.join(pdir, "config_schema.json"), "w", encoding="utf-8") as f:
        json.dump({"pages": []}, f, ensure_ascii=False)
    with open(os.path.join(pdir, "plugin_runner.py"), "w", encoding="utf-8") as f:
        f.write("print('ok')\n")
    return pdir


class _FakeStdin:
    def __init__(self, on_stop):
        self._on_stop = on_stop

    def write(self, data: bytes) -> None:
        if b"STOP" in data:
            self._on_stop()

    async def drain(self) -> None:
        return None


class _FakeProc:
    def __init__(self, lines: list[bytes]) -> None:
        self.pid = 42424
        self.returncode: int | None = None
        self._done = asyncio.Event()
        self._lines = list(lines)
        self.stdout = self._build_stdout()
        self.stderr = self._build_empty_stream()
        self.stdin = _FakeStdin(self._finish)

    def _build_stdout(self) -> asyncio.StreamReader:
        reader = asyncio.StreamReader()
        for line in self._lines:
            reader.feed_data(line)
        return reader

    def _build_empty_stream(self) -> asyncio.StreamReader:
        reader = asyncio.StreamReader()
        reader.feed_eof()
        return reader

    def _finish(self) -> None:
        if self.returncode is None:
            self.returncode = 0
            self.stdout.feed_eof()
            self._done.set()

    async def wait(self) -> int:
        await self._done.wait()
        assert self.returncode is not None
        return self.returncode

    def kill(self) -> None:
        self._finish()


class TestRealtimeLibrarySync(unittest.IsolatedAsyncioTestCase):
    async def test_works_batch_emits_throttled_library_updated_and_marks_dirty(self) -> None:
        orig_throttle = ep_mod._LIBRARY_UPDATE_THROTTLE_SEC
        ep_mod._LIBRARY_UPDATE_THROTTLE_SEC = 0.08
        try:
            with tempfile.TemporaryDirectory() as td:
                plugins_root = os.path.join(td, "plugins")
                lib_dir = os.path.join(td, "lib")
                col_dir = os.path.join(lib_dir, "收藏夹", "日常")
                os.makedirs(col_dir, exist_ok=True)
                for wid in ("7001", "7002"):
                    with open(os.path.join(col_dir, f"{wid}-0.mp4"), "wb") as f:
                        f.write(b"0" * 128)

                _create_dummy_plugin(plugins_root, "douyin")
                hub = MultiSourceDatabaseHub()
                thumbs = ThumbnailService(os.path.join(td, "thumbs"), os.path.join(td, "avatars"))
                ws_events: list[dict] = []
                dirty_calls = 0

                def _on_dirty() -> None:
                    nonlocal dirty_calls
                    dirty_calls += 1

                pm = PluginManager(
                    plugins_root,
                    hub,
                    thumbs,
                    broadcast_cb=ws_events.append,
                    on_library_changed=_on_dirty,
                )
                hub.set_library_root("douyin", lib_dir)
                plugin = pm.get_plugin("douyin")
                inst = plugin.get_instance(DEFAULT_INSTANCE_ID, create=True)

                def _payload(wid: str) -> dict:
                    return {
                        "items": [
                            {
                                "source": "douyin",
                                "work_id": wid,
                                "creator_handle": "favorites_100",
                                "creator_display_name": "日常",
                                "creator_group_name": "收藏夹",
                                "creator_group_type": "favorites",
                                "folder_rel_path": "收藏夹/日常",
                                "library_root": lib_dir,
                                "title": f"视频 {wid}",
                                "media_files": [
                                    {
                                        "media_index": 0,
                                        "rel_path": f"收藏夹/日常/{wid}-0.mp4",
                                        "media_type": "video",
                                        "width": 720,
                                        "height": 1280,
                                        "file_size": 128,
                                    }
                                ],
                            }
                        ]
                    }

                # 首次入库应立即发一次 library_updated
                await pm._handle_plugin_event(plugin, inst, {"type": "works_batch", "data": _payload("7001")})
                lib_evs_1 = [e for e in ws_events if e.get("type") == "library_updated"]
                self.assertEqual(len(lib_evs_1), 1)
                self.assertEqual(lib_evs_1[0].get("plugin_id"), "douyin")
                self.assertGreaterEqual(dirty_calls, 1)

                # 节流窗口内第二次入库不会立即刷屏，但会在尾刷延迟后补发一次
                await pm._handle_plugin_event(plugin, inst, {"type": "works_batch", "data": _payload("7002")})
                self.assertEqual(len([e for e in ws_events if e.get("type") == "library_updated"]), 1)
                await asyncio.sleep(0.14)
                self.assertEqual(len([e for e in ws_events if e.get("type") == "library_updated"]), 2)

                await pm.shutdown_all()
                thumbs.close()
                hub.close_all()
        finally:
            ep_mod._LIBRARY_UPDATE_THROTTLE_SEC = orig_throttle

    async def test_stop_plugin_drains_stdout_and_never_drops_library_updated(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plugins_root = os.path.join(td, "plugins")
            lib_dir = os.path.join(td, "lib")
            col_dir = os.path.join(lib_dir, "收藏夹", "精选")
            os.makedirs(col_dir, exist_ok=True)
            with open(os.path.join(col_dir, "8001-0.mp4"), "wb") as f:
                f.write(b"1" * 256)

            _create_dummy_plugin(plugins_root, "douyin")
            hub = MultiSourceDatabaseHub()
            thumbs = ThumbnailService(os.path.join(td, "thumbs"), os.path.join(td, "avatars"))
            ws_events: list[dict] = []
            pm = PluginManager(plugins_root, hub, thumbs, broadcast_cb=ws_events.append)
            hub.set_library_root("douyin", lib_dir)
            plugin = pm.get_plugin("douyin")
            inst = plugin.get_instance(DEFAULT_INSTANCE_ID, create=True)

            ev_line = (
                "@@EVENT@@"
                + json.dumps(
                    {
                        "type": "works_batch",
                        "data": {
                            "items": [
                                {
                                    "source": "douyin",
                                    "work_id": "8001",
                                    "creator_handle": "favorites_200",
                                    "creator_display_name": "精选",
                                    "creator_group_name": "收藏夹",
                                    "creator_group_type": "favorites",
                                    "folder_rel_path": "收藏夹/精选",
                                    "library_root": lib_dir,
                                    "title": "停止前落盘",
                                    "media_files": [
                                        {
                                            "media_index": 0,
                                            "rel_path": "收藏夹/精选/8001-0.mp4",
                                            "media_type": "video",
                                            "width": 720,
                                            "height": 1280,
                                            "file_size": 256,
                                        }
                                    ],
                                }
                            ]
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8")

            proc = _FakeProc([ev_line])
            inst.process = proc  # type: ignore[assignment]
            inst.status["state"] = "running"
            inst.reader_task = asyncio.create_task(pm._read_stdout_loop(plugin, inst, proc))  # type: ignore[arg-type]

            await pm.stop_plugin("douyin")
            lib_evs = [e for e in ws_events if e.get("type") == "library_updated"]
            self.assertGreaterEqual(len(lib_evs), 1)
            # 最终收尾广播应携带 summary 计数
            final_ev = lib_evs[-1]
            self.assertEqual(final_ev["data"].get("work_count"), 1)

            thumbs.close()
            hub.close_all()


class TestDouyinFolderReconcileAndCacheInvalidation(unittest.TestCase):
    def test_douyin_favorites_reuses_scanned_folder_creator_without_duplication(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lib_dir = os.path.join(td, "lib")
            col_dir = os.path.join(lib_dir, "收藏夹", "猫猫")
            os.makedirs(col_dir, exist_ok=True)
            with open(os.path.join(col_dir, "5001-0.mp4"), "wb") as f:
                f.write(b"A" * 512)

            db = MediaDatabase(os.path.join(td, "douyin.db"), library_root=lib_dir)
            # 1. 先由磁盘扫描建出收藏夹（handle = favorites_猫猫）
            db.scan_library_folder("douyin", lib_dir, probe_dimensions=False)
            c_before = db._get_conn().execute(
                "SELECT id, handle, folder_rel_path FROM creators WHERE source = 'douyin'"
            ).fetchall()
            self.assertEqual(len(c_before), 1)
            orig_cid = int(c_before[0]["id"])
            self.assertEqual(c_before[0]["handle"], "favorites_猫猫")

            # 2. 随后抖音爬虫以 favorites_<collects_id> 上报 profile 与新下载作品
            with open(os.path.join(col_dir, "5002-0.mp4"), "wb") as f:
                f.write(b"B" * 1024)
            cid_after_prof = db.upsert_creator_profile(
                {
                    "source": "douyin",
                    "handle": "favorites_735999",
                    "display_name": "猫猫",
                    "folder_rel_path": "收藏夹/猫猫",
                    "library_root": lib_dir,
                    "group_name": "收藏夹",
                    "group_type": "favorites",
                    "favcat_name": "猫猫",
                }
            )
            self.assertEqual(cid_after_prof, orig_cid)

            db.upsert_crawled_works_batch(
                [
                    {
                        "source": "douyin",
                        "work_id": "5002",
                        "creator_handle": "favorites_735999",
                        "creator_display_name": "猫猫",
                        "creator_group_name": "收藏夹",
                        "creator_group_type": "favorites",
                        "folder_rel_path": "收藏夹/猫猫",
                        "library_root": lib_dir,
                        "title": "新下载猫猫视频",
                        "media_files": [
                            {
                                "media_index": 0,
                                "rel_path": "收藏夹/猫猫/5002-0.mp4",
                                "media_type": "video",
                                "width": 720,
                                "height": 1280,
                                "file_size": 1024,
                            }
                        ],
                    }
                ]
            )

            c_after = db._get_conn().execute(
                "SELECT id, handle, work_count FROM creators WHERE source = 'douyin'"
            ).fetchall()
            self.assertEqual(len(c_after), 1)
            self.assertEqual(int(c_after[0]["id"]), orig_cid)
            self.assertEqual(c_after[0]["handle"], "favorites_735999")
            self.assertEqual(int(c_after[0]["work_count"]), 2)

            stream = db.query_works_stream(creator_id=orig_cid, source="douyin")
            self.assertEqual({it["work_id"] for it in stream["items"]}, {"5001", "5002"})
            db.close_all()

    def test_upsert_invalidates_media_path_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lib_dir = os.path.join(td, "lib")
            col_dir = os.path.join(lib_dir, "收藏夹", "缓存")
            os.makedirs(col_dir, exist_ok=True)
            f0 = os.path.join(col_dir, "6001-0.mp4")
            with open(f0, "wb") as f:
                f.write(b"X" * 100)

            db = MediaDatabase(os.path.join(td, "douyin.db"), library_root=lib_dir)
            db.upsert_crawled_works_batch(
                [
                    {
                        "source": "douyin",
                        "work_id": "6001",
                        "creator_handle": "favorites_600",
                        "creator_display_name": "缓存",
                        "creator_group_type": "favorites",
                        "folder_rel_path": "收藏夹/缓存",
                        "library_root": lib_dir,
                        "media_files": [
                            {
                                "media_index": 0,
                                "rel_path": "收藏夹/缓存/6001-0.mp4",
                                "media_type": "video",
                                "width": 720,
                                "height": 1280,
                                "file_size": 100,
                            }
                        ],
                    }
                ]
            )
            wid = int(db._get_conn().execute("SELECT id FROM works WHERE work_id = '6001'").fetchone()["id"])
            info1 = db.resolve_media_path_by_work(wid, 0)
            self.assertIsNotNone(info1)
            self.assertEqual(info1["file_size"], 100)

            # 更新同一作品文件大小并再次入库，LRU 缓存必须失效并返回新大小
            with open(f0, "wb") as f:
                f.write(b"Y" * 512)
            db.upsert_crawled_works_batch(
                [
                    {
                        "source": "douyin",
                        "work_id": "6001",
                        "creator_handle": "favorites_600",
                        "creator_display_name": "缓存",
                        "creator_group_type": "favorites",
                        "folder_rel_path": "收藏夹/缓存",
                        "library_root": lib_dir,
                        "media_files": [
                            {
                                "media_index": 0,
                                "rel_path": "收藏夹/缓存/6001-0.mp4",
                                "media_type": "video",
                                "width": 720,
                                "height": 1280,
                                "file_size": 512,
                            }
                        ],
                    }
                ]
            )
            info2 = db.resolve_media_path_by_work(wid, 0)
            self.assertIsNotNone(info2)
            self.assertEqual(info2["file_size"], 512)
            db.close_all()


if __name__ == "__main__":
    unittest.main()
