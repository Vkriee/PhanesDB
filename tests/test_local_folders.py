"""本地文件夹图库发现、增量扫描、去重与路由离线测试。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from PIL import Image

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.app_config import get_default_app_settings, load_app_settings, update_app_settings
from core.db import MediaDatabase
from core.db.capabilities import SourceCapabilities
from core.db.scanner_local import (
    LOCAL_GROUP_NAME,
    LOCAL_SOURCE_ID,
    build_local_folder_handle,
    discover_local_folders,
    is_plugin_occupied_dir,
    normalize_local_library_config,
    remove_local_folder_from_db,
    resolve_effective_media_library_root,
    scan_local_folders_into_db,
)
from core.server import PhanesDBCoreServer


class _FakePlugin:
    def __init__(self, lib_path: str):
        self._lib_path = lib_path

    def get_library_path(self) -> str:
        return self._lib_path


class _FakePluginManager:
    def __init__(self, paths: list[str]):
        self.plugins = {f"p{i}": _FakePlugin(p) for i, p in enumerate(paths)}


def _make_png(path: str, size: tuple[int, int] = (320, 240)) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Image.new("RGB", size, (40, 120, 200)).save(path, "PNG")


class LocalFoldersUnitTests(unittest.TestCase):
    def test_app_config_line_cap_and_defaults(self) -> None:
        cfg_path = os.path.join(PROJECT_ROOT, "core", "app_config.py")
        with open(cfg_path, "r", encoding="utf-8") as f:
            line_count = sum(1 for _ in f)
        self.assertLessEqual(line_count, 700, f"core/app_config.py exceeds 700 lines: {line_count}")

        defaults = get_default_app_settings()
        self.assertIn("local_library", defaults)
        self.assertEqual(defaults["local_library"], {"folders": [], "excluded_auto_folders": []})

    def test_normalize_config_and_cross_drive_handles(self) -> None:
        raw = {
            "folders": ["  D:/Art/Wallpapers/  ", "d:\\art\\wallpapers", "", None, 123, "E:\\Backup\\Wallpapers"],
            "excluded_auto_folders": ["  C:/Media/Skip  ", "c:\\media\\skip"],
        }
        norm = normalize_local_library_config(raw)
        self.assertEqual(len(norm["folders"]), 2)
        self.assertEqual(len(norm["excluded_auto_folders"]), 1)

        h1 = build_local_folder_handle(r"D:\Art\Wallpapers")
        h2 = build_local_folder_handle(r"E:\Backup\Wallpapers")
        self.assertTrue(h1.startswith("local_"))
        self.assertTrue(h2.startswith("local_"))
        self.assertNotEqual(h1, h2)
        self.assertEqual(h1, build_local_folder_handle(r"d:/art/wallpapers/"))

    def test_auto_discovery_and_plugin_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib_root = os.path.join(tmp, "LibRoot")
            os.makedirs(lib_root)
            unmanaged = os.path.join(lib_root, "MyPhotos")
            hidden = os.path.join(lib_root, ".cache")
            excluded = os.path.join(lib_root, "Skipped")
            plugin_dir = os.path.join(lib_root, "TwitterMedia")
            plugin_nested = os.path.join(plugin_dir, "Sub")
            manual_dir = os.path.join(tmp, "ExternalArt")
            parent_of_plugin = tmp
            for d in (unmanaged, hidden, excluded, plugin_nested, manual_dir):
                os.makedirs(d, exist_ok=True)

            pm = _FakePluginManager([plugin_dir])
            self.assertTrue(is_plugin_occupied_dir(plugin_dir, [plugin_dir]))
            self.assertTrue(is_plugin_occupied_dir(plugin_nested, [plugin_dir]))
            self.assertTrue(is_plugin_occupied_dir(parent_of_plugin, [plugin_dir]))
            self.assertFalse(is_plugin_occupied_dir(unmanaged, [plugin_dir]))
            # 跨盘符路径比较不应抛 ValueError
            self.assertFalse(is_plugin_occupied_dir(r"Z:\OtherDrive\Art", [r"C:\SomeDrive\Plugin"]))

            settings = {
                "plugins_global": {"paths": {"library_root": lib_root}},
                "local_library": {
                    "folders": [manual_dir, plugin_nested],
                    "excluded_auto_folders": [excluded],
                },
            }
            self.assertEqual(
                resolve_effective_media_library_root(settings, tmp),
                os.path.normpath(os.path.abspath(lib_root)),
            )
            discovered = discover_local_folders(settings, pm, tmp)
            names = {f["name"]: f["origin"] for f in discovered["folders"]}
            self.assertEqual(names, {"ExternalArt": "manual", "MyPhotos": "auto"})

    def test_scan_independent_works_nested_flatten_reconcile_and_db_only_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "local.db")
            folder_a = os.path.join(tmp, "FolderA")
            folder_b = os.path.join(tmp, "FolderB")
            img1 = os.path.join(folder_a, "IMG-001.png")
            img2 = os.path.join(folder_a, "IMG-002.png")
            nested_img = os.path.join(folder_a, "sub", "deep", "art.png")
            zero_img = os.path.join(folder_a, "empty.png")
            part_img = os.path.join(folder_a, "loading.png.part")
            tmp_img = os.path.join(folder_a, "writing.tmp")
            dl_img = os.path.join(folder_a, "fetch.downloading")
            hidden_img = os.path.join(folder_a, ".hidden.png")
            b_img = os.path.join(folder_b, "cover.png")

            _make_png(img1, (320, 240))
            _make_png(img2, (640, 480))
            _make_png(nested_img, (200, 300))
            _make_png(b_img, (500, 500))
            with open(zero_img, "wb") as f:
                f.write(b"")
            for skip_p in (part_img, tmp_img, dl_img, hidden_img):
                _make_png(skip_p, (100, 100))

            # 尝试构造符号链接（Windows 无权限时通过 mock 覆盖检测路径）
            symlink_target = os.path.join(tmp, "outside.png")
            _make_png(symlink_target, (120, 120))
            symlink_created = False
            symlink_path = os.path.join(folder_a, "link.png")
            try:
                os.symlink(symlink_target, symlink_path)
                symlink_created = True
            except (OSError, NotImplementedError):
                pass

            db = MediaDatabase(
                db_path,
                capabilities=SourceCapabilities(sort_order=999, work_noun="作品", scan_mode="local"),
            )
            try:
                folders = [
                    {"path": folder_a, "name": "FolderA", "origin": "manual", "exists": True},
                    {"path": folder_b, "name": "FolderB", "origin": "manual", "exists": True},
                ]
                res1 = scan_local_folders_into_db(db, folders)
                self.assertTrue(res1["ok"])
                self.assertEqual(res1["scanned_folders"], 2)
                self.assertEqual(res1["new_works"], 4)

                # 验证 IMG-001 / IMG-002 是 2 条独立作品，未合并
                conn = db._get_conn()
                creators = conn.execute("SELECT * FROM creators WHERE source = ? ORDER BY display_name", (LOCAL_SOURCE_ID,)).fetchall()
                self.assertEqual(len(creators), 2)
                ca = creators[0]
                self.assertEqual(ca["group_name"], LOCAL_GROUP_NAME)
                self.assertEqual(ca["group_type"], "local_folder")
                self.assertEqual(int(ca["work_count"]), 3)
                self.assertEqual(int(ca["media_count"]), 3)

                # 验证 get_creator_detail 与 scanner_probe 支持绝对路径
                detail = db.get_creator_detail(int(ca["id"]))
                self.assertIsNotNone(detail)
                self.assertEqual(detail["full_folder_path"], os.path.normpath(folder_a))
                self.assertNotIn("/", detail["full_folder_path"])

                probed_cnt, aborted = db._probe_unprobed_media_batches(LOCAL_SOURCE_ID, tmp, probe_workers=2)
                self.assertFalse(aborted)
                self.assertEqual(probed_cnt, 4)

                img1_row = conn.execute(
                    "SELECT width, height, rel_path FROM media_files WHERE rel_path = ?",
                    (img1.replace("\\", "/"),),
                ).fetchone()
                self.assertEqual((int(img1_row["width"]), int(img1_row["height"])), (320, 240))

                # 模拟手工修改已有宽高标记并复扫，验证未变更文件保留已探测尺寸
                conn.execute(
                    "UPDATE media_files SET width = 777, height = 888 WHERE rel_path = ?",
                    (img2.replace("\\", "/"),),
                )
                conn.commit()
                os.remove(nested_img)

                res2 = scan_local_folders_into_db(db, folders)
                self.assertEqual(res2["removed_works"], 1)
                self.assertEqual(res2["new_works"], 0)
                kept = conn.execute(
                    "SELECT width, height FROM media_files WHERE rel_path = ?",
                    (img2.replace("\\", "/"),),
                ).fetchone()
                self.assertEqual((int(kept["width"]), int(kept["height"])), (777, 888))

                # 模拟符号链接过滤（若系统未允许创建真实 symlink，用 patch 验证跳过逻辑）
                if not symlink_created:
                    orig_scan = os.scandir
                    from core.db import scanner_local as sl_mod

                    with patch.object(
                        sl_mod,
                        "_is_reparse_or_symlink",
                        side_effect=lambda entry: entry.name == "IMG-001.png",
                    ):
                        res_link = scan_local_folders_into_db(db, folders)
                        self.assertEqual(res_link["removed_works"], 1)
                    _ = orig_scan

                # 从配置移除 FolderB（经复扫清理），验证 DB 清除而磁盘文件完好
                res3 = scan_local_folders_into_db(db, [folders[0]])
                self.assertEqual(res3["removed_folders"], 1)
                self.assertTrue(os.path.isfile(b_img))

                # 显式 remove_local_folder_from_db：仅删 DB，绝不删磁盘文件
                rem = remove_local_folder_from_db(db, folder_a)
                self.assertEqual(rem["removed_creators"], 1)
                self.assertGreaterEqual(rem["removed_works"], 1)
                self.assertTrue(os.path.isfile(img1))
                self.assertTrue(os.path.isfile(img2))
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM works WHERE source = ?", (LOCAL_SOURCE_ID,)).fetchone()[0],
                    0,
                )
            finally:
                db.close_all()


class LocalFoldersHttpTests(unittest.TestCase):
    def test_local_folders_routes_and_source_meta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings_file = os.path.join(tmp, "app_settings.json")
            lib_root = os.path.join(tmp, "MediaRoot")
            manual_dir = os.path.join(tmp, "ManualDir")
            auto_dir = os.path.join(lib_root, "AutoSub")
            plugin_dir = os.path.join(lib_root, "PluginOccupied")
            for d in (manual_dir, auto_dir, plugin_dir):
                os.makedirs(d, exist_ok=True)
            _make_png(os.path.join(manual_dir, "m1.png"), (256, 256))
            _make_png(os.path.join(auto_dir, "a1.png"), (256, 256))

            with open(settings_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "plugins_global": {"paths": {"library_root": lib_root}},
                        "local_library": {"folders": [], "excluded_auto_folders": []},
                    },
                    f,
                )

            def _load_tmp(path=None):
                return load_app_settings(path or settings_file)

            def _update_tmp(patch_data, path=None):
                return update_app_settings(patch_data, path or settings_file)

            async def _run() -> None:
                srv = PhanesDBCoreServer(
                    auto_scan_on_start=False,
                    snapshot_path=os.path.join(tmp, "snap.json"),
                )
                srv.plugin_manager = _FakePluginManager([plugin_dir])
                srv.plugin_manager.plugins_root = os.path.join(tmp, "plugins")
                srv.plugin_manager.list_plugins = lambda probe_env=False: []
                # 重定向 local DB 到临时目录，避免污染工作区 data/local.db
                srv.db.register_db(
                    LOCAL_SOURCE_ID,
                    os.path.join(tmp, "local.db"),
                    capabilities=SourceCapabilities(sort_order=999, work_noun="作品", scan_mode="local"),
                )
                await srv.start()
                try:
                    async with httpx.AsyncClient(base_url=srv.base_url, trust_env=False, timeout=15.0) as client:
                        # bootstrap & overview 包含 source_meta
                        boot = (await client.get("/api/bootstrap")).json()
                        self.assertIn("local", boot.get("source_meta", {}))
                        self.assertTrue(boot["source_meta"]["local"]["is_local_folder"])
                        ov = (await client.get("/api/overview")).json()
                        self.assertIn("local", ov.get("source_meta", {}))

                        # GET 初始列出 AutoSub，排除 PluginOccupied
                        lst0 = (await client.get("/api/local-folders")).json()
                        self.assertEqual([f["name"] for f in lst0["folders"]], ["AutoSub"])

                        # 故障注入：非法 JSON / 不存在目录 / 插件占用目录
                        r_bad = await client.post(
                            "/api/local-folders/add",
                            content=b"{bad",
                            headers={"Content-Type": "application/json"},
                        )
                        self.assertEqual(r_bad.status_code, 400)
                        r_miss = await client.post("/api/local-folders/add", json={"path": os.path.join(tmp, "NoSuchDir")})
                        self.assertEqual(r_miss.status_code, 400)
                        r_plug = await client.post("/api/local-folders/add", json={"path": plugin_dir})
                        self.assertEqual(r_plug.status_code, 400)

                        # 添加手动目录
                        r_add = await client.post("/api/local-folders/add", json={"path": manual_dir})
                        self.assertEqual(r_add.status_code, 200)
                        add_data = r_add.json()
                        self.assertTrue(add_data["ok"])
                        self.assertEqual({f["name"] for f in add_data["folders"]}, {"ManualDir", "AutoSub"})

                        # 移除自动目录 -> 进入 excluded_auto_folders，且磁盘文件完好
                        r_rem_auto = await client.post("/api/local-folders/remove", json={"path": auto_dir})
                        self.assertEqual(r_rem_auto.status_code, 200)
                        rem_data = r_rem_auto.json()
                        self.assertEqual([f["name"] for f in rem_data["folders"]], ["ManualDir"])
                        self.assertEqual(len(rem_data["excluded_auto_folders"]), 1)
                        self.assertTrue(os.path.isfile(os.path.join(auto_dir, "a1.png")))

                        # 恢复自动发现目录
                        r_res = await client.post("/api/local-folders/restore-auto", json={})
                        self.assertEqual(r_res.status_code, 200)
                        res_data = r_res.json()
                        self.assertEqual(res_data["excluded_auto_folders"], [])
                        self.assertEqual({f["name"] for f in res_data["folders"]}, {"ManualDir", "AutoSub"})

                        # 移除手动目录 -> DB 删除但磁盘完好
                        r_rem_man = await client.post("/api/local-folders/remove", json={"path": manual_dir})
                        self.assertEqual(r_rem_man.status_code, 200)
                        self.assertTrue(os.path.isfile(os.path.join(manual_dir, "m1.png")))
                finally:
                    await srv.stop()

            with (
                patch("core.server.app.load_app_settings", side_effect=_load_tmp),
                patch("core.server.app.update_app_settings", side_effect=_update_tmp),
                patch("core.routes.library.load_app_settings", side_effect=_load_tmp),
                patch("core.server.prewarm.load_app_settings", side_effect=_load_tmp),
            ):
                asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
