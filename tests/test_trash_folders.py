"""插件文件夹回收站全链路、配置联动与故障注入测试。"""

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
from core.db.queries_audio import resolve_trashed_folder_audio_path
from core.db.trash_folder_ops import resolve_trashed_folder_media_path
from core.plugin_manager.hook_loader import OnlineActionError
from core.routes import RequestContext
from core.routes.media import handle_media_routes
from core.routes.trash import handle_trash_routes, run_expired_trash_cleanup
from plugins.douyin import core_hooks as douyin_hooks
from plugins.ehentai import core_hooks as ehentai_hooks
from plugins.hunter import core_hooks as hunter_hooks
from plugins.jmcomic import core_hooks as jmcomic_hooks
from plugins.pixiv import core_hooks as pixiv_hooks
from plugins.twitter import core_hooks as twitter_hooks
from tools.migrations import runner as migration_runner
import importlib

mig_039 = importlib.import_module("tools.migrations.039_trash_folders")


def _make_ctx(server, method: str, path: str, body: dict | None = None, qs: dict | None = None, raw_sent: list | None = None):
    sent: list[tuple[int, dict]] = []
    raw_bucket = raw_sent if raw_sent is not None else []

    class _FakeServer:
        def __init__(self, real):
            self._real = real

        def __getattr__(self, name):
            return getattr(self._real, name)

        async def _send_json(self, writer, payload, *, status=200, keep_alive=True, cors_origin=None):
            sent.append((status, payload))

        async def _send_response(
            self,
            writer,
            status,
            body_bytes,
            content_type="application/octet-stream",
            *,
            extra_headers=None,
            head_only=False,
            keep_alive=True,
            cors_origin=None,
        ):
            raw_bucket.append((status, body_bytes, content_type, dict(extra_headers or {})))

        async def _stream_file_with_range(
            self,
            writer,
            file_path,
            headers,
            *,
            keep_alive=True,
            head_only=False,
            cache_control="public, max-age=31536000",
            cors_origin=None,
        ):
            with open(file_path, "rb") as f:
                data = f.read()
            raw_bucket.append((200, b"" if head_only else data, "application/octet-stream", {"X-Stream-Path": file_path}))

    raw = json.dumps(body or {}, ensure_ascii=False).encode("utf-8") if body is not None else b""
    ctx = RequestContext(
        server=_FakeServer(server),  # type: ignore[arg-type]
        method=method,
        path=path,
        qs=qs or {},
        headers={},
        body_bytes=raw,
        writer=SimpleNamespace(is_closing=lambda: False, transport=None),  # type: ignore[arg-type]
        keep_alive=False,
    )
    return ctx, sent


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class _DummyPlugin:
    def __init__(self, source: str, config: dict, hooks_mod, *, manifest: dict | None = None):
        self.id = source
        self.source = source
        self._config = json.loads(json.dumps(config))
        self._hooks_mod = hooks_mod
        self.manifest = manifest or {
            "supports_online_unfavorite": True,
            "online_unfav_ui": {"default_actions": ["like"]},
        }
        self.saved_count = 0

    def load_raw_config(self):
        return json.loads(json.dumps(self._config))

    def load_config(self, *, resolve_global: bool = True):
        return self.load_raw_config()

    def save_config(self, patch_cfg: dict):
        merged = _deep_merge(self._config, patch_cfg)
        norm_fn = getattr(self._hooks_mod, "normalize_config", None)
        if callable(norm_fn):
            res = norm_fn(merged, {})
            if isinstance(res, dict):
                merged = res
        self._config = merged
        self.saved_count += 1
        return self.load_raw_config()

    def get_hooks(self):
        mod = self._hooks_mod
        return SimpleNamespace(
            get=lambda name: getattr(mod, name, None) if callable(getattr(mod, name, None)) else None,
            has=lambda name: callable(getattr(mod, name, None)),
        )


class _FakePluginManager:
    def __init__(self, plugins: dict[str, _DummyPlugin]):
        self.plugins = plugins
        self.running: set[str] = set()
        self.removed_queue_calls: list[tuple[str, dict]] = []

    def get_plugin(self, source: str):
        return self.plugins[source]

    def has_running_instance(self, source: str) -> bool:
        return source in self.running

    async def remove_queued_tasks_for_folder(self, source: str, creator_info: dict):
        self.removed_queue_calls.append((source, dict(creator_info)))
        return []

    def serialize_plugin(self, plugin, probe_env: bool = False):
        return {"id": plugin.id, "config": plugin.load_raw_config()}


class _FakeJobManager:
    def __init__(self, active_map: dict[tuple[str, int], str] | None = None):
        self.active_map = dict(active_map or {})
        self.cancelled: list[str] = []

    def get_active_job_for_folder(self, source: str, creator_id: int):
        jid = self.active_map.get((source, int(creator_id)))
        return {"job_id": jid} if jid else None

    async def cancel_job(self, job_id: str):
        self.cancelled.append(job_id)
        return {"job_id": job_id, "status": "cancelled"}


class TestTrashFolders(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.lib_tw = os.path.join(self.root, "lib_twitter")
        self.lib_dy = os.path.join(self.root, "lib_douyin")
        self.lib_local = os.path.join(self.root, "lib_local")
        for d in (self.lib_tw, self.lib_dy, self.lib_local):
            os.makedirs(d, exist_ok=True)

        self.db_tw = MediaDatabase(
            os.path.join(self.root, "twitter.db"),
            library_root=self.lib_tw,
            capabilities=SourceCapabilities(),
        )
        self.db_dy = MediaDatabase(
            os.path.join(self.root, "douyin.db"),
            library_root=self.lib_dy,
            capabilities=SourceCapabilities(unfavorite_cascades_favorite_folders=True),
        )
        self.db_local = MediaDatabase(
            os.path.join(self.root, "local.db"),
            library_root=self.lib_local,
            capabilities=SourceCapabilities(),
        )

        self.hub = MultiSourceDatabaseHub(
            {
                "twitter": self.db_tw,
                "douyin": self.db_dy,
                "local": self.db_local,
            }
        )

        self.tw_plugin = _DummyPlugin(
            "twitter",
            {
                "targets": {"medias": ["Alice", "Bob"], "media_types": {"alice": "image", "bob": "video"}},
                "crawler": {"crawl_likes": True},
                "auth": {"account_name": "myacc", "uid": "999"},
            },
            twitter_hooks,
        )
        self.dy_plugin = _DummyPlugin(
            "douyin",
            {
                "targets": {"creators": ["SEC_A"]},
                "crawler": {"crawl_uncategorized_favorites": True, "disabled_collects_ids": []},
            },
            douyin_hooks,
        )
        self.pm = _FakePluginManager({"twitter": self.tw_plugin, "douyin": self.dy_plugin})
        self.ws_events: list[dict] = []
        self.ai_jm = _FakeJobManager()
        self.series_jm = _FakeJobManager()
        self.srv = SimpleNamespace(
            db=self.hub,
            plugin_manager=self.pm,
            ai_job_manager=self.ai_jm,
            series_job_manager=self.series_jm,
            thumbs=None,
            broadcast_sync=lambda ev: self.ws_events.append(ev),
            schedule_bootstrap_snapshot_refresh=lambda: None,
        )

    def tearDown(self) -> None:
        self.db_tw.close_all()
        self.db_dy.close_all()
        self.db_local.close_all()
        self._tmp.cleanup()

    def _seed_creator_work(
        self,
        db: MediaDatabase,
        lib_root: str,
        *,
        source: str,
        handle: str,
        display_name: str,
        folder_rel: str,
        work_id: str,
        filename: str,
        content: bytes = b"imgdata",
        is_favorite: bool = False,
        group_type: str = "",
        favcat: int = -1,
    ) -> tuple[int, int, str]:
        abs_dir = os.path.join(lib_root, *folder_rel.split("/"))
        os.makedirs(abs_dir, exist_ok=True)
        abs_file = os.path.join(abs_dir, filename)
        with open(abs_file, "wb") as f:
            f.write(content)
        rel_file = f"{folder_rel}/{filename}"
        db.upsert_crawled_works_batch(
            [
                {
                    "source": source,
                    "work_id": work_id,
                    "creator_handle": handle,
                    "creator_display_name": display_name,
                    "creator_group_type": group_type,
                    "creator_favcat": favcat,
                    "folder_rel_path": folder_rel,
                    "title": f"title_{work_id}",
                    "content_text": f"text_{work_id}",
                    "published_at": int(time.time()),
                    "media_files": [
                        {
                            "media_index": 0,
                            "rel_path": rel_file,
                            "media_type": "image",
                            "width": 100,
                            "height": 100,
                            "file_size": len(content),
                        }
                    ],
                }
            ]
        )
        with db._write_lock:
            conn = db._get_conn()
            crow = conn.execute("SELECT id FROM creators WHERE source = ? AND handle = ?", (source, handle)).fetchone()
            cid = int(crow["id"])
            wrow = conn.execute(
                "SELECT id FROM works WHERE source = ? AND creator_id = ? AND work_id = ?",
                (source, cid, work_id),
            ).fetchone()
            wid = int(wrow["id"])
            if is_favorite:
                conn.execute("UPDATE works SET is_favorite = 1 WHERE id = ?", (wid,))
            conn.commit()
        return cid, wid, abs_file

    def test_migration_039_idempotent_and_backup(self):
        proj = os.path.join(self.root, "mig_proj")
        tw_data = os.path.join(proj, "plugins", "twitter", "data")
        os.makedirs(tw_data, exist_ok=True)
        db_file = os.path.join(tw_data, "twitter.db")
        conn = sqlite3.connect(db_file)
        conn.execute("CREATE TABLE creators (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, handle TEXT)")
        conn.execute("INSERT INTO creators(source, handle) VALUES ('twitter', 'u1')")
        conn.execute("PRAGMA user_version = 13")
        conn.commit()
        conn.close()

        res1 = mig_039.migrate(proj)
        self.assertFalse(res1["skipped"])
        self.assertTrue(res1["backup_dir"] and os.path.isdir(res1["backup_dir"]))
        self.assertEqual(res1["errors"], [])

        conn2 = sqlite3.connect(db_file)
        cols = {r[1] for r in conn2.execute("PRAGMA table_info(creators)").fetchall()}
        self.assertIn("trashed_at", cols)
        has_tf = conn2.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trash_folders'").fetchone()
        self.assertIsNotNone(has_tf)
        ver = conn2.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(ver, 14)
        self.assertLessEqual(ver, CURRENT_SCHEMA_VERSION)
        conn2.close()

        # 幂等二跑直接跳过
        res2 = mig_039.migrate(proj)
        self.assertTrue(res2["skipped"])
        self.assertEqual(res2["databases"], [])

    def test_trash_isolate_no_rescan_filter_cover_and_restore(self):
        cid, w_keep, abs_keep = self._seed_creator_work(
            self.db_dy,
            self.lib_dy,
            source="douyin",
            handle="favorites_123",
            display_name="精选合集",
            folder_rel="收藏夹/精选合集",
            work_id="dy_1",
            filename="dy_1-0.jpg",
            content=b"JPEG_COVER_DATA",
            is_favorite=True,
            group_type="favorites",
        )
        _, w_single_del, _ = self._seed_creator_work(
            self.db_dy,
            self.lib_dy,
            source="douyin",
            handle="favorites_123",
            display_name="精选合集",
            folder_rel="收藏夹/精选合集",
            work_id="dy_2",
            filename="dy_2-0.jpg",
            content=b"SINGLE_DEL",
            group_type="favorites",
        )
        # 先独立单删 dy_2，后续文件夹还原时它不能被误还原
        self.db_dy.move_works_to_trash([w_single_del], action_type="delete")
        self.ai_jm.active_map[("douyin", cid)] = "ai_job_1"
        self.series_jm.active_map[("douyin", cid)] = "sr_job_1"

        # 预览接口
        ctx_p, sent_p = _make_ctx(self.srv, "GET", "/api/trash/folders/preview", qs={"source": ["douyin"], "creator_id": [str(cid)]})
        asyncio.run(handle_trash_routes(ctx_p))
        self.assertEqual(sent_p[0][0], 200)
        self.assertTrue(sent_p[0][1]["in_target_list"])
        self.assertEqual(sent_p[0][1]["local_favorite_count"], 1)
        self.assertEqual(sent_p[0][1]["work_count"], 1)

        # 执行移入回收站（未传 online_unfavorite，默认必须为 False）
        ctx_t, sent_t = _make_ctx(self.srv, "POST", "/api/trash/folders", body={"source": "douyin", "creator_id": cid})
        asyncio.run(handle_trash_routes(ctx_t))
        self.assertEqual(sent_t[0][0], 200)
        folder = sent_t[0][1]["folder"]
        self.assertFalse(folder["online_unfavorite"])
        self.assertTrue(sent_t[0][1]["config_unlinked"])
        self.assertIn("123", self.dy_plugin.load_raw_config()["crawler"]["disabled_collects_ids"])
        self.assertEqual(self.ai_jm.cancelled, ["ai_job_1"])
        self.assertEqual(self.series_jm.cancelled, ["sr_job_1"])
        self.assertEqual(len(self.pm.removed_queue_calls), 1)

        # 物理已隔离至 .phanes_trash/ 且空父目录 收藏夹/ 已清理，lib_dy 仍在
        self.assertFalse(os.path.exists(abs_keep))
        self.assertFalse(os.path.exists(os.path.join(self.lib_dy, "收藏夹")))
        self.assertTrue(os.path.isdir(self.lib_dy))
        trashed_abs = os.path.join(self.lib_dy, *folder["trashed_rel_path"].split("/"), "dy_1-0.jpg")
        self.assertTrue(os.path.isfile(trashed_abs))

        # 正常查询已过滤，且重新 ingest 不会复活
        self.assertIsNone(self.db_dy.get_creator_detail(cid))
        self.assertEqual(self.db_dy.query_gallery_creators()["total"], 0)
        self.assertEqual(self.db_dy.list_creators_tree(), {})
        self.db_dy.upsert_creator_profile({"source": "douyin", "handle": "favorites_123", "display_name": "RESCAN"})
        self.db_dy.upsert_crawled_works_batch(
            [{"source": "douyin", "work_id": "dy_new", "creator_handle": "favorites_123", "folder_rel_path": "收藏夹/精选合集"}]
        )
        self.assertEqual(self.db_dy.query_gallery_creators()["total"], 0)

        # GET /api/trash?action_type=folder 仅返回 folders
        ctx_l, sent_l = _make_ctx(self.srv, "GET", "/api/trash", qs={"action_type": ["folder"]})
        asyncio.run(handle_trash_routes(ctx_l))
        self.assertEqual(sent_l[0][1]["items"], [])
        self.assertEqual(len(sent_l[0][1]["folders"]), 1)
        self.assertEqual(sent_l[0][1]["folder_count"], 1)
        self.assertEqual(sent_l[0][1]["trash_count"], 2)  # 1 work + 1 folder

        # 回收站封面缩略图经 FileNotFoundError 回退解析到 .phanes_trash/
        class _FakeThumbs:
            def __init__(self):
                self.seen_paths: list[str] = []

            async def ensure_thumbnail_result(self, full_media_path: str, **kw):
                self.seen_paths.append(full_media_path)
                if not os.path.isfile(full_media_path):
                    raise FileNotFoundError(full_media_path)
                return b"WEBP_OK", False

        fake_thumbs = _FakeThumbs()
        self.srv.thumbs = fake_thumbs
        raw_resp: list = []
        ctx_m, _ = _make_ctx(self.srv, "GET", f"/api/thumb/{w_keep}", qs={"source": ["douyin"]}, raw_sent=raw_resp)
        asyncio.run(handle_media_routes(ctx_m))
        self.assertEqual(raw_resp[0][0], 200)
        self.assertEqual(raw_resp[0][1], b"WEBP_OK")
        self.assertIn(".phanes_trash", fake_thumbs.seen_paths[-1])

        # 还原文件夹：物理归位、重新勾选同步、保留 is_favorite=1、不误还原 dy_2
        ctx_r, sent_r = _make_ctx(
            self.srv,
            "POST",
            "/api/trash/folders/restore",
            body={"items": [{"id": folder["id"], "source": "douyin"}]},
        )
        asyncio.run(handle_trash_routes(ctx_r))
        self.assertEqual(sent_r[0][0], 200)
        self.assertEqual(sent_r[0][1]["restored_count"], 1)
        self.assertEqual(sent_r[0][1]["config_restored_count"], 1)
        self.assertNotIn("123", self.dy_plugin.load_raw_config()["crawler"]["disabled_collects_ids"])
        self.assertTrue(os.path.isfile(abs_keep))
        conn = self.db_dy._get_conn()
        w1_row = conn.execute("SELECT trashed_at, is_favorite FROM works WHERE id = ?", (w_keep,)).fetchone()
        w2_row = conn.execute("SELECT trashed_at FROM works WHERE id = ?", (w_single_del,)).fetchone()
        self.assertEqual(w1_row["trashed_at"], 0)
        self.assertEqual(w1_row["is_favorite"], 1)
        self.assertGreater(w2_row["trashed_at"], 0)

    def test_hardlink_protection_multifolder_unfav_and_remote_failure_defer(self):
        cid_a, _, file_a = self._seed_creator_work(
            self.db_dy, self.lib_dy,
            source="douyin", handle="favorites_a", display_name="A", folder_rel="收藏夹/A",
            work_id="shared_1", filename="shared_1-0.jpg", content=b"SHARED", group_type="favorites",
        )
        # 在 A 中再加一个独有作品 unique_1
        self._seed_creator_work(
            self.db_dy, self.lib_dy,
            source="douyin", handle="favorites_a", display_name="A", folder_rel="收藏夹/A",
            work_id="unique_1", filename="unique_1-0.jpg", content=b"UNIQUE", group_type="favorites",
        )
        _, _, file_b = self._seed_creator_work(
            self.db_dy, self.lib_dy,
            source="douyin", handle="favorites_b", display_name="B", folder_rel="收藏夹/B",
            work_id="shared_1", filename="shared_1-0.jpg", content=b"TEMP", group_type="favorites",
        )
        os.remove(file_b)
        os.link(file_a, file_b)

        past = int(time.time()) - 40 * 86400
        folder = self.db_dy.move_folder_to_trash(
            cid_a, source="douyin", is_likes_folder=True, online_unfavorite=True, now_ts=past
        ) if hasattr(self.db_dy, "move_folder_to_trash") else self.hub.move_folder_to_trash(
            cid_a, source="douyin", is_likes_folder=True, online_unfavorite=True, now_ts=past
        )

        # 远端取消收藏失败：到期清理必须保留该文件夹并顺延 expires_at
        called_work_ids: list[str] = []

        async def _fail_unfav(srv, source, detail, **kw):
            called_work_ids.append(str(detail["work_id"]))
            raise OnlineActionError("网络超时")

        with patch("core.routes.trash_folders.execute_plugin_unfavorite", _fail_unfav):
            res_fail = asyncio.run(run_expired_trash_cleanup(self.srv, now_ts=int(time.time())))
        self.assertFalse(res_fail["ok"])
        self.assertEqual(called_work_ids, ["unique_1"])  # shared_1 在夹 B 仍活跃，绝不能被取消！
        self.assertEqual(self.hub.count_trash_folders(source="douyin"), 1)
        still = self.hub.list_trash_folders(source="douyin")[0]
        self.assertGreater(still["expires_at"], int(time.time()) + 3600)

        # 远端成功：彻底清除后，硬链接另一份 file_b 必须完好无损！
        called_work_ids.clear()

        async def _ok_unfav(srv, source, detail, **kw):
            called_work_ids.append(str(detail["work_id"]))
            return {"ok": True}

        with patch("core.routes.trash_folders.execute_plugin_unfavorite", _ok_unfav):
            ctx_pg, sent_pg = _make_ctx(
                self.srv,
                "POST",
                "/api/trash/folders/purge",
                body={"items": [{"id": folder["id"], "source": "douyin"}]},
            )
            asyncio.run(handle_trash_routes(ctx_pg))
        self.assertTrue(sent_pg[0][1]["ok"])
        self.assertEqual(called_work_ids, ["unique_1"])
        self.assertEqual(self.hub.count_trash_folders(source="douyin"), 0)
        self.assertTrue(os.path.isfile(file_b))
        with open(file_b, "rb") as f:
            self.assertEqual(f.read(), b"SHARED")

    def test_guards_local_400_running_409_permission_error_409_and_skip_unlink(self):
        # local 源拒绝 400
        lcid, _, _ = self._seed_creator_work(
            self.db_local, self.lib_local,
            source="local", handle="l1", display_name="L1", folder_rel="L1",
            work_id="lw1", filename="lw1-0.jpg",
        )
        ctx_loc, sent_loc = _make_ctx(self.srv, "POST", "/api/trash/folders", body={"source": "local", "creator_id": lcid})
        asyncio.run(handle_trash_routes(ctx_loc))
        self.assertEqual(sent_loc[0][0], 400)

        # twitter 运行中拦截 409
        tcid, _, tabs = self._seed_creator_work(
            self.db_tw, self.lib_tw,
            source="twitter", handle="Alice", display_name="Alice", folder_rel="Alice(1)",
            work_id="tw1", filename="tw1-0.jpg",
        )
        self.pm.running.add("twitter")
        ctx_run, sent_run = _make_ctx(self.srv, "POST", "/api/trash/folders", body={"source": "twitter", "creator_id": tcid})
        asyncio.run(handle_trash_routes(ctx_run))
        self.assertEqual(sent_run[0][0], 409)
        self.assertTrue(os.path.isfile(tabs))
        self.pm.running.clear()

        # PermissionError 文件占用：零 DB 改动且零配置改动
        with patch("core.db.trash_folder_ops.os.replace", side_effect=PermissionError("locked")):
            ctx_pe, sent_pe = _make_ctx(self.srv, "POST", "/api/trash/folders", body={"source": "twitter", "creator_id": tcid})
            asyncio.run(handle_trash_routes(ctx_pe))
        self.assertEqual(sent_pe[0][0], 409)
        self.assertEqual(self.hub.count_trash_folders(source="twitter"), 0)
        self.assertIn("Alice", self.tw_plugin.load_raw_config()["targets"]["medias"])
        self.assertEqual(self.tw_plugin.saved_count, 0)

        # skip_config_unlink + removed_target_payload 流程：还原时仍自动加回！
        self.tw_plugin._config["targets"]["medias"] = ["Bob"]
        ctx_sk, sent_sk = _make_ctx(
            self.srv,
            "POST",
            "/api/trash/folders",
            body={
                "source": "twitter",
                "creator_id": tcid,
                "skip_config_unlink": True,
                "removed_target_payload": {"kind": "media", "removed_media": "Alice", "saved_media_type": "image"},
            },
        )
        asyncio.run(handle_trash_routes(ctx_sk))
        self.assertEqual(sent_sk[0][0], 200)
        self.assertFalse(sent_sk[0][1]["config_unlinked"])
        fid = sent_sk[0][1]["folder"]["id"]

        ctx_rs, sent_rs = _make_ctx(self.srv, "POST", "/api/trash/folders/restore", body={"items": [{"id": fid, "source": "twitter"}]})
        asyncio.run(handle_trash_routes(ctx_rs))
        self.assertEqual(sent_rs[0][1]["config_restored_count"], 1)
        self.assertIn("Alice", self.tw_plugin.load_raw_config()["targets"]["medias"])
        self.assertEqual(self.tw_plugin.load_raw_config()["targets"]["media_types"]["alice"], "image")

    def test_all_plugin_config_link_hooks(self):
        # Pixiv
        p_cfg = {"targets": {"artist_uids": ["111", "222"]}}
        p_info = {"external_id": "111", "handle": "111"}
        self.assertTrue(pixiv_hooks.inspect_folder_config_link(p_info, p_cfg)["in_target_list"])
        u = pixiv_hooks.unlink_folder_from_config(p_info, p_cfg)
        self.assertEqual(u["config_patch"]["targets"]["artist_uids"], ["222"])
        r = pixiv_hooks.relink_folder_to_config(u["restore_payload"], u["config_patch"])
        self.assertIn("111", r["config_patch"]["targets"]["artist_uids"])

        # EHentai
        eh_cfg = {"crawler": {"favcats": [0, 2, 5]}}
        eh_info = {"favcat": 2, "handle": "favcat_2", "display_name": "Fav2"}
        u = ehentai_hooks.unlink_folder_from_config(eh_info, eh_cfg)
        self.assertEqual(u["config_patch"]["crawler"]["favcats"], [0, 5])
        r = ehentai_hooks.relink_folder_to_config(u["restore_payload"], u["config_patch"])
        self.assertEqual(r["config_patch"]["crawler"]["favcats"], [0, 2, 5])

        # JMComic: author / fav / local_favorites
        jm_cfg = {"targets": {"authors": ["A1", "A2"]}, "crawler": {"disabled_collects_ids": []}}
        u_auth = jmcomic_hooks.unlink_folder_from_config({"group_type": "author", "handle": "A1"}, jm_cfg)
        self.assertEqual(u_auth["config_patch"]["targets"]["authors"], ["A2"])
        r_auth = jmcomic_hooks.relink_folder_to_config(u_auth["restore_payload"], u_auth["config_patch"])
        self.assertIn("A1", r_auth["config_patch"]["targets"]["authors"])
        u_fav = jmcomic_hooks.unlink_folder_from_config({"handle": "fav_77", "display_name": "F77"}, jm_cfg)
        self.assertEqual(u_fav["config_patch"]["crawler"]["disabled_collects_ids"], ["77"])
        r_fav = jmcomic_hooks.relink_folder_to_config(u_fav["restore_payload"], u_fav["config_patch"])
        self.assertEqual(r_fav["config_patch"]["crawler"]["disabled_collects_ids"], [])
        self.assertFalse(jmcomic_hooks.unlink_folder_from_config({"handle": "local_favorites"}, jm_cfg)["changed"])

        # Hunter: no-op
        self.assertFalse(hunter_hooks.inspect_folder_config_link({"handle": "x"}, {})["in_target_list"])
        self.assertFalse(hunter_hooks.unlink_folder_from_config({"handle": "x"}, {})["changed"])
        self.assertFalse(hunter_hooks.relink_folder_to_config({"x": 1}, {})["changed"])

    def _seed_rated_work_extra(
        self,
        db: MediaDatabase,
        lib_root: str,
        *,
        source: str,
        handle: str,
        display_name: str,
        folder_rel: str,
        work_id: str,
        filename: str,
        width: int,
        height: int,
        media_type: str = "image",
        published_at: int = 1700000000,
        rating: str | None = None,
        content: bytes = b"imgdata",
        is_favorite: bool = False,
        audio_rel: str | None = None,
    ) -> tuple[int, int, str]:
        abs_dir = os.path.join(lib_root, *folder_rel.split("/"))
        os.makedirs(abs_dir, exist_ok=True)
        abs_file = os.path.join(abs_dir, filename)
        with open(abs_file, "wb") as f:
            f.write(content)
        rel_file = f"{folder_rel}/{filename}"
        extra: dict = {}
        if audio_rel:
            extra["audio"] = {"rel_path": audio_rel, "title": "BGM", "duration_ms": 5000, "file_size": 12}
        db.upsert_crawled_works_batch(
            [
                {
                    "source": source,
                    "work_id": work_id,
                    "creator_handle": handle,
                    "creator_display_name": display_name,
                    "folder_rel_path": folder_rel,
                    "title": f"title_{work_id}",
                    "content_text": f"caption_{work_id}",
                    "published_at": published_at,
                    "extra_metadata": extra,
                    "media_files": [
                        {
                            "media_index": 0,
                            "rel_path": rel_file,
                            "media_type": media_type,
                            "width": width,
                            "height": height,
                            "file_size": len(content),
                        }
                    ],
                }
            ]
        )
        with db._write_lock:
            conn = db._get_conn()
            crow = conn.execute("SELECT id FROM creators WHERE source = ? AND handle = ?", (source, handle)).fetchone()
            cid = int(crow["id"])
            wrow = conn.execute(
                "SELECT id FROM works WHERE source = ? AND creator_id = ? AND work_id = ?",
                (source, cid, work_id),
            ).fetchone()
            wid = int(wrow["id"])
            if is_favorite:
                conn.execute("UPDATE works SET is_favorite = 1 WHERE id = ?", (wid,))
            if rating is not None:
                conn.execute(
                    "INSERT INTO work_ai_summary(work_id, rating_level, updated_at) VALUES (?, ?, ?)",
                    (wid, rating, int(time.time())),
                )
            conn.commit()
        return cid, wid, abs_file

    def test_list_trash_folders_preview_works_and_teen_mode_cover_fallback(self):
        base_ts = 1700001000
        # 插入 8 个作品：最新 1 个设为 r18（默认封面），倒数第 2 个单删排除，其余 all_ages
        wids = []
        cid = 0
        for i in range(8):
            is_r18 = i == 7
            is_vid = i == 6
            cid, wid, _ = self._seed_rated_work_extra(
                self.db_dy,
                self.lib_dy,
                source="douyin",
                handle="fav_preview",
                display_name="预览测试夹",
                folder_rel="收藏夹/预览测试夹",
                work_id=f"pv_{i}",
                filename=f"pv_{i}-0.{'mp4' if is_vid else 'jpg'}",
                width=800 + i * 10,
                height=1200 + i * 20,
                media_type="video" if is_vid else "image",
                published_at=base_ts + i * 10,
                rating="r18" if is_r18 else "all_ages",
            )
            wids.append(wid)

        # 再建一个纯 r18 文件夹，开启青少年模式后 preview_works 为空且 cover_work_row_id 置 None
        cid_r18_only, wid_r18_only, _ = self._seed_rated_work_extra(
            self.db_dy,
            self.lib_dy,
            source="douyin",
            handle="fav_r18_only",
            display_name="纯R18夹",
            folder_rel="收藏夹/纯R18夹",
            work_id="r18_only_1",
            filename="r18_only_1-0.jpg",
            width=600,
            height=900,
            published_at=base_ts + 100,
            rating="r18",
        )

        # 单删索引为 5 的作品
        self.db_dy.move_works_to_trash([wids[5]], action_type="delete", now_ts=base_ts + 500)
        folder = self.hub.move_folder_to_trash(cid, source="douyin", now_ts=base_ts + 1000)
        folder_r18 = self.hub.move_folder_to_trash(cid_r18_only, source="douyin", now_ts=base_ts + 1001)
        self.assertEqual(folder["cover_work_row_id"], wids[7])

        # 无内容过滤：最多 6 张，倒序排除单删的 wids[5]
        listed_all = self.hub.list_trash_folders(source="douyin")
        f_main = next(it for it in listed_all if it["id"] == folder["id"])
        pws = f_main["preview_works"]
        self.assertEqual(len(pws), 6)
        self.assertEqual([p["id"] for p in pws], [wids[7], wids[6], wids[4], wids[3], wids[2], wids[1]])
        self.assertEqual(pws[0]["width"], 870)
        self.assertEqual(pws[0]["height"], 1340)
        self.assertEqual(pws[0]["cover_width"], 870)
        self.assertEqual(pws[0]["cover_height"], 1340)
        self.assertEqual(pws[0]["media_type"], "image")
        self.assertEqual(pws[0]["cover_type"], "image")
        self.assertEqual(pws[0]["page_count"], 1)
        self.assertFalse(pws[0]["has_video"])
        self.assertFalse(pws[0]["is_video"])
        self.assertTrue(pws[1]["has_video"])
        self.assertTrue(pws[1]["is_video"])
        self.assertEqual(pws[0]["source"], "douyin")

        # 开启青少年模式：不得泄露 r18 封面，preview_works 仅含 all_ages
        self.hub.set_allowed_ratings(frozenset({"all_ages"}))
        try:
            listed_teen = self.hub.list_trash_folders(source="douyin")
            ft_main = next(it for it in listed_teen if it["id"] == folder["id"])
            self.assertEqual(
                [p["id"] for p in ft_main["preview_works"]],
                [wids[6], wids[4], wids[3], wids[2], wids[1], wids[0]],
            )
            self.assertEqual(ft_main["cover_work_row_id"], wids[6])
            self.assertEqual(ft_main["cover_rel_path"], "")

            ft_r18 = next(it for it in listed_teen if it["id"] == folder_r18["id"])
            self.assertEqual(ft_r18["preview_works"], [])
            self.assertIsNone(ft_r18["cover_work_row_id"])
            self.assertEqual(ft_r18["cover_rel_path"], "")
        finally:
            self.hub.set_allowed_ratings(None)

        # 验证 hub 直接查无 source 抛 ValueError
        with self.assertRaises(ValueError):
            self.hub.get_trash_folder_works(folder["id"], source="")

    def test_get_trash_folder_works_route_pagination_isolation_and_teen_mode(self):
        base_ts = 1700002000
        dy_wids = []
        dy_cid = 0
        for i in range(4):
            dy_cid, wid, _ = self._seed_rated_work_extra(
                self.db_dy,
                self.lib_dy,
                source="douyin",
                handle="fav_works_dy",
                display_name="DY作品夹",
                folder_rel="收藏夹/DY作品夹",
                work_id=f"dyw_{i}",
                filename=f"dyw_{i}-0.jpg",
                width=500 + i,
                height=700 + i,
                published_at=base_ts + i,
                rating="r18" if i == 3 else "all_ages",
                is_favorite=(i == 2),
            )
            dy_wids.append(wid)
        tw_cid, tw_wid, _ = self._seed_rated_work_extra(
            self.db_tw,
            self.lib_tw,
            source="twitter",
            handle="tw_iso",
            display_name="TW隔离夹",
            folder_rel="tw_iso",
            work_id="tww_0",
            filename="tww_0-0.jpg",
            width=400,
            height=400,
            published_at=base_ts + 50,
            rating="all_ages",
        )
        # 单删 dy_wids[1]，不应出现在 folder works 中
        self.db_dy.move_works_to_trash([dy_wids[1]], action_type="delete", now_ts=base_ts + 100)
        dy_folder = self.hub.move_folder_to_trash(dy_cid, source="douyin", now_ts=base_ts + 200)
        tw_folder = self.hub.move_folder_to_trash(tw_cid, source="twitter", now_ts=base_ts + 200)

        # 缺 source 返 400
        ctx_400, sent_400 = _make_ctx(self.srv, "GET", f"/api/trash/folders/{dy_folder['id']}/works")
        asyncio.run(handle_trash_routes(ctx_400))
        self.assertEqual(sent_400[0][0], 400)

        # 未知源 / 不存在 ID 返 404
        ctx_unk, sent_unk = _make_ctx(
            self.srv, "GET", f"/api/trash/folders/{dy_folder['id']}/works", qs={"source": ["unknown_site"]}
        )
        asyncio.run(handle_trash_routes(ctx_unk))
        self.assertEqual(sent_unk[0][0], 404)

        ctx_nf, sent_nf = _make_ctx(
            self.srv, "GET", "/api/trash/folders/999999/works", qs={"source": ["douyin"]}
        )
        asyncio.run(handle_trash_routes(ctx_nf))
        self.assertEqual(sent_nf[0][0], 404)

        # 分页第 1 页（offset=0, limit=2）
        ctx_p1, sent_p1 = _make_ctx(
            self.srv,
            "GET",
            f"/api/trash/folders/{dy_folder['id']}/works",
            qs={"source": ["douyin"], "offset": ["0"], "limit": ["2"]},
        )
        asyncio.run(handle_trash_routes(ctx_p1))
        self.assertEqual(sent_p1[0][0], 200)
        p1 = sent_p1[0][1]
        self.assertTrue(p1["ok"])
        self.assertEqual(p1["total"], 3)
        self.assertEqual(p1["offset"], 0)
        self.assertEqual(p1["limit"], 2)
        self.assertTrue(p1["has_more"])
        self.assertEqual([it["id"] for it in p1["items"]], [dy_wids[3], dy_wids[2]])
        it0 = p1["items"][1]
        for key in (
            "id", "source", "creator_id", "creator_name", "creator_handle",
            "title", "caption", "cover_width", "cover_height", "cover_type",
            "media_count", "has_video", "published_at", "like_count", "is_favorited", "trashed_at",
        ):
            self.assertIn(key, it0)
        self.assertTrue(it0["is_favorited"])
        self.assertEqual(it0["caption"], "caption_dyw_2")
        self.assertEqual(p1["folder"]["id"], dy_folder["id"])
        self.assertEqual(len(p1["folder"]["preview_works"]), 3)

        # 多库隔离：twitter 源查同 ID 返回 twitter 夹
        ctx_tw, sent_tw = _make_ctx(
            self.srv,
            "GET",
            f"/api/trash/folders/{tw_folder['id']}/works",
            qs={"source": ["twitter"], "limit": ["999"]},
        )
        asyncio.run(handle_trash_routes(ctx_tw))
        self.assertEqual(sent_tw[0][0], 200)
        self.assertEqual(sent_tw[0][1]["limit"], 200)  # 钳位 1..200
        self.assertEqual([it["id"] for it in sent_tw[0][1]["items"]], [tw_wid])

        # 青少年模式过滤
        self.hub.set_allowed_ratings(frozenset({"all_ages"}))
        try:
            ctx_tm, sent_tm = _make_ctx(
                self.srv,
                "GET",
                f"/api/trash/folders/{dy_folder['id']}/works",
                qs={"source": ["douyin"]},
            )
            asyncio.run(handle_trash_routes(ctx_tm))
            self.assertEqual(sent_tm[0][0], 200)
            tm = sent_tm[0][1]
            self.assertEqual(tm["total"], 2)
            self.assertEqual([it["id"] for it in tm["items"]], [dy_wids[2], dy_wids[0]])
        finally:
            self.hub.set_allowed_ratings(None)

    def test_media_audio_and_work_detail_remap_for_trashed_folder(self):
        # 构造带伴随音频的 all_ages 作品与一个 r18 作品
        folder_rel = "收藏夹/音频夹"
        audio_filename = "aud_1-audio.mp3"
        cid, wid_ok, abs_orig_img = self._seed_rated_work_extra(
            self.db_dy,
            self.lib_dy,
            source="douyin",
            handle="fav_audio",
            display_name="音频夹",
            folder_rel=folder_rel,
            work_id="aud_1",
            filename="aud_1-0.jpg",
            width=640,
            height=480,
            content=b"RAW_IMG_OK",
            rating="all_ages",
            audio_rel=f"{folder_rel}/{audio_filename}",
        )
        abs_orig_audio = os.path.join(self.lib_dy, *folder_rel.split("/"), audio_filename)
        with open(abs_orig_audio, "wb") as f:
            f.write(b"ID3_AUDIO_BYTES")

        _, wid_r18, _ = self._seed_rated_work_extra(
            self.db_dy,
            self.lib_dy,
            source="douyin",
            handle="fav_audio",
            display_name="音频夹",
            folder_rel=folder_rel,
            work_id="aud_r18",
            filename="aud_r18-0.jpg",
            width=640,
            height=480,
            content=b"RAW_IMG_R18",
            rating="r18",
        )

        # 再测一个真实 work_as_folder 子目录结构，验证 full_folder_path 重映射
        folder_rel_waf = "收藏夹/画集夹"
        self.db_dy.set_capabilities(SourceCapabilities(work_as_folder=True))
        waf_cid, waf_wid, _ = self._seed_rated_work_extra(
            self.db_dy,
            self.lib_dy,
            source="douyin",
            handle="fav_waf",
            display_name="画集夹",
            folder_rel=f"{folder_rel_waf}/Book_1",
            work_id="book_1",
            filename="001.jpg",
            width=800,
            height=1200,
            content=b"BOOK_IMG",
            rating="all_ages",
        )
        # 将 creator.folder_rel_path 指向父级收藏夹目录，模拟真实 work_as_folder 2 级结构
        with self.db_dy._write_lock:
            wconn = self.db_dy._get_conn()
            wconn.execute("UPDATE creators SET folder_rel_path = ? WHERE id = ?", (folder_rel_waf, waf_cid))
            wconn.commit()
        self.hub.move_folder_to_trash(waf_cid, source="douyin")
        waf_detail = self.db_dy.get_work_detail(waf_wid)
        self.assertIsNotNone(waf_detail)
        assert waf_detail is not None
        self.assertTrue(os.path.isdir(waf_detail["full_folder_path"]))
        self.assertIn(".phanes_trash", waf_detail["full_folder_path"])
        self.assertTrue(waf_detail["full_folder_path"].replace("\\", "/").endswith("/Book_1"))

        self.db_dy.set_capabilities(SourceCapabilities())
        folder = self.hub.move_folder_to_trash(cid, source="douyin")
        self.assertFalse(os.path.isfile(abs_orig_img))
        self.assertFalse(os.path.isfile(abs_orig_audio))

        # 1) get_work_detail 正常重映射路径并附带 trash_folder_info
        detail = self.db_dy.get_work_detail(wid_ok)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertIsNotNone(detail["trash_folder_info"])
        tfi = detail["trash_folder_info"]
        self.assertEqual(tfi["folder_id"], folder["id"])
        self.assertEqual(tfi["display_name"], "音频夹")
        self.assertEqual(tfi["trashed_at"], folder["trashed_at"])
        self.assertEqual(tfi["expires_at"], folder["expires_at"])
        self.assertGreater(tfi["remaining_days"], 0)
        remapped_media_path = detail["media_files"][0]["full_path"]
        self.assertTrue(os.path.isfile(remapped_media_path))
        self.assertIn(".phanes_trash", remapped_media_path)

        # 2) GET /api/media/{id} 回退直出回收站隔离文件
        raw_media: list = []
        ctx_m, sent_m = _make_ctx(
            self.srv, "GET", f"/api/media/{wid_ok}", qs={"source": ["douyin"]}, raw_sent=raw_media
        )
        asyncio.run(handle_media_routes(ctx_m))
        self.assertEqual(sent_m, [])
        self.assertEqual(raw_media[0][0], 200)
        self.assertEqual(raw_media[0][1], b"RAW_IMG_OK")

        # 3) 青少年模式拦截 R18 /api/media 与 resolve_trashed_folder_media_path
        self.hub.set_allowed_ratings(frozenset({"all_ages"}))
        try:
            self.assertIsNone(resolve_trashed_folder_media_path(self.db_dy, wid_r18, 0))
            raw_r18: list = []
            ctx_r18, sent_r18 = _make_ctx(
                self.srv, "GET", f"/api/media/{wid_r18}", qs={"source": ["douyin"]}, raw_sent=raw_r18
            )
            asyncio.run(handle_media_routes(ctx_r18))
            self.assertEqual(raw_r18, [])
            self.assertEqual(sent_r18[0][0], 404)
        finally:
            self.hub.set_allowed_ratings(None)

        # 4) GET /api/audio/{id} 与 resolve_audio_path_by_work 回收站安全回退
        audio_info = self.db_dy.resolve_audio_path_by_work(wid_ok)
        self.assertIsNotNone(audio_info)
        assert audio_info is not None
        self.assertTrue(os.path.isfile(audio_info["full_path"]))
        self.assertIn(".phanes_trash", audio_info["full_path"])

        raw_aud: list = []
        ctx_a, sent_a = _make_ctx(
            self.srv, "GET", f"/api/audio/{wid_ok}", qs={"source": ["douyin"]}, raw_sent=raw_aud
        )
        asyncio.run(handle_media_routes(ctx_a))
        self.assertEqual(sent_a, [])
        self.assertEqual(raw_aud[0][0], 200)
        self.assertEqual(raw_aud[0][1], b"ID3_AUDIO_BYTES")

        # 5) 路径穿越防护：resolve_trashed_folder_audio_path 拒绝 .. 穿越
        evil_audio = dict(audio_info)
        evil_audio["rel_path"] = "../outside.mp3"
        self.assertIsNone(
            resolve_trashed_folder_audio_path(
                evil_audio,
                folder_rel_path=folder_rel,
                trashed_rel_path=folder["trashed_rel_path"],
                library_root=self.lib_dy,
            )
        )
        evil_prefix_res = resolve_trashed_folder_audio_path(
            audio_info,
            folder_rel_path=folder_rel,
            trashed_rel_path="../../outside",
            library_root=self.lib_dy,
        )
        self.assertIsNone(evil_prefix_res)


if __name__ == "__main__":
    unittest.main()
