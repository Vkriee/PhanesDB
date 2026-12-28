"""抖音随视频落盘入库与存量假入库清理迁移 024 离线自动化测试。"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.db import MediaDatabase
from plugins.douyin import (
    library_index as dy_lib,
    media_pipeline as dy_pipe,
    models as dy_models,
)


def _load_migration_024():
    path = os.path.join(PROJECT_ROOT, "tools", "migrations", "024_clean_douyin_missing_media.py")
    spec = importlib.util.spec_from_file_location("mig_024_clean_douyin", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _DummySpider:
    def __init__(self) -> None:
        self.name = "DummyDouyinSpider"
        self._queued: set[str] = set()
        self._pending_works: dict = {}
        self.requests: list = []
        self.blacklisted_ids: set[str] = set()
        self.stats: dict[str, int] = {
            "tweets": 0,
            "tags": 0,
            "queued": 0,
            "downloaded": 0,
            "copied": 0,
            "skipped": 0,
            "failed": 0,
            "bytes": 0,
            "stubbed_images": 0,
        }

    def enqueue_request(self, req) -> None:
        self.requests.append(req)

    async def resolve_original_play(self, request, response) -> None:
        pass

    async def save_media(self, request, response) -> None:
        pass

    async def on_download_error(self, request, exc) -> None:
        pass


class TestDouyinOnSaveIngestion(unittest.IsolatedAsyncioTestCase):
    async def test_video_ingests_only_on_save_and_failed_never_ingests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dy_lib.Library.load(td, force=True)
            subpath = os.path.join(td, "收藏夹", "cute")
            os.makedirs(subpath, exist_ok=True)
            dy_lib.Library.register_dir(subpath, handle="favorites_101")

            w_ok = dy_models.DouyinWork(
                aweme_id="8001",
                aweme_type=0,
                media_type=4,
                post_type="video",
                title="成功视频",
                content_text="成功视频 #cos",
                tags=["cos"],
                source_url="https://www.douyin.com/video/8001",
                media_items=[
                    dy_models.DouyinMediaItem(
                        index=0,
                        media_type="video",
                        urls=["https://v26-web.douyinvod.com/ok.mp4"],
                        ext="mp4",
                        width=1080,
                        height=1920,
                        duration_ms=12000,
                    )
                ],
            )
            w_fail = dy_models.DouyinWork(
                aweme_id="8002",
                aweme_type=0,
                media_type=4,
                post_type="video",
                title="失败视频",
                content_text="失败视频",
                source_url="https://www.douyin.com/video/8002",
                media_items=[
                    dy_models.DouyinMediaItem(
                        index=0,
                        media_type="video",
                        urls=["https://v26-web.douyinvod.com/fail.mp4"],
                        ext="mp4",
                        width=1080,
                        height=1920,
                        duration_ms=9000,
                    )
                ],
            )

            spider = _DummySpider()
            events: list[tuple[str, dict]] = []
            await dy_pipe.process_works_batch(
                spider,
                [w_ok, w_fail],
                creator_handle="favorites_101",
                creator_display_name="cute",
                subpath=subpath,
                folder_rel_path="收藏夹/cute",
                library_root=td,
                emit_fn=lambda t, d: events.append((t, d)),
            )

            # 规划阶段不得提前入库
            self.assertEqual(events, [])
            self.assertEqual(len(spider.requests), 2)

            # 8001 成功落盘 -> 随视频一起发射 works_batch + file_saved
            req_ok = next(r for r in spider.requests if r.meta["work_id"] == "8001")
            mp4_bytes = b"\x00\x00\x00\x18ftypmp42" + b"0" * 64
            with open(req_ok.meta["save_path"], "wb") as f:
                f.write(mp4_bytes)
            resp_ok = SimpleNamespace(
                meta=req_ok.meta,
                saved_path=req_ok.meta["save_path"],
                bytes_written=len(mp4_bytes),
                response=SimpleNamespace(status_code=200, url=str(req_ok.request.url), headers={"content-type": "video/mp4"}),
            )
            await dy_pipe.save_media_response(spider, req_ok, resp_ok, lambda t, d: events.append((t, d)))

            # 8002 下载 403 且无回退 -> 绝不入库，且清理 pending state
            req_fail = next(r for r in spider.requests if r.meta["work_id"] == "8002")
            resp_fail = SimpleNamespace(
                meta=req_fail.meta,
                saved_path=None,
                bytes_written=0,
                response=SimpleNamespace(status_code=403, url=str(req_fail.request.url), headers={}),
            )
            await dy_pipe.save_media_response(spider, req_fail, resp_fail, lambda t, d: events.append((t, d)))

            self.assertEqual([t for t, _ in events], ["works_batch", "file_saved"])
            wb_item = events[0][1]["items"][0]
            self.assertEqual(wb_item["work_id"], "8001")
            self.assertEqual(len(wb_item["media_files"]), 1)
            self.assertEqual(wb_item["media_files"][0]["file_size"], len(mp4_bytes))
            self.assertEqual(spider._pending_works, {})

    async def test_audio_after_visual_updates_only_audio_and_all_visual_fail_cleans_orphan_audio(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dy_lib.Library.load(td, force=True)
            subpath = os.path.join(td, "收藏夹", "notes")
            os.makedirs(subpath, exist_ok=True)
            dy_lib.Library.register_dir(subpath, handle="favorites_201")

            # 作品 A：2 图 + 音频；图 0 成功 -> 音频晚于图 0 成功 -> 图 1 失败
            w_a = dy_models.DouyinWork(
                aweme_id="9001",
                aweme_type=68,
                media_type=2,
                post_type="images",
                title="多图作品A",
                media_items=[
                    dy_models.DouyinMediaItem(index=0, media_type="image", urls=["https://cdn.example/a0.webp"], ext="webp"),
                    dy_models.DouyinMediaItem(index=1, media_type="image", urls=["https://cdn.example/a1.webp"], ext="webp"),
                ],
                audio=dy_models.DouyinAudioItem(urls=["https://cdn.example/a.mp3"], title="BGM A"),
            )
            # 作品 B：1 图 + 音频；音频先成功 -> 唯一图片失败 -> 不入库且删除孤儿音频
            w_b = dy_models.DouyinWork(
                aweme_id="9002",
                aweme_type=68,
                media_type=2,
                post_type="images",
                title="全失败作品B",
                media_items=[
                    dy_models.DouyinMediaItem(index=0, media_type="image", urls=["https://cdn.example/b0.webp"], ext="webp"),
                ],
                audio=dy_models.DouyinAudioItem(urls=["https://cdn.example/b.mp3"], title="BGM B"),
            )

            spider = _DummySpider()
            events: list[tuple[str, dict]] = []
            await dy_pipe.process_works_batch(
                spider,
                [w_a, w_b],
                creator_handle="favorites_201",
                creator_display_name="notes",
                subpath=subpath,
                folder_rel_path="收藏夹/notes",
                library_root=td,
                emit_fn=lambda t, d: events.append((t, d)),
            )

            # 作品 A：图 0 先落盘
            req_a0 = next(r for r in spider.requests if r.meta["work_id"] == "9001" and not r.meta["is_audio"] and r.meta["media_index"] == 0)
            with open(req_a0.meta["save_path"], "wb") as f:
                f.write(b"RIFF\x10\x00\x00\x00WEBPVP8 ")
            await dy_pipe.save_media_response(
                spider,
                req_a0,
                SimpleNamespace(
                    meta=req_a0.meta,
                    saved_path=req_a0.meta["save_path"],
                    bytes_written=16,
                    response=SimpleNamespace(status_code=200, url=str(req_a0.request.url), headers={"content-type": "image/webp"}),
                ),
                lambda t, d: events.append((t, d)),
            )

            # 作品 A：音频后落盘 -> 仅发射 media_files=[] 回填 audio，绝不提前写入未下载的图 1
            req_aa = next(r for r in spider.requests if r.meta["work_id"] == "9001" and r.meta["is_audio"])
            with open(req_aa.meta["save_path"], "wb") as f:
                f.write(b"ID3\x04\x00\x00\x00\x00\x00\x00audio_a")
            await dy_pipe.save_media_response(
                spider,
                req_aa,
                SimpleNamespace(
                    meta=req_aa.meta,
                    saved_path=req_aa.meta["save_path"],
                    bytes_written=17,
                    response=SimpleNamespace(status_code=200, url=str(req_aa.request.url), headers={"content-type": "audio/mpeg"}),
                ),
                lambda t, d: events.append((t, d)),
            )

            # 作品 A：图 1 失败
            req_a1 = next(r for r in spider.requests if r.meta["work_id"] == "9001" and not r.meta["is_audio"] and r.meta["media_index"] == 1)
            await dy_pipe.handle_download_error(spider, req_a1, RuntimeError("timeout"))

            # 验证作品 A 两次 works_batch（首次带图 0，二次仅更新音频且 media_files=[]）
            wb_a = [d["items"][0] for t, d in events if t == "works_batch" and d["items"][0]["work_id"] == "9001"]
            self.assertEqual(len(wb_a), 2)
            self.assertEqual([m["media_index"] for m in wb_a[0]["media_files"]], [0])
            self.assertEqual(wb_a[1]["media_files"], [])
            self.assertEqual(wb_a[1]["extra_metadata"]["audio"]["rel_path"], "收藏夹/notes/9001-audio.mp3")

            # 作品 B：音频先落盘，随后唯一图 0 失败 -> 绝不入库且孤儿音频被删除
            req_ba = next(r for r in spider.requests if r.meta["work_id"] == "9002" and r.meta["is_audio"])
            with open(req_ba.meta["save_path"], "wb") as f:
                f.write(b"ID3\x04\x00\x00\x00\x00\x00\x00audio_b")
            await dy_pipe.save_media_response(
                spider,
                req_ba,
                SimpleNamespace(
                    meta=req_ba.meta,
                    saved_path=req_ba.meta["save_path"],
                    bytes_written=17,
                    response=SimpleNamespace(status_code=200, url=str(req_ba.request.url), headers={"content-type": "audio/mpeg"}),
                ),
                lambda t, d: events.append((t, d)),
            )
            orphan_mp3 = os.path.join(subpath, "9002-audio.mp3")
            self.assertTrue(os.path.isfile(orphan_mp3))

            req_b0 = next(r for r in spider.requests if r.meta["work_id"] == "9002" and not r.meta["is_audio"])
            await dy_pipe.handle_download_error(spider, req_b0, RuntimeError("403"))

            wb_b = [d["items"][0] for t, d in events if t == "works_batch" and d["items"][0]["work_id"] == "9002"]
            self.assertEqual(wb_b, [])
            self.assertFalse(os.path.exists(orphan_mp3))
            self.assertEqual(spider._pending_works, {})

    async def test_existing_on_disk_work_refreshes_metadata_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            subpath = os.path.join(td, "收藏夹", "existing")
            os.makedirs(subpath, exist_ok=True)
            existing_mp4 = os.path.join(subpath, "9100-0.mp4")
            with open(existing_mp4, "wb") as f:
                f.write(b"1234567890")
            dy_lib.Library.load(td, force=True)

            w = dy_models.DouyinWork(
                aweme_id="9100",
                aweme_type=0,
                media_type=4,
                post_type="video",
                title="已存在视频",
                media_items=[
                    dy_models.DouyinMediaItem(index=0, media_type="video", urls=["https://cdn.example/9100.mp4"], ext="mp4"),
                ],
            )
            spider = _DummySpider()
            events: list[tuple[str, dict]] = []
            res = await dy_pipe.process_works_batch(
                spider,
                [w],
                creator_handle="favorites_301",
                creator_display_name="existing",
                subpath=subpath,
                folder_rel_path="收藏夹/existing",
                library_root=td,
                emit_fn=lambda t, d: events.append((t, d)),
            )
            self.assertEqual(res["new_queued"], 0)
            self.assertEqual(spider.requests, [])
            wb = [d for t, d in events if t == "works_batch"]
            self.assertEqual(len(wb), 1)
            self.assertEqual(wb[0]["items"][0]["media_files"][0]["file_size"], 10)
            self.assertEqual(spider._pending_works, {})


class TestMigration024CleanDouyinMissingMedia(unittest.TestCase):
    def test_cleans_fake_works_partial_media_stale_audio_and_is_idempotent(self) -> None:
        mig = _load_migration_024()
        with tempfile.TemporaryDirectory() as root:
            plugin_dir = os.path.join(root, "plugins", "douyin")
            db_dir = os.path.join(plugin_dir, "data")
            lib_dir = os.path.join(root, "PhanesDBDB", "douyin")
            os.makedirs(db_dir, exist_ok=True)
            os.makedirs(os.path.join(lib_dir, "收藏夹", "cute"), exist_ok=True)
            os.makedirs(os.path.join(root, "data"), exist_ok=True)

            # 写入过期 bootstrap_snapshot.json，验证迁移后被移除
            snap_path = os.path.join(root, "data", "bootstrap_snapshot.json")
            with open(snap_path, "w", encoding="utf-8") as f:
                json.dump({"version": 1}, f)

            # 在磁盘仅写入部分真实文件
            real_vid = os.path.join(lib_dir, "收藏夹", "cute", "1001-0.mp4")
            with open(real_vid, "wb") as f:
                f.write(b"A" * 2048)
            real_img = os.path.join(lib_dir, "收藏夹", "cute", "1002-1.webp")
            with open(real_img, "wb") as f:
                f.write(b"B" * 512)
            # 0 字节损坏文件也应被视为无效
            zero_vid = os.path.join(lib_dir, "收藏夹", "cute", "1004-0.mp4")
            with open(zero_vid, "wb") as f:
                pass

            db_path = os.path.join(db_dir, "douyin.db")
            db = MediaDatabase(db_path, library_root=lib_dir)
            db.upsert_crawled_works_batch(
                [
                    # 1001：真实存在（但 DB 故意写成 file_size=0 验证顺带修正）
                    {
                        "source": "douyin",
                        "work_id": "1001",
                        "creator_handle": "favorites_1",
                        "creator_display_name": "cute",
                        "library_root": lib_dir,
                        "folder_rel_path": "收藏夹/cute",
                        "title": "有效视频",
                        "tags": [{"name": "有效标签"}],
                        "media_files": [
                            {
                                "media_index": 0,
                                "rel_path": "收藏夹/cute/1001-0.mp4",
                                "media_type": "video",
                                "width": 1080,
                                "height": 1920,
                                "duration_ms": 5000,
                                "file_size": 0,
                            }
                        ],
                    },
                    # 1002：多图作品，index=0 缺失、index=1 存在，且附带一个缺失的伴随音频
                    {
                        "source": "douyin",
                        "work_id": "1002",
                        "creator_handle": "favorites_1",
                        "creator_display_name": "cute",
                        "library_root": lib_dir,
                        "folder_rel_path": "收藏夹/cute",
                        "title": "半缺失图文",
                        "extra_metadata": {
                            "post_type": "images",
                            "audio": {"rel_path": "收藏夹/cute/1002-audio.mp3", "file_size": 999},
                        },
                        "media_files": [
                            {
                                "media_index": 0,
                                "rel_path": "收藏夹/cute/1002-0.webp",
                                "media_type": "image",
                                "width": 800,
                                "height": 1000,
                                "file_size": 0,
                            },
                            {
                                "media_index": 1,
                                "rel_path": "收藏夹/cute/1002-1.webp",
                                "media_type": "image",
                                "width": 800,
                                "height": 1200,
                                "file_size": 512,
                            },
                        ],
                    },
                    # 1003：完全假入库（磁盘无文件）
                    {
                        "source": "douyin",
                        "work_id": "1003",
                        "creator_handle": "favorites_2",
                        "creator_display_name": "cute",
                        "library_root": lib_dir,
                        "folder_rel_path": "收藏夹/cute",
                        "title": "纯假入库视频",
                        "tags": [{"name": "假标签"}],
                        "media_files": [
                            {
                                "media_index": 0,
                                "rel_path": "收藏夹/cute/1003-0.mp4",
                                "media_type": "video",
                                "width": 1080,
                                "height": 1920,
                                "file_size": 0,
                            }
                        ],
                    },
                    # 1004：磁盘为 0 字节文件 -> 视作无效并清理
                    {
                        "source": "douyin",
                        "work_id": "1004",
                        "creator_handle": "favorites_2",
                        "creator_display_name": "cute",
                        "library_root": lib_dir,
                        "folder_rel_path": "收藏夹/cute",
                        "title": "空文件假入库",
                        "media_files": [
                            {
                                "media_index": 0,
                                "rel_path": "收藏夹/cute/1004-0.mp4",
                                "media_type": "video",
                                "file_size": 0,
                            }
                        ],
                    },
                ]
            )
            # 人为将 1001 的 file_size 改为 0 以测试 size_fixes
            with db._write_lock:
                c = db._get_conn()
                c.execute("UPDATE media_files SET file_size = 0 WHERE rel_path = '收藏夹/cute/1001-0.mp4'")
                c.commit()
            db.close_all()

            res1 = mig.migrate(root)
            self.assertFalse(res1["skipped"])
            self.assertEqual(res1["removed_media_files"], 3)  # 1002-0, 1003-0, 1004-0
            self.assertEqual(res1["removed_works"], 2)  # 1003, 1004
            self.assertEqual(res1["cleared_audios"], 1)  # 1002 缺失音频
            self.assertEqual(res1["fixed_sizes"], 1)  # 1001 字节数修复
            self.assertTrue(res1["backup_dir"] and os.path.isdir(res1["backup_dir"]))
            self.assertFalse(os.path.exists(snap_path))

            # 校验数据库结果
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            try:
                works = {r["work_id"]: dict(r) for r in conn.execute("SELECT * FROM works").fetchall()}
                self.assertEqual(set(works.keys()), {"1001", "1002"})
                self.assertEqual(works["1001"]["cover_file_size"], 2048)
                self.assertEqual(works["1002"]["media_count"], 1)
                self.assertEqual(works["1002"]["cover_rel_path"], "收藏夹/cute/1002-1.webp")
                self.assertNotIn("audio", json.loads(works["1002"]["extra_metadata_json"]))

                # FTS 中已无 1003 / 1004
                fts_ids = {r["work_id_str"] for r in conn.execute("SELECT work_id_str FROM works_fts").fetchall()}
                self.assertEqual(fts_ids, {"1001", "1002"})

                # 创作者统计已重算
                creators = {r["handle"]: dict(r) for r in conn.execute("SELECT * FROM creators").fetchall()}
                self.assertEqual(creators["favorites_1"]["work_count"], 2)
                self.assertEqual(creators["favorites_1"]["media_count"], 2)
                self.assertEqual(creators["favorites_1"]["photo_count"], 1)
                self.assertEqual(creators["favorites_1"]["video_count"], 1)
                self.assertEqual(creators["favorites_1"]["total_bytes"], 2048 + 512)
                self.assertEqual(creators["favorites_2"]["work_count"], 0)
                self.assertEqual(creators["favorites_2"]["media_count"], 0)
                self.assertEqual(creators["favorites_2"]["total_bytes"], 0)
            finally:
                conn.close()

            # 二次运行严格幂等，不生成多余备份
            res2 = mig.migrate(root)
            self.assertTrue(res2["skipped"])
            self.assertIsNone(res2["backup_dir"])


if __name__ == "__main__":
    unittest.main()
