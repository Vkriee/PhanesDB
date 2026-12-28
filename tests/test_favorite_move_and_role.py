"""阶段二离线回归与故障注入测试：全插件收藏文件夹角色判定、实心书签元数据透传与跨收藏夹移动。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.db import MediaDatabase, MultiSourceDatabaseHub, SourceCapabilities  # noqa: E402
from core.plugin_manager.hook_loader import MoveFavoriteContext, OnlineActionError, UnfavoriteContext  # noqa: E402
from core.routes import RequestContext  # noqa: E402
from core.routes.library import handle_library_routes  # noqa: E402
from core.routes.move_actions import handle_list_favorite_folders, handle_move_favorite_works  # noqa: E402
from plugins.douyin import core_hooks as douyin_hooks  # noqa: E402
from plugins.douyin import spider_common as douyin_spider_common  # noqa: E402
from plugins.ehentai import core_hooks as ehentai_hooks  # noqa: E402
from plugins.jmcomic import core_hooks as jmcomic_hooks  # noqa: E402


class _FakeServer:
    def __init__(self, db: Any, plugin_manager: Any) -> None:
        self.db = db
        self.plugin_manager = plugin_manager
        self.events: list[dict[str, Any]] = []
        self.snapshot_refreshes = 0
        self.responses: list[tuple[int, Any]] = []

    def broadcast_sync(self, event: dict[str, Any]) -> None:
        self.events.append(event)

    def schedule_bootstrap_snapshot_refresh(self) -> None:
        self.snapshot_refreshes += 1

    async def _send_json(self, writer, payload, *, status=200, keep_alive=True, cors_origin=None) -> None:
        del writer, keep_alive, cors_origin
        self.responses.append((status, payload))


def _make_ctx(
    srv: _FakeServer,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    qs: dict[str, list[str]] | None = None,
) -> RequestContext:
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    return RequestContext(
        server=srv,  # type: ignore[arg-type]
        method=method,
        path=path,
        qs=qs or {},
        headers={},
        body_bytes=raw,
        writer=None,  # type: ignore[arg-type]
        keep_alive=False,
    )


def _setup_gallery_db(tmp_path: Path, source: str, *, work_as_folder: bool) -> tuple[MediaDatabase, Path]:
    lib = tmp_path / f"lib_{source}"
    lib.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / f"{source}.db"
    caps = SourceCapabilities(work_as_folder=work_as_folder)
    db = MediaDatabase(str(db_path), library_root=str(lib), capabilities=caps)
    return db, lib


class TestFavoriteMoveAndRole(unittest.TestCase):
    def test_move_ops_nested_gallery_folder_and_chapters(self) -> None:
        """目录型多话图集（work_as_folder=True）整本原子迁移并重写章节/媒体路径与计数。"""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            db, lib = _setup_gallery_db(tmp_path, "jmcomic", work_as_folder=True)
            ch1 = lib / "收藏A" / "漫画甲(1001)" / "第1话"
            ch2 = lib / "收藏A" / "漫画甲(1001)" / "第2话"
            ch1.mkdir(parents=True)
            ch2.mkdir(parents=True)
            (ch1 / "001.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"a" * 32)
            (ch2 / "001.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"b" * 48)

            db.upsert_crawled_works_batch(
                [
                    {
                        "source": "jmcomic",
                        "work_id": "1001",
                        "creator_handle": "fav_10",
                        "creator_display_name": "收藏A",
                        "creator_external_id": "10",
                        "folder_rel_path": "收藏A",
                        "library_root": str(lib),
                        "title": "漫画甲",
                        "extra_metadata": {
                            "fav_fid": "10",
                            "chapters": [
                                {"key": "ch1", "title": "第1话", "folder_rel_path": "收藏A/漫画甲(1001)/第1话"},
                                {"key": "ch2", "title": "第2话", "folder_rel_path": "收藏A/漫画甲(1001)/第2话"},
                            ],
                        },
                        "media_files": [
                            {"media_index": 0, "rel_path": "收藏A/漫画甲(1001)/第1话/001.jpg", "media_type": "image", "file_size": 36},
                            {"media_index": 1, "rel_path": "收藏A/漫画甲(1001)/第2话/001.jpg", "media_type": "image", "file_size": 52},
                        ],
                    }
                ]
            )

            conn = db._get_conn()
            wid = int(conn.execute("SELECT id FROM works WHERE work_id = '1001'").fetchone()["id"])
            self.assertEqual(
                os.path.normcase(db.resolve_media_path_by_work(wid, 0)["full_path"]),
                os.path.normcase(str(lib / "收藏A" / "漫画甲(1001)" / "第1话" / "001.jpg")),
            )

            res = db.move_work_to_creator(
                wid,
                {
                    "folder_id": "20",
                    "name": "收藏B",
                    "handle": "fav_20",
                    "folder_rel_path": "收藏B",
                    "external_id": "20",
                    "group_type": "favorites",
                },
                extra_metadata_patch={"fav_fid": "20", "fav_folder_name": "收藏B"},
            )
            self.assertTrue(res["moved"])
            self.assertFalse((lib / "收藏A" / "漫画甲(1001)").exists())
            self.assertTrue((lib / "收藏A").exists())
            self.assertTrue((lib / "收藏B" / "漫画甲(1001)" / "第1话" / "001.jpg").is_file())
            self.assertTrue((lib / "收藏B" / "漫画甲(1001)" / "第2话" / "001.jpg").is_file())

            det = db.get_work_detail(wid)
            self.assertIsNotNone(det)
            assert det is not None
            self.assertEqual(det["creator_handle"], "fav_20")
            self.assertEqual(det["cover_rel_path"], "收藏B/漫画甲(1001)/第1话/001.jpg")
            self.assertEqual(
                [m["rel_path"] for m in det["media_files"]],
                ["收藏B/漫画甲(1001)/第1话/001.jpg", "收藏B/漫画甲(1001)/第2话/001.jpg"],
            )
            self.assertEqual(det["extra_metadata"]["fav_fid"], "20")
            self.assertEqual(det["extra_metadata"]["chapters"][0]["folder_rel_path"], "收藏B/漫画甲(1001)/第1话")
            self.assertEqual(
                os.path.normcase(db.resolve_media_path_by_work(wid, 0)["full_path"]),
                os.path.normcase(str(lib / "收藏B" / "漫画甲(1001)" / "第1话" / "001.jpg")),
            )

            old_c = db.get_creator_detail(res["from_creator_id"])
            new_c = db.get_creator_detail(res["to_creator_id"])
            self.assertEqual(old_c["work_count"], 0)
            self.assertEqual(new_c["work_count"], 1)
            db.close_all()

    def test_move_ops_single_file_with_audio_and_shared_path_protection(self) -> None:
        """单文件+伴随音频迁移；故障注入：若另一收藏夹共享物理路径则复制不破坏原文件。"""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            db, lib = _setup_gallery_db(tmp_path, "douyin", work_as_folder=False)
            fav_a = lib / "收藏夹" / "分组A"
            fav_a.mkdir(parents=True)
            vid_a = fav_a / "7400001-0.mp4"
            aud_a = fav_a / "7400001-audio.mp3"
            vid_a.write_bytes(b"FAKE_MP4_DATA_123456")
            aud_a.write_bytes(b"FAKE_MP3_DATA_999")

            db.upsert_crawled_works_batch(
                [
                    {
                        "source": "douyin",
                        "work_id": "7400001",
                        "creator_handle": "favorites_101",
                        "creator_display_name": "分组A",
                        "creator_external_id": "101",
                        "folder_rel_path": "收藏夹/分组A",
                        "library_root": str(lib),
                        "extra_metadata": {"audio": {"rel_path": "收藏夹/分组A/7400001-audio.mp3"}},
                        "media_files": [
                            {"media_index": 0, "rel_path": "收藏夹/分组A/7400001-0.mp4", "media_type": "video", "file_size": 20}
                        ],
                    },
                    {
                        "source": "douyin",
                        "work_id": "7400001",
                        "creator_handle": "favorites_102",
                        "creator_display_name": "分组B",
                        "creator_external_id": "102",
                        "folder_rel_path": "收藏夹/分组B",
                        "library_root": str(lib),
                        "extra_metadata": {"audio": {"rel_path": "收藏夹/分组A/7400001-audio.mp3"}},
                        "media_files": [
                            {"media_index": 0, "rel_path": "收藏夹/分组A/7400001-0.mp4", "media_type": "video", "file_size": 20}
                        ],
                    },
                ]
            )

            conn = db._get_conn()
            wid_a = int(
                conn.execute(
                    "SELECT w.id FROM works w JOIN creators c ON c.id = w.creator_id WHERE c.handle = 'favorites_101'"
                ).fetchone()["id"]
            )
            res = db.move_work_to_creator(
                wid_a,
                {
                    "folder_id": "103",
                    "name": "分组C",
                    "handle": "favorites_103",
                    "folder_rel_path": "收藏夹/分组C",
                    "external_id": "103",
                    "group_name": "收藏夹",
                    "group_type": "favorites",
                },
            )
            self.assertTrue(res["moved"])
            self.assertTrue(vid_a.is_file())
            self.assertTrue(aud_a.is_file())
            self.assertTrue((lib / "收藏夹" / "分组C" / "7400001-0.mp4").is_file())
            self.assertTrue((lib / "收藏夹" / "分组C" / "7400001-audio.mp3").is_file())

            det = db.get_work_detail(wid_a)
            self.assertEqual(det["media_files"][0]["rel_path"], "收藏夹/分组C/7400001-0.mp4")
            self.assertEqual(det["extra_metadata"]["audio"]["rel_path"], "收藏夹/分组C/7400001-audio.mp3")
            db.close_all()

    def test_move_ops_disk_permission_error_rolls_back_cleanly(self) -> None:
        """故障注入：多文件移动中途遇 Windows PermissionError 时回滚已移文件且不污染 DB。"""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            db, lib = _setup_gallery_db(tmp_path, "douyin", work_as_folder=False)
            fav_a = lib / "收藏夹" / "分组A"
            fav_a.mkdir(parents=True)
            f0 = fav_a / "7400002-0.jpg"
            f1 = fav_a / "7400002-1.jpg"
            f0.write_bytes(b"IMG0_DATA")
            f1.write_bytes(b"IMG1_DATA")

            db.upsert_crawled_works_batch(
                [
                    {
                        "source": "douyin",
                        "work_id": "7400002",
                        "creator_handle": "favorites_101",
                        "creator_display_name": "分组A",
                        "folder_rel_path": "收藏夹/分组A",
                        "library_root": str(lib),
                        "media_files": [
                            {"media_index": 0, "rel_path": "收藏夹/分组A/7400002-0.jpg", "media_type": "image", "file_size": 9},
                            {"media_index": 1, "rel_path": "收藏夹/分组A/7400002-1.jpg", "media_type": "image", "file_size": 9},
                        ],
                    }
                ]
            )
            wid = int(db._get_conn().execute("SELECT id FROM works WHERE work_id = '7400002'").fetchone()["id"])

            from core.db import move_ops

            real_move = move_ops._move_or_copy_single_file
            calls = {"n": 0}

            def _flaky_move(src_abs: str, dst_abs: str, *, keep_source: bool = False):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise PermissionError("file locked by another process")
                return real_move(src_abs, dst_abs, keep_source=keep_source)

            with patch.object(move_ops, "_move_or_copy_single_file", side_effect=_flaky_move):
                with self.assertRaises(PermissionError):
                    db.move_work_to_creator(
                        wid,
                        {
                            "folder_id": "103",
                            "name": "分组C",
                            "handle": "favorites_103",
                            "folder_rel_path": "收藏夹/分组C",
                            "external_id": "103",
                        },
                    )

            self.assertTrue(f0.is_file())
            self.assertTrue(f1.is_file())
            self.assertFalse((lib / "收藏夹" / "分组C" / "7400002-0.jpg").exists())
            det = db.get_work_detail(wid)
            self.assertEqual(det["creator_handle"], "favorites_101")
            self.assertEqual(det["media_files"][0]["rel_path"], "收藏夹/分组A/7400002-0.jpg")
            db.close_all()

    def test_move_ops_target_duplicate_merges_and_trashed_rejected(self) -> None:
        """目标收藏夹已存在同 work_id 时安全合并保留本地红心；回收站内作品禁止移动。"""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            db, lib = _setup_gallery_db(tmp_path, "douyin", work_as_folder=False)
            for g in ("分组A", "分组B"):
                d = lib / "收藏夹" / g
                d.mkdir(parents=True)
                (d / "7400003-0.mp4").write_bytes(b"SAME_VIDEO")

            db.upsert_crawled_works_batch(
                [
                    {
                        "source": "douyin",
                        "work_id": "7400003",
                        "creator_handle": "favorites_1",
                        "creator_display_name": "分组A",
                        "folder_rel_path": "收藏夹/分组A",
                        "library_root": str(lib),
                        "media_files": [
                            {"media_index": 0, "rel_path": "收藏夹/分组A/7400003-0.mp4", "media_type": "video", "file_size": 10}
                        ],
                    },
                    {
                        "source": "douyin",
                        "work_id": "7400003",
                        "creator_handle": "favorites_2",
                        "creator_display_name": "分组B",
                        "folder_rel_path": "收藏夹/分组B",
                        "library_root": str(lib),
                        "media_files": [
                            {"media_index": 0, "rel_path": "收藏夹/分组B/7400003-0.mp4", "media_type": "video", "file_size": 10}
                        ],
                    },
                ]
            )
            conn = db._get_conn()
            wid_a = int(
                conn.execute(
                    "SELECT w.id FROM works w JOIN creators c ON c.id = w.creator_id WHERE c.handle = 'favorites_1'"
                ).fetchone()["id"]
            )
            wid_b = int(
                conn.execute(
                    "SELECT w.id FROM works w JOIN creators c ON c.id = w.creator_id WHERE c.handle = 'favorites_2'"
                ).fetchone()["id"]
            )
            db.toggle_work_favorite(wid_a, True)

            res = db.move_work_to_creator(
                wid_a,
                {
                    "folder_id": "2",
                    "name": "分组B",
                    "handle": "favorites_2",
                    "folder_rel_path": "收藏夹/分组B",
                    "external_id": "2",
                },
            )
            self.assertTrue(res["moved"])
            self.assertEqual(res["merged_into_work_id"], wid_b)
            self.assertIsNone(db.get_work_detail(wid_a))
            det_b = db.get_work_detail(wid_b)
            self.assertIsNotNone(det_b)
            self.assertTrue(det_b["is_favorite"])

            db.move_works_to_trash([wid_b], action_type="delete")
            with self.assertRaisesRegex(ValueError, "回收站"):
                db.move_work_to_creator(
                    wid_b,
                    {
                        "folder_id": "1",
                        "name": "分组A",
                        "handle": "favorites_1",
                        "folder_rel_path": "收藏夹/分组A",
                        "external_id": "1",
                    },
                )
            db.close_all()

    def test_ehentai_hooks_role_list_move_and_fault_injection(self) -> None:
        """EHentai 收藏夹角色判定、0~9 列表与远端移动/取消收藏及 403 脱敏校验。"""
        self.assertEqual(ehentai_hooks.resolve_folder_role({"favcat": 3, "handle": "favcat_3"}, {}), {"is_likes_folder": True})
        self.assertEqual(ehentai_hooks.resolve_folder_role({"favcat": -1, "handle": "other"}, {}), {"is_likes_folder": False})

        folders = ehentai_hooks.list_favorite_folders(
            {},
            [{"id": 5, "favcat": 2, "favcat_name": "精选", "folder_rel_path": "2_精选", "work_count": 12}],
        )
        self.assertEqual(len(folders), 10)
        self.assertEqual(folders[2]["name"], "精选")
        self.assertEqual(folders[2]["creator_id"], 5)
        self.assertEqual(folders[2]["work_count"], 12)
        self.assertEqual(folders[0]["folder_rel_path"], "0_Favorites 0")

        captured: list[tuple[str, dict[str, Any]]] = []

        class _MockResp:
            def __init__(self, status_code: int, text: str = "ok") -> None:
                self.status_code = status_code
                self.text = text

        class _MockClient:
            def __init__(self, resp: _MockResp) -> None:
                self._resp = resp

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url: str, data: dict[str, Any], headers: dict[str, Any]):
                del headers
                captured.append((url, dict(data)))
                return self._resp

        work_det = {"work_id": "321000", "source_url": "https://e-hentai.org/g/321000/abcdef1234/"}
        cfg = {"auth": {"cookies": "ipb_member_id=999; ipb_pass_hash=SUPER_SECRET_HASH"}}
        ctx = MoveFavoriteContext(plugin_id="ehentai", source="ehentai", plugin_dir=Path("."))

        res = asyncio.run(
            ehentai_hooks.move_favorite_work(
                work_det,
                folders[4],
                cfg,
                ctx,
                client_factory=lambda _kw: _MockClient(_MockResp(200, "<html>Applied</html>")),
            )
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["extra_metadata_patch"]["favcat"], 4)
        self.assertTrue(captured[-1][0].endswith("/gallerypopups.php?gid=321000&t=abcdef1234&act=addfav"))
        self.assertEqual(captured[-1][1]["favcat"], "4")

        unfav_ctx = UnfavoriteContext(plugin_id="ehentai", source="ehentai", plugin_dir=Path("."))
        ures = asyncio.run(
            ehentai_hooks.unfavorite_work(
                work_det,
                cfg,
                unfav_ctx,
                client_factory=lambda _kw: _MockClient(_MockResp(200, "<html>Removed</html>")),
            )
        )
        self.assertTrue(ures["ok"])
        self.assertEqual(captured[-1][1]["favcat"], "favdel")

        with self.assertRaises(OnlineActionError) as exc_ctx:
            asyncio.run(
                ehentai_hooks.move_favorite_work(
                    work_det,
                    folders[4],
                    cfg,
                    ctx,
                    client_factory=lambda _kw: _MockClient(_MockResp(403, "forbidden")),
                )
            )
        self.assertNotIn("SUPER_SECRET_HASH", str(exc_ctx.exception))
        self.assertIn("Cookies", str(exc_ctx.exception))

    def test_jmcomic_hooks_list_and_move_constraints(self) -> None:
        """JMComic list_favorite_folders 标记 fid='0' 不可移入；支持从 local_favorites 两步收藏并移入自定义收藏夹。"""
        cfg = {
            "auth": {"username": "tester", "password": "secret"},
            "crawler": {
                "known_collects": [
                    {"id": "0", "name": "全部收藏"},
                    {"id": "88", "name": "精选本子"},
                ]
            },
        }
        db_creators = [
            {"id": 1, "handle": "local_favorites", "display_name": "本地收藏", "folder_rel_path": "本地收藏", "work_count": 3},
            {"id": 2, "handle": "fav_88", "external_id": "88", "display_name": "精选本子", "folder_rel_path": "精选本子", "work_count": 7},
        ]
        folders = jmcomic_hooks.list_favorite_folders(cfg, db_creators)
        by_id = {f["folder_id"]: f for f in folders}
        self.assertNotIn("local_favorites", by_id)
        self.assertFalse(by_id["0"]["can_be_target"])
        self.assertTrue(by_id["88"]["can_be_target"])
        self.assertEqual(by_id["88"]["creator_id"], 2)

        ctx = MoveFavoriteContext(plugin_id="jmcomic", source="jmcomic", plugin_dir=Path("."))
        # 作者目录（含扁平 creator_group_type）与目标 fid='0' 均被拒收
        with self.assertRaises(OnlineActionError):
            asyncio.run(
                jmcomic_hooks.move_favorite_work(
                    {"work_id": "123456", "creator_handle": "some_author", "creator_group_type": "author"},
                    by_id["88"],
                    cfg,
                    ctx,
                )
            )
        with self.assertRaisesRegex(OnlineActionError, "全部收藏"):
            asyncio.run(
                jmcomic_hooks.move_favorite_work(
                    {"work_id": "123456", "creator_handle": "local_favorites"},
                    by_id["0"],
                    cfg,
                    ctx,
                )
            )

        called: list[tuple[str, str, str]] = []

        class _FakeJmClient:
            def login(self, u, p):
                del u, p
                return None

            def add_favorite_album(self, aid, folder_id="0"):
                called.append(("add", str(aid), str(folder_id)))
                return {"ok": True}

            def move_favorite_album(self, aid, fid, username=""):
                del username
                called.append(("move", str(aid), str(fid)))
                return {"ok": True}

        # 本地收藏移入自定义收藏夹：先 add(aid, '0') 再 move(aid, '88')
        res_local = asyncio.run(
            jmcomic_hooks.move_favorite_work(
                {"work_id": "123456", "creator_handle": "local_favorites", "creator_folder_rel_path": "本地收藏"},
                by_id["88"],
                cfg,
                ctx,
                client_factory=lambda _opt: _FakeJmClient(),
            )
        )
        self.assertTrue(res_local["ok"])
        self.assertEqual(called, [("add", "123456", "0"), ("move", "123456", "88")])
        self.assertEqual(
            res_local["extra_metadata_patch"],
            {"fav_fid": "88", "fav_folder_name": "精选本子", "fav_name": "精选本子"},
        )

        # 已在在线收藏夹之间移动：仅调 move_favorite_album
        called.clear()
        res = asyncio.run(
            jmcomic_hooks.move_favorite_work(
                {"work_id": "123456", "creator_handle": "fav_0", "creator_folder_rel_path": "全部收藏"},
                by_id["88"],
                cfg,
                ctx,
                client_factory=lambda _opt: _FakeJmClient(),
            )
        )
        self.assertTrue(res["ok"])
        self.assertEqual(called, [("move", "123456", "88")])
        self.assertEqual(
            res["extra_metadata_patch"],
            {"fav_fid": "88", "fav_folder_name": "精选本子", "fav_name": "精选本子"},
        )

    def test_jmcomic_local_fav_move_route_and_fault_injection(self) -> None:
        """端到端与故障注入：本地收藏能力透传、两步幂等重试恢复、回滚失败不吞错、缺凭据与 429 批量熔断。"""
        from core.routes.work_actions import resolve_creator_folder_capabilities

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            db, lib = _setup_gallery_db(tmp_path, "jmcomic", work_as_folder=True)
            book_dir = lib / "本地收藏" / "测试本子(422866)" / "第1话"
            book_dir.mkdir(parents=True)
            (book_dir / "001.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"x" * 32)
            book2_dir = lib / "本地收藏" / "测试本子二(422867)" / "第1话"
            book2_dir.mkdir(parents=True)
            (book2_dir / "001.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"y" * 32)

            db.upsert_crawled_works_batch(
                [
                    {
                        "source": "jmcomic",
                        "work_id": "422866",
                        "creator_handle": "local_favorites",
                        "creator_display_name": "本地收藏",
                        "creator_external_id": "",
                        "folder_rel_path": "本地收藏",
                        "group_type": "favorites",
                        "library_root": str(lib),
                        "title": "测试本子",
                        "extra_metadata": {
                            "fav_fid": "",
                            "fav_name": "本地收藏",
                            "chapters": [
                                {"key": "ch1", "title": "第1话", "folder_rel_path": "本地收藏/测试本子(422866)/第1话"},
                            ],
                        },
                        "media_files": [
                            {"media_index": 0, "rel_path": "本地收藏/测试本子(422866)/第1话/001.jpg", "media_type": "image", "file_size": 36},
                        ],
                    },
                    {
                        "source": "jmcomic",
                        "work_id": "422867",
                        "creator_handle": "local_favorites",
                        "creator_display_name": "本地收藏",
                        "creator_external_id": "",
                        "folder_rel_path": "本地收藏",
                        "group_type": "favorites",
                        "library_root": str(lib),
                        "title": "测试本子二",
                        "extra_metadata": {"fav_fid": "", "fav_name": "本地收藏"},
                        "media_files": [
                            {"media_index": 0, "rel_path": "本地收藏/测试本子二(422867)/第1话/001.jpg", "media_type": "image", "file_size": 36},
                        ],
                    },
                ]
            )

            hub = MultiSourceDatabaseHub()
            hub.register_db("jmcomic", db)
            rows = db._get_conn().execute("SELECT id, work_id, creator_id FROM works ORDER BY work_id ASC").fetchall()
            wid1, wid2 = int(rows[0]["id"]), int(rows[1]["id"])
            local_cid = int(rows[0]["creator_id"])

            jm_cfg: dict[str, Any] = {
                "auth": {"username": "tester", "password": "secret"},
                "crawler": {"known_collects": [{"id": "0", "name": "全部收藏"}, {"id": "88", "name": "精选本子"}]},
            }

            class _FakeJmHooks:
                def get(self, name: str):
                    return getattr(jmcomic_hooks, name, None)

                def has(self, name: str) -> bool:
                    return hasattr(jmcomic_hooks, name)

            class _FakeEhHooks:
                def get(self, name: str):
                    return getattr(ehentai_hooks, name, None)

                def has(self, name: str) -> bool:
                    return hasattr(ehentai_hooks, name)

            class _FakeJmPlugin:
                id = "jmcomic"
                plugin_dir = str(tmp_path / "jm_plugin")
                manifest = {"id": "jmcomic", "supports_online_unfavorite": True, "supports_move_favorite": True}

                def get_hooks(self):
                    return _FakeJmHooks()

                def load_config(self):
                    return jm_cfg

            class _FakeEhPlugin:
                id = "ehentai"
                plugin_dir = str(tmp_path / "eh_plugin")
                manifest = {"id": "ehentai", "supports_online_unfavorite": True, "supports_move_favorite": True}

                def get_hooks(self):
                    return _FakeEhHooks()

                def load_config(self):
                    return {}

            class _FakePM:
                def get_plugin(self, source: str):
                    if source == "jmcomic":
                        return _FakeJmPlugin()
                    if source == "ehentai":
                        return _FakeEhPlugin()
                    return None

                def has_running_instance(self, plugin_id: str) -> bool:
                    del plugin_id
                    return False

            srv = _FakeServer(hub, _FakePM())

            # 1) 验证能力透传：GET /api/creators/{id} 与 GET /api/works/{id} 均带 can_move_favorite=True 且 is_likes_folder=False
            asyncio.run(
                handle_library_routes(_make_ctx(srv, "GET", f"/api/creators/{local_cid}", qs={"source": ["jmcomic"]}))
            )
            st_c, creator_payload = srv.responses[-1]
            self.assertEqual(st_c, 200)
            self.assertFalse(creator_payload["is_likes_folder"])
            self.assertTrue(creator_payload["can_move_favorite"])
            self.assertTrue(creator_payload["supports_move_favorite"])

            asyncio.run(
                handle_library_routes(_make_ctx(srv, "GET", f"/api/works/{wid1}", qs={"source": ["jmcomic"]}))
            )
            st_w, work_payload = srv.responses[-1]
            self.assertEqual(st_w, 200)
            self.assertFalse(work_payload["is_likes_folder"])
            self.assertTrue(work_payload["can_move_favorite"])

            # 其他未声明 can_move_favorite 的插件（如 ehentai）向后兼容回退到 is_likes_folder
            eh_caps_fav = resolve_creator_folder_capabilities(srv, {"source": "ehentai", "favcat": 2, "handle": "favcat_2"})
            eh_caps_other = resolve_creator_folder_capabilities(srv, {"source": "ehentai", "favcat": -1, "handle": "other"})
            self.assertTrue(eh_caps_fav["can_move_favorite"])
            self.assertFalse(eh_caps_other["can_move_favorite"])

            # 2) 故障注入 1：非幂等 toggle 自动回滚失败 -> 绝不重试 add、不调 move、不搬移本地目录
            ctx_hook = MoveFavoriteContext(plugin_id="jmcomic", source="jmcomic", plugin_dir=Path("."))
            add_calls = 0
            move_calls = 0

            class _RollbackFailClient:
                def login(self, u, p):
                    del u, p

                def add_favorite_album(self, aid, folder_id="0"):
                    nonlocal add_calls
                    del aid, folder_id
                    add_calls += 1
                    raise RuntimeError("收藏操作不符合预期（期望 [add]，实际为 [remove]），且自动回滚失败")

                def move_favorite_album(self, aid, fid, username=""):
                    nonlocal move_calls
                    del aid, fid, username
                    move_calls += 1

            with self.assertRaisesRegex(OnlineActionError, "自动回滚失败"):
                asyncio.run(
                    jmcomic_hooks.move_favorite_work(
                        {"work_id": "422866", "creator_handle": "local_favorites"},
                        {"folder_id": "88", "name": "精选本子"},
                        jm_cfg,
                        ctx_hook,
                        client_factory=lambda _opt: _RollbackFailClient(),
                    )
                )
            self.assertEqual(add_calls, 1)
            self.assertEqual(move_calls, 0)

            # 3) 故障注入 2：首次第一步成功、第二步瞬断失败（本地不动）；重试时第一步命中已收藏自动回滚后直接第二步成功并搬移目录
            phase = {"step": 1, "add_count": 0, "move_count": 0}

            class _TwoPhaseRecoverClient:
                def login(self, u, p):
                    del u, p

                def add_favorite_album(self, aid, folder_id="0"):
                    del aid, folder_id
                    phase["add_count"] += 1
                    if phase["step"] == 1:
                        return {"ok": True}
                    raise RuntimeError("收藏操作不符合预期，期望 [add]，实际为 [remove]（已自动回滚还原收藏状态）: 已移除收藏")

                def move_favorite_album(self, aid, fid, username=""):
                    del aid, fid, username
                    phase["move_count"] += 1
                    if phase["step"] == 1:
                        raise ConnectionError("network reset")
                    return {"ok": True}

            from unittest.mock import AsyncMock

            with patch(
                "plugins.jmcomic.client_adapter.JmClientAdapter._ensure_client",
                new_callable=AsyncMock,
                return_value=_TwoPhaseRecoverClient(),
            ):
                # 首次移动：第二步网络失败 -> 返回 failed 且本地文件仍在 本地收藏
                asyncio.run(
                    handle_move_favorite_works(
                        _make_ctx(
                            srv,
                            "POST",
                            "/api/works/move-favorite",
                            body={"source": "jmcomic", "ids": [wid1], "target_folder_id": "88", "throttle_sec": 0},
                        )
                    )
                )
                st_f, p_f = srv.responses[-1]
                self.assertEqual(st_f, 200)
                self.assertFalse(p_f["ok"])
                self.assertEqual(p_f["moved_count"], 0)
                self.assertTrue((lib / "本地收藏" / "测试本子(422866)" / "第1话" / "001.jpg").is_file())

                # 重试移动：第一步识别已收藏回滚（且不重试 add），第二步成功并原子搬移到 精选本子
                phase["step"] = 2
                add_before_retry = phase["add_count"]
                asyncio.run(
                    handle_move_favorite_works(
                        _make_ctx(
                            srv,
                            "POST",
                            "/api/works/move-favorite",
                            body={"source": "jmcomic", "ids": [wid1], "target_folder_id": "88", "throttle_sec": 0},
                        )
                    )
                )
                st_ok, p_ok = srv.responses[-1]
                self.assertEqual(st_ok, 200)
                self.assertTrue(p_ok["ok"])
                self.assertEqual(p_ok["moved_count"], 1)
                self.assertEqual(phase["add_count"] - add_before_retry, 1)
                self.assertFalse((lib / "本地收藏" / "测试本子(422866)").exists())
                self.assertTrue((lib / "精选本子" / "测试本子(422866)" / "第1话" / "001.jpg").is_file())
                moved_detail = db.get_work_detail(wid1)
                self.assertEqual(moved_detail["extra_metadata"].get("fav_fid"), "88")
                self.assertEqual(moved_detail["extra_metadata"].get("fav_name"), "精选本子")

            # 4) 故障注入 3：缺凭据拒收 & 429 限流触发批量熔断，本地文件不搬移
            book3_dir = lib / "本地收藏" / "测试本子三(422868)" / "第1话"
            book3_dir.mkdir(parents=True)
            (book3_dir / "001.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"z" * 32)
            db.upsert_crawled_works_batch(
                [
                    {
                        "source": "jmcomic",
                        "work_id": "422868",
                        "creator_handle": "local_favorites",
                        "creator_display_name": "本地收藏",
                        "creator_external_id": "",
                        "folder_rel_path": "本地收藏",
                        "group_type": "favorites",
                        "library_root": str(lib),
                        "title": "测试本子三",
                        "extra_metadata": {"fav_fid": "", "fav_name": "本地收藏"},
                        "media_files": [
                            {"media_index": 0, "rel_path": "本地收藏/测试本子三(422868)/第1话/001.jpg", "media_type": "image", "file_size": 36},
                        ],
                    }
                ]
            )
            wid3 = int(db._get_conn().execute("SELECT id FROM works WHERE work_id = '422868'").fetchone()["id"])

            with self.assertRaisesRegex(OnlineActionError, "凭据"):
                asyncio.run(
                    jmcomic_hooks.move_favorite_work(
                        {"work_id": "422867", "creator_handle": "local_favorites"},
                        {"folder_id": "88", "name": "精选本子"},
                        {"auth": {}},
                        ctx_hook,
                    )
                )

            rate_limit_calls = 0

            class _RateLimitedJmClient:
                def login(self, u, p):
                    del u, p

                def add_favorite_album(self, aid, folder_id="0"):
                    nonlocal rate_limit_calls
                    del aid, folder_id
                    rate_limit_calls += 1
                    raise RuntimeError("HTTP 429 too many requests")

            with patch(
                "plugins.jmcomic.client_adapter.JmClientAdapter._ensure_client",
                new_callable=AsyncMock,
                return_value=_RateLimitedJmClient(),
            ):
                asyncio.run(
                    handle_move_favorite_works(
                        _make_ctx(
                            srv,
                            "POST",
                            "/api/works/move-favorite",
                            body={"source": "jmcomic", "ids": [wid2, wid3], "target_folder_id": "88", "throttle_sec": 0},
                        )
                    )
                )
            st_429, p_429 = srv.responses[-1]
            self.assertEqual(st_429, 200)
            self.assertFalse(p_429["ok"])
            self.assertTrue(p_429["aborted_early"])
            self.assertEqual(rate_limit_calls, 1)
            self.assertEqual(len(p_429["failed"]), 2)
            self.assertTrue((lib / "本地收藏" / "测试本子二(422867)" / "第1话" / "001.jpg").is_file())
            self.assertTrue((lib / "本地收藏" / "测试本子三(422868)" / "第1话" / "001.jpg").is_file())
            db.close_all()

    def test_douyin_hooks_move_hybrid_queue_and_flush(self) -> None:
        """抖音移动收藏夹：未运行时零连接 Chrome 直接原子入队，爬虫启动前 flush_pending_moves 清空。"""
        with tempfile.TemporaryDirectory() as td:
            plugin_dir = Path(td) / "douyin_plugin"
            (plugin_dir / "data").mkdir(parents=True)
            ctx = MoveFavoriteContext(
                plugin_id="douyin",
                source="douyin",
                plugin_dir=plugin_dir,
                has_running_instance=lambda: False,
            )
            folders = douyin_hooks.list_favorite_folders(
                {"crawler": {"known_collects": [{"id": "555", "name": "灵感参考"}]}},
                [{"id": 9, "handle": "favorites", "display_name": "默认收藏", "folder_rel_path": "收藏夹/默认收藏"}],
            )
            self.assertEqual(len(folders), 1)
            self.assertEqual(folders[0]["folder_id"], "555")
            self.assertEqual(folders[0]["folder_rel_path"], "收藏夹/灵感参考")

            res = asyncio.run(
                douyin_hooks.move_favorite_work(
                    {"work_id": "7400000000000001001", "creator_handle": "favorites_111", "creator_external_id": "111"},
                    folders[0],
                    {},
                    ctx,
                )
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["queued"])
            qpath = str(plugin_dir / "data" / "pending_move_favorite.json")
            queued = douyin_hooks.load_douyin_pending_moves(qpath)
            self.assertEqual(len(queued), 1)
            self.assertEqual(queued[0]["aweme_id"], "7400000000000001001")
            self.assertEqual(queued[0]["to_collects_id"], "555")
            self.assertEqual(queued[0]["from_collects_id"], "111")

            flushed: list[tuple[str, str]] = []

            async def _fake_move_fn(tab, aid, *, to_collects_id, to_collects_name, from_collects_id=""):
                del tab, to_collects_name, from_collects_id
                flushed.append((aid, to_collects_id))
                return True, 0, "ok"

            cnt = asyncio.run(
                douyin_spider_common.flush_pending_moves(None, queue_path=qpath, delay_sec=0.0, move_fn=_fake_move_fn)  # type: ignore[arg-type]
            )
            self.assertEqual(cnt, 1)
            self.assertEqual(flushed, [("7400000000000001001", "555")])
            self.assertEqual(douyin_hooks.load_douyin_pending_moves(qpath), [])

    def test_route_move_favorite_and_429_circuit_breaker(self) -> None:
        """路由端到端：GET /api/works/{id} 透传收藏夹角色 + POST /api/works/move-favorite 429 熔断保护。"""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            db, lib = _setup_gallery_db(tmp_path, "ehentai", work_as_folder=True)
            for gid in ("1001", "1002"):
                gdir = lib / "0_Favorites 0" / f"Gallery({gid})"
                gdir.mkdir(parents=True)
                (gdir / "001.jpg").write_bytes(b"JPG_DATA")

            db.upsert_crawled_works_batch(
                [
                    {
                        "source": "ehentai",
                        "work_id": gid,
                        "creator_handle": "favcat_0",
                        "creator_display_name": "Favorites 0",
                        "creator_favcat": 0,
                        "creator_favcat_name": "Favorites 0",
                        "folder_rel_path": "0_Favorites 0",
                        "library_root": str(lib),
                        "source_url": f"https://e-hentai.org/g/{gid}/abc123/",
                        "media_files": [
                            {"media_index": 0, "rel_path": f"0_Favorites 0/Gallery({gid})/001.jpg", "media_type": "image", "file_size": 8}
                        ],
                    }
                    for gid in ("1001", "1002")
                ]
            )

            hub = MultiSourceDatabaseHub()
            hub.register_db("ehentai", db)
            rows = db._get_conn().execute("SELECT id, work_id FROM works ORDER BY work_id ASC").fetchall()
            wid1, wid2 = int(rows[0]["id"]), int(rows[1]["id"])

            mode = {"fail_429": False}

            class _FakeHooks:
                def get(self, name: str):
                    return getattr(self, name, None)

                def has(self, name: str) -> bool:
                    return hasattr(self, name)

                def resolve_folder_role(self, detail, cfg):
                    return ehentai_hooks.resolve_folder_role(detail, cfg)

                def list_favorite_folders(self, cfg, db_creators):
                    return ehentai_hooks.list_favorite_folders(cfg, db_creators)

                async def move_favorite_work(self, work_detail, target_folder, cfg, ctx):
                    del work_detail, cfg, ctx
                    if mode["fail_429"]:
                        raise OnlineActionError("EHentai 触发频率限制 (429)")
                    return {
                        "ok": True,
                        "mode": "instant",
                        "queued": False,
                        "message": "ok",
                        "extra_metadata_patch": {"favcat": int(target_folder["favcat"])},
                    }

                async def unfavorite_work(self, work_detail, cfg, ctx):
                    del work_detail, cfg, ctx
                    return {"ok": True}

            class _FakePlugin:
                id = "ehentai"
                plugin_dir = str(tmp_path)
                manifest = {
                    "id": "ehentai",
                    "supports_online_unfavorite": True,
                    "supports_move_favorite": True,
                }

                def get_hooks(self):
                    return _FakeHooks()

                def load_config(self):
                    return {}

            class _FakePM:
                def get_plugin(self, source: str):
                    return _FakePlugin() if source == "ehentai" else None

            srv = _FakeServer(hub, _FakePM())

            ctx_det = _make_ctx(srv, "GET", f"/api/works/{wid1}", qs={"source": ["ehentai"]})
            handled = asyncio.run(handle_library_routes(ctx_det))
            self.assertTrue(handled)
            status, payload = srv.responses[-1]
            self.assertEqual(status, 200)
            self.assertTrue(payload["is_likes_folder"])
            self.assertTrue(payload["supports_online_unfavorite"])
            self.assertTrue(payload["supports_move_favorite"])

            ctx_list = _make_ctx(srv, "GET", "/api/plugins/ehentai/favorite-folders")
            asyncio.run(handle_list_favorite_folders(ctx_list, "ehentai"))
            status, payload = srv.responses[-1]
            self.assertEqual(status, 200)
            self.assertEqual(len(payload["folders"]), 10)

            mode["fail_429"] = True
            ctx_429 = _make_ctx(
                srv,
                "POST",
                "/api/works/move-favorite",
                body={"source": "ehentai", "ids": [wid1, wid2], "target_folder_id": "3", "throttle_sec": 0},
            )
            asyncio.run(handle_move_favorite_works(ctx_429))
            status, payload = srv.responses[-1]
            self.assertEqual(status, 200)
            self.assertFalse(payload["ok"])
            self.assertTrue(payload["aborted_early"])
            self.assertEqual(payload["moved_count"], 0)
            self.assertEqual(len(payload["failed"]), 2)
            self.assertTrue((lib / "0_Favorites 0" / "Gallery(1001)" / "001.jpg").is_file())

            mode["fail_429"] = False
            ctx_ok = _make_ctx(
                srv,
                "POST",
                "/api/works/move-favorite",
                body={"source": "ehentai", "ids": [wid1, wid2], "target_folder_id": "3", "throttle_sec": 0},
            )
            asyncio.run(handle_move_favorite_works(ctx_ok))
            status, payload = srv.responses[-1]
            self.assertEqual(status, 200)
            self.assertTrue(payload["ok"], f"move failed: {payload}")
            self.assertEqual(payload["moved_count"], 2)
            self.assertTrue((lib / "3_Favorites 3" / "Gallery(1001)" / "001.jpg").is_file())
            self.assertTrue((lib / "3_Favorites 3" / "Gallery(1002)" / "001.jpg").is_file())
            moved_events = [ev for ev in srv.events if ev.get("type") == "work_moved"]
            self.assertEqual(len(moved_events), 1)
            self.assertEqual(moved_events[0]["data"]["work_ids"], [wid1, wid2])
            db.close_all()

    def test_douyin_batch_move_reuses_connected_hub_session_and_closes_on_exit(self) -> None:
        """抖音批量走已连接 CDP Hub 时同批次仅建连 1 次，批次结束即释放会话。"""
        from contextlib import AsyncExitStack
        from unittest.mock import patch
        from plugins.douyin import online_actions as douyin_oa

        stats = {"init": 0, "connect": 0, "aexit": 0, "xhr": []}

        class _FakeCDPSession:
            def __init__(self, **kwargs):
                del kwargs
                stats["init"] += 1

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                del exc_type, exc, tb
                stats["aexit"] += 1

            async def connect(self):
                stats["connect"] += 1

            async def xhr_post_json(self, path, form_data=None):
                del form_data
                stats["xhr"].append(path)
                return 200, {"status_code": 0}, ""

        class _FakeHub:
            def has_connected_upstream(self, addr, user_dir):
                del addr, user_dir
                return True

        with tempfile.TemporaryDirectory() as td:
            plugin_dir = Path(td) / "douyin_plugin"
            (plugin_dir / "data").mkdir(parents=True)
            target = {"folder_id": "555", "name": "灵感参考"}

            async def _run() -> None:
                batch_state: dict = {}
                async with AsyncExitStack() as stack:
                    for aid in ("7400000000000002001", "7400000000000002002"):
                        ctx = MoveFavoriteContext(
                            plugin_id="douyin",
                            source="douyin",
                            plugin_dir=plugin_dir,
                            has_running_instance=lambda: False,
                            batch_stack=stack,
                            batch_state=batch_state,
                        )
                        res = await douyin_oa.move_favorite_work(
                            {"work_id": aid, "creator_handle": "favorites_111", "creator_external_id": "111"},
                            target,
                            {},
                            ctx,
                        )
                        self.assertTrue(res["ok"])
                        self.assertFalse(res["queued"])
                    self.assertEqual(stats["init"], 1)
                    self.assertEqual(stats["connect"], 1)
                    self.assertEqual(stats["aexit"], 0)
                self.assertEqual(stats["aexit"], 1)
                self.assertEqual(len(stats["xhr"]), 2)

            with (
                patch.object(douyin_oa, "get_active_cdp_hub", return_value=_FakeHub()),
                patch.object(douyin_oa, "_DouyinCollectsCDPSession", _FakeCDPSession),
            ):
                asyncio.run(_run())

    def test_douyin_batch_move_mid_batch_session_failure_falls_back_and_recovers(self) -> None:
        """故障注入：批内 CDP 会话中途异常时立即清理并降级入队，后续条目重建新会话恢复。"""
        from contextlib import AsyncExitStack
        from unittest.mock import patch
        from plugins.douyin import online_actions as douyin_oa

        stats = {"init": 0, "connect": 0, "aexit": 0, "calls": 0}

        class _FlakyCDPSession:
            def __init__(self, **kwargs):
                del kwargs
                stats["init"] += 1
                self.seq = stats["init"]

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                del exc_type, exc, tb
                stats["aexit"] += 1

            async def connect(self):
                stats["connect"] += 1

            async def xhr_post_json(self, path, form_data=None):
                del path, form_data
                stats["calls"] += 1
                if stats["calls"] == 1:
                    raise RuntimeError("CDP target closed")
                return 200, {"status_code": 0}, ""

        class _FakeHub:
            def has_connected_upstream(self, addr, user_dir):
                del addr, user_dir
                return True

        with tempfile.TemporaryDirectory() as td:
            plugin_dir = Path(td) / "douyin_plugin"
            (plugin_dir / "data").mkdir(parents=True)
            target = {"folder_id": "555", "name": "灵感参考"}

            async def _run() -> None:
                batch_state: dict = {}
                async with AsyncExitStack() as stack:
                    ctx1 = MoveFavoriteContext(
                        plugin_id="douyin",
                        source="douyin",
                        plugin_dir=plugin_dir,
                        has_running_instance=lambda: False,
                        batch_stack=stack,
                        batch_state=batch_state,
                    )
                    res1 = await douyin_oa.move_favorite_work(
                        {"work_id": "7400000000000003001", "creator_handle": "favorites_111", "creator_external_id": "111"},
                        target,
                        {},
                        ctx1,
                    )
                    self.assertTrue(res1["ok"])
                    self.assertTrue(res1["queued"])
                    self.assertEqual(stats["aexit"], 1)

                    ctx2 = MoveFavoriteContext(
                        plugin_id="douyin",
                        source="douyin",
                        plugin_dir=plugin_dir,
                        has_running_instance=lambda: False,
                        batch_stack=stack,
                        batch_state=batch_state,
                    )
                    res2 = await douyin_oa.move_favorite_work(
                        {"work_id": "7400000000000003002", "creator_handle": "favorites_111", "creator_external_id": "111"},
                        target,
                        {},
                        ctx2,
                    )
                    self.assertTrue(res2["ok"])
                    self.assertFalse(res2["queued"])
                    self.assertEqual(stats["init"], 2)
                    self.assertEqual(stats["connect"], 2)
                self.assertEqual(stats["aexit"], 2)

            with (
                patch.object(douyin_oa, "get_active_cdp_hub", return_value=_FakeHub()),
                patch.object(douyin_oa, "_DouyinCollectsCDPSession", _FlakyCDPSession),
            ):
                asyncio.run(_run())

            qpath = str(plugin_dir / "data" / "pending_move_favorite.json")
            queued = douyin_hooks.load_douyin_pending_moves(qpath)
            self.assertEqual([item["aweme_id"] for item in queued], ["7400000000000003001"])

    def test_douyin_route_move_429_aborts_and_releases_batch_session(self) -> None:
        """故障注入：抖音路由遇 429 提前熔断时，批内 CDP 会话必须由 AsyncExitStack 自动释放。"""
        from unittest.mock import patch
        from plugins.douyin import online_actions as douyin_oa

        stats = {"init": 0, "aexit": 0}

        class _RateLimitedCDPSession:
            def __init__(self, **kwargs):
                del kwargs
                stats["init"] += 1

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                del exc_type, exc, tb
                stats["aexit"] += 1

            async def connect(self):
                return None

            async def xhr_post_json(self, path, form_data=None):
                del path, form_data
                return 429, {"status_code": 429, "status_msg": "too many requests"}, ""

        class _FakeHub:
            def has_connected_upstream(self, addr, user_dir):
                del addr, user_dir
                return True

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            db, lib = _setup_gallery_db(tmp_path, "douyin", work_as_folder=False)
            src_dir = lib / "收藏夹" / "旧分组"
            src_dir.mkdir(parents=True)
            for aid in ("7400000000000004001", "7400000000000004002"):
                (src_dir / f"{aid}.mp4").write_bytes(b"MP4_DATA")

            db.upsert_crawled_works_batch(
                [
                    {
                        "source": "douyin",
                        "work_id": aid,
                        "creator_handle": "favorites_111",
                        "creator_external_id": "111",
                        "creator_display_name": "旧分组",
                        "folder_rel_path": "收藏夹/旧分组",
                        "library_root": str(lib),
                        "media_files": [
                            {"media_index": 0, "rel_path": f"收藏夹/旧分组/{aid}.mp4", "media_type": "video", "file_size": 8}
                        ],
                    }
                    for aid in ("7400000000000004001", "7400000000000004002")
                ]
            )

            hub = MultiSourceDatabaseHub()
            hub.register_db("douyin", db)
            rows = db._get_conn().execute("SELECT id, work_id FROM works ORDER BY work_id ASC").fetchall()
            wid1, wid2 = int(rows[0]["id"]), int(rows[1]["id"])

            class _FakeHooks:
                def get(self, name: str):
                    return getattr(douyin_hooks, name, None)

                def has(self, name: str) -> bool:
                    return hasattr(douyin_hooks, name)

            class _FakePlugin:
                id = "douyin"
                plugin_dir = str(tmp_path / "douyin_plugin")
                manifest = {"id": "douyin", "supports_move_favorite": True}

                def get_hooks(self):
                    return _FakeHooks()

                def load_config(self):
                    return {"crawler": {"known_collects": [{"id": "555", "name": "灵感参考"}]}}

            class _FakePM:
                def get_plugin(self, source: str):
                    return _FakePlugin() if source == "douyin" else None

                def has_running_instance(self, plugin_id: str) -> bool:
                    del plugin_id
                    return False

            srv = _FakeServer(hub, _FakePM())
            ctx_req = _make_ctx(
                srv,
                "POST",
                "/api/works/move-favorite",
                body={"source": "douyin", "ids": [wid1, wid2], "target_folder_id": "555", "throttle_sec": 0},
            )
            with (
                patch.object(douyin_oa, "get_active_cdp_hub", return_value=_FakeHub()),
                patch.object(douyin_oa, "_DouyinCollectsCDPSession", _RateLimitedCDPSession),
            ):
                asyncio.run(handle_move_favorite_works(ctx_req))

            status, payload = srv.responses[-1]
            self.assertEqual(status, 200)
            self.assertFalse(payload["ok"])
            self.assertTrue(payload["aborted_early"])
            self.assertEqual(payload["moved_count"], 0)
            self.assertEqual(len(payload["failed"]), 2)
            self.assertEqual(stats["init"], 1)
            self.assertEqual(stats["aexit"], 1)
            db.close_all()


if __name__ == "__main__":
    unittest.main()
