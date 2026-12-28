"""
离线单元测试：覆盖单文件 SQLite 缩略图缓存、编号数据迁移脚本、初次部署默认配置生成与更新检查状态。
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest

from PIL import Image

from core.plugin_manager import ManagedPlugin
from core.thumbs import ThumbnailService
from core.updater import AppUpdater
from tools.migrations.runner import (
    clear_all_migration_backups,
    create_migration_backup,
    delete_migration_backup,
    ensure_fresh_install_state,
    list_migration_backups,
    load_migration_state,
    migration_backups_dir,
    run_pending_migrations,
)


class TestSingleFileThumbCacheAndMigrations(unittest.TestCase):
    def test_sqlite_thumb_cache_generate_and_stats(self):
        with tempfile.TemporaryDirectory() as td:
            src_img = os.path.join(td, "sample.jpg")
            Image.new("RGB", (800, 600), (40, 120, 200)).save(src_img, format="JPEG")

            thumbs_dir = os.path.join(td, "data", "thumbs")
            avatars_dir = os.path.join(td, "data", "avatars")
            db_path = os.path.join(td, "data", "thumbs_cache.db")
            svc = ThumbnailService(thumbs_dir, avatars_dir, cache_db_path=db_path)
            try:
                data1 = asyncio.run(svc.ensure_thumbnail_bytes(src_img, target_height=240))
                self.assertTrue(len(data1) > 0)
                self.assertEqual(data1[:4], b"RIFF")

                # 第二次命中 SQLite 缓存
                data2 = asyncio.run(svc.ensure_thumbnail_bytes(src_img, target_height=240))
                self.assertEqual(data1, data2)

                # 生成头像也进入同一个 SQLite 单文件
                ava = asyncio.run(
                    svc.ensure_creator_avatar_bytes("twitter", "demo_artist", fallback_image_path=src_img)
                )
                self.assertIsNotNone(ava)
                self.assertEqual(ava[:4], b"RIFF")

                stats = svc.get_cache_stats()
                self.assertEqual(stats["file_count"], 2)
                self.assertTrue(os.path.isfile(db_path))
                self.assertFalse(hasattr(svc, "clear_thumbs_cache"))
            finally:
                svc.close()

    def test_migration_001_packs_legacy_thumbs_and_cleans_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            # 模拟仓库内已存在 tools/migrations/001_thumbs_to_db.py（复用真实脚本目录）
            # 复制真实脚本到临时项目
            real_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            mig_dst = os.path.join(td, "tools", "migrations")
            os.makedirs(mig_dst, exist_ok=True)
            with open(os.path.join(real_root, "tools", "migrations", "001_thumbs_to_db.py"), "r", encoding="utf-8") as rf:
                with open(os.path.join(mig_dst, "001_thumbs_to_db.py"), "w", encoding="utf-8") as wf:
                    wf.write(rf.read())

            # 写入旧版散文件缩略图与头像
            old_thumb_dir = os.path.join(td, "data", "thumbs", "ab")
            old_ava_dir = os.path.join(td, "data", "avatars")
            os.makedirs(old_thumb_dir, exist_ok=True)
            os.makedirs(old_ava_dir, exist_ok=True)
            with open(os.path.join(old_thumb_dir, "abcdef123456.webp"), "wb") as f:
                f.write(b"RIFF\x00\x00\x00\x00WEBPthumb")
            with open(os.path.join(old_ava_dir, "pixiv_999.webp"), "wb") as f:
                f.write(b"RIFF\x00\x00\x00\x00WEBPava")

            res = run_pending_migrations(td)
            self.assertEqual(res["last_applied"], 1)
            self.assertEqual(len(res["applied"]), 1)
            self.assertFalse(os.path.exists(os.path.join(td, "data", "thumbs")))
            self.assertFalse(os.path.exists(os.path.join(td, "data", "avatars")))

            # 验证数据已在 thumbs_cache.db 中可读
            svc = ThumbnailService(
                os.path.join(td, "data", "thumbs"),
                os.path.join(td, "data", "avatars"),
                cache_db_path=os.path.join(td, "data", "thumbs_cache.db"),
            )
            try:
                self.assertEqual(svc.get_cache_stats()["file_count"], 2)
                self.assertEqual(svc._store.get("abcdef123456"), b"RIFF\x00\x00\x00\x00WEBPthumb")
                self.assertEqual(svc._store.get("pixiv_999"), b"RIFF\x00\x00\x00\x00WEBPava")
            finally:
                svc.close()

            # 再次运行应幂等跳过
            res2 = run_pending_migrations(td)
            self.assertEqual(res2["applied"], [])

    def test_fresh_install_skips_historical_migrations(self):
        with tempfile.TemporaryDirectory() as td:
            real_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            mig_dst = os.path.join(td, "tools", "migrations")
            os.makedirs(mig_dst, exist_ok=True)
            with open(os.path.join(real_root, "tools", "migrations", "001_thumbs_to_db.py"), "r", encoding="utf-8") as rf:
                with open(os.path.join(mig_dst, "001_thumbs_to_db.py"), "w", encoding="utf-8") as wf:
                    wf.write(rf.read())

            st = ensure_fresh_install_state(td)
            self.assertEqual(st["last_applied"], 1)
            self.assertEqual(load_migration_state(td)["last_applied"], 1)

    def test_plugin_and_app_fallback_to_default_config_without_writing_files(self):
        from core.app_config import load_app_settings
        from core.plugin_sdk import load_plugin_config

        with tempfile.TemporaryDirectory() as td:
            pdir = os.path.join(td, "demo_plugin")
            os.makedirs(pdir, exist_ok=True)
            default_cfg = {
                "run_mode": "update",
                "paths": {"library_path": ""},
                "crawler": {"delay": 1.5, "new_flag": True},
            }
            with open(os.path.join(pdir, "default_config.json"), "w", encoding="utf-8") as f:
                json.dump(default_cfg, f)

            manifest = {"id": "demo", "source": "demo", "name": "Demo"}
            plugin = ManagedPlugin(pdir, manifest)
            cfg_path = os.path.join(pdir, "config.json")
            # 未自定义配置时不自动生成 config.json，直接回退读取 default_config.json
            self.assertFalse(os.path.isfile(cfg_path))
            self.assertEqual(plugin.load_config()["crawler"]["delay"], 1.5)
            self.assertEqual(load_plugin_config(pdir)["crawler"]["delay"], 1.5)

            # 模拟已有用户配置（缺少新版本键 new_flag）：读时合并补齐且不擅自改写磁盘文件
            user_raw = {"run_mode": "traverse", "paths": {"library_path": "D:\\my_lib"}, "crawler": {"delay": 3.0}}
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(user_raw, f)

            plugin2 = ManagedPlugin(pdir, manifest)
            merged = plugin2.load_config()
            self.assertEqual(merged["run_mode"], "traverse")
            self.assertEqual(merged["paths"]["library_path"], "D:\\my_lib")
            self.assertEqual(merged["crawler"]["delay"], 3.0)
            self.assertTrue(merged["crawler"]["new_flag"])
            with open(cfg_path, "r", encoding="utf-8") as f:
                self.assertNotIn("new_flag", json.load(f)["crawler"])

            # 全局 app_settings.json 缺失时同样直接回退默认配置，不写盘生成
            missing_app_cfg = os.path.join(td, "app_settings.json")
            app_cfg = load_app_settings(missing_app_cfg)
            self.assertFalse(os.path.isfile(missing_app_cfg))
            self.assertEqual(app_cfg["preferences"]["theme"], "dark")

    def test_migration_005_cleans_unmodified_configs_and_preserves_custom(self):
        import importlib.util

        real_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        mig_path = os.path.join(real_root, "tools", "migrations", "005_cleanup_unmodified_default_configs.py")
        spec = importlib.util.spec_from_file_location("mig_005_test", mig_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "core"), exist_ok=True)
            os.makedirs(os.path.join(td, "data"), exist_ok=True)
            os.makedirs(os.path.join(td, "plugins", "pixiv"), exist_ok=True)
            os.makedirs(os.path.join(td, "plugins", "twitter"), exist_ok=True)

            app_def = {"preferences": {"theme": "dark"}}
            with open(os.path.join(td, "core", "default_app_settings.json"), "w", encoding="utf-8") as f:
                json.dump(app_def, f)
            with open(os.path.join(td, "data", "app_settings.json"), "w", encoding="utf-8") as f:
                json.dump(app_def, f)

            px_def = {"run_mode": "update", "auth": {"cookies": ""}}
            with open(os.path.join(td, "plugins", "pixiv", "default_config.json"), "w", encoding="utf-8") as f:
                json.dump(px_def, f)
            with open(os.path.join(td, "plugins", "pixiv", "config.json"), "w", encoding="utf-8") as f:
                json.dump(px_def, f)

            tw_def = {"run_mode": "update", "paths": {"library_path": ""}}
            tw_custom = {"run_mode": "update", "paths": {"library_path": "D:\\my_twitter"}}
            with open(os.path.join(td, "plugins", "twitter", "default_config.json"), "w", encoding="utf-8") as f:
                json.dump(tw_def, f)
            with open(os.path.join(td, "plugins", "twitter", "config.json"), "w", encoding="utf-8") as f:
                json.dump(tw_custom, f)

            res1 = mod.migrate(td)
            self.assertFalse(res1["skipped"])
            self.assertEqual(sorted(res1["removed"]), ["data/app_settings.json", "plugins/pixiv/config.json"])
            self.assertIsNotNone(res1["backup_dir"])
            self.assertTrue(os.path.isfile(os.path.join(res1["backup_dir"], "manifest.json")))
            self.assertFalse(os.path.isfile(os.path.join(td, "data", "app_settings.json")))
            self.assertFalse(os.path.isfile(os.path.join(td, "plugins", "pixiv", "config.json")))
            # 自定义配置必须原样保留
            self.assertTrue(os.path.isfile(os.path.join(td, "plugins", "twitter", "config.json")))

            # 幂等重跑
            res2 = mod.migrate(td)
            self.assertTrue(res2["skipped"])
            self.assertEqual(res2["removed"], [])

    def test_updater_non_git_dir_is_safe(self):
        with tempfile.TemporaryDirectory() as td:
            upd = AppUpdater(td)
            st = upd.get_status()
            self.assertFalse(st["is_git_repo"])
            self.assertFalse(st["has_update"])

    def test_short_fts_index_and_migration_002(self):
        import sqlite3
        from core.db import MediaDatabase, MultiSourceDatabaseHub

        with tempfile.TemporaryDirectory() as td:
            real_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            mig_dst = os.path.join(td, "tools", "migrations")
            os.makedirs(mig_dst, exist_ok=True)
            with open(
                os.path.join(real_root, "tools", "migrations", "002_optimize_search_indexes.py"),
                "r",
                encoding="utf-8",
            ) as rf:
                with open(os.path.join(mig_dst, "002_optimize_search_indexes.py"), "w", encoding="utf-8") as wf:
                    wf.write(rf.read())

            tw_db_path = os.path.join(td, "plugins", "twitter", "data", "twitter.db")
            px_db_path = os.path.join(td, "plugins", "pixiv", "data", "pixiv.db")
            db1 = MediaDatabase(tw_db_path)
            db2 = MediaDatabase(px_db_path)
            try:
                db1.upsert_crawled_works_batch(
                    [
                        {
                            "source": "twitter",
                            "work_id": "9900112233",
                            "creator_handle": "artist_one",
                            "creator_name": "画师甲",
                            "author_handle": "artist_one",
                            "author_name": "画师甲",
                            "title": "银发魔女的星夜",
                            "content_text": "深夜涂鸦一只小猫与魔法书",
                            "tags": [{"name": "魔女", "translated_name": "Witch", "namespace": "hashtag"}],
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "a/9900112233-0.jpg",
                                    "media_type": "image",
                                    "width": 800,
                                    "height": 600,
                                    "alt_text": "white cat under stars",
                                }
                            ],
                        }
                    ]
                )
                db2.upsert_crawled_works_batch(
                    [
                        {
                            "source": "pixiv",
                            "work_id": "88776655",
                            "creator_handle": "pixiv_two",
                            "creator_name": "画师乙",
                            "author_handle": "pixiv_two",
                            "author_name": "画师乙",
                            "title": "蓝天与白猫",
                            "content_text": "夏日风景练习",
                            "tags": [{"name": "cat", "translated_name": "猫", "namespace": "tag"}],
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "b/88776655_p0.jpg",
                                    "media_type": "image",
                                    "width": 1000,
                                    "height": 700,
                                    "alt_text": "",
                                }
                            ],
                        }
                    ]
                )

                hub = MultiSourceDatabaseHub({"twitter": db1, "pixiv": db2})
                # 1 字短词、2 字短词、3+ 字长词、英文 alt_text 均通过索引命中且跨库并行合并
                self.assertEqual(hub.query_works_stream(query="猫")["total"], 2)
                self.assertEqual(hub.query_works_stream(query="魔女")["total"], 1)
                self.assertEqual(hub.query_works_stream(query="魔法书")["total"], 1)
                self.assertEqual(hub.query_works_stream(query="stars")["total"], 1)
                # 自由关键词检索可命中作者名（已取消 Option A 对作者名的屏蔽）
                self.assertEqual(hub.query_works_stream(query="画师甲")["total"], 1)
                # 联想建议跨库并行正常返回
                sug = hub.query_search_suggestions("artist_one")
                self.assertTrue(any(c["handle"] == "artist_one" for c in sug["creators"]))
                # #标签 与 @作者 索引优先交集检索
                self.assertEqual(hub.query_works_stream(query="#魔女")["total"], 1)
                self.assertEqual(hub.query_works_stream(query="@artist_one")["total"], 1)
                self.assertEqual(hub.query_works_stream(query="@画师甲 #魔女 猫")["total"], 1)
                self.assertEqual(hub.query_works_stream(query="@pixiv_two #魔女")["total"], 0)
                # FTS 倒排优化与冷启动索引预热均可正常执行
                hub.optimize_fts_indexes()
                warm = hub.warmup_search_indexes()
                self.assertIn("twitter", warm)
                self.assertIn("pixiv", warm)
                self.assertGreater(warm["twitter"]["fts_bytes"], 0)
                self.assertGreater(warm["twitter"]["short_bytes"], 0)
            finally:
                db1.close_all()
                db2.close_all()

            # 模拟旧版 v3 数据库（无 works_fts_short 数据且 user_version=3），验证迁移 002 自动补建并幂等
            conn = sqlite3.connect(tw_db_path)
            try:
                conn.execute("DELETE FROM works_fts_short")
                conn.execute("DROP INDEX IF EXISTS idx_media_alt_nonempty")
                conn.execute("PRAGMA user_version = 3")
                conn.commit()
            finally:
                conn.close()

            res = run_pending_migrations(td)
            self.assertEqual(res["last_applied"], 2)
            self.assertEqual(len(res["applied"]), 1)

            conn = sqlite3.connect(tw_db_path)
            try:
                ver = conn.execute("PRAGMA user_version").fetchone()[0]
                short_cnt = conn.execute("SELECT COUNT(*) FROM works_fts_short").fetchone()[0]
                idx_row = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_media_alt_nonempty'"
                ).fetchone()
                self.assertEqual(ver, 4)
                self.assertEqual(short_cnt, 1)
                self.assertIsNotNone(idx_row)
            finally:
                conn.close()

            # 幂等跳过
            res2 = run_pending_migrations(td)
            self.assertEqual(res2["applied"], [])

    def test_migration_backup_and_7day_healthy_run_cleanup(self):
        from tools.migrations.runner import (
            cleanup_expired_migration_backups,
            create_migration_backup,
        )

        with tempfile.TemporaryDirectory() as td:
            # 准备核心配置文件与用户独立的 bak/ 目录（绝不可被误删）
            cfg_path = os.path.join(td, "data", "app_settings.json")
            os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write('{"version": 1}')

            user_bak = os.path.join(td, "bak", "manual_backup.json")
            os.makedirs(os.path.dirname(user_bak), exist_ok=True)
            with open(user_bak, "w", encoding="utf-8") as f:
                f.write('{"keep": true}')

            t0 = 1_700_000_000
            bdir = create_migration_backup(td, "004_test_core_upgrade", [cfg_path], retention_days=7, now_ts=t0)
            self.assertIsNotNone(bdir)
            assert bdir is not None
            self.assertTrue(os.path.isfile(os.path.join(bdir, "manifest.json")))
            self.assertTrue(os.path.isfile(os.path.join(bdir, "files", "data", "app_settings.json")))

            # 1. 即使距离备份已过 10 天，但首次正常启动仅打标 first_healthy_run_at，绝不立即删除
            t_first_run = t0 + 10 * 86400
            r1 = cleanup_expired_migration_backups(td, retention_days=7, now_ts=t_first_run)
            self.assertEqual(len(r1["stamped"]), 1)
            self.assertEqual(r1["removed"], [])
            self.assertTrue(os.path.isdir(bdir))

            # 2. 正常运行第 3 天：保留备份
            r2 = cleanup_expired_migration_backups(td, retention_days=7, now_ts=t_first_run + 3 * 86400)
            self.assertEqual(r2["removed"], [])
            self.assertTrue(os.path.isdir(bdir))

            # 3. 正常运行满 7 天后：自动清理迁移备份，且绝不触碰用户根目录 bak/
            r3 = cleanup_expired_migration_backups(td, retention_days=7, now_ts=t_first_run + 7 * 86400 + 1)
            self.assertEqual(len(r3["removed"]), 1)
            self.assertFalse(os.path.exists(bdir))
            self.assertTrue(os.path.isfile(user_bak))

    def test_portable_storage_paths_and_migration_003(self):
        from core.app_config import normalize_storage_for_save, resolve_storage_path

        with tempfile.TemporaryDirectory() as td:
            new_root = os.path.join(td, "PhanesDB")
            os.makedirs(os.path.join(new_root, "data"), exist_ok=True)

            # 旧目录 PhanesHub 的默认尾缀路径自动迁移到新目录 PhanesDB
            old_thumbs = os.path.join(td, "PhanesHub", "data", "thumbs_cache.db")
            old_db = os.path.join(td, "PhanesHub", "plugins", "twitter", "data", "twitter.db")
            self.assertEqual(
                resolve_storage_path(old_thumbs, "thumbs_db_path", project_root=new_root),
                os.path.normpath(os.path.join(new_root, "data", "thumbs_cache.db")),
            )
            self.assertEqual(
                resolve_storage_path(old_db, "db_path", project_root=new_root),
                os.path.normpath(os.path.join(new_root, "plugins", "twitter", "data", "twitter.db")),
            )
            # 外部自定义盘符路径保持不变
            custom_path = os.path.join(td, "ExternalCache", "my_thumbs.db")
            self.assertEqual(
                resolve_storage_path(custom_path, "thumbs_db_path", project_root=new_root),
                os.path.normpath(custom_path),
            )

            # 保存时转为相对路径
            saved = normalize_storage_for_save(
                {"thumbs_db_path": old_thumbs, "db_path": old_db},
                project_root=new_root,
            )
            self.assertEqual(saved["thumbs_db_path"], "data/thumbs_cache.db")
            self.assertEqual(saved["db_path"], "plugins/twitter/data/twitter.db")

            # 验证迁移 004 能把 app_settings.json 里的旧绝对路径洗成相对路径
            real_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            mig_dst = os.path.join(new_root, "tools", "migrations")
            os.makedirs(mig_dst, exist_ok=True)
            with open(
                os.path.join(real_root, "tools", "migrations", "004_relative_storage_paths.py"),
                "r",
                encoding="utf-8",
            ) as rf:
                with open(os.path.join(mig_dst, "004_relative_storage_paths.py"), "w", encoding="utf-8") as wf:
                    wf.write(rf.read())

            settings_file = os.path.join(new_root, "data", "app_settings.json")
            with open(settings_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "storage": {
                            "db_path": old_db,
                            "thumbs_db_path": old_thumbs,
                            "thumbs_dir": os.path.join(td, "PhanesHub", "data", "thumbs"),
                            "avatars_dir": os.path.join(td, "PhanesHub", "data", "avatars"),
                        }
                    },
                    f,
                    ensure_ascii=False,
                )

            res = run_pending_migrations(new_root)
            self.assertEqual(res["last_applied"], 4)
            self.assertEqual(len(res["applied"]), 1)
            with open(settings_file, "r", encoding="utf-8") as f:
                after = json.load(f)
            self.assertEqual(after["storage"]["thumbs_db_path"], "data/thumbs_cache.db")
            self.assertEqual(after["storage"]["db_path"], "plugins/twitter/data/twitter.db")

            # 幂等跳过
            res2 = run_pending_migrations(new_root)
            self.assertEqual(res2["applied"], [])

    def test_bootstrap_readiness_stamp_and_csc_discovery(self):
        from tools.bootstrap import (
            check_environment_ready,
            find_csc_executable,
            requirements_sha256,
            save_bootstrap_stamp,
        )

        with tempfile.TemporaryDirectory() as td:
            req_file = os.path.join(td, "requirements.txt")
            with open(req_file, "w", encoding="utf-8") as f:
                f.write("websockets>=14.0\n")

            # 空目录应检测到全部缺失项
            st0 = check_environment_ready(td)
            self.assertFalse(st0["ready"])
            self.assertEqual(
                set(st0["missing"]),
                {"venv", "python_deps", "ui_dist", "host_exe"},
            )

            # 补齐虚拟环境入口、前端构建产物、宿主 exe 与依赖哈希标记后应全部就绪
            scripts_dir = os.path.join(td, ".venv", "Scripts" if os.name == "nt" else "bin")
            os.makedirs(scripts_dir, exist_ok=True)
            for name in (("python.exe", "pythonw.exe") if os.name == "nt" else ("python",)):
                with open(os.path.join(scripts_dir, name), "wb") as f:
                    f.write(b"stub")
            os.makedirs(os.path.join(td, "ui", "dist"), exist_ok=True)
            with open(os.path.join(td, "ui", "dist", "index.html"), "w", encoding="utf-8") as f:
                f.write("<html></html>")
            os.makedirs(os.path.join(td, "host"), exist_ok=True)
            with open(os.path.join(td, "host", "PhanesDBHost.exe"), "wb") as f:
                f.write(b"MZ")
            save_bootstrap_stamp(td)

            st1 = check_environment_ready(td)
            self.assertTrue(st1["ready"])
            self.assertEqual(st1["missing"], [])

            # 修改 requirements.txt 后应立即检测到依赖需重新同步
            with open(req_file, "a", encoding="utf-8") as f:
                f.write("Pillow>=10.0\n")
            st2 = check_environment_ready(td)
            self.assertFalse(st2["ready"])
            self.assertEqual(st2["missing"], ["python_deps"])
            self.assertNotEqual(st1["requirements_sha256"], requirements_sha256(td))

        if os.name == "nt":
            csc = find_csc_executable()
            self.assertTrue(csc and os.path.isfile(csc))

    def test_autostart_command_prefers_launcher_exe(self):
        from core import autostart

        cmd = autostart.get_autostart_command()
        if os.path.isfile(os.path.join(autostart.PROJECT_ROOT, "PhanesDB.exe")):
            self.assertIn("PhanesDB.exe", cmd)
        self.assertIn("--autostart", cmd)

    def test_autostart_registry_startup_approved_validation_and_reconcile(self):
        from unittest import mock
        from core import autostart

        class _FakeKey:
            def __init__(self, store, subkey):
                self._store = store
                self._subkey = subkey

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        class _FakeWinReg:
            HKEY_CURRENT_USER = object()
            KEY_READ = 1
            KEY_SET_VALUE = 2
            REG_SZ = 1
            REG_BINARY = 3

            def __init__(self):
                self.store = {}
                self.fail_run_write = False

            def OpenKey(self, root, subkey, reserved=0, access=0):
                if subkey not in self.store:
                    raise FileNotFoundError(subkey)
                return _FakeKey(self.store, subkey)

            def CreateKeyEx(self, root, subkey, reserved=0, access=0):
                if self.fail_run_write and subkey == autostart.RUN_REG_PATH:
                    raise OSError("access denied")
                self.store.setdefault(subkey, {})
                return _FakeKey(self.store, subkey)

            def QueryValueEx(self, key, name):
                bucket = self.store.get(key._subkey, {})
                if name not in bucket:
                    raise FileNotFoundError(name)
                return bucket[name]

            def SetValueEx(self, key, name, reserved, reg_type, value):
                if self.fail_run_write and key._subkey == autostart.RUN_REG_PATH:
                    raise OSError("access denied")
                self.store.setdefault(key._subkey, {})[name] = (value, reg_type)

            def DeleteValue(self, key, name):
                bucket = self.store.get(key._subkey, {})
                if name not in bucket:
                    raise FileNotFoundError(name)
                del bucket[name]

        with tempfile.TemporaryDirectory() as tmp_root:
            launcher = os.path.join(tmp_root, "PhanesDB.exe")
            with open(launcher, "wb") as f:
                f.write(b"MZ")
            fake_reg = _FakeWinReg()

            with mock.patch.object(autostart, "winreg", fake_reg), mock.patch.object(
                autostart.os, "name", "nt"
            ):
                # 1. 开启自启应同时写入 Run 与 StartupApproved 启用标记
                self.assertTrue(autostart.set_autostart_enabled(True, project_root=tmp_root))
                self.assertTrue(autostart.is_autostart_enabled(project_root=tmp_root))
                self.assertEqual(
                    fake_reg.store[autostart.RUN_REG_PATH][autostart.RUN_VALUE_NAME][0],
                    f'"{launcher}" --autostart',
                )
                approved_val = fake_reg.store[autostart.STARTUP_APPROVED_REG_PATH][
                    autostart.RUN_VALUE_NAME
                ][0]
                self.assertEqual(approved_val[0] & 1, 0)

                # 2. 模拟 Windows 任务管理器禁用 StartupApproved (0x03...) -> 识别为未启用
                fake_reg.store[autostart.STARTUP_APPROVED_REG_PATH][autostart.RUN_VALUE_NAME] = (
                    b"\x03" + b"\x00" * 11,
                    fake_reg.REG_BINARY,
                )
                self.assertFalse(autostart.is_autostart_enabled(project_root=tmp_root))
                cfg = {"preferences": {"auto_start": True}}
                autostart.reconcile_autostart_setting(cfg, project_root=tmp_root)
                self.assertFalse(cfg["preferences"]["auto_start"])

                # 3. 再次开启应自动重置 StartupApproved 为启用态并恢复生效
                self.assertTrue(autostart.set_autostart_enabled(True, project_root=tmp_root))
                self.assertTrue(autostart.is_autostart_enabled(project_root=tmp_root))

                # 4. 指向旧目录/失效路径或缺少 --autostart 的注册表值应判为无效
                fake_reg.store[autostart.RUN_REG_PATH][autostart.RUN_VALUE_NAME] = (
                    r'"C:\OldDir\PhanesDB\PhanesDB.exe" --autostart',
                    fake_reg.REG_SZ,
                )
                self.assertFalse(autostart.is_autostart_enabled(project_root=tmp_root))
                fake_reg.store[autostart.RUN_REG_PATH][autostart.RUN_VALUE_NAME] = (
                    f'"{launcher}"',
                    fake_reg.REG_SZ,
                )
                self.assertFalse(autostart.is_autostart_enabled(project_root=tmp_root))

                # 5. 关闭自启应清理 Run 与 StartupApproved
                self.assertFalse(autostart.set_autostart_enabled(False, project_root=tmp_root))
                self.assertNotIn(
                    autostart.RUN_VALUE_NAME,
                    fake_reg.store.get(autostart.RUN_REG_PATH, {}),
                )
                self.assertNotIn(
                    autostart.RUN_VALUE_NAME,
                    fake_reg.store.get(autostart.STARTUP_APPROVED_REG_PATH, {}),
                )

                # 6. 注册表写入被拒绝时优雅返回 False 而非抛异常
                fake_reg.fail_run_write = True
                self.assertFalse(autostart.set_autostart_enabled(True, project_root=tmp_root))

    def test_migration_018_removes_long_run_mode_and_is_idempotent(self):
        import importlib.util

        real_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        mig_path = os.path.join(real_root, "tools", "migrations", "018_remove_long_run_mode.py")
        spec = importlib.util.spec_from_file_location("mig_018_test", mig_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as td:
            tw_dir = os.path.join(td, "plugins", "twitter")
            px_dir = os.path.join(td, "plugins", "pixiv")
            eh_dir = os.path.join(td, "plugins", "ehentai")
            os.makedirs(tw_dir, exist_ok=True)
            os.makedirs(px_dir, exist_ok=True)
            os.makedirs(eh_dir, exist_ok=True)

            tw_cfg = os.path.join(tw_dir, "config.json")
            px_cfg = os.path.join(px_dir, "config.json")
            eh_cfg = os.path.join(eh_dir, "config.json")

            with open(tw_cfg, "w", encoding="utf-8") as f:
                json.dump({"run_mode": "long_run", "long_run": {"interval_hours": 6.0}, "paths": {"library_path": "D:/tw"}}, f)
            with open(px_cfg, "w", encoding="utf-8") as f:
                json.dump({"run_mode": "traverse", "long_run": {"interval_hours": 6.0}}, f)
            with open(eh_cfg, "w", encoding="utf-8") as f:
                json.dump({"run_mode": "update"}, f)

            res1 = mod.migrate(td)
            self.assertFalse(res1["skipped"])
            self.assertEqual(res1["cleaned"], 2)
            self.assertTrue(res1["backup_dir"] and os.path.isdir(res1["backup_dir"]))

            with open(tw_cfg, "r", encoding="utf-8") as f:
                tw_after = json.load(f)
            self.assertEqual(tw_after["run_mode"], "update")
            self.assertNotIn("long_run", tw_after)
            self.assertEqual(tw_after["paths"]["library_path"], "D:/tw")

            with open(px_cfg, "r", encoding="utf-8") as f:
                px_after = json.load(f)
            self.assertEqual(px_after["run_mode"], "traverse")
            self.assertNotIn("long_run", px_after)

            # 第二次执行严格幂等，不产生重复备份
            res2 = mod.migrate(td)
            self.assertTrue(res2["skipped"])
            self.assertEqual(res2["cleaned"], 0)
            self.assertIsNone(res2["backup_dir"])

    def test_startup_maintenance_cleans_backups_once_and_fault_injection(self):
        import io
        import threading
        from unittest import mock

        from core.server import lifecycle as lifecycle_mod

        class _FakePluginManager:
            def __init__(self):
                self.started = False

            async def start_startup_incremental_plugins(self, *, stagger_sec=0.0, stop_event=None):
                self.started = True

        class _FakeDB:
            def __init__(self):
                self.warmed = False

            def warmup_search_indexes(self, stop_event=None, serial=True, pause_between_sec=1.0):
                self.warmed = True
                return {"ok": True}

        class _FakeServer(lifecycle_mod._LifecycleMixin):
            def __init__(self):
                self._stop_event = threading.Event()
                self.plugin_manager = _FakePluginManager()
                self.db = _FakeDB()
                self.sync_called = False
                self.trash_called = False

            async def _startup_auto_sync(self, *, delay_sec=0.0):
                self.sync_called = True

            async def _run_expired_trash_cleanup_safe(self):
                self.trash_called = True
                return {}

        # 1. 普通启动 _startup_maintenance_pipeline（未调用 run_background_prewarm）触发清理且单次生命周期内去重
        srv = _FakeServer()
        fake_res = {"stamped": ["b1"], "removed": ["b0"]}
        with mock.patch(
            "tools.migrations.runner.cleanup_expired_migration_backups",
            return_value=fake_res,
        ) as m_clean:
            asyncio.run(
                srv._startup_maintenance_pipeline(
                    sync_delay_sec=0.0,
                    warmup_gap_sec=0.0,
                    plugin_stagger_sec=0.0,
                )
            )
            self.assertTrue(srv.sync_called)
            self.assertTrue(srv.trash_called)
            self.assertTrue(srv.plugin_manager.started)
            self.assertTrue(srv.db.warmed)
            m_clean.assert_called_once_with(lifecycle_mod.PROJECT_ROOT, retention_days=7)

            # 再次调用 _cleanup_expired_migration_backups_safe 应被去重跳过
            dup_res = asyncio.run(srv._cleanup_expired_migration_backups_safe(retention_days=7))
            self.assertEqual(dup_res, {})
            m_clean.assert_called_once()

        # 2. 故障注入 1：stop_event 已置位时跳过清理
        srv_stopped = _FakeServer()
        srv_stopped._stop_event.set()
        with mock.patch(
            "tools.migrations.runner.cleanup_expired_migration_backups",
            return_value=fake_res,
        ) as m_clean_stopped:
            res_stopped = asyncio.run(srv_stopped._cleanup_expired_migration_backups_safe())
            self.assertEqual(res_stopped, {})
            m_clean_stopped.assert_not_called()

        # 3. 故障注入 2：cleanup_expired_migration_backups 抛出 OSError 时不阻断后续插件增量启动与 FTS 预热
        srv_err = _FakeServer()
        stderr_buf = io.StringIO()
        with mock.patch(
            "tools.migrations.runner.cleanup_expired_migration_backups",
            side_effect=OSError("disk locked"),
        ) as m_clean_err, mock.patch.object(lifecycle_mod.sys, "stderr", stderr_buf):
            asyncio.run(
                srv_err._startup_maintenance_pipeline(
                    sync_delay_sec=0.0,
                    warmup_gap_sec=0.0,
                    plugin_stagger_sec=0.0,
                )
            )
            m_clean_err.assert_called_once_with(lifecycle_mod.PROJECT_ROOT, retention_days=7)
            self.assertTrue(srv_err.plugin_manager.started)
            self.assertTrue(srv_err.db.warmed)
            self.assertIn("OSError", stderr_buf.getvalue())
            self.assertFalse(getattr(srv_err, "_migration_backup_cleanup_done", False))

    def test_migration_backup_tagging_grouping_delete_clear_and_security(self):
        with tempfile.TemporaryDirectory() as td:
            # 构造两个待执行迁移脚本，模拟同一次更新触发多个备份
            migs_dir = os.path.join(td, "tools", "migrations")
            os.makedirs(migs_dir, exist_ok=True)
            data_a = os.path.join(td, "data", "a.txt")
            data_b = os.path.join(td, "data", "b.txt")
            os.makedirs(os.path.dirname(data_a), exist_ok=True)
            with open(data_a, "w", encoding="utf-8") as f:
                f.write("alpha" * 20)
            with open(data_b, "w", encoding="utf-8") as f:
                f.write("bravo" * 30)

            for fname, target in (
                ("001_first_step.py", "data/a.txt"),
                ("002_second_step.py", "data/b.txt"),
            ):
                with open(os.path.join(migs_dir, fname), "w", encoding="utf-8") as f:
                    f.write(
                        "from tools.migrations.runner import create_migration_backup\n"
                        "def migrate(project_root, progress_cb=None):\n"
                        f"    b = create_migration_backup(project_root, '{fname[:-3]}', ['{target}'])\n"
                        "    return {'backup_dir': b}\n"
                    )

            # 1. 更新版本打标写入 manifest.json，且同次更新多迁移归并为 1 条显示
            res = run_pending_migrations(
                td,
                update_version="e23dc3",
                update_id="20261229_103000_e23dc3",
            )
            self.assertEqual(len(res["applied"]), 2)
            for rec in res["applied"]:
                bdir = rec["result"]["backup_dir"]
                with open(os.path.join(bdir, "manifest.json"), "r", encoding="utf-8") as f:
                    mf = json.load(f)
                self.assertEqual(mf["update_version"], "e23dc3")
                self.assertEqual(mf["update_id"], "20261229_103000_e23dc3")
                self.assertIn("migration", mf)
                self.assertIn("retention_days", mf)
                self.assertIn("first_healthy_run_at", mf)

            # 2. 迁移结束后上下文已恢复，后续无版本备份不携带上一批次的 version/update_id
            legacy_dir = create_migration_backup(td, "000_legacy", ["data/a.txt"], now_ts=1700000000)
            self.assertIsNotNone(legacy_dir)
            with open(os.path.join(legacy_dir, "manifest.json"), "r", encoding="utf-8") as f:
                legacy_mf = json.load(f)
            self.assertNotIn("update_version", legacy_mf)
            self.assertNotIn("update_id", legacy_mf)

            # 3. 列表归并与旧备份兼容显示，按 created_at 降序
            items = list_migration_backups(td)
            self.assertEqual(len(items), 2)
            batch_item = items[0]
            legacy_item = items[1]
            self.assertEqual(batch_item["backup_id"], "20261229_103000_e23dc3")
            self.assertEqual(batch_item["version"], "e23dc3")
            self.assertEqual(batch_item["label"], "e23dc3 版本的备份")
            self.assertEqual(batch_item["migrations"], ["001_first_step", "002_second_step"])
            self.assertEqual(len(batch_item["dir_names"]), 2)
            self.assertEqual(batch_item["file_count"], 2)
            self.assertGreater(batch_item["size_bytes"], 0)
            self.assertEqual(batch_item["remaining_days"], 7)

            self.assertEqual(legacy_item["version"], "")
            self.assertEqual(legacy_item["label"], "历史备份（000_legacy）")
            self.assertEqual(len(legacy_item["dir_names"]), 1)

            # 4. 目录穿越与非法 ID 拦截
            for bad_id in ("", "..", "../escape", "a/b", "a\\b", "x:y", "foo..bar", "bad\x00id"):
                with self.assertRaises(ValueError):
                    delete_migration_backup(td, bad_id)

            missing = delete_migration_backup(td, "nonexistent_backup_id")
            self.assertFalse(missing["ok"])
            self.assertTrue(missing["not_found"])

            # 5. 外部目录安全不受影响 & 单个删除仅移除目标批次
            outside_dir = os.path.join(td, "outside_keep")
            os.makedirs(outside_dir, exist_ok=True)
            with open(os.path.join(outside_dir, "keep.txt"), "w", encoding="utf-8") as f:
                f.write("keep")

            del_res = delete_migration_backup(td, batch_item["backup_id"])
            self.assertTrue(del_res["ok"])
            self.assertEqual(del_res["deleted_dirs"], 2)
            self.assertGreater(del_res["freed_bytes"], 0)
            after_del = list_migration_backups(td)
            self.assertEqual(len(after_del), 1)
            self.assertEqual(after_del[0]["backup_id"], legacy_item["backup_id"])
            self.assertTrue(os.path.isfile(os.path.join(outside_dir, "keep.txt")))

            # 6. 再补一份备份后一键清理
            create_migration_backup(td, "003_extra", ["data/b.txt"], update_version="ab12cd", update_id="20261229_110000_ab12cd")
            self.assertEqual(len(list_migration_backups(td)), 2)
            clr_res = clear_all_migration_backups(td)
            self.assertTrue(clr_res["ok"])
            self.assertEqual(clr_res["deleted_dirs"], 2)
            self.assertGreater(clr_res["freed_bytes"], 0)
            self.assertEqual(list_migration_backups(td), [])
            self.assertFalse(os.path.exists(migration_backups_dir(td)))
            self.assertTrue(os.path.isfile(os.path.join(outside_dir, "keep.txt")))

    def test_backups_http_routes(self):
        from unittest import mock

        from core.routes import system as system_routes

        class _FakeCtx:
            def __init__(self, method: str, path: str, body: dict | None = None):
                self.server = object()
                self.method = method
                self.path = path
                self._body = body or {}
                self.responses: list[tuple[dict, int]] = []

            def json_body(self) -> dict:
                return self._body

            async def send_json(self, data: dict, status: int = 200):
                self.responses.append((data, status))

        with tempfile.TemporaryDirectory() as td:
            src_f = os.path.join(td, "data", "sample.db")
            os.makedirs(os.path.dirname(src_f), exist_ok=True)
            with open(src_f, "wb") as f:
                f.write(b"x" * 128)
            create_migration_backup(
                td,
                "004_route_test",
                ["data/sample.db"],
                update_version="e23dc3",
                update_id="20261229_120000_e23dc3",
            )

            with mock.patch.object(system_routes, "PROJECT_ROOT", td):
                # GET /api/backups
                c_list = _FakeCtx("GET", "/api/backups")
                handled = asyncio.run(system_routes.handle_system_routes(c_list))
                self.assertTrue(handled)
                payload, code = c_list.responses[-1]
                self.assertEqual(code, 200)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["total_count"], 1)
                self.assertEqual(payload["backups"][0]["label"], "e23dc3 版本的备份")

                # POST /api/backups/delete - 空 ID 返回 400
                c_empty = _FakeCtx("POST", "/api/backups/delete", {"backup_id": ""})
                asyncio.run(system_routes.handle_system_routes(c_empty))
                self.assertEqual(c_empty.responses[-1][1], 400)

                # POST /api/backups/delete - 穿越 ID 返回 400
                c_bad = _FakeCtx("POST", "/api/backups/delete", {"backup_id": "../secret"})
                asyncio.run(system_routes.handle_system_routes(c_bad))
                self.assertEqual(c_bad.responses[-1][1], 400)

                # POST /api/backups/delete - 不存在 ID 返回 404
                c_miss = _FakeCtx("POST", "/api/backups/delete", {"backup_id": "missing_id"})
                asyncio.run(system_routes.handle_system_routes(c_miss))
                self.assertEqual(c_miss.responses[-1][1], 404)

                # POST /api/backups/delete - 正常删除
                c_del = _FakeCtx(
                    "POST",
                    "/api/backups/delete",
                    {"backup_id": "20261229_120000_e23dc3"},
                )
                asyncio.run(system_routes.handle_system_routes(c_del))
                del_payload, del_code = c_del.responses[-1]
                self.assertEqual(del_code, 200)
                self.assertTrue(del_payload["ok"])
                self.assertEqual(del_payload["deleted_dirs"], 1)
                self.assertEqual(del_payload["total_count"], 0)

                # POST /api/backups/clear - 一键清理
                create_migration_backup(td, "005_clear_test", ["data/sample.db"])
                c_clr = _FakeCtx("POST", "/api/backups/clear", {})
                asyncio.run(system_routes.handle_system_routes(c_clr))
                clr_payload, clr_code = c_clr.responses[-1]
                self.assertEqual(clr_code, 200)
                self.assertTrue(clr_payload["ok"])
                self.assertEqual(clr_payload["deleted_dirs"], 1)
                self.assertEqual(clr_payload["backups"], [])
                self.assertEqual(clr_payload["total_count"], 0)
                self.assertEqual(clr_payload["total_bytes"], 0)

                # POST /api/cache/clear 已彻底移除，不再处理
                c_cache_clr = _FakeCtx("POST", "/api/cache/clear", {})
                self.assertFalse(asyncio.run(system_routes.handle_system_routes(c_cache_clr)))
                self.assertEqual(c_cache_clr.responses, [])


if __name__ == "__main__":
    unittest.main()
