"""
@role: test/thumb-priority-cancel 缩略图优先级门控、断连感知、异步可中断视频编码与线程池隔离故障注入测试
"""

from __future__ import annotations

import asyncio
import glob
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from PIL import Image

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core import media_probe as media_probe_mod
from core.routes.context import RequestContext
from core.routes.media import handle_media_routes
from core.thumbs import encoders as encoders_mod
from core.thumbs import service as service_mod
from core.thumbs.service import ThumbnailService, _LifoConcurrencyGate, _PriorityLifoGate


class TestThumbPriorityAndCancel(unittest.TestCase):
    def test_priority_lifo_gate_order_and_pruning(self):
        async def _run():
            gate = _PriorityLifoGate(1)
            self.assertIs(_LifoConcurrencyGate, _PriorityLifoGate)
            order: list[str] = []
            hold = asyncio.Event()
            aborted = False

            async def worker(
                name: str,
                *,
                priority: int = 0,
                abort_fn=None,
                wait_hold: bool = False,
            ):
                async with gate.slot(abort_check=abort_fn, priority=priority):
                    order.append(name)
                    if wait_hold:
                        await hold.wait()

            t_hold = asyncio.create_task(worker("holder", priority=0, wait_hold=True))
            await asyncio.sleep(0)

            t_bg_old = asyncio.create_task(worker("bg_old", priority=2))
            t_near_old = asyncio.create_task(worker("near_old", priority=1))
            t_bg_new = asyncio.create_task(worker("bg_new", priority=2))
            t_vp_old = asyncio.create_task(worker("vp_old", priority=0))
            t_vp_dead = asyncio.create_task(
                worker("vp_dead", priority=0, abort_fn=lambda: aborted)
            )
            t_near_new = asyncio.create_task(worker("near_new", priority=1))
            t_vp_new = asyncio.create_task(worker("vp_new", priority=0))
            await asyncio.sleep(0)

            aborted = True
            hold.set()

            results = await asyncio.gather(
                t_hold,
                t_bg_old,
                t_near_old,
                t_bg_new,
                t_vp_old,
                t_vp_dead,
                t_near_new,
                t_vp_new,
                return_exceptions=True,
            )
            self.assertIsInstance(results[5], asyncio.CancelledError)
            self.assertEqual(
                order,
                [
                    "holder",
                    "vp_new",
                    "vp_old",
                    "near_new",
                    "near_old",
                    "bg_new",
                    "bg_old",
                ],
            )
            self.assertEqual(gate._in_use, 0)

        asyncio.run(_run())

    def test_async_video_thumb_abort_kills_subprocess_and_cleans_tmp(self):
        async def _run():
            real_create = asyncio.create_subprocess_exec
            tmp_dir = tempfile.gettempdir()
            before_files = set(glob.glob(os.path.join(tmp_dir, "phanes_vthumb_*.webp")))
            captured_tmp: list[str] = []
            started = asyncio.Event()

            async def fake_create_subprocess_exec(*args, **kwargs):
                tmp_path = str(args[-1])
                captured_tmp.append(tmp_path)
                # 在 Windows 下持有临时文件写入句柄并 sleep(10)，验证先 kill + wait 再 os.remove 不会留下残留
                child_code = (
                    "import sys, time; "
                    "f = open(sys.argv[1], 'wb'); "
                    "f.write(b'partial'); f.flush(); "
                    "time.sleep(10)"
                )
                # 使用 _base_executable 避开 Windows venv 启动器多一层子进程导致的孤儿句柄，
                # 精确模拟真实原生 ffmpeg.exe 持有临时文件写入句柄并 sleep(10)
                child_exe = getattr(sys, "_base_executable", sys.executable)
                proc = await real_create(
                    child_exe,
                    "-c",
                    child_code,
                    tmp_path,
                    stdout=kwargs.get("stdout", asyncio.subprocess.DEVNULL),
                    stderr=kwargs.get("stderr", asyncio.subprocess.DEVNULL),
                    creationflags=kwargs.get("creationflags", 0),
                )
                started.set()
                return proc

            aborted = False

            with mock.patch.object(
                encoders_mod, "FFMPEG_BIN", "fake_ffmpeg"
            ), mock.patch.object(
                asyncio, "create_subprocess_exec", side_effect=fake_create_subprocess_exec
            ):
                task = asyncio.create_task(
                    encoders_mod._encode_video_thumb_bytes_async(
                        "dummy.mp4",
                        420,
                        abort_check=lambda: aborted,
                        attempt_timeout=8.0,
                        poll_interval=0.05,
                    )
                )
                await asyncio.wait_for(started.wait(), timeout=2.0)
                await asyncio.sleep(0.05)

                t0 = time.monotonic()
                aborted = True
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=2.0)
                elapsed_ms = (time.monotonic() - t0) * 1000.0

            self.assertLess(elapsed_ms, 500.0, f"子进程中止耗时过长: {elapsed_ms:.1f}ms")
            self.assertTrue(captured_tmp, "应已创建临时输出文件")
            for tp in captured_tmp:
                self.assertFalse(os.path.exists(tp), f"临时文件未清理: {tp}")
            after_files = set(glob.glob(os.path.join(tmp_dir, "phanes_vthumb_*.webp")))
            self.assertEqual(after_files - before_files, set())

        asyncio.run(_run())

    def test_inflight_dual_waiter_refcount_and_cancel_all(self):
        with tempfile.TemporaryDirectory() as td:
            src_img = os.path.join(td, "sample.jpg")
            Image.new("RGB", (640, 480), (20, 90, 180)).save(src_img, format="JPEG")
            svc = ThumbnailService(
                os.path.join(td, "thumbs"),
                os.path.join(td, "avatars"),
                cache_db_path=os.path.join(td, "thumbs_cache.db"),
                max_workers=4,
            )
            try:
                async def _run():
                    # 场景 1：A 断连瞬间退出，B 仍能正常拿到缩略图且底层仅编码一次
                    encode_calls = 0
                    gate_ev = threading.Event()
                    entered = asyncio.Event()
                    loop = asyncio.get_running_loop()

                    def slow_encode(path: str, h: int) -> bytes:
                        nonlocal encode_calls
                        encode_calls += 1
                        loop.call_soon_threadsafe(entered.set)
                        gate_ev.wait(timeout=3.0)
                        return b"RIFF\x00\x00\x00\x00WEBPfake1"

                    abort_a = False
                    abort_b = False
                    with mock.patch.object(
                        service_mod, "_encode_image_thumb_bytes_sync", side_effect=slow_encode
                    ):
                        ta = asyncio.create_task(
                            svc.ensure_thumbnail_bytes(
                                src_img, target_height=240, abort_check=lambda: abort_a
                            )
                        )
                        tb = asyncio.create_task(
                            svc.ensure_thumbnail_bytes(
                                src_img, target_height=240, abort_check=lambda: abort_b
                            )
                        )
                        await asyncio.wait_for(entered.wait(), timeout=2.0)

                        t0 = time.monotonic()
                        abort_a = True
                        with self.assertRaises(asyncio.CancelledError):
                            await asyncio.wait_for(ta, timeout=1.0)
                        self.assertLess((time.monotonic() - t0) * 1000.0, 400.0)
                        self.assertFalse(tb.done())

                        gate_ev.set()
                        res_b = await asyncio.wait_for(tb, timeout=2.0)
                        self.assertEqual(res_b, b"RIFF\x00\x00\x00\x00WEBPfake1")
                        self.assertEqual(encode_calls, 1)

                    # 场景 2：A 和 B 全部断连 -> 后台任务被取消
                    src_vid = os.path.join(td, "clip.mp4")
                    with open(src_vid, "wb") as f:
                        f.write(b"fake-video")

                    vid_started = asyncio.Event()
                    vid_cancelled = asyncio.Event()

                    async def slow_video_encode(
                        path, target_height=420, fw=1280, fh=720, *, abort_check=None
                    ):
                        vid_started.set()
                        try:
                            while True:
                                if abort_check and abort_check():
                                    raise asyncio.CancelledError()
                                await asyncio.sleep(0.02)
                        except asyncio.CancelledError:
                            vid_cancelled.set()
                            raise

                    abort_c = False
                    abort_d = False
                    with mock.patch.object(
                        service_mod, "_encode_video_thumb_with_status_async", side_effect=slow_video_encode
                    ):
                        tc = asyncio.create_task(
                            svc.ensure_thumbnail_bytes(
                                src_vid,
                                media_type="video",
                                target_height=240,
                                abort_check=lambda: abort_c,
                            )
                        )
                        td_task = asyncio.create_task(
                            svc.ensure_thumbnail_bytes(
                                src_vid,
                                media_type="video",
                                target_height=240,
                                abort_check=lambda: abort_d,
                            )
                        )
                        await asyncio.wait_for(vid_started.wait(), timeout=2.0)
                        abort_c = True
                        abort_d = True
                        res_pair = await asyncio.wait_for(
                            asyncio.gather(tc, td_task, return_exceptions=True),
                            timeout=2.0,
                        )
                        self.assertIsInstance(res_pair[0], asyncio.CancelledError)
                        self.assertIsInstance(res_pair[1], asyncio.CancelledError)
                        await asyncio.wait_for(vid_cancelled.wait(), timeout=1.0)
                        self.assertEqual(svc._inflight, {})

                asyncio.run(_run())
            finally:
                svc.close()

    def test_video_sem_and_cache_executor_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            cached_img = os.path.join(td, "cached.jpg")
            fresh_img = os.path.join(td, "fresh.jpg")
            Image.new("RGB", (400, 300), (10, 150, 50)).save(cached_img, format="JPEG")
            Image.new("RGB", (400, 300), (200, 40, 80)).save(fresh_img, format="JPEG")

            vid_paths = []
            for i in range(4):
                vp = os.path.join(td, f"slow_{i}.mp4")
                with open(vp, "wb") as f:
                    f.write(b"vid")
                vid_paths.append(vp)

            svc = ThumbnailService(
                os.path.join(td, "thumbs"),
                os.path.join(td, "avatars"),
                cache_db_path=os.path.join(td, "thumbs_cache.db"),
                max_workers=6,
            )
            try:
                async def _run():
                    # 预先写入一条缓存缩略图
                    warm_bytes = await svc.ensure_thumbnail_bytes(cached_img, target_height=200)
                    self.assertEqual(warm_bytes[:4], b"RIFF")

                    # video_limit = min(6, min(4, max(2, 3))) = 3
                    self.assertEqual(svc._video_sem._limit, 3)

                    release_videos = asyncio.Event()
                    all_vid_slots_busy = asyncio.Event()
                    active_vids = 0

                    async def blocking_video(
                        path, target_height=420, fw=1280, fh=720, *, abort_check=None
                    ):
                        nonlocal active_vids
                        active_vids += 1
                        if active_vids >= svc._video_sem._limit:
                            all_vid_slots_busy.set()
                        await release_videos.wait()
                        return b"RIFF\x00\x00\x00\x00WEBPvid", False

                    # 同时验证 store.put 执行于并发槽释放之后
                    put_in_use_snapshot: list[tuple[int, int]] = []
                    real_put = svc._store.put

                    def spy_put(key: str, kind: str, data: bytes) -> None:
                        put_in_use_snapshot.append((svc._sem._in_use, svc._video_sem._in_use))
                        real_put(key, kind, data)

                    with mock.patch.object(
                        service_mod, "_encode_video_thumb_with_status_async", side_effect=blocking_video
                    ), mock.patch.object(svc._store, "put", side_effect=spy_put):
                        vid_tasks = [
                            asyncio.create_task(
                                svc.ensure_thumbnail_bytes(vp, media_type="video", target_height=200)
                            )
                            for vp in vid_paths
                        ]
                        await asyncio.wait_for(all_vid_slots_busy.wait(), timeout=2.0)

                        # 全部视频槽已占满时，图片编码与已缓存缩略图仍毫秒级返回
                        t_cache = time.monotonic()
                        hit = await asyncio.wait_for(
                            svc.ensure_thumbnail_bytes(cached_img, target_height=200),
                            timeout=1.0,
                        )
                        cache_ms = (time.monotonic() - t_cache) * 1000.0
                        self.assertEqual(hit, warm_bytes)
                        self.assertLess(cache_ms, 500.0)

                        t_img = time.monotonic()
                        img_bytes = await asyncio.wait_for(
                            svc.ensure_thumbnail_bytes(fresh_img, target_height=200),
                            timeout=1.5,
                        )
                        img_ms = (time.monotonic() - t_img) * 1000.0
                        self.assertEqual(img_bytes[:4], b"RIFF")
                        self.assertLess(img_ms, 1000.0)

                        # 图片任务写回缓存时，自身槽位已经释放（仅 3 个阻塞视频仍占着槽位）
                        self.assertEqual(put_in_use_snapshot[0], (3, 3))

                        release_videos.set()
                        await asyncio.wait_for(asyncio.gather(*vid_tasks), timeout=2.0)

                    self.assertEqual(svc._video_sem._in_use, 0)
                    self.assertEqual(svc._sem._in_use, 0)

                asyncio.run(_run())
            finally:
                svc.close()

    def test_windows_loopback_tcp_disconnect_detected_by_request_context(self):
        async def _probe(mode: str) -> dict[str, object]:
            done = asyncio.Event()
            observed: dict[str, object] = {}

            async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
                try:
                    await reader.readuntil(b"\r\n\r\n")
                    ctx = RequestContext(
                        server=None,  # type: ignore[arg-type]
                        method="GET",
                        path="/api/thumb/1",
                        qs={},
                        headers={},
                        body_bytes=b"",
                        writer=writer,
                        keep_alive=True,
                        reader=reader,
                    )
                    self.assertFalse(ctx.is_disconnected())
                    t0 = time.monotonic()
                    while time.monotonic() - t0 < 2.0:
                        if ctx.is_disconnected():
                            observed["detected"] = True
                            observed["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
                            observed["writer_closing"] = writer.is_closing()
                            observed["reader_eof"] = reader.at_eof()
                            observed["reader_exc"] = repr(getattr(reader, "_exception", None))
                            break
                        await asyncio.sleep(0.02)
                    else:
                        observed["detected"] = False
                finally:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except Exception:
                        pass
                    done.set()

            server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                sock = socket.create_connection(("127.0.0.1", port))
                sock.sendall(b"GET /api/thumb/1 HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                await asyncio.sleep(0.05)
                if mode == "rst":
                    sock.setsockopt(
                        socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                    )
                sock.close()
                await asyncio.wait_for(done.wait(), timeout=3.0)
            finally:
                server.close()
                await server.wait_closed()
            return observed

        async def _run():
            fin_obs = await _probe("fin")
            self.assertTrue(fin_obs.get("detected"), f"FIN 断连未检测到: {fin_obs}")
            self.assertTrue(fin_obs.get("reader_eof"), f"FIN 断连应触发 reader.at_eof(): {fin_obs}")
            self.assertLess(float(fin_obs["elapsed_ms"]), 1000.0)

            rst_obs = await _probe("rst")
            self.assertTrue(rst_obs.get("detected"), f"RST 断连未检测到: {rst_obs}")
            self.assertLess(float(rst_obs["elapsed_ms"]), 1000.0)

        asyncio.run(_run())

    def test_ffmpeg_bin_never_locks_none_and_video_exts_extended(self):
        prev_enc = encoders_mod._ffmpeg_bin_cache
        prev_probe = media_probe_mod._ffmpeg_bin_cache
        try:
            encoders_mod._ffmpeg_bin_cache = None
            media_probe_mod._ffmpeg_bin_cache = None
            with mock.patch.object(encoders_mod.shutil, "which", side_effect=[None, sys.executable]):
                self.assertIsNone(encoders_mod.get_ffmpeg_bin())
                self.assertIsNone(encoders_mod._ffmpeg_bin_cache)
                self.assertEqual(encoders_mod.get_ffmpeg_bin(), sys.executable)
            with mock.patch.object(media_probe_mod.shutil, "which", side_effect=[None, sys.executable]):
                self.assertIsNone(media_probe_mod._get_ffmpeg_bin())
                self.assertIsNone(media_probe_mod._ffmpeg_bin_cache)
                self.assertEqual(media_probe_mod._get_ffmpeg_bin(), sys.executable)
        finally:
            encoders_mod._ffmpeg_bin_cache = prev_enc
            media_probe_mod._ffmpeg_bin_cache = prev_probe

        for ext in (".mkv", ".avi", ".ts", ".flv", ".wmv", ".mpg", ".mpeg"):
            self.assertEqual(media_probe_mod.classify_media_ext(f"demo{ext}"), "video")

    def test_three_stage_video_fallback_async(self):
        class _FakeProc:
            def __init__(self, rc: int, err: bytes = b""):
                self.returncode = rc
                self.stderr = None
                self._err = err

            async def wait(self) -> int:
                return self.returncode

            def kill(self) -> None:
                pass

        async def _run():
            tmp_dir = tempfile.gettempdir()
            before_webp = set(glob.glob(os.path.join(tmp_dir, "phanes_vthumb_*.webp")))
            before_png = set(glob.glob(os.path.join(tmp_dir, "phanes_vthumb_*.png")))

            # 用例 1：第 1 级 (-ss 0.15) 失败 -> 第 2 级 (无 -ss) 成功
            calls_1: list[list[str]] = []

            async def fake_exec_stage2(*args, **kwargs):
                cmd = [str(a) for a in args]
                calls_1.append(cmd)
                if "-ss" in cmd:
                    return _FakeProc(1)
                with open(cmd[-1], "wb") as f:
                    f.write(b"RIFF\x00\x00\x00\x00WEBPstage2")
                return _FakeProc(0)

            with mock.patch.object(encoders_mod, "FFMPEG_BIN", "fake_ffmpeg"), mock.patch.object(
                asyncio, "create_subprocess_exec", side_effect=fake_exec_stage2
            ):
                data, is_fb = await encoders_mod._encode_video_thumb_with_status_async(
                    "sample.mp4", 420, poll_interval=0.01
                )
            self.assertFalse(is_fb)
            self.assertEqual(data, b"RIFF\x00\x00\x00\x00WEBPstage2")
            self.assertEqual(len(calls_1), 2)
            self.assertIn("-ss", calls_1[0])
            self.assertNotIn("-ss", calls_1[1])
            self.assertIn("-map", calls_1[0])
            self.assertIn("0:v:0", calls_1[0])

            # 用例 2：第 1、2 级 WebP 失败 -> 第 3 级 PNG 转 Pillow WebP 成功
            calls_2: list[list[str]] = []

            async def fake_exec_stage3(*args, **kwargs):
                cmd = [str(a) for a in args]
                calls_2.append(cmd)
                if "png" in cmd:
                    Image.new("RGB", (64, 48), (120, 40, 200)).save(cmd[-1], format="PNG")
                    return _FakeProc(0)
                return _FakeProc(1)

            with mock.patch.object(encoders_mod, "FFMPEG_BIN", "fake_ffmpeg"), mock.patch.object(
                asyncio, "create_subprocess_exec", side_effect=fake_exec_stage3
            ):
                data3, is_fb3 = await encoders_mod._encode_video_thumb_with_status_async(
                    "weird.mkv", 420, poll_interval=0.01
                )
            self.assertFalse(is_fb3)
            self.assertEqual(data3[:4], b"RIFF")
            self.assertEqual(data3[8:12], b"WEBP")
            self.assertEqual(len(calls_2), 3)

            # 用例 3：三级全失败 -> 返回兜底占位图并标记 is_fallback=True
            async def fake_exec_all_fail(*args, **kwargs):
                return _FakeProc(1)

            with mock.patch.object(encoders_mod, "FFMPEG_BIN", "fake_ffmpeg"), mock.patch.object(
                asyncio, "create_subprocess_exec", side_effect=fake_exec_all_fail
            ):
                fb_data, is_fb_all = await encoders_mod._encode_video_thumb_with_status_async(
                    "broken.mp4", 420, poll_interval=0.01
                )
            self.assertTrue(is_fb_all)
            self.assertEqual(fb_data[:4], b"RIFF")

            after_webp = set(glob.glob(os.path.join(tmp_dir, "phanes_vthumb_*.webp")))
            after_png = set(glob.glob(os.path.join(tmp_dir, "phanes_vthumb_*.png")))
            self.assertEqual(after_webp - before_webp, set())
            self.assertEqual(after_png - before_png, set())

        asyncio.run(_run())

    def test_fallback_poster_never_cached_and_media_route_headers(self):
        with tempfile.TemporaryDirectory() as td:
            src_vid = os.path.join(td, "clip.mp4")
            with open(src_vid, "wb") as f:
                f.write(b"fake-video-content")
            svc = ThumbnailService(
                os.path.join(td, "thumbs"),
                os.path.join(td, "avatars"),
                cache_db_path=os.path.join(td, "thumbs_cache.db"),
                max_workers=4,
            )
            try:
                async def _run():
                    calls = 0

                    async def fake_encode(path, target_height=420, fw=1280, fh=720, *, abort_check=None):
                        nonlocal calls
                        calls += 1
                        if calls == 1:
                            return b"RIFF\x00\x00\x00\x00WEBPfallback", True
                        return b"RIFF\x00\x00\x00\x00WEBPreal", False

                    with mock.patch.object(
                        service_mod, "_encode_video_thumb_with_status_async", side_effect=fake_encode
                    ):
                        d1, fb1 = await svc.ensure_thumbnail_result(
                            src_vid, media_type="video", target_height=240
                        )
                        self.assertTrue(fb1)
                        self.assertEqual(d1, b"RIFF\x00\x00\x00\x00WEBPfallback")

                        # 第二次必须重新尝试编码，说明占位图未毒化 thumbs_cache.db
                        d2, fb2 = await svc.ensure_thumbnail_result(
                            src_vid, media_type="video", target_height=240
                        )
                        self.assertFalse(fb2)
                        self.assertEqual(d2, b"RIFF\x00\x00\x00\x00WEBPreal")
                        self.assertEqual(calls, 2)

                    # 验证路由响应头：占位图 no-store + X-Phanes-Thumb-Fallback: 1；真实图 immutable
                    class _FakeDb:
                        def __init__(self, path: str):
                            self._path = path

                        def get_allowed_ratings(self):
                            return None

                        def resolve_media_path_by_work(self, wid, midx, source=None):
                            return {
                                "full_path": self._path,
                                "media_type": "video",
                                "width": 640,
                                "height": 360,
                                "file_size": 100,
                                "file_mtime": 1,
                            }

                    class _FakeCtx:
                        def __init__(self, srv):
                            self.server = srv
                            self.path = "/api/thumb/1/0"
                            self.method = "GET"
                            self.status = None
                            self.headers = {}
                            self.body = b""

                        def is_disconnected(self):
                            return False

                        def q_int(self, key, default):
                            return default

                        def q_str(self, key, default=""):
                            return default

                        async def send_response(self, status, body, content_type="application/octet-stream", extra_headers=None, head_only=False):
                            self.status = status
                            self.body = body
                            self.headers = dict(extra_headers or {})

                        async def send_json(self, obj, status=200):
                            self.status = status
                            self.body = obj

                        async def stream_file(self, *args, **kwargs):
                            raise AssertionError("video should not stream_file from thumb route")

                    fake_srv = types.SimpleNamespace(db=_FakeDb(src_vid), thumbs=svc)

                    # 1) 兜底占位图 -> 200 + no-store + X-Phanes-Thumb-Fallback: 1
                    ctx_fb = _FakeCtx(fake_srv)
                    with mock.patch.object(
                        svc, "ensure_thumbnail_result", new=mock.AsyncMock(return_value=(b"FB", True))
                    ):
                        handled = await handle_media_routes(ctx_fb)
                    self.assertTrue(handled)
                    self.assertEqual(ctx_fb.status, 200)
                    self.assertEqual(ctx_fb.headers.get("Cache-Control"), "no-store, max-age=0")
                    self.assertEqual(ctx_fb.headers.get("X-Phanes-Thumb-Fallback"), "1")

                    # 2) 真实缩略图 -> 200 + immutable
                    ctx_ok = _FakeCtx(fake_srv)
                    with mock.patch.object(
                        svc, "ensure_thumbnail_result", new=mock.AsyncMock(return_value=(b"OK", False))
                    ):
                        handled = await handle_media_routes(ctx_ok)
                    self.assertTrue(handled)
                    self.assertEqual(ctx_ok.status, 200)
                    self.assertEqual(
                        ctx_ok.headers.get("Cache-Control"), "public, max-age=31536000, immutable"
                    )
                    self.assertNotIn("X-Phanes-Thumb-Fallback", ctx_ok.headers)

                    # 3) 磁盘视频真实存在但编码抛临时异常 -> 200 兜底占位图（绝不返回 404）
                    ctx_exc = _FakeCtx(fake_srv)
                    with mock.patch.object(
                        svc, "ensure_thumbnail_result", new=mock.AsyncMock(side_effect=RuntimeError("boom"))
                    ):
                        handled = await handle_media_routes(ctx_exc)
                    self.assertTrue(handled)
                    self.assertEqual(ctx_exc.status, 200)
                    self.assertEqual(ctx_exc.headers.get("Cache-Control"), "no-store, max-age=0")
                    self.assertEqual(ctx_exc.headers.get("X-Phanes-Thumb-Fallback"), "1")

                    # 4) 真正缺失文件 -> 404
                    missing_srv = types.SimpleNamespace(
                        db=_FakeDb(os.path.join(td, "missing.mp4")), thumbs=svc
                    )
                    ctx_miss = _FakeCtx(missing_srv)
                    with mock.patch.object(
                        svc, "ensure_thumbnail_result", new=mock.AsyncMock(side_effect=FileNotFoundError())
                    ):
                        handled = await handle_media_routes(ctx_miss)
                    self.assertTrue(handled)
                    self.assertEqual(ctx_miss.status, 404)

                asyncio.run(_run())
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()
