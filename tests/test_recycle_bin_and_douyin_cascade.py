"""阶段一离线回归与故障注入测试：回收站全链路、抖音多收藏夹联动、30 天自动清理与迁移 027。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.db import CURRENT_SCHEMA_VERSION, MediaDatabase, MultiSourceDatabaseHub, SourceCapabilities
from core.plugin_manager.hook_loader import OnlineActionError
from core.routes import RequestContext
from core.routes.trash import handle_trash_routes, run_expired_trash_cleanup
from tools.migrations import runner as migration_runner


def _make_ctx(server, method: str, path: str, body: dict | None = None, qs: dict | None = None):
    sent: list[tuple[int, dict]] = []

    class _FakeServer:
        def __init__(self, real):
            self._real = real

        def __getattr__(self, name):
            return getattr(self._real, name)

        async def _send_json(self, writer, payload, *, status=200, keep_alive=True, cors_origin=None):
            sent.append((status, payload))

    raw = json.dumps(body or {}, ensure_ascii=False).encode("utf-8") if body is not None else b""
    ctx = RequestContext(
        server=_FakeServer(server),  # type: ignore[arg-type]
        method=method,
        path=path,
        qs=qs or {},
        headers={},
        body_bytes=raw,
        writer=None,  # type: ignore[arg-type]
        keep_alive=False,
    )
    return ctx, sent


class _DummyPlugin:
    def __init__(self, source: str, manifest: dict, hooks_map: dict):
        self.id = source
        self.manifest = manifest
        self._hooks_map = hooks_map

    def load_config(self):
        return {}

    def get_hooks(self):
        hooks_map = self._hooks_map

        class _Hooks:
            def has(self, name: str) -> bool:
                return name in hooks_map

            def get(self, name: str):
                return hooks_map.get(name)

        return _Hooks()


class _DummyPluginManager:
    def __init__(self, plugins: dict[str, _DummyPlugin]):
        self._plugins = plugins

    def get_plugin(self, pid: str):
        return self._plugins.get(pid)

    def has_running_instance(self, pid: str) -> bool:
        return False


class TestRecycleBinAndDouyinCascade(unittest.TestCase):
    def _create_douyin_env(self, tmpdir: str):
        lib_root = os.path.join(tmpdir, "douyin_lib")
        os.makedirs(os.path.join(lib_root, "收藏夹", "动漫"), exist_ok=True)
        os.makedirs(os.path.join(lib_root, "收藏夹", "精选"), exist_ok=True)
        os.makedirs(os.path.join(lib_root, "画师A(sec_a)"), exist_ok=True)

        f1 = os.path.join(lib_root, "收藏夹", "动漫", "7123456-0.mp4")
        f2 = os.path.join(lib_root, "收藏夹", "精选", "7123456-0.mp4")
        f3 = os.path.join(lib_root, "画师A(sec_a)", "7123456-0.mp4")
        for fp in (f1, f2, f3):
            with open(fp, "wb") as f:
                f.write(b"\x00\x00\x00\x18ftypmp42" + b"0" * 64)

        caps = SourceCapabilities(
            work_noun="作品",
            supports_sidecar_audio=True,
            match_favorites_by_folder=True,
            favorites_subdir_name="收藏夹",
            unfavorite_cascades_favorite_folders=True,
        )
        db = MediaDatabase(os.path.join(tmpdir, "douyin.db"), library_root=lib_root, capabilities=caps)
        db.upsert_crawled_works_batch(
            [
                {
                    "source": "douyin",
                    "work_id": "7123456",
                    "creator_handle": "favorites_1",
                    "creator_display_name": "动漫",
                    "creator_group_name": "收藏夹",
                    "creator_group_type": "favorites",
                    "folder_rel_path": "收藏夹/动漫",
                    "title": "测试抖音视频",
                    "content_text": "多收藏夹测试内容",
                    "published_at": 1700000100,
                    "media_files": [{"media_index": 0, "rel_path": "收藏夹/动漫/7123456-0.mp4", "media_type": "video"}],
                },
                {
                    "source": "douyin",
                    "work_id": "7123456",
                    "creator_handle": "favorites_2",
                    "creator_display_name": "精选",
                    "creator_group_name": "收藏夹",
                    "creator_group_type": "favorites",
                    "folder_rel_path": "收藏夹/精选",
                    "title": "测试抖音视频",
                    "content_text": "多收藏夹测试内容",
                    "published_at": 1700000100,
                    "media_files": [{"media_index": 0, "rel_path": "收藏夹/精选/7123456-0.mp4", "media_type": "video"}],
                },
                {
                    "source": "douyin",
                    "work_id": "7123456",
                    "creator_handle": "sec_a",
                    "creator_display_name": "画师A",
                    "folder_rel_path": "画师A(sec_a)",
                    "title": "测试抖音视频",
                    "content_text": "多收藏夹测试内容",
                    "published_at": 1700000100,
                    "media_files": [{"media_index": 0, "rel_path": "画师A(sec_a)/7123456-0.mp4", "media_type": "video"}],
                },
            ]
        )
        hub = MultiSourceDatabaseHub({"douyin": db})
        rows = db._get_conn().execute(
            "SELECT w.id, c.handle FROM works w JOIN creators c ON c.id = w.creator_id ORDER BY w.id"
        ).fetchall()
        by_handle = {r["handle"]: int(r["id"]) for r in rows}
        return db, hub, by_handle, (f1, f2, f3)

    def test_douyin_multi_collection_unfav_cascade_restore_and_single_remote_purge(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db, hub, by_handle, (f1, f2, f3) = self._create_douyin_env(tmpdir)
            try:
                unfav_calls: list[str] = []

                async def _fake_unfav(detail, cfg, ctx):
                    unfav_calls.append(str(detail["work_id"]))
                    return {"ok": True, "work_id": detail["work_id"], "results": {"collect": "removed"}}

                def _role_hook(creator_detail, cfg):
                    gt = str(creator_detail.get("group_type") or "")
                    h = str(creator_detail.get("handle") or "")
                    return {"is_likes_folder": gt == "favorites" or h.startswith("favorites_")}

                plugin = _DummyPlugin(
                    "douyin",
                    {
                        "supports_online_unfavorite": True,
                        "unfavorite_cascades_favorite_folders": True,
                        "online_unfav_ui": {"default_actions": ["bookmark"]},
                    },
                    {"unfavorite_work": _fake_unfav, "resolve_folder_role": _role_hook},
                )
                events: list[dict] = []
                srv = SimpleNamespace(
                    db=hub,
                    plugin_manager=_DummyPluginManager({"douyin": plugin}),
                    broadcast_sync=lambda msg: events.append(msg),
                )

                # 1. 在收藏夹「动漫」中取消收藏：自动联动「精选」一并入回收站，但不影响目标创作者「画师A」
                ctx, sent = _make_ctx(
                    srv,
                    "POST",
                    "/api/trash",
                    {"action_type": "unfavorite", "items": [{"id": by_handle["favorites_1"], "source": "douyin"}]},
                )
                asyncio.run(handle_trash_routes(ctx))
                self.assertEqual(sent[0][0], 200)
                trashed_ids = set(sent[0][1]["trashed_work_ids"])
                self.assertEqual(trashed_ids, {by_handle["favorites_1"], by_handle["favorites_2"]})
                self.assertNotIn(by_handle["sec_a"], trashed_ids)
                # 本地文件尚未物理删除
                self.assertTrue(os.path.isfile(f1))
                self.assertTrue(os.path.isfile(f2))
                self.assertTrue(os.path.isfile(f3))
                # 正常查询已隐藏两个收藏夹副本，仅剩画师A
                stream = hub.query_works_stream(source="douyin")
                self.assertEqual(stream["total"], 1)
                self.assertEqual(stream["items"][0]["id"], by_handle["sec_a"])
                # 回收站按 group_key 合并展示为 1 条，linked_count == 2
                trash_list = hub.list_trash_items(source="douyin")
                self.assertEqual(trash_list["total"], 1)
                self.assertEqual(trash_list["items"][0]["linked_count"], 2)
                self.assertEqual(hub.get_summary_counts()["trash_count"], 1)

                # 2. 在回收站取消操作（还原）：两个收藏夹副本一并无损恢复
                ctx_r, sent_r = _make_ctx(
                    srv,
                    "POST",
                    "/api/trash/restore",
                    {"items": [{"id": by_handle["favorites_1"], "source": "douyin"}]},
                )
                asyncio.run(handle_trash_routes(ctx_r))
                self.assertEqual(sent_r[0][0], 200)
                self.assertEqual(
                    set(sent_r[0][1]["restored_work_ids"]),
                    {by_handle["favorites_1"], by_handle["favorites_2"]},
                )
                self.assertEqual(hub.get_summary_counts()["work_count"], 1)
                self.assertEqual(
                    sum(int(c["work_count"]) for c in hub.list_creators_tree().get("douyin", [])),
                    3,
                )
                self.assertEqual(hub.count_trash_items(), 0)

                # 3. 再次入桶并彻底清除：远端取消收藏仅执行 1 次，但两个收藏夹磁盘文件与库记录一并删除
                ctx2, _ = _make_ctx(
                    srv,
                    "POST",
                    "/api/trash",
                    {"action_type": "unfavorite", "items": [{"id": by_handle["favorites_1"], "source": "douyin"}]},
                )
                asyncio.run(handle_trash_routes(ctx2))
                ctx_p, sent_p = _make_ctx(
                    srv,
                    "POST",
                    "/api/trash/purge",
                    {"items": [{"id": by_handle["favorites_1"], "source": "douyin"}]},
                )
                asyncio.run(handle_trash_routes(ctx_p))
                self.assertEqual(sent_p[0][0], 200)
                self.assertTrue(sent_p[0][1]["ok"])
                self.assertEqual(unfav_calls, ["7123456"])
                self.assertFalse(os.path.isfile(f1))
                self.assertFalse(os.path.isfile(f2))
                self.assertTrue(os.path.isfile(f3))
                self.assertEqual(hub.query_works_stream(source="douyin")["total"], 1)
            finally:
                db.close_all()

    def test_blacklist_in_trash_blocks_crawler_and_restore_unblacklists(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db, hub, by_handle, (f1, f2, f3) = self._create_douyin_env(tmpdir)
            try:
                res = hub.move_works_to_trash(
                    [by_handle["favorites_1"]],
                    source="douyin",
                    action_type="blacklist",
                )
                # 黑名单联动同 work_id 全部副本
                self.assertEqual(len(res["trashed_work_ids"]), 3)
                self.assertTrue(hub.is_work_blacklisted("douyin", "7123456"))
                self.assertEqual(hub.query_works_stream(source="douyin")["total"], 0)
                # 还原后撤销黑名单并恢复全部副本
                rres = hub.restore_trash_items([by_handle["favorites_1"]], source="douyin")
                self.assertEqual(len(rres["restored_work_ids"]), 3)
                self.assertFalse(hub.is_work_blacklisted("douyin", "7123456"))
                self.assertEqual(hub.get_summary_counts()["work_count"], 1)
                self.assertEqual(
                    sum(int(c["work_count"]) for c in hub.list_creators_tree().get("douyin", [])),
                    3,
                )
            finally:
                db.close_all()

    def test_expired_auto_purge_defers_on_remote_failure_and_purges_delete(self):
        """故障注入：30 天到期清理时，远端取消收藏报错不静默删文件而顺延 24h；离线 delete 项正常彻底清除。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            lib_root = os.path.join(tmpdir, "tw_lib")
            os.makedirs(os.path.join(lib_root, "artist(a1)"), exist_ok=True)
            f_del = os.path.join(lib_root, "artist(a1)", "1001-0.jpg")
            f_unfav = os.path.join(lib_root, "artist(a1)", "1002-0.jpg")
            for fp in (f_del, f_unfav):
                with open(fp, "wb") as f:
                    f.write(b"\xff\xd8\xff\xe0" + b"0" * 32)

            db = MediaDatabase(os.path.join(tmpdir, "twitter.db"), library_root=lib_root)
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "twitter",
                            "work_id": "1001",
                            "creator_handle": "a1",
                            "creator_display_name": "Artist 1",
                            "folder_rel_path": "artist(a1)",
                            "media_files": [{"media_index": 0, "rel_path": "artist(a1)/1001-0.jpg", "media_type": "image"}],
                        },
                        {
                            "source": "twitter",
                            "work_id": "1002",
                            "creator_handle": "a1",
                            "creator_display_name": "Artist 1",
                            "folder_rel_path": "artist(a1)",
                            "media_files": [{"media_index": 0, "rel_path": "artist(a1)/1002-0.jpg", "media_type": "image"}],
                        },
                    ]
                )
                wmap = {
                    r["work_id"]: int(r["id"])
                    for r in db._get_conn().execute("SELECT id, work_id FROM works").fetchall()
                }
                hub = MultiSourceDatabaseHub({"twitter": db})
                old_ts = int(time.time()) - 35 * 86400
                hub.move_works_to_trash([wmap["1001"]], source="twitter", action_type="delete", now_ts=old_ts)
                hub.move_works_to_trash([wmap["1002"]], source="twitter", action_type="unfavorite", now_ts=old_ts)

                async def _failing_unfav(detail, cfg, ctx):
                    raise OnlineActionError("Cookie 已失效，请重新登录")

                plugin = _DummyPlugin(
                    "twitter",
                    {"supports_online_unfavorite": True},
                    {"unfavorite_work": _failing_unfav},
                )
                srv = SimpleNamespace(
                    db=hub,
                    plugin_manager=_DummyPluginManager({"twitter": plugin}),
                    broadcast_sync=lambda msg: None,
                )

                res = asyncio.run(run_expired_trash_cleanup(srv))
                self.assertEqual(res["purged_work_ids"], [wmap["1001"]])
                self.assertFalse(os.path.isfile(f_del))
                # 远端失败的 unfavorite 项绝不被静默删除，文件保留且顺延到期时间并记录 last_error
                self.assertTrue(os.path.isfile(f_unfav))
                self.assertEqual(len(res["deferred"]), 1)
                rem = hub.list_trash_items(source="twitter")["items"]
                self.assertEqual(len(rem), 1)
                self.assertIn("Cookie", rem[0]["last_error"])
                self.assertGreater(rem[0]["expires_at"], int(time.time()))
            finally:
                db.close_all()

    def test_reingest_does_not_resurrect_trashed_work(self):
        """故障注入：作品在回收站期间被爬虫重新上报入库，不得复活至正常图库或 FTS。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            lib_root = os.path.join(tmpdir, "px_lib")
            os.makedirs(os.path.join(lib_root, "u1(1)"), exist_ok=True)
            fp = os.path.join(lib_root, "u1(1)", "999_p0.jpg")
            with open(fp, "wb") as f:
                f.write(b"\xff\xd8\xff\xe0" + b"0" * 32)
            db = MediaDatabase(os.path.join(tmpdir, "pixiv.db"), library_root=lib_root)
            try:
                payload = {
                    "source": "pixiv",
                    "work_id": "999",
                    "creator_handle": "1",
                    "creator_display_name": "u1",
                    "folder_rel_path": "u1(1)",
                    "title": "星空测试图",
                    "media_files": [{"media_index": 0, "rel_path": "u1(1)/999_p0.jpg", "media_type": "image"}],
                }
                db.upsert_crawled_works_batch([payload])
                wid = int(db._get_conn().execute("SELECT id FROM works WHERE work_id = '999'").fetchone()["id"])
                db.move_works_to_trash([wid], action_type="delete")
                # 重新入库
                db.upsert_crawled_works_batch([payload])
                self.assertEqual(db.query_works_stream(source="pixiv")["total"], 0)
                self.assertEqual(db.query_works_stream(source="pixiv", query="星空")["total"], 0)
                self.assertEqual(db.count_trash_items(), 1)
            finally:
                db.close_all()

    def test_migration_027_upgrades_v8_db_and_cleans_settings_idempotently(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        mig_path = os.path.join(repo_root, "tools", "migrations", "027_recycle_bin.py")
        mig = migration_runner._load_module("027_recycle_bin", mig_path)
        with tempfile.TemporaryDirectory() as tmpdir:
            db_dir = os.path.join(tmpdir, "plugins", "twitter", "data")
            data_dir = os.path.join(tmpdir, "data")
            os.makedirs(db_dir, exist_ok=True)
            os.makedirs(data_dir, exist_ok=True)
            db_path = os.path.join(db_dir, "twitter.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE works (id INTEGER PRIMARY KEY, source TEXT, work_id TEXT, is_favorite INTEGER DEFAULT 0)"
            )
            conn.execute("PRAGMA user_version = 8")
            conn.commit()
            conn.close()

            settings_path = os.path.join(data_dir, "app_settings.json")
            with open(settings_path, "w", encoding="utf-8") as f:
                json.dump({"preferences": {"theme": "dark", "confirm_before_delete": True}}, f)

            r1 = mig.migrate(tmpdir)
            self.assertFalse(r1["skipped"])
            self.assertTrue(r1["settings_cleaned"])
            self.assertEqual(len(r1["databases"]), 1)

            conn2 = sqlite3.connect(db_path)
            cols = {r[1] for r in conn2.execute("PRAGMA table_info(works)").fetchall()}
            tables = {r[0] for r in conn2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            ver = int(conn2.execute("PRAGMA user_version").fetchone()[0])
            conn2.close()
            self.assertIn("trashed_at", cols)
            self.assertIn("trash_items", tables)
            self.assertEqual(ver, mig.TARGET_SCHEMA_VERSION)

            with open(settings_path, "r", encoding="utf-8") as f:
                cleaned = json.load(f)
            self.assertNotIn("confirm_before_delete", cleaned["preferences"])
            self.assertEqual(cleaned["preferences"]["theme"], "dark")

            # 二次执行严格幂等跳过
            r2 = mig.migrate(tmpdir)
            self.assertTrue(r2["skipped"])

    def test_trash_list_media_stats_multi_and_empty(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lib_root = os.path.join(tmpdir, "lib")
            os.makedirs(lib_root, exist_ok=True)
            db = MediaDatabase(os.path.join(tmpdir, "pixiv.db"), library_root=lib_root)
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "pixiv",
                            "work_id": "1001",
                            "creator_handle": "artist_a",
                            "creator_display_name": "画师A",
                            "folder_rel_path": "artist_a",
                            "title": "混合多图视频作品",
                            "published_at": 1700000100,
                            "media_files": [
                                {"media_index": 0, "rel_path": "artist_a/1001-0.png", "media_type": "image", "file_size": 1000},
                                {"media_index": 1, "rel_path": "artist_a/1001-1.gif", "media_type": "gif", "file_size": 500},
                                {"media_index": 2, "rel_path": "artist_a/1001-2.mp4", "media_type": "video", "file_size": 2500},
                            ],
                        },
                        {
                            "source": "pixiv",
                            "work_id": "1002",
                            "creator_handle": "artist_a",
                            "creator_display_name": "画师A",
                            "folder_rel_path": "artist_a",
                            "title": "无媒体边界作品",
                            "published_at": 1700000200,
                            "media_files": [],
                        },
                    ]
                )
                rows = db._get_conn().execute("SELECT id, work_id FROM works").fetchall()
                id_map = {str(r["work_id"]): int(r["id"]) for r in rows}
                db.move_works_to_trash(list(id_map.values()), action_type="delete")
                hub = MultiSourceDatabaseHub({"pixiv": db})
                res = hub.list_trash_items(source="pixiv")
                by_wid = {it["work_id"]: it for it in res["items"]}
                self.assertEqual(by_wid["1001"]["photo_count"], 2)
                self.assertEqual(by_wid["1001"]["video_count"], 1)
                self.assertEqual(by_wid["1001"]["total_bytes"], 4000)
                self.assertEqual(by_wid["1002"]["photo_count"], 0)
                self.assertEqual(by_wid["1002"]["video_count"], 0)
                self.assertEqual(by_wid["1002"]["total_bytes"], 0)
            finally:
                db.close_all()


if __name__ == "__main__":
    unittest.main()
