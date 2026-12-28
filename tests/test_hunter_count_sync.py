"""#18 回归测试：冷启动快照同步、WS 晚连补发、Hunter 默认库扫描回退与收编计数原子性。"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

from core.db import MediaDatabase
from core.plugin_manager.models import ManagedPlugin
from core.server import PhanesDBCoreServer
from plugins.hunter.promote_service import promote_candidate_to_library
from plugins.hunter.session_store import HunterSessionStore


def _make_tiny_jpeg_bytes() -> bytes:
    from PIL import Image
    import io

    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color=(32, 64, 128)).save(buf, format="JPEG")
    return buf.getvalue()


class TestHunterCountAndCacheSync(unittest.TestCase):
    def test_managed_plugin_default_library_dir_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "hunter"
            pdir.mkdir(parents=True)
            manifest = {
                "id": "hunter",
                "source": "hunter",
                "name": "哈基米",
                "library_path_key": "paths.library_path",
                "default_library_dir": "PhanesDBDB/hunter",
            }
            (pdir / "default_config.json").write_text(
                json.dumps({"paths": {"library_path": ""}}), encoding="utf-8"
            )
            plugin = ManagedPlugin(str(pdir), manifest, project_root=td)
            expected_default = os.path.abspath(str(Path(td) / "PhanesDBDB" / "hunter"))
            self.assertEqual(plugin.get_library_path(), expected_default)

            custom_dir = os.path.abspath(str(Path(td) / "custom_lib"))
            plugin.save_config({"paths": {"library_path": custom_dir}})
            self.assertEqual(plugin.get_library_path(), custom_dir)

    def test_promote_writes_work_before_creator_profile_no_zero_count_window(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "hunter"
            staging_dir = pdir / "data" / "staging" / "s1"
            staging_dir.mkdir(parents=True)
            img_path = staging_dir / "cand1.jpg"
            img_path.write_bytes(_make_tiny_jpeg_bytes())

            store = HunterSessionStore(str(pdir / "data" / "hunter_sessions.db"))
            hunter_db = MediaDatabase(str(pdir / "data" / "hunter.db"))
            call_order: list[str] = []
            orig_batch = hunter_db.upsert_crawled_works_batch
            orig_profile = hunter_db.upsert_creator_profile

            def _wrapped_batch(items):
                call_order.append("batch")
                res = orig_batch(items)
                row = hunter_db._get_conn().execute(
                    "SELECT work_count, folder_rel_path FROM creators WHERE source='hunter' AND handle='hunter_pixiv'"
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(int(row["work_count"]), 1)
                self.assertEqual(str(row["folder_rel_path"]), "hunter_pixiv")
                return res

            def _wrapped_profile(payload):
                call_order.append("profile")
                return orig_profile(payload)

            hunter_db.upsert_crawled_works_batch = _wrapped_batch  # type: ignore[method-assign]
            hunter_db.upsert_creator_profile = _wrapped_profile  # type: ignore[method-assign]

            try:
                sess = store.create_session(title="test")
                store.add_candidate(
                    sess["id"],
                    {
                        "source_site": "pixiv",
                        "source_work_id": "998877",
                        "source_url": "https://www.pixiv.net/artworks/998877",
                        "title": "Test Pixiv",
                        "preview_url": "",
                        "original_url": "",
                        "staging_path": str(img_path),
                        "width": 64,
                        "height": 48,
                        "taste_score": 0.9,
                        "vlm_score": 0.0,
                        "vlm_reason": "Pixiv 热度 1234",
                        "suggested_tags": ["test_tag"],
                    },
                )
                cands = store.list_candidates(sess["id"], decision="pending")
                self.assertEqual(len(cands), 1)
                out = promote_candidate_to_library(
                    store=store,
                    session=sess,
                    candidate=cands[0],
                    plugin_dir=str(pdir),
                    plugin_cfg={
                        "paths": {"library_path": str(pdir / "lib")},
                        "runtime": {"write_session_tags": False},
                    },
                    hunter_db=hunter_db,
                )
                self.assertIsNotNone(out["work_row_id"])
                self.assertEqual(call_order, ["batch", "profile"])
                crow = hunter_db._get_conn().execute(
                    "SELECT work_count, external_id, folder_rel_path FROM creators WHERE source='hunter' AND handle='hunter_pixiv'"
                ).fetchone()
                self.assertEqual(int(crow["work_count"]), 1)
                self.assertEqual(str(crow["external_id"]), "pixiv")
                self.assertEqual(str(crow["folder_rel_path"]), "hunter_pixiv")
            finally:
                hunter_db.close_all()
                store.close_all()

    def test_ws_late_connect_receives_live_overview_snapshot_and_persists_dirty(self):
        async def _run():
            import httpx
            from websockets.asyncio.client import connect as ws_connect

            with tempfile.TemporaryDirectory() as td:
                snap_path = os.path.join(td, "bootstrap_snapshot.json")
                stale_snap = {
                    "version": 1,
                    "gallery_sort_by": "works_desc",
                    "summary": {
                        "creator_count": 0,
                        "work_count": 0,
                        "media_count": 0,
                        "photo_count": 0,
                        "video_count": 0,
                        "total_bytes": 0,
                        "favorite_count": 0,
                        "tag_count": 0,
                        "db_path": "",
                        "db_size_bytes": 0,
                        "db_size_mb": 0.0,
                        "databases": [],
                    },
                    "creators_tree": {},
                    "initial_gallery": {"sort_by": "works_desc", "total": 0, "offset": 0, "limit": 20, "items": []},
                }
                Path(snap_path).write_text(json.dumps(stale_snap), encoding="utf-8")

                srv = PhanesDBCoreServer(auto_scan_on_start=False, snapshot_path=snap_path)
                # 挂接隔离的测试库，避免读写真实用户插件库
                test_db_path = os.path.join(td, "hunter_test.db")
                test_db = MediaDatabase(test_db_path)
                srv.db.close_all()
                srv.db._dbs.clear()
                srv.db.register_db("hunter", test_db)

                img_dir = Path(td) / "lib" / "hunter_pixiv"
                img_dir.mkdir(parents=True)
                img_file = img_dir / "1001.jpg"
                img_file.write_bytes(_make_tiny_jpeg_bytes())
                test_db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "hunter",
                            "work_id": "pixiv_1001",
                            "creator_handle": "hunter_pixiv",
                            "creator_display_name": "PIXIV",
                            "folder_rel_path": "hunter_pixiv",
                            "library_root": str(Path(td) / "lib"),
                            "title": "w1",
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "hunter_pixiv/1001.jpg",
                                    "library_root": str(Path(td) / "lib"),
                                    "media_type": "image",
                                    "width": 64,
                                    "height": 48,
                                    "file_size": img_file.stat().st_size,
                                    "file_mtime": int(img_file.stat().st_mtime),
                                }
                            ],
                        }
                    ]
                )

                await srv.start()
                try:
                    async with httpx.AsyncClient(trust_env=False) as client:
                        resp = await client.get(f"{srv.base_url}/api/bootstrap")
                        self.assertEqual(resp.status_code, 200)
                        boot = resp.json()
                        self.assertTrue(boot["from_snapshot"])
                        self.assertEqual(boot["summary"]["work_count"], 0)

                    # 模拟后台实时校对在前端 WS 建连前已跑完（原竞态场景）
                    if srv._snapshot_refresh_task is not None:
                        await srv._snapshot_refresh_task
                    self.assertTrue(srv._bootstrap_live_ready)

                    # 前端此时才连接 WS，应立即收到 connected + 补发的 overview_snapshot (work_count=1)
                    async with ws_connect(srv.ws_url) as ws:
                        m1 = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                        m2 = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                        self.assertEqual(m1["type"], "connected")
                        self.assertEqual(m2["type"], "overview_snapshot")
                        self.assertEqual(m2["data"]["summary"]["work_count"], 1)

                    # 再次写入第 2 条作品并触发防抖快照刷新，验证磁盘快照落盘更新
                    img_file2 = img_dir / "1002.jpg"
                    img_file2.write_bytes(_make_tiny_jpeg_bytes())
                    test_db.upsert_crawled_works_batch(
                        [
                            {
                                "source": "hunter",
                                "work_id": "pixiv_1002",
                                "creator_handle": "hunter_pixiv",
                                "creator_display_name": "PIXIV",
                                "folder_rel_path": "hunter_pixiv",
                                "library_root": str(Path(td) / "lib"),
                                "title": "w2",
                                "media_files": [
                                    {
                                        "media_index": 0,
                                        "rel_path": "hunter_pixiv/1002.jpg",
                                        "library_root": str(Path(td) / "lib"),
                                        "media_type": "image",
                                        "width": 64,
                                        "height": 48,
                                        "file_size": img_file2.stat().st_size,
                                        "file_mtime": int(img_file2.stat().st_mtime),
                                    }
                                ],
                            }
                        ]
                    )
                    srv.schedule_bootstrap_snapshot_refresh(delay_sec=0.05)
                    await asyncio.sleep(0.35)
                    persisted = json.loads(Path(snap_path).read_text(encoding="utf-8"))
                    self.assertEqual(persisted["summary"]["work_count"], 2)
                finally:
                    await srv.stop()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
