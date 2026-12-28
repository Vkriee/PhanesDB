"""离线自动化测试：Card 8 作品黑名单分库底座、迁移 014、文件夹角色判定与批量在线取消收藏。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.db import MediaDatabase, MultiSourceDatabaseHub
from core.db.helpers import CURRENT_SCHEMA_VERSION
from core.plugin_manager.hook_loader import OnlineActionError, load_plugin_hooks_by_id
from core.routes import RequestContext
from core.routes.library import handle_library_routes


class _FakePlugin:
    def __init__(self, manifest: dict, config: dict):
        self.id = str(manifest.get("id") or "")
        self.manifest = manifest
        self._config = config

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


def _seed_work(db: MediaDatabase, lib_root: str, *, source: str, handle: str, external_id: str, work_id: str, fname: str) -> tuple[int, int, str]:
    folder_rel = f"{handle}({external_id or handle})"
    abs_dir = os.path.join(lib_root, folder_rel)
    os.makedirs(abs_dir, exist_ok=True)
    abs_file = os.path.join(abs_dir, fname)
    with open(abs_file, "wb") as f:
        f.write(b"fake-image-bytes")

    cid = db.upsert_creator_profile(
        {
            "source": source,
            "handle": handle,
            "external_id": external_id,
            "display_name": handle,
            "library_root": lib_root,
            "folder_rel_path": folder_rel,
        }
    )
    db.upsert_crawled_works_batch(
        [
            {
                "source": source,
                "work_id": work_id,
                "creator_handle": handle,
                "library_root": lib_root,
                "folder_rel_path": folder_rel,
                "title": f"Work {work_id}",
                "content_text": f"content {work_id}",
                "published_at": 1700000000,
                "media_files": [
                    {
                        "media_index": 0,
                        "rel_path": f"{folder_rel}/{fname}",
                        "original_url": f"https://example.com/{fname}",
                        "media_type": "image",
                        "width": 800,
                        "height": 600,
                        "file_size": 16,
                    }
                ],
            }
        ]
    )
    row = db._get_conn().execute(
        "SELECT id FROM works WHERE source = ? AND work_id = ?",
        (source, work_id),
    ).fetchone()
    return cid, int(row["id"]), abs_file


class TestWorkBlacklistAndBatchUnfav(unittest.TestCase):
    def test_01_db_schema_and_blacklist_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            tw_db = MediaDatabase(os.path.join(tmp, "twitter.db"))
            px_db = MediaDatabase(os.path.join(tmp, "pixiv.db"))
            hub = MultiSourceDatabaseHub({"twitter": tw_db, "pixiv": px_db})
            try:
                ver = tw_db._get_conn().execute("PRAGMA user_version").fetchone()[0]
                self.assertEqual(ver, CURRENT_SCHEMA_VERSION)
                self.assertGreaterEqual(CURRENT_SCHEMA_VERSION, 9)

                lib_root = os.path.join(tmp, "lib")
                _, wid1, f1 = _seed_work(
                    tw_db, lib_root, source="twitter", handle="alice", external_id="alice", work_id="10001", fname="10001-0.jpg"
                )
                _, wid2, f2 = _seed_work(
                    tw_db, lib_root, source="twitter", handle="alice", external_id="alice", work_id="10002", fname="10002-0.jpg"
                )
                _, px_wid, f_px = _seed_work(
                    px_db, lib_root, source="pixiv", handle="999", external_id="999", work_id="10001", fname="10001_p0.jpg"
                )

                res = hub.blacklist_works([wid1, wid2, 999999], source="twitter", delete_disk_files=True, reason="user_hide")
                self.assertEqual(res["deleted_work_ids"], [wid1, wid2])
                self.assertEqual(res["removed_disk_files"], 2)
                self.assertEqual(res["not_found_ids"], [999999])
                self.assertFalse(os.path.exists(f1))
                self.assertFalse(os.path.exists(f2))

                self.assertTrue(hub.is_work_blacklisted("twitter", "10001"))
                self.assertTrue(hub.is_work_blacklisted("twitter", "10002"))
                self.assertEqual(hub.list_blacklisted_work_ids("twitter"), {"10001", "10002"})

                # 分库隔离：pixiv 中同 work_id 不受影响
                self.assertFalse(hub.is_work_blacklisted("pixiv", "10001"))
                self.assertTrue(os.path.exists(f_px))
                self.assertIsNotNone(hub.get_work_detail(px_wid, source="pixiv"))
            finally:
                hub.close_all()

    def test_02_migration_014_backup_and_idempotent(self):
        mig_path = os.path.join(PROJECT_ROOT, "tools", "migrations", "014_work_blacklist.py")
        spec = importlib.util.spec_from_file_location("mig_014", mig_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            tw_data = os.path.join(tmp, "plugins", "twitter", "data")
            os.makedirs(tw_data, exist_ok=True)
            db_path = os.path.join(tw_data, "twitter.db")

            # 构造 v5 旧库（不含 work_blacklist）
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE works (id INTEGER PRIMARY KEY, source TEXT, work_id TEXT)")
            conn.execute("PRAGMA user_version = 5")
            conn.commit()
            conn.close()

            res1 = mod.migrate(tmp)
            self.assertFalse(res1["skipped"])
            self.assertTrue(os.path.isdir(res1["backup_dir"]))
            self.assertTrue(os.path.isfile(os.path.join(res1["backup_dir"], "manifest.json")))

            conn = sqlite3.connect(db_path)
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            ver = conn.execute("PRAGMA user_version").fetchone()[0]
            conn.close()
            self.assertIn("work_blacklist", tables)
            self.assertEqual(ver, 6)

            # 第二次执行严格幂等跳过
            res2 = mod.migrate(tmp)
            self.assertTrue(res2["skipped"])
            self.assertNotIn("backup_dir", res2)

    def test_03_creator_folder_capabilities_and_blacklist_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            tw_db = MediaDatabase(os.path.join(tmp, "twitter.db"))
            px_db = MediaDatabase(os.path.join(tmp, "pixiv.db"))
            eh_db = MediaDatabase(os.path.join(tmp, "ehentai.db"))
            hub = MultiSourceDatabaseHub({"twitter": tw_db, "pixiv": px_db, "ehentai": eh_db})
            try:
                lib_root = os.path.join(tmp, "lib")
                tw_likes_cid, tw_wid, tw_file = _seed_work(
                    tw_db, lib_root, source="twitter", handle="MyLikesAcc", external_id="MyLikesAcc", work_id="20001", fname="20001-0.jpg"
                )
                tw_artist_cid, _, _ = _seed_work(
                    tw_db, lib_root, source="twitter", handle="ArtistA", external_id="ArtistA", work_id="20002", fname="20002-0.jpg"
                )
                px_my_cid, _, _ = _seed_work(
                    px_db, lib_root, source="pixiv", handle="11111", external_id="11111", work_id="30001", fname="30001_p0.jpg"
                )
                px_bm_cid, _, _ = _seed_work(
                    px_db, lib_root, source="pixiv", handle="22222", external_id="22222", work_id="30002", fname="30002_p0.jpg"
                )
                px_artist_cid, _, _ = _seed_work(
                    px_db, lib_root, source="pixiv", handle="33333", external_id="33333", work_id="30003", fname="30003_p0.jpg"
                )
                eh_cid, _, _ = _seed_work(
                    eh_db, lib_root, source="ehentai", handle="favcat_0", external_id="0", work_id="40001", fname="001.jpg"
                )

                plugins = {
                    "twitter": _FakePlugin(
                        {"id": "twitter"},
                        {
                            "auth": {"account_name": "@mylikesacc", "uid": "90001"},
                            "targets": {"medias": ["ArtistA"]},
                        },
                    ),
                    "pixiv": _FakePlugin(
                        {"id": "pixiv"},
                        {
                            "auth": {"uid": "11111"},
                            "targets": {
                                "crawl_my_bookmarks": True,
                                "artist_uids": ["33333"],
                            },
                        },
                    ),
                    "ehentai": _FakePlugin({"id": "ehentai", "supports_online_unfavorite": False}, {}),
                }
                srv = _FakeServer(hub, plugins)

                async def _run():
                    for cid, src, exp_likes, exp_unfav in (
                        (tw_likes_cid, "twitter", True, True),
                        (tw_artist_cid, "twitter", False, True),
                        (px_my_cid, "pixiv", True, True),
                        (px_bm_cid, "pixiv", False, True),
                        (px_artist_cid, "pixiv", False, True),
                        (eh_cid, "ehentai", True, False),
                    ):
                        srv.responses.clear()
                        handled = await handle_library_routes(
                            _make_ctx(srv, "GET", f"/api/creators/{cid}", qs={"source": [src]})
                        )
                        self.assertTrue(handled)
                        status, data = srv.responses[-1]
                        self.assertEqual(status, 200)
                        self.assertEqual(data["is_likes_folder"], exp_likes, f"{src}:{cid}")
                        self.assertEqual(data["supports_online_unfavorite"], exp_unfav, f"{src}:{cid}")

                    # 缺少 source 应返回 400
                    srv.responses.clear()
                    await handle_library_routes(_make_ctx(srv, "POST", "/api/works/blacklist", {"ids": [tw_wid]}))
                    self.assertEqual(srv.responses[-1][0], 400)

                    # 正常拉黑并广播 work_deleted
                    srv.responses.clear()
                    srv.broadcasts.clear()
                    await handle_library_routes(
                        _make_ctx(srv, "POST", "/api/works/blacklist", {"ids": [tw_wid], "source": "twitter"})
                    )
                    status, data = srv.responses[-1]
                    self.assertEqual(status, 200)
                    self.assertTrue(data["ok"])
                    self.assertEqual(data["deleted_work_ids"], [tw_wid])
                    self.assertFalse(os.path.exists(tw_file))
                    self.assertTrue(hub.is_work_blacklisted("twitter", "20001"))
                    deleted_events = [b for b in srv.broadcasts if b.get("type") == "work_deleted"]
                    self.assertEqual(len(deleted_events), 1)
                    self.assertEqual(srv.broadcasts[0]["type"], "work_deleted")

                asyncio.run(_run())
            finally:
                hub.close_all()

    def test_04_batch_online_unfavorite_success_and_circuit_breaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            tw_db = MediaDatabase(os.path.join(tmp, "twitter.db"))
            hub = MultiSourceDatabaseHub({"twitter": tw_db})
            try:
                lib_root = os.path.join(tmp, "lib")
                _, w1, f1 = _seed_work(
                    tw_db, lib_root, source="twitter", handle="me", external_id="me", work_id="50001", fname="50001-0.jpg"
                )
                _, w2, f2 = _seed_work(
                    tw_db, lib_root, source="twitter", handle="me", external_id="me", work_id="50002", fname="50002-0.jpg"
                )
                _, w3, f3 = _seed_work(
                    tw_db, lib_root, source="twitter", handle="me", external_id="me", work_id="50003", fname="50003-0.jpg"
                )

                plugins = {
                    "twitter": _FakePlugin(
                        {"id": "twitter", "supports_online_unfavorite": True},
                        {"auth": {"cookies": "auth_token=a; ct0=b"}, "downloader": {}},
                    ),
                    "ehentai": _FakePlugin({"id": "ehentai", "supports_online_unfavorite": False}, {}),
                }
                srv = _FakeServer(hub, plugins)

                async def _run():
                    # 不支持站点返回 400
                    srv.responses.clear()
                    await handle_library_routes(
                        _make_ctx(srv, "POST", "/api/works/batch-online-unfavorite", {"ids": [1], "source": "ehentai"})
                    )
                    self.assertEqual(srv.responses[-1][0], 400)

                    # 第 1 条成功、第 2 条触发 429 熔断中止第 3 条
                    mock_unfav = AsyncMock(
                        side_effect=[
                            {"ok": True, "source": "twitter", "work_id": "50001", "results": {"like": "removed"}},
                            OnlineActionError("Twitter 接口触发频率限制 (HTTP 429)，请稍后再试"),
                        ]
                    )
                    with patch("plugins.twitter.core_hooks.unfavorite_twitter_work", mock_unfav):
                        srv.responses.clear()
                        srv.broadcasts.clear()
                        await handle_library_routes(
                            _make_ctx(
                                srv,
                                "POST",
                                "/api/works/batch-online-unfavorite",
                                {
                                    "ids": [w1, w2, w3],
                                    "source": "twitter",
                                    "also_delete_local": True,
                                    "throttle_sec": 0,
                                },
                            )
                        )
                    status, data = srv.responses[-1]
                    self.assertEqual(status, 200)
                    self.assertFalse(data["ok"])
                    self.assertTrue(data["partial"])
                    self.assertTrue(data["aborted_early"])
                    self.assertEqual(data["deleted_work_ids"], [w1])
                    self.assertEqual(len(data["succeeded"]), 1)
                    self.assertEqual(len(data["failed"]), 2)
                    self.assertEqual(mock_unfav.await_count, 2)
                    self.assertFalse(os.path.exists(f1))
                    self.assertTrue(os.path.exists(f2))
                    self.assertTrue(os.path.exists(f3))
                    self.assertEqual(len(srv.broadcasts), 1)
                    self.assertEqual(srv.broadcasts[0]["type"], "work_deleted")

                asyncio.run(_run())
            finally:
                hub.close_all()


if __name__ == "__main__":
    unittest.main()
