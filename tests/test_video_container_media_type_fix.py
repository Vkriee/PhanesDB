"""验证视频容器扩展名统一对应 media_type='video' 的全链路不变量与按需自愈测试。"""

from __future__ import annotations

import importlib
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TWITTER_DIR = os.path.join(ROOT, "plugins", "twitter")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if TWITTER_DIR not in sys.path:
    sys.path.insert(0, TWITTER_DIR)

from core.db import MediaDatabase
from core.media_probe import MediaProbeResult, probe_media_file
from core.plugin_manager.event_processor import _PluginEventMixin
from core.routes.media import handle_media_routes
from core.thumbs import service as thumb_service_mod
from core.thumbs.service import ThumbnailService
from graphql_models import Media
from graphql_parser import _populate_media_attachments
from media_pipeline import serialize_like_for_db


class _DummyEventProcessor(_PluginEventMixin):
    def __init__(self, db: MediaDatabase):
        self.db = db


def _seed_legacy_gif_mp4(db: MediaDatabase, lib_root: str, *, work_id: str, rel_path: str) -> tuple[int, str]:
    full_path = os.path.join(lib_root, rel_path.replace("/", os.sep))
    os.makedirs(os.path.dirname(full_path), exist_ok=True)
    with open(full_path, "wb") as f:
        f.write(b"\x00\x00\x00\x18ftypiso5\x00\x00\x02\x00iso5mp41")
    fsize = os.path.getsize(full_path)
    fmtime = int(os.stat(full_path).st_mtime)
    folder_rel = os.path.dirname(rel_path).replace("\\", "/")

    conn = db._get_conn()
    conn.execute(
        """
        INSERT INTO creators (source, external_id, handle, display_name, work_count, folder_rel_path)
        VALUES ('twitter', 'u1', 'artist', 'Artist', 1, ?)
        """,
        (folder_rel,),
    )
    cid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    conn.execute(
        """
        INSERT INTO works (
            source, work_id, creator_id, title, media_count, has_video,
            cover_rel_path, cover_type, cover_width, cover_height, cover_duration_ms, cover_file_size
        ) VALUES ('twitter', ?, ?, 'gif mp4', 1, 0, ?, 'gif', 1280, 720, 0, ?)
        """,
        (work_id, cid, rel_path, fsize),
    )
    wid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    conn.execute(
        """
        INSERT INTO media_files (
            work_id, media_index, rel_path, media_type, width, height, duration_ms, bitrate, file_size, file_mtime
        ) VALUES (?, 0, ?, 'gif', 1280, 720, 0, 0, ?, ?)
        """,
        (wid, rel_path, fsize, fmtime),
    )
    conn.commit()
    return wid, full_path


class TestVideoContainerMediaTypeInvariant(unittest.TestCase):
    def test_twitter_animated_gif_parses_and_serializes_as_video(self) -> None:
        like = Media()
        like.entryId = "2132644572241289625"
        like.author_handle = "artist"
        like.author_name = "Artist"
        medias = [
            {
                "type": "animated_gif",
                "url": "https://t.co/abc",
                "original_info": {"width": 1280, "height": 720},
                "video_info": {
                    "variants": [
                        {
                            "content_type": "video/mp4",
                            "bitrate": 0,
                            "url": "https://video.twimg.com/tweet_video/abc.mp4",
                        }
                    ]
                },
            }
        ]
        _populate_media_attachments(like, medias)
        self.assertEqual(len(like.videos), 1)
        self.assertEqual(like.video_metas[0]["media_type"], "video")

        rec = serialize_like_for_db(
            like,
            xid="artist",
            username="Artist",
            subpath=os.path.join("lib", "artist"),
            library_path="lib",
        )
        self.assertEqual(rec["media_files"][0]["media_type"], "video")

        # 即使上游误传 video_metas.media_type="gif"，序列化为 .mp4 时仍强制为 "video"
        like.video_metas[0]["media_type"] = "gif"
        rec_forced = serialize_like_for_db(
            like,
            xid="artist",
            username="Artist",
            subpath=os.path.join("lib", "artist"),
            library_path="lib",
        )
        self.assertEqual(rec_forced["media_files"][0]["media_type"], "video")

    def test_probe_media_file_overrides_gif_hint_for_mp4(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mp4_path = os.path.join(td, "clip.mp4")
            with open(mp4_path, "wb") as f:
                f.write(b"\x00" * 1024)
            with patch("core.media_probe._probe_mp4_file", return_value=(1280, 720, 1100)):
                pr = probe_media_file(mp4_path, media_type="gif")
            self.assertEqual(pr.media_type, "video")
            self.assertEqual((pr.width, pr.height, pr.duration_ms), (1280, 720, 1100))
            self.assertGreater(pr.bitrate, 0)

            gif_path = os.path.join(td, "anim.gif")
            Image.new("RGB", (8, 6), color=(1, 2, 3)).save(gif_path, format="GIF")
            gpr = probe_media_file(gif_path, media_type="gif")
            self.assertEqual(gpr.media_type, "gif")
            self.assertEqual((gpr.width, gpr.height), (8, 6))

    def test_ingest_helpers_normalizes_gif_mp4_to_video_and_sets_has_video(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "twitter.db")
            lib_root = os.path.join(td, "lib")
            artist_dir = os.path.join(lib_root, "artist")
            os.makedirs(artist_dir, exist_ok=True)
            mp4_path = os.path.join(artist_dir, "1001-0.mp4")
            with open(mp4_path, "wb") as f:
                f.write(b"\x00" * 256)
            gif_path = os.path.join(artist_dir, "1002-0.gif")
            Image.new("RGB", (10, 12), color=(4, 5, 6)).save(gif_path, format="GIF")

            db = MediaDatabase(db_path, library_root=lib_root)
            try:
                batch = [
                    {
                        "source": "twitter",
                        "work_id": "1001",
                        "creator_handle": "artist",
                        "creator_display_name": "Artist",
                        "library_root": lib_root,
                        "folder_rel_path": "artist",
                        "media_files": [
                            {
                                "media_index": 0,
                                "rel_path": "artist/1001-0.mp4",
                                "media_type": "gif",
                                "width": 1280,
                                "height": 720,
                                "duration_ms": 0,
                            }
                        ],
                    },
                    {
                        "source": "twitter",
                        "work_id": "1002",
                        "creator_handle": "artist",
                        "creator_display_name": "Artist",
                        "library_root": lib_root,
                        "folder_rel_path": "artist",
                        "media_files": [
                            {
                                "media_index": 0,
                                "rel_path": "artist/1002-0.gif",
                                "media_type": "gif",
                                "width": 10,
                                "height": 12,
                                "duration_ms": 0,
                            }
                        ],
                    },
                ]
                db.upsert_crawled_works_batch(batch)
                # 再次以 media_type="gif" 复写同一 .mp4 作品，确保不会被回退覆盖
                db.upsert_crawled_works_batch([batch[0]])

                conn = db._get_conn()
                w1 = conn.execute(
                    "SELECT id, cover_type, has_video FROM works WHERE source='twitter' AND work_id='1001'"
                ).fetchone()
                m1 = conn.execute("SELECT media_type FROM media_files WHERE work_id=?", (int(w1["id"]),)).fetchone()
                self.assertEqual(m1["media_type"], "video")
                self.assertEqual(w1["cover_type"], "video")
                self.assertEqual(w1["has_video"], 1)

                w2 = conn.execute(
                    "SELECT id, cover_type, has_video FROM works WHERE source='twitter' AND work_id='1002'"
                ).fetchone()
                m2 = conn.execute("SELECT media_type FROM media_files WHERE work_id=?", (int(w2["id"]),)).fetchone()
                self.assertEqual(m2["media_type"], "gif")
                self.assertEqual(w2["cover_type"], "gif")
                self.assertEqual(w2["has_video"], 0)
            finally:
                db.close_all()

    def test_queries_detail_self_heals_legacy_gif_mp4_row(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "twitter.db")
            lib_root = os.path.join(td, "lib")
            db = MediaDatabase(db_path, library_root=lib_root)
            try:
                wid, _ = _seed_legacy_gif_mp4(db, lib_root, work_id="1", rel_path="a/1-0.mp4")
                conn = db._get_conn()

                with patch("core.media_probe._probe_mp4_file", return_value=(1280, 720, 1100)):
                    info = db.resolve_media_path_by_work(wid, 0)
                self.assertIsNotNone(info)
                assert info is not None
                self.assertEqual(info["media_type"], "video")

                # 命中 LRU 缓存的二次调用也必须返回 video
                cached_info = db.resolve_media_path_by_work(wid, 0)
                self.assertIsNotNone(cached_info)
                assert cached_info is not None
                self.assertEqual(cached_info["media_type"], "video")

                m_row = conn.execute("SELECT media_type, duration_ms FROM media_files WHERE work_id=?", (wid,)).fetchone()
                w_row = conn.execute("SELECT cover_type, has_video FROM works WHERE id=?", (wid,)).fetchone()
                self.assertEqual(m_row["media_type"], "video")
                self.assertEqual(m_row["duration_ms"], 1100)
                self.assertEqual(w_row["cover_type"], "video")
                self.assertEqual(w_row["has_video"], 1)

                # 回退为脏状态并模拟缓存已存旧项，验证 get_work_detail 也能自愈并刷新返回值与缓存
                conn.execute("UPDATE media_files SET media_type='gif', duration_ms=0 WHERE work_id=?", (wid,))
                conn.execute("UPDATE works SET cover_type='gif', has_video=0 WHERE id=?", (wid,))
                conn.commit()
                with db._media_cache_lock:
                    db._media_path_cache[(wid, 0)]["media_type"] = "gif"

                with patch("core.media_probe._probe_mp4_file", return_value=(1280, 720, 1500)):
                    detail = db.get_work_detail(wid)
                self.assertIsNotNone(detail)
                assert detail is not None
                self.assertEqual(detail["media_files"][0]["media_type"], "video")
                self.assertEqual(detail["media_files"][0]["duration_ms"], 1500)
                self.assertEqual(detail["cover_type"], "video")
                self.assertEqual(detail["has_video"], 1)

                m_row2 = conn.execute("SELECT media_type, duration_ms FROM media_files WHERE work_id=?", (wid,)).fetchone()
                w_row2 = conn.execute("SELECT cover_type, has_video FROM works WHERE id=?", (wid,)).fetchone()
                self.assertEqual(m_row2["media_type"], "video")
                self.assertEqual(m_row2["duration_ms"], 1500)
                self.assertEqual(w_row2["cover_type"], "video")
                self.assertEqual(w_row2["has_video"], 1)
                with db._media_cache_lock:
                    self.assertNotIn((wid, 0), db._media_path_cache)
            finally:
                db.close_all()

    def test_queries_detail_self_heal_preserves_valid_dims_and_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "twitter.db")
            lib_root = os.path.join(td, "lib")
            db = MediaDatabase(db_path, library_root=lib_root)
            try:
                wid, _ = _seed_legacy_gif_mp4(db, lib_root, work_id="3", rel_path="a/3-0.mp4")
                conn = db._get_conn()
                conn.execute(
                    "UPDATE media_files SET width=720, height=1280, duration_ms=4200, bitrate=987654 WHERE work_id=?",
                    (wid,),
                )
                conn.execute(
                    "UPDATE works SET cover_width=720, cover_height=1280, cover_duration_ms=4200 WHERE id=?",
                    (wid,),
                )
                conn.commit()
                fallback = MediaProbeResult(media_type="video", width=1280, height=720, duration_ms=0, bitrate=0)

                with patch("core.db.queries_detail.probe_media_file", return_value=fallback):
                    info = db.resolve_media_path_by_work(wid, 0)
                self.assertIsNotNone(info)
                assert info is not None
                self.assertEqual(info["media_type"], "video")
                self.assertEqual((info["width"], info["height"]), (720, 1280))

                cached_info = db.resolve_media_path_by_work(wid, 0)
                self.assertIsNotNone(cached_info)
                assert cached_info is not None
                self.assertEqual((cached_info["media_type"], cached_info["width"], cached_info["height"]), ("video", 720, 1280))

                m_row = conn.execute(
                    "SELECT media_type, width, height, duration_ms, bitrate FROM media_files WHERE work_id=?",
                    (wid,),
                ).fetchone()
                w_row = conn.execute(
                    "SELECT cover_type, has_video, cover_width, cover_height, cover_duration_ms FROM works WHERE id=?",
                    (wid,),
                ).fetchone()
                self.assertEqual(
                    (m_row["media_type"], m_row["width"], m_row["height"], m_row["duration_ms"], m_row["bitrate"]),
                    ("video", 720, 1280, 4200, 987654),
                )
                self.assertEqual(
                    (w_row["cover_type"], w_row["has_video"], w_row["cover_width"], w_row["cover_height"], w_row["cover_duration_ms"]),
                    ("video", 1, 720, 1280, 4200),
                )

                # 回退 media_type='gif' 并验证 get_work_detail 同样保留有效宽高/时长/码率
                conn.execute("UPDATE media_files SET media_type='gif' WHERE work_id=?", (wid,))
                conn.execute("UPDATE works SET cover_type='gif', has_video=0 WHERE id=?", (wid,))
                conn.commit()
                with db._media_cache_lock:
                    db._media_path_cache[(wid, 0)]["media_type"] = "gif"

                with patch("core.db.queries_detail.probe_media_file", return_value=fallback):
                    detail = db.get_work_detail(wid)
                self.assertIsNotNone(detail)
                assert detail is not None
                mf = detail["media_files"][0]
                self.assertEqual(
                    (mf["media_type"], mf["width"], mf["height"], mf["duration_ms"], mf["bitrate"]),
                    ("video", 720, 1280, 4200, 987654),
                )
                self.assertEqual(
                    (detail["cover_type"], detail["has_video"], detail["cover_width"], detail["cover_height"], detail["cover_duration_ms"]),
                    ("video", 1, 720, 1280, 4200),
                )
                m_row2 = conn.execute(
                    "SELECT media_type, width, height, duration_ms, bitrate FROM media_files WHERE work_id=?",
                    (wid,),
                ).fetchone()
                self.assertEqual(
                    (m_row2["media_type"], m_row2["width"], m_row2["height"], m_row2["duration_ms"], m_row2["bitrate"]),
                    ("video", 720, 1280, 4200, 987654),
                )
            finally:
                db.close_all()

    def test_queries_detail_self_heal_refreshes_creator_photo_and_video_counts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "twitter.db")
            lib_root = os.path.join(td, "lib")
            db = MediaDatabase(db_path, library_root=lib_root)
            try:
                wid, _ = _seed_legacy_gif_mp4(db, lib_root, work_id="4", rel_path="a/4-0.mp4")
                conn = db._get_conn()
                cid = int(conn.execute("SELECT creator_id FROM works WHERE id=?", (wid,)).fetchone()[0])
                conn.execute(
                    "UPDATE creators SET media_count=1, photo_count=1, video_count=0 WHERE id=?",
                    (cid,),
                )
                conn.commit()

                with patch("core.media_probe._probe_mp4_file", return_value=(1280, 720, 1100)):
                    info = db.resolve_media_path_by_work(wid, 0)
                self.assertIsNotNone(info)
                assert info is not None
                self.assertEqual(info["media_type"], "video")
                c_row = conn.execute(
                    "SELECT media_count, photo_count, video_count FROM creators WHERE id=?",
                    (cid,),
                ).fetchone()
                self.assertEqual((c_row["media_count"], c_row["photo_count"], c_row["video_count"]), (1, 0, 1))

                # 回退为脏状态并验证 get_work_detail 也能重算 creators 统计
                conn.execute("UPDATE media_files SET media_type='gif', duration_ms=0 WHERE work_id=?", (wid,))
                conn.execute("UPDATE works SET cover_type='gif', has_video=0 WHERE id=?", (wid,))
                conn.execute(
                    "UPDATE creators SET media_count=1, photo_count=1, video_count=0 WHERE id=?",
                    (cid,),
                )
                conn.commit()
                with db._media_cache_lock:
                    db._media_path_cache.pop((wid, 0), None)

                with patch("core.media_probe._probe_mp4_file", return_value=(1280, 720, 1500)):
                    detail = db.get_work_detail(wid)
                self.assertIsNotNone(detail)
                assert detail is not None
                self.assertEqual(detail["media_files"][0]["media_type"], "video")
                c_row2 = conn.execute(
                    "SELECT media_count, photo_count, video_count FROM creators WHERE id=?",
                    (cid,),
                ).fetchone()
                self.assertEqual((c_row2["media_count"], c_row2["photo_count"], c_row2["video_count"]), (1, 0, 1))
            finally:
                db.close_all()

    def test_event_processor_file_saved_upgrades_gif_mp4_and_prewarm_type(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "twitter.db")
            lib_root = os.path.join(td, "lib")
            db = MediaDatabase(db_path, library_root=lib_root)
            try:
                wid, _ = _seed_legacy_gif_mp4(db, lib_root, work_id="2", rel_path="a/2-0.mp4")
                proc = _DummyEventProcessor(db)
                meta_out: dict = {}
                with patch("core.media_probe._probe_mp4_file", return_value=(1280, 720, 1200)):
                    updated = proc._update_saved_file_probe(
                        {
                            "source": "twitter",
                            "library_root": lib_root,
                            "rel_path": "a/2-0.mp4",
                            "creator_handle": "artist",
                        },
                        meta_out=meta_out,
                    )
                self.assertTrue(updated)
                self.assertEqual(meta_out["prewarm_jobs"][0]["media_type"], "video")
                conn = db._get_conn()
                m_row = conn.execute("SELECT media_type, duration_ms FROM media_files WHERE work_id=?", (wid,)).fetchone()
                w_row = conn.execute("SELECT cover_type, has_video FROM works WHERE id=?", (wid,)).fetchone()
                self.assertEqual(m_row["media_type"], "video")
                self.assertEqual(m_row["duration_ms"], 1200)
                self.assertEqual(w_row["cover_type"], "video")
                self.assertEqual(w_row["has_video"], 1)
            finally:
                db.close_all()


class _FakeThumbCtx:
    def __init__(self, srv: object, path: str = "/api/thumb/1/0") -> None:
        self.server = srv
        self.path = path
        self.method = "GET"
        self.status: int | None = None
        self.content_type: str | None = None
        self.headers: dict[str, str] = {}
        self.body: object = b""
        self.stream_file_called = False

    def is_disconnected(self) -> bool:
        return False

    def q_int(self, key: str, default: int) -> int:
        return default

    def q_str(self, key: str, default: str = "") -> str:
        return default

    async def send_response(
        self,
        status: int,
        body: bytes,
        content_type: str = "application/octet-stream",
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        self.status = status
        self.content_type = content_type
        self.body = body
        self.headers = dict(extra_headers or {})

    async def send_json(self, obj: object, status: int = 200) -> None:
        self.status = status
        self.content_type = "application/json"
        self.body = obj

    async def stream_file(self, *args: object, **kwargs: object) -> None:
        self.stream_file_called = True


class TestThumbServiceAndRouteVideoDefense(unittest.IsolatedAsyncioTestCase):
    async def test_service_routes_gif_typed_mp4_to_video_encoder_not_pillow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sample_mp4 = os.path.join(td, "sample.mp4")
            with open(sample_mp4, "wb") as f:
                f.write(b"\x00\x00\x00\x18ftypiso5\x00\x00\x02\x00iso5mp41")

            svc = ThumbnailService(
                os.path.join(td, "thumbs"),
                os.path.join(td, "avatars"),
                cache_db_path=os.path.join(td, "thumbs_cache.db"),
                max_workers=2,
            )
            try:
                fake_webp = b"RIFF\x00\x00\x00\x00WEBP"
                with (
                    patch.object(
                        thumb_service_mod,
                        "_encode_video_thumb_with_status_async",
                        new=AsyncMock(return_value=(fake_webp, False)),
                    ) as mock_video_enc,
                    patch.object(
                        thumb_service_mod,
                        "_encode_image_thumb_bytes_sync",
                        side_effect=AssertionError("should not invoke Pillow for .mp4"),
                    ) as mock_img_enc,
                ):
                    data, is_fallback = await svc.ensure_thumbnail_result(
                        sample_mp4,
                        media_type="gif",
                        target_height=420,
                        width=1280,
                        height=720,
                    )
                mock_video_enc.assert_awaited_once()
                mock_img_enc.assert_not_called()
                self.assertEqual(data, fake_webp)
                self.assertFalse(is_fallback)
            finally:
                svc.close()

    async def test_thumb_route_never_streams_raw_mp4_when_media_type_is_gif_and_encoder_raises(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sample_mp4 = os.path.join(td, "sample.mp4")
            with open(sample_mp4, "wb") as f:
                f.write(b"\x00\x00\x00\x18ftypiso5\x00\x00\x02\x00iso5mp41")

            svc = ThumbnailService(
                os.path.join(td, "thumbs"),
                os.path.join(td, "avatars"),
                cache_db_path=os.path.join(td, "thumbs_cache.db"),
                max_workers=2,
            )
            try:
                class _FakeDb:
                    def get_allowed_ratings(self):
                        return None

                    def resolve_media_path_by_work(self, wid, midx, source=None):
                        return {
                            "full_path": sample_mp4,
                            "media_type": "gif",
                            "width": 1280,
                            "height": 720,
                            "file_size": 1024,
                            "file_mtime": 1,
                        }

                srv = types.SimpleNamespace(db=_FakeDb(), thumbs=svc)
                ctx = _FakeThumbCtx(srv)
                with patch.object(
                    svc,
                    "ensure_thumbnail_result",
                    new=AsyncMock(side_effect=RuntimeError("encoder failed")),
                ):
                    handled = await handle_media_routes(ctx)

                self.assertTrue(handled)
                self.assertFalse(ctx.stream_file_called)
                self.assertEqual(ctx.status, 200)
                self.assertEqual(ctx.content_type, "image/webp")
                self.assertEqual(ctx.headers.get("Cache-Control"), "no-store, max-age=0")
                self.assertEqual(ctx.headers.get("X-Phanes-Thumb-Fallback"), "1")
                self.assertIsInstance(ctx.body, bytes)
                self.assertTrue(bytes(ctx.body).startswith(b"RIFF"))
            finally:
                svc.close()

    async def test_thumb_route_trashed_folder_video_exception_returns_fallback_poster(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing_mp4 = os.path.join(td, "missing.mp4")
            trashed_mp4 = os.path.join(td, "trashed", "sample.mp4")
            os.makedirs(os.path.dirname(trashed_mp4), exist_ok=True)
            with open(trashed_mp4, "wb") as f:
                f.write(b"\x00\x00\x00\x18ftypiso5\x00\x00\x02\x00iso5mp41")

            svc = ThumbnailService(
                os.path.join(td, "thumbs"),
                os.path.join(td, "avatars"),
                cache_db_path=os.path.join(td, "thumbs_cache.db"),
                max_workers=2,
            )
            try:
                class _FakeDb:
                    def get_allowed_ratings(self):
                        return None

                    def resolve_media_path_by_work(self, wid, midx, source=None):
                        return {
                            "full_path": missing_mp4,
                            "media_type": "gif",
                            "width": 1280,
                            "height": 720,
                            "file_size": 1024,
                            "file_mtime": 1,
                        }

                    def resolve_trashed_folder_media_path(self, wid, midx, source=None):
                        return {
                            "full_path": trashed_mp4,
                            "media_type": "gif",
                            "width": 1280,
                            "height": 720,
                            "file_size": 1024,
                            "file_mtime": 1,
                        }

                srv = types.SimpleNamespace(db=_FakeDb(), thumbs=svc)
                ctx = _FakeThumbCtx(srv)
                with patch.object(
                    svc,
                    "ensure_thumbnail_result",
                    new=AsyncMock(side_effect=[FileNotFoundError(missing_mp4), RuntimeError("trashed encode failed")]),
                ):
                    handled = await handle_media_routes(ctx)

                self.assertTrue(handled)
                self.assertFalse(ctx.stream_file_called)
                self.assertEqual(ctx.status, 200)
                self.assertEqual(ctx.content_type, "image/webp")
                self.assertEqual(ctx.headers.get("Cache-Control"), "no-store, max-age=0")
                self.assertEqual(ctx.headers.get("X-Phanes-Thumb-Fallback"), "1")
                self.assertIsInstance(ctx.body, bytes)
                self.assertTrue(bytes(ctx.body).startswith(b"RIFF"))
            finally:
                svc.close()


class TestMigration041FixVideoContainerMediaType(unittest.TestCase):
    def test_migration_041_repairs_gif_mp4_creates_backup_and_is_idempotent(self) -> None:
        mig = importlib.import_module("tools.migrations.041_fix_video_container_media_type")
        with tempfile.TemporaryDirectory() as td:
            twitter_db_path = os.path.join(td, "plugins", "twitter", "data", "twitter.db")
            hunter_db_path = os.path.join(td, "plugins", "hunter", "data", "hunter_sessions.db")
            os.makedirs(os.path.dirname(twitter_db_path), exist_ok=True)
            os.makedirs(os.path.dirname(hunter_db_path), exist_ok=True)

            # 写入 hunter_sessions.db（即使存在同名表与脏数据也必须被排除）
            hdb = MediaDatabase(hunter_db_path, library_root=os.path.join(td, "lib"))
            try:
                _seed_legacy_gif_mp4(hdb, os.path.join(td, "lib"), work_id="h1", rel_path="h/h1-0.mp4")
            finally:
                hdb.close_all()

            lib_root = os.path.join(td, "lib")
            db = MediaDatabase(twitter_db_path, library_root=lib_root)
            try:
                conn = db._get_conn()
                orig_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
                conn.execute(
                    """
                    INSERT INTO creators (source, external_id, handle, display_name, work_count, media_count, photo_count, video_count, folder_rel_path)
                    VALUES ('twitter', 'u1', 'artist', 'Artist', 4, 5, 5, 0, '逆流茶会(niliuchahui)')
                    """
                )
                cid1 = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
                conn.execute(
                    """
                    INSERT INTO creators (source, external_id, handle, display_name, work_count, media_count, photo_count, video_count, folder_rel_path)
                    VALUES ('twitter', 'u2', 'onlytrashed', 'OnlyTrashed', 1, 1, 1, 0, 'onlytrashed')
                    """
                )
                cid2 = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

                # 作品 A：animated_gif 落盘 .mp4 但记为 gif
                conn.execute(
                    """
                    INSERT INTO works (
                        source, work_id, creator_id, title, media_count, has_video,
                        cover_rel_path, cover_type, cover_width, cover_height, cover_duration_ms, cover_file_size, trashed_at
                    ) VALUES ('twitter', 'A', ?, 'work A', 1, 0, '逆流茶会(niliuchahui)/2132644572241289625-0.mp4', 'gif', 1280, 720, 0, 100, 0)
                    """,
                    (cid1,),
                )
                wid_a = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
                conn.execute(
                    """
                    INSERT INTO media_files (work_id, media_index, rel_path, media_type, width, height, duration_ms, file_size, file_mtime)
                    VALUES (?, 0, '逆流茶会(niliuchahui)/2132644572241289625-0.mp4', 'gif', 1280, 720, 0, 100, 1)
                    """,
                    (wid_a,),
                )

                # 作品 B：真 .gif 文件（必须保持 gif 与 has_video=0）
                conn.execute(
                    """
                    INSERT INTO works (
                        source, work_id, creator_id, title, media_count, has_video,
                        cover_rel_path, cover_type, cover_width, cover_height, cover_duration_ms, cover_file_size, trashed_at
                    ) VALUES ('twitter', 'B', ?, 'work B', 1, 0, '逆流茶会(niliuchahui)/real-0.gif', 'gif', 320, 240, 0, 200, 0)
                    """,
                    (cid1,),
                )
                wid_b = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
                conn.execute(
                    """
                    INSERT INTO media_files (work_id, media_index, rel_path, media_type, width, height, duration_ms, file_size, file_mtime)
                    VALUES (?, 0, '逆流茶会(niliuchahui)/real-0.gif', 'gif', 320, 240, 0, 200, 1)
                    """,
                    (wid_b,),
                )

                # 作品 C：多图+视频混合（0: .jpg image, 1: .MP4 gif 大写扩展名）
                conn.execute(
                    """
                    INSERT INTO works (
                        source, work_id, creator_id, title, media_count, has_video,
                        cover_rel_path, cover_type, cover_width, cover_height, cover_duration_ms, cover_file_size, trashed_at
                    ) VALUES ('twitter', 'C', ?, 'work C', 2, 0, '逆流茶会(niliuchahui)/mix-0.jpg', 'image', 1000, 1000, 0, 300, 0)
                    """,
                    (cid1,),
                )
                wid_c = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
                conn.execute(
                    """
                    INSERT INTO media_files (work_id, media_index, rel_path, media_type, width, height, duration_ms, file_size, file_mtime)
                    VALUES (?, 0, '逆流茶会(niliuchahui)/mix-0.jpg', 'image', 1000, 1000, 0, 300, 1)
                    """,
                    (wid_c,),
                )
                conn.execute(
                    """
                    INSERT INTO media_files (work_id, media_index, rel_path, media_type, width, height, duration_ms, file_size, file_mtime)
                    VALUES (?, 1, '逆流茶会(niliuchahui)/mix-1.MP4', 'gif', 1280, 720, 2500, 400, 1)
                    """,
                    (wid_c,),
                )

                # 作品 D：已软删（trashed_at > 0）的 .mp4 gif 行
                conn.execute(
                    """
                    INSERT INTO works (
                        source, work_id, creator_id, title, media_count, has_video,
                        cover_rel_path, cover_type, cover_width, cover_height, cover_duration_ms, cover_file_size, trashed_at
                    ) VALUES ('twitter', 'D', ?, 'work D', 1, 0, '逆流茶会(niliuchahui)/trashed-0.mp4', 'gif', 1280, 720, 0, 500, 1700000000)
                    """,
                    (cid1,),
                )
                wid_d = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
                conn.execute(
                    """
                    INSERT INTO media_files (work_id, media_index, rel_path, media_type, width, height, duration_ms, file_size, file_mtime)
                    VALUES (?, 0, '逆流茶会(niliuchahui)/trashed-0.mp4', 'gif', 1280, 720, 0, 500, 1)
                    """,
                    (wid_d,),
                )

                # 创作者 u2：仅有一条已软删作品，验证统计重算为 0（而非 NULL）
                conn.execute(
                    """
                    INSERT INTO works (
                        source, work_id, creator_id, title, media_count, has_video,
                        cover_rel_path, cover_type, cover_width, cover_height, cover_duration_ms, cover_file_size, trashed_at
                    ) VALUES ('twitter', 'E', ?, 'work E', 1, 0, 'onlytrashed/e-0.mp4', 'gif', 640, 480, 0, 600, 1700000000)
                    """,
                    (cid2,),
                )
                wid_e = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
                conn.execute(
                    """
                    INSERT INTO media_files (work_id, media_index, rel_path, media_type, width, height, duration_ms, file_size, file_mtime)
                    VALUES (?, 0, 'onlytrashed/e-0.mp4', 'gif', 640, 480, 0, 600, 1)
                    """,
                    (wid_e,),
                )
                conn.commit()
            finally:
                db.close_all()

            res1 = mig.migrate(td)
            self.assertFalse(res1["skipped"])
            self.assertEqual(res1["errors"], [])
            backup_dir = res1["backup_dir"]
            self.assertIsNotNone(backup_dir)
            assert backup_dir is not None
            self.assertTrue(os.path.isdir(backup_dir))
            self.assertTrue(
                os.path.isfile(os.path.join(backup_dir, "files", "plugins", "twitter", "data", "twitter.db"))
            )
            self.assertFalse(
                os.path.exists(os.path.join(backup_dir, "files", "plugins", "hunter", "data", "hunter_sessions.db"))
            )

            # 校验 hunter_sessions.db 未被触碰
            hconn = sqlite3.connect(hunter_db_path)
            try:
                self.assertEqual(hconn.execute("SELECT media_type FROM media_files").fetchone()[0], "gif")
            finally:
                hconn.close()

            conn = sqlite3.connect(twitter_db_path)
            conn.row_factory = sqlite3.Row
            try:
                new_ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
                self.assertEqual(new_ver, orig_ver)

                wa = conn.execute("SELECT cover_type, has_video FROM works WHERE id=?", (wid_a,)).fetchone()
                ma = conn.execute("SELECT media_type FROM media_files WHERE work_id=?", (wid_a,)).fetchone()
                self.assertEqual(ma["media_type"], "video")
                self.assertEqual(wa["cover_type"], "video")
                self.assertEqual(wa["has_video"], 1)

                wb = conn.execute("SELECT cover_type, has_video FROM works WHERE id=?", (wid_b,)).fetchone()
                mb = conn.execute("SELECT media_type FROM media_files WHERE work_id=?", (wid_b,)).fetchone()
                self.assertEqual(mb["media_type"], "gif")
                self.assertEqual(wb["cover_type"], "gif")
                self.assertEqual(wb["has_video"], 0)

                wc = conn.execute(
                    "SELECT cover_type, has_video, cover_duration_ms FROM works WHERE id=?", (wid_c,)
                ).fetchone()
                mc_rows = conn.execute(
                    "SELECT media_index, media_type FROM media_files WHERE work_id=? ORDER BY media_index ASC",
                    (wid_c,),
                ).fetchall()
                self.assertEqual([r["media_type"] for r in mc_rows], ["image", "video"])
                self.assertEqual(wc["cover_type"], "image")
                self.assertEqual(wc["has_video"], 1)
                self.assertEqual(wc["cover_duration_ms"], 2500)

                wd = conn.execute("SELECT cover_type, has_video FROM works WHERE id=?", (wid_d,)).fetchone()
                md = conn.execute("SELECT media_type FROM media_files WHERE work_id=?", (wid_d,)).fetchone()
                self.assertEqual(md["media_type"], "video")
                self.assertEqual(wd["cover_type"], "video")
                self.assertEqual(wd["has_video"], 1)

                c1 = conn.execute("SELECT photo_count, video_count FROM creators WHERE id=?", (cid1,)).fetchone()
                self.assertEqual((c1["photo_count"], c1["video_count"]), (2, 2))

                c2 = conn.execute("SELECT photo_count, video_count FROM creators WHERE id=?", (cid2,)).fetchone()
                self.assertEqual((c2["photo_count"], c2["video_count"]), (0, 0))
            finally:
                conn.close()

            # 二次执行必须完全幂等且不重复创建备份
            res2 = mig.migrate(td)
            self.assertTrue(res2["skipped"])
            self.assertIsNone(res2["backup_dir"])
            self.assertEqual(res2["errors"], [])
            self.assertEqual(res2["databases"], [])

    def test_migration_041_fault_injection_corrupt_db_continues_other_dbs(self) -> None:
        mig = importlib.import_module("tools.migrations.041_fix_video_container_media_type")
        with tempfile.TemporaryDirectory() as td:
            corrupt_db_path = os.path.join(td, "plugins", "aaa_corrupt", "data", "corrupt.db")
            os.makedirs(os.path.dirname(corrupt_db_path), exist_ok=True)
            with open(corrupt_db_path, "wb") as f:
                f.write(b"NOT A VALID SQLITE DATABASE HEADER")

            twitter_db_path = os.path.join(td, "plugins", "twitter", "data", "twitter.db")
            lib_root = os.path.join(td, "lib")
            db = MediaDatabase(twitter_db_path, library_root=lib_root)
            try:
                wid, _ = _seed_legacy_gif_mp4(db, lib_root, work_id="t1", rel_path="a/t1-0.mp4")
            finally:
                db.close_all()

            res = mig.migrate(td)
            self.assertFalse(res["skipped"])
            self.assertEqual(len(res["errors"]), 1)
            self.assertEqual(res["errors"][0]["db"], "corrupt.db")
            self.assertEqual(res["errors"][0]["stage"], "prescan")
            self.assertIsNotNone(res["backup_dir"])

            conn = sqlite3.connect(twitter_db_path)
            conn.row_factory = sqlite3.Row
            try:
                m_row = conn.execute("SELECT media_type FROM media_files WHERE work_id=?", (wid,)).fetchone()
                w_row = conn.execute("SELECT cover_type, has_video FROM works WHERE id=?", (wid,)).fetchone()
                self.assertEqual(m_row["media_type"], "video")
                self.assertEqual(w_row["cover_type"], "video")
                self.assertEqual(w_row["has_video"], 1)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
