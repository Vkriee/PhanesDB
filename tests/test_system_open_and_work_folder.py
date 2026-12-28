"""系统路径定位（Win32 Shell API 防错开文档目录）与图集根目录路径解析单元测试。"""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.db import MediaDatabase, SourceCapabilities
from core.server import http_protocol


class _DummyServer(http_protocol._HttpProtocolMixin):
    def __init__(self, plugins_root: str) -> None:
        self.plugin_manager = types.SimpleNamespace(plugins_root=plugins_root)


class _FakeWinFunc:
    def __init__(self, fn):
        self._fn = fn
        self.argtypes = None
        self.restype = None
        self.calls: list[tuple] = []

    def __call__(self, *args):
        self.calls.append(args)
        return self._fn(*args)


def _make_fake_windll(
    *,
    com_hr: int = 0,
    create_pidl_fn=None,
    clone_pidl_fn=None,
    remove_last_fn=None,
    find_last_fn=None,
    select_hr: int = 0,
):
    freed_pidls: list[int] = []
    uninit_count = [0]

    ole32 = types.SimpleNamespace(
        CoInitializeEx=_FakeWinFunc(lambda _reserved, _flags: com_hr),
        CoUninitialize=_FakeWinFunc(lambda: uninit_count.__setitem__(0, uninit_count[0] + 1)),
    )
    shell32 = types.SimpleNamespace(
        ILCreateFromPathW=_FakeWinFunc(create_pidl_fn or (lambda _p: 1001)),
        ILClone=_FakeWinFunc(clone_pidl_fn or (lambda pidl: pidl + 1000)),
        ILRemoveLastID=_FakeWinFunc(remove_last_fn or (lambda _pidl: 1)),
        ILFindLastID=_FakeWinFunc(find_last_fn or (lambda pidl: pidl + 50)),
        ILFree=_FakeWinFunc(lambda pidl: freed_pidls.append(pidl)),
        SHOpenFolderAndSelectItems=_FakeWinFunc(
            lambda _parent, _cidl, _apidl, _flags: select_hr
        ),
    )
    windll = types.SimpleNamespace(ole32=ole32, shell32=shell32)
    return windll, freed_pidls, uninit_count


class TestSystemOpenAndWorkFolder(unittest.TestCase):
    def test_01_select_file_and_folder_with_spaces_and_commas_uses_shell_api(self):
        """路径含空格、英文逗号与方括号时，通过 SHOpenFolderAndSelectItems 定位，不调用 explorer.exe CLI。"""
        with tempfile.TemporaryDirectory() as td:
            gallery_dir = os.path.join(td, "0_Fav", "[Author] Title, Vol. 1 (123456)")
            os.makedirs(gallery_dir, exist_ok=True)
            cover_path = os.path.join(gallery_dir, "001, cover.jpg")
            with open(cover_path, "wb") as f:
                f.write(b"\xff\xd8\xff")

            srv = _DummyServer(td)
            for target in (gallery_dir, cover_path):
                windll, freed_pidls, uninit_count = _make_fake_windll()
                with (
                    mock.patch.object(http_protocol.ctypes, "windll", windll, create=True),
                    mock.patch.object(http_protocol.os, "name", "nt"),
                    mock.patch.object(http_protocol.os, "startfile", create=True) as mock_startfile,
                ):
                    srv._handle_system_open("select_file", target)

                self.assertEqual(windll.shell32.ILCreateFromPathW.calls, [(os.path.normpath(target),)])
                self.assertEqual(len(windll.shell32.SHOpenFolderAndSelectItems.calls), 1)
                parent_pidl, cidl, _apidl, flags = windll.shell32.SHOpenFolderAndSelectItems.calls[0]
                self.assertEqual(parent_pidl, 2001)
                self.assertEqual(cidl, 1)
                self.assertEqual(flags, 0)
                self.assertEqual(freed_pidls, [2001, 1001])
                self.assertEqual(uninit_count[0], 1)
                mock_startfile.assert_not_called()

    def test_02_fault_injection_com_changed_mode_skips_co_uninitialize(self):
        """故障注入：线程已以 MTA 初始化（RPC_E_CHANGED_MODE）时仍完成定位且不失衡调用 CoUninitialize。"""
        with tempfile.TemporaryDirectory() as td:
            target = os.path.join(td, "Book, Part 2")
            os.makedirs(target, exist_ok=True)
            srv = _DummyServer(td)

            windll, freed_pidls, uninit_count = _make_fake_windll(com_hr=-2147417850)
            with (
                mock.patch.object(http_protocol.ctypes, "windll", windll, create=True),
                mock.patch.object(http_protocol.os, "name", "nt"),
                mock.patch.object(http_protocol.os, "startfile", create=True) as mock_startfile,
            ):
                srv._handle_system_open("select_file", target)

            self.assertEqual(len(windll.shell32.SHOpenFolderAndSelectItems.calls), 1)
            self.assertEqual(freed_pidls, [2001, 1001])
            self.assertEqual(uninit_count[0], 0)
            mock_startfile.assert_not_called()

    def test_03_fault_injection_pidl_null_and_shell_error_fallback_to_dir(self):
        """故障注入：ILCreateFromPathW 返回空或 SHOpenFolderAndSelectItems 失败时安全降级打开目录/父目录。"""
        with tempfile.TemporaryDirectory() as td:
            gallery_dir = os.path.join(td, "精选", "[Circle] Book, Vol. 2")
            os.makedirs(gallery_dir, exist_ok=True)
            cover_path = os.path.join(gallery_dir, "001.jpg")
            with open(cover_path, "wb") as f:
                f.write(b"\xff\xd8\xff")

            srv = _DummyServer(td)

            # 1) 文件路径 ILCreateFromPathW 返回 None -> 降级打开父目录 gallery_dir
            windll1, freed1, uninit1 = _make_fake_windll(create_pidl_fn=lambda _p: None)
            with (
                mock.patch.object(http_protocol.ctypes, "windll", windll1, create=True),
                mock.patch.object(http_protocol.os, "name", "nt"),
                mock.patch.object(http_protocol.os, "startfile", create=True) as mock_startfile,
            ):
                srv._handle_system_open("select_file", cover_path)
            mock_startfile.assert_called_once_with(gallery_dir)
            self.assertEqual(freed1, [])
            self.assertEqual(uninit1[0], 1)

            # 2) 目录路径 SHOpenFolderAndSelectItems 返回 E_FAIL -> 释放 PIDL 并降级打开 gallery_dir
            windll2, freed2, uninit2 = _make_fake_windll(select_hr=-2147467259)
            with (
                mock.patch.object(http_protocol.ctypes, "windll", windll2, create=True),
                mock.patch.object(http_protocol.os, "name", "nt"),
                mock.patch.object(http_protocol.os, "startfile", create=True) as mock_startfile,
            ):
                srv._handle_system_open("select_file", gallery_dir)
            mock_startfile.assert_called_once_with(gallery_dir)
            self.assertEqual(freed2, [2001, 1001])
            self.assertEqual(uninit2[0], 1)

    def test_04_fault_injection_missing_target_raises_file_not_found(self):
        """故障注入：目标文件或目录不存在时显式抛出 FileNotFoundError（而非静默成功或误开文档目录）。"""
        with tempfile.TemporaryDirectory() as td:
            srv = _DummyServer(td)
            missing = os.path.join(td, "not_exists", "001.jpg")
            with self.assertRaises(FileNotFoundError):
                srv._handle_system_open("select_file", missing)
            with self.assertRaises(FileNotFoundError):
                srv._handle_system_open("folder", missing)

    def test_05_get_work_detail_returns_full_folder_path_for_work_as_folder(self):
        """work_as_folder=True 的 2 级与 3 级图集返回图集根目录 full_folder_path，非图集不返回。"""
        with tempfile.TemporaryDirectory() as td:
            # 1) 2 级单话图集（模拟 ehentai / 单话 jmcomic）
            gal2_root = os.path.join(td, "lib_gal2")
            gal2_dir = os.path.join(gal2_root, "0_未分类", "[Artist] Gallery, Vol. 1 (100)")
            os.makedirs(gal2_dir, exist_ok=True)
            with open(os.path.join(gal2_dir, "001.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff")

            db_gal2 = MediaDatabase(
                os.path.join(td, "gal2.db"),
                library_root=gal2_root,
                capabilities=SourceCapabilities(work_as_folder=True),
            )
            try:
                db_gal2.upsert_crawled_works_batch(
                    [
                        {
                            "source": "mock_gal2",
                            "work_id": "100",
                            "creator_handle": "0_未分类",
                            "creator_display_name": "未分类",
                            "folder_rel_path": "0_未分类",
                            "library_root": gal2_root,
                            "title": "[Artist] Gallery, Vol. 1",
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "0_未分类/[Artist] Gallery, Vol. 1 (100)/001.jpg",
                                    "media_type": "image",
                                    "width": 100,
                                    "height": 100,
                                }
                            ],
                        }
                    ]
                )
                wid = int(
                    db_gal2._get_conn()
                    .execute("SELECT id FROM works WHERE work_id = '100'")
                    .fetchone()["id"]
                )
                detail = db_gal2.get_work_detail(wid)
                self.assertIsNotNone(detail)
                self.assertEqual(
                    os.path.normpath(detail["full_folder_path"]),
                    os.path.normpath(gal2_dir),
                )
            finally:
                db_gal2.close_all()

            # 2) 3 级多话图集（模拟多话 jmcomic）-> 指向本子根目录，而非第1话子目录
            gal3_root = os.path.join(td, "lib_gal3")
            gal3_book_dir = os.path.join(gal3_root, "精选", "My Book, Series (200)")
            gal3_ch1_dir = os.path.join(gal3_book_dir, "第1话")
            os.makedirs(gal3_ch1_dir, exist_ok=True)
            with open(os.path.join(gal3_ch1_dir, "001.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff")

            db_gal3 = MediaDatabase(
                os.path.join(td, "gal3.db"),
                library_root=gal3_root,
                capabilities=SourceCapabilities(work_as_folder=True),
            )
            try:
                db_gal3.upsert_crawled_works_batch(
                    [
                        {
                            "source": "mock_gal3",
                            "work_id": "200",
                            "creator_handle": "精选",
                            "creator_display_name": "精选",
                            "folder_rel_path": "精选",
                            "library_root": gal3_root,
                            "title": "My Book, Series",
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "精选/My Book, Series (200)/第1话/001.jpg",
                                    "media_type": "image",
                                    "width": 100,
                                    "height": 100,
                                }
                            ],
                        }
                    ]
                )
                wid = int(
                    db_gal3._get_conn()
                    .execute("SELECT id FROM works WHERE work_id = '200'")
                    .fetchone()["id"]
                )
                detail = db_gal3.get_work_detail(wid)
                self.assertIsNotNone(detail)
                self.assertEqual(
                    os.path.normpath(detail["full_folder_path"]),
                    os.path.normpath(gal3_book_dir),
                )
            finally:
                db_gal3.close_all()

            # 3) 标准单文件站点（work_as_folder=False）-> 不返回 full_folder_path
            std_root = os.path.join(td, "lib_std")
            std_dir = os.path.join(std_root, "author_a")
            os.makedirs(std_dir, exist_ok=True)
            with open(os.path.join(std_dir, "999_0.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff")

            db_std = MediaDatabase(
                os.path.join(td, "std.db"),
                library_root=std_root,
                capabilities=SourceCapabilities(work_as_folder=False),
            )
            try:
                db_std.upsert_crawled_works_batch(
                    [
                        {
                            "source": "mock_std",
                            "work_id": "999",
                            "creator_handle": "author_a",
                            "creator_display_name": "Author A",
                            "folder_rel_path": "author_a",
                            "library_root": std_root,
                            "title": "Normal Work",
                            "media_files": [
                                {
                                    "media_index": 0,
                                    "rel_path": "author_a/999_0.jpg",
                                    "media_type": "image",
                                    "width": 100,
                                    "height": 100,
                                }
                            ],
                        }
                    ]
                )
                wid = int(
                    db_std._get_conn()
                    .execute("SELECT id FROM works WHERE work_id = '999'")
                    .fetchone()["id"]
                )
                detail = db_std.get_work_detail(wid)
                self.assertIsNotNone(detail)
                self.assertNotIn("full_folder_path", detail)
            finally:
                db_std.close_all()


if __name__ == "__main__":
    unittest.main()
