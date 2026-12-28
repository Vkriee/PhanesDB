"""离线回归与故障注入测试：JMComic 插件全链路（目标解析、坏图拒落盘、解混淆、GIF 转 MP4、多话追更、跨目录迁移、STOP 撤退、429/鉴权脱敏与多插件 Hook 隔离）。"""

from __future__ import annotations

import asyncio
import json
import math
import os
import sqlite3
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from jmcomic import JmImageTool  # noqa: E402

from core.db import MediaDatabase  # noqa: E402
from core.db.capabilities import SourceCapabilities  # noqa: E402
from core.creeper import logger as phanes_logger  # noqa: E402
from core.plugin_manager.hook_loader import (  # noqa: E402
    OnlineActionError,
    UnfavoriteContext,
    clear_hook_cache,
    load_plugin_hooks_by_id,
)
from core.thumbs import FFMPEG_BIN  # noqa: E402
from plugins.jmcomic.album_downloader import download_single_album  # noqa: E402
from plugins.jmcomic.client_adapter import (  # noqa: E402
    JmAuthError,
    JmClientAdapter,
    JmRateLimitError,
)
from plugins.jmcomic.config import LOCAL_FAV_DIR_NAME, LOCAL_FAV_HANDLE, redact_secrets  # noqa: E402
from plugins.jmcomic.core_hooks import (  # noqa: E402
    normalize_config,
    resolve_folder_role,
    resolve_targets,
    sync_collects,
    unfavorite_work,
)
from plugins.jmcomic.fav_sync import (  # noqa: E402
    format_album_dir,
    reconcile_album_folder_moves,
)
from plugins.jmcomic.image_decoder import (  # noqa: E402
    InvalidImageDataError,
    JmImageDecoder,
    convert_gif_bytes_to_mp4_async,
    detect_image_format,
)
from plugins.jmcomic.spider import JMComicSpider  # noqa: E402


def _make_png_bytes(width: int = 40, height: int = 100, color: tuple[int, int, int] = (40, 120, 200)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_striped_image(width: int = 32, height: int = 107) -> Image.Image:
    """构造每行颜色唯一且高度不能被 10 整除的测试图，用于严格验证解混淆像素还原。"""
    img = Image.new("RGB", (width, height))
    px = img.load()
    for y in range(height):
        r = (y * 7) % 256
        g = (y * 13 + 31) % 256
        b = (y * 19 + 97) % 256
        for x in range(width):
            px[x, y] = (r, g, b)
    return img


def _scramble_image_like_jm(orig: Image.Image, num: int) -> Image.Image:
    """JmImageTool.decode_image(num, img) 的精确逆变换，生成真实混淆图。"""
    if num <= 0:
        return orig.copy()
    w, h = orig.size
    scrambled = Image.new("RGB", (w, h))
    over = h % num
    for i in range(num):
        move = math.floor(h / num)
        y_src_in_scrambled = h - (move * (i + 1)) - over
        y_dst_in_decoded = move * i
        if i == 0:
            move += over
        else:
            y_dst_in_decoded += over
        strip = orig.crop((0, y_dst_in_decoded, w, y_dst_in_decoded + move))
        scrambled.paste(strip, (0, y_src_in_scrambled, w, y_src_in_scrambled + move))
    return scrambled


def _make_animated_gif_bytes(width: int = 31, height: int = 23) -> bytes:
    """构造奇数宽高的 2 帧合法 GIF89a 动图（同时验证偶数宽高补齐逻辑）。"""
    f1 = Image.new("RGB", (width, height), (220, 40, 60))
    f2 = Image.new("RGB", (width, height), (40, 180, 220))
    buf = BytesIO()
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    return buf.getvalue()


def _jm_caps() -> SourceCapabilities:
    return SourceCapabilities.from_manifest(
        {
            "scan_mode": "nested_gallery",
            "work_as_folder": True,
            "work_moves_across_creators": True,
            "match_favorites_by_folder": True,
        }
    )


def _base_cfg(library_path: str, **overrides) -> dict:
    cfg = {
        "run_mode": "update",
        "paths": {"library_path": library_path},
        "targets": {"albums": []},
        "auth": {
            "username": "",
            "password": "",
            "cookies": "",
            "account_status": "未配置账号",
            "account_name": "",
        },
        "crawler": {
            "auto_run_update_on_startup": False,
            "client_impl": "api",
            "crawl_favorites": True,
            "traverse_skip_favorites": False,
            "crawl_local_targets": True,
            "disabled_collects_ids": [],
            "known_collects": [],
            "image_format": "webp",
            "webp_quality": 95,
            "gif_to_mp4": True,
            "api_delay_min": 0.0,
            "api_delay_max": 0.0,
            "image_concurrency": 2,
        },
        "network": {
            "api_domains": [],
            "html_domains": [],
            "proxy": None,
            "connect_timeout": 5,
            "read_timeout": 10,
            "retry_times": 2,
        },
    }
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    return cfg


class _FakeImgResp:
    def __init__(self, content: bytes, http_code: int = 200) -> None:
        self.content = content
        self.http_code = http_code


class _FakePhotoDetail:
    def __init__(self, photo_id: str, page_urls: list[tuple[str, str]], scramble_id: str = "") -> None:
        self.photo_id = photo_id
        self.scramble_id = scramble_id
        self.images = [
            {
                "download_url": url,
                "filename_without_suffix": fname,
                "aid": photo_id,
                "scramble_id": scramble_id,
            }
            for fname, url in page_urls
        ]


class _FakeAlbumDetail:
    def __init__(
        self,
        album_id: str,
        name: str,
        episode_list: list[tuple[str, int, str]],
        *,
        authors: list[str] | None = None,
        works: list[str] | None = None,
        actors: list[str] | None = None,
        tags: list[str] | None = None,
    ) -> None:
        self.album_id = album_id
        self.name = name
        self.description = f"简介 {name}"
        self.episode_list = episode_list
        self.authors = authors or ["测试作者"]
        self.works = works or ["测试原作"]
        self.actors = actors or ["测试角色"]
        self.tags = tags or ["中文", "全彩"]
        self.likes = "1.2K"
        self.views = "5.6K"
        self.comment_count = 12
        self.pub_date = "2026-01-10"
        self.update_date = "2026-02-20"


class _FakeFavPage:
    def __init__(
        self,
        content: list[tuple[str, dict]],
        *,
        total: int | None = None,
        page_count: int = 1,
        folder_list: list[dict] | None = None,
    ) -> None:
        self.content = content
        self.total = total if total is not None else len(content)
        self.page_count = page_count
        self.folder_list = folder_list or []


class TestJMComicPluginFaultInjection(unittest.IsolatedAsyncioTestCase):
    async def test_01_resolve_targets_normalize_and_folder_role(self) -> None:
        """resolve_targets 混合车牌号/前缀/镜像站链接/脏输入提取去重 + normalize_config + folder_role。"""
        raw = """
        # 注释行应被跳过
        422866
        JM422866, jm00123456;
        https://18comic.vip/album/422866/some-title
        https://jmcomic-zzz.one/album/778899
        https://18comic.org/photo/998877/
        000000
        invalid_text_abc
        https://example.com/not-jm/123
        """
        res = await resolve_targets(raw, {})
        self.assertEqual(res["targets"], ["422866", "123456", "778899", "998877"])
        self.assertEqual([r["album_id"] for r in res["resolved"]], ["422866", "123456", "778899", "998877"])
        failed_raws = [f["raw"] for f in res["failed"]]
        self.assertIn("000000", failed_raws)
        self.assertIn("invalid_text_abc", failed_raws)
        self.assertIn("https://example.com/not-jm/123", failed_raws)

        # normalize_config 边界裁剪与去重
        merged = normalize_config(
            {
                "targets": {"albums": ["JM422866", "https://18comic.vip/album/422866/", " 999 "]},
                "crawler": {
                    "disabled_collects_ids": ["12", "12", " 34 "],
                    "client_impl": "UNKNOWN",
                    "image_format": "bmp",
                    "webp_quality": 10,
                    "image_concurrency": 99,
                    "api_delay_min": 5.0,
                    "api_delay_max": 1.0,
                },
                "network": {
                    "api_domains": ["https://www.cdn-a.com/path", "www.cdn-a.com"],
                    "proxy": "   ",
                },
                "auth": {"username": " alice ", "password": "", "cookies": ""},
            },
            {},
        )
        self.assertEqual(merged["targets"]["albums"], ["422866", "999"])
        self.assertEqual(merged["crawler"]["disabled_collects_ids"], ["12", "34"])
        self.assertEqual(merged["crawler"]["client_impl"], "api")
        self.assertEqual(merged["crawler"]["image_format"], "webp")
        self.assertEqual(merged["crawler"]["webp_quality"], 60)
        self.assertEqual(merged["crawler"]["image_concurrency"], 16)
        self.assertEqual(merged["crawler"]["api_delay_min"], 5.0)
        self.assertEqual(merged["crawler"]["api_delay_max"], 5.0)
        self.assertEqual(merged["network"]["api_domains"], ["www.cdn-a.com"])
        self.assertIsNone(merged["network"]["proxy"])
        self.assertEqual(merged["auth"]["account_status"], "未配置账号")

        # resolve_folder_role：本地收藏不支持在线取消收藏但支持移入收藏夹，账号收藏夹两者均支持
        self.assertEqual(
            resolve_folder_role({"handle": LOCAL_FAV_HANDLE, "folder_rel_path": LOCAL_FAV_DIR_NAME}, {}),
            {"is_likes_folder": False, "can_move_favorite": True},
        )
        self.assertEqual(
            resolve_folder_role({"handle": "fav_77", "folder_rel_path": "精选", "group_type": "favorites"}, {}),
            {"is_likes_folder": True, "can_move_favorite": True},
        )

        # 本地收藏调用 unfavorite_work 应直接抛出 OnlineActionError
        ctx = UnfavoriteContext(
            plugin_id="jmcomic",
            source="jmcomic",
            plugin_dir=Path(PROJECT_ROOT) / "plugins" / "jmcomic",
        )
        with self.assertRaises(OnlineActionError):
            await unfavorite_work(
                {"work_id": "422866", "creator_handle": LOCAL_FAV_HANDLE},
                _base_cfg(""),
                ctx,
            )

    async def test_02_html_interception_and_zero_byte_reject_retry_never_completed(self) -> None:
        """图片返回 HTML 拦截页或 0 字节时拒落盘并重试，绝不标记 download_completed=true；重试恢复时正常完成。"""
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            db_path = os.path.join(tmp, "jmcomic.db")
            cfg = _base_cfg(lib, network={"retry_times": 2})
            valid_png = _make_png_bytes(30, 40)

            call_counts: dict[str, int] = {}

            class FakeClient:
                def get_album_detail(self, aid: str):
                    return _FakeAlbumDetail(aid, "坏包测试本", [(aid, 1, "第1话")])

                def get_photo_detail(self, pid: str, **kwargs):
                    return _FakePhotoDetail(
                        pid,
                        [
                            ("00001", "https://cdn.test/html_forever.webp"),
                            ("00002", "https://cdn.test/zero_forever.webp"),
                            ("00003", "https://cdn.test/html_then_ok.webp"),
                        ],
                        scramble_id="",
                    )

                def get_jm_image(self, url: str):
                    call_counts[url] = call_counts.get(url, 0) + 1
                    if "html_forever" in url:
                        return _FakeImgResp(b"<html><body>502 Bad Gateway</body></html>", 200)
                    if "zero_forever" in url:
                        return _FakeImgResp(b"", 200)
                    # 第 1 次返回 HTML 拦截页，第 2 次返回合法图像
                    if call_counts[url] == 1:
                        return _FakeImgResp(b"<!DOCTYPE html><title>CF Challenge</title>", 200)
                    return _FakeImgResp(valid_png, 200)

            events: list[tuple[str, dict]] = []
            stop_event = asyncio.Event()
            adapter = JmClientAdapter(
                cfg,
                client=FakeClient(),
                stop_event=stop_event,
                max_app_retries=1,
                transient_base_delay=0.01,
            )
            decoder = JmImageDecoder(max_workers=2, ffmpeg_bin=None)
            spider = JMComicSpider(
                cfg=cfg,
                db_path=db_path,
                plugin_dir=tmp,
                adapter=adapter,
                decoder=decoder,
                stop_event=stop_event,
                emit_fn=lambda ev, data: events.append((ev, data)),
            )

            try:
                res = await download_single_album(
                    spider=spider,
                    adapter=adapter,
                    decoder=decoder,
                    album_id="50001",
                    fid="",
                    fav_name=LOCAL_FAV_DIR_NAME,
                    fav_dir=LOCAL_FAV_DIR_NAME,
                    is_local=True,
                    local_state=None,
                    disk_index={},
                    mode="update",
                    stop_event=stop_event,
                    emit_fn=spider.emit_fn,
                )
            finally:
                decoder.close()

            # 必须重试了 HTML 页与 0 字节响应
            self.assertGreaterEqual(call_counts["https://cdn.test/html_forever.webp"], 2)
            self.assertGreaterEqual(call_counts["https://cdn.test/zero_forever.webp"], 2)
            self.assertEqual(call_counts["https://cdn.test/html_then_ok.webp"], 2)

            # 整本绝不能标记完成，仅第 3 页成功落盘
            self.assertFalse(res["completed"])
            self.assertEqual(res["downloaded"], 1)
            self.assertEqual(res["failed"], 2)

            album_dir = os.path.join(lib, LOCAL_FAV_DIR_NAME, format_album_dir("坏包测试本", "50001"))
            files = sorted(os.listdir(album_dir))
            self.assertEqual(files, ["003.webp"])
            self.assertFalse(any(f.endswith(".part") or f.endswith(".tmp") for f in files))

            batch_events = [d for ev, d in events if ev == "works_batch"]
            self.assertTrue(batch_events)
            last_item = batch_events[-1]["items"][0]
            self.assertFalse(last_item["extra_metadata"]["download_completed"])
            self.assertEqual(len(last_item["media_files"]), 1)

    async def test_03_image_descramble_and_gif_to_mp4_timeout_cancel_fallback(self) -> None:
        """图片解混淆像素级还原 + GIF 转 MP4 正常路径 / 超时清理 .part.mp4 / 取消清理 / 无 FFmpeg 降级 .gif。"""
        with tempfile.TemporaryDirectory() as tmp:
            # 1) 验证真实像素级解混淆
            orig = _make_striped_image(32, 107)
            aid = "422866"
            scramble_id = "220980"
            fname_stem = "00001"
            num = JmImageTool.get_num(scramble_id, aid, fname_stem)
            self.assertGreater(num, 0)

            scrambled = _scramble_image_like_jm(orig, num)
            buf = BytesIO()
            scrambled.save(buf, format="PNG")
            scrambled_bytes = buf.getvalue()

            decoder = JmImageDecoder(max_workers=2, ffmpeg_bin=FFMPEG_BIN)
            try:
                out_png_dir = os.path.join(tmp, "descramble")
                res_png = await decoder.process_and_save_image(
                    scrambled_bytes,
                    output_dir=out_png_dir,
                    stem="001",
                    filename_without_suffix=fname_stem,
                    aid=aid,
                    scramble_id=scramble_id,
                    image_format="png",
                )
                self.assertEqual(res_png.media_type, "image")
                self.assertEqual((res_png.width, res_png.height), (32, 107))
                with Image.open(res_png.path) as restored:
                    self.assertEqual(restored.convert("RGB").tobytes(), orig.convert("RGB").tobytes())

                # 同时校验 HTML 坏字节在 decoder 层直接抛 InvalidImageDataError
                with self.assertRaises(InvalidImageDataError):
                    await decoder.process_and_save_image(
                        b"<html>blocked</html>",
                        output_dir=out_png_dir,
                        stem="bad",
                        filename_without_suffix="00002",
                        aid=aid,
                        scramble_id=scramble_id,
                    )

                # 2) GIF 转 MP4 正常路径（本机有 FFmpeg 时跑真转码，无则用模拟 FFmpeg 验证）
                gif_bytes = _make_animated_gif_bytes(31, 23)
                self.assertEqual(detect_image_format(gif_bytes), "gif")

                mp4_dir = os.path.join(tmp, "gif_ok")
                if FFMPEG_BIN and os.path.isfile(FFMPEG_BIN):
                    res_mp4 = await decoder.process_and_save_image(
                        gif_bytes,
                        output_dir=mp4_dir,
                        stem="001",
                        filename_without_suffix="00001",
                        aid=aid,
                        scramble_id="",
                        gif_to_mp4=True,
                    )
                    self.assertTrue(res_mp4.converted_from_gif)
                    self.assertEqual(res_mp4.media_type, "video")
                    self.assertTrue(res_mp4.path.endswith(".mp4"))
                    self.assertGreater(res_mp4.file_size, 0)
                    # 奇数 31x23 经 pad=ceil(iw/2)*2 应补齐为偶数 32x24
                    self.assertEqual((res_mp4.width, res_mp4.height), (32, 24))
                    self.assertFalse(any(".part" in f for f in os.listdir(mp4_dir)))
            finally:
                decoder.close()

            # 3) FFmpeg 超时与取消：立即 kill 子进程并清理 .part.mp4
            timeout_dir = os.path.join(tmp, "gif_timeout")
            os.makedirs(timeout_dir, exist_ok=True)
            fake_ffmpeg = os.path.join(tmp, "fake_ffmpeg.exe")
            with open(fake_ffmpeg, "wb") as f:
                f.write(b"stub")

            killed_flags: list[bool] = []

            class _SlowFakeProc:
                def __init__(self, tmp_mp4_path: str) -> None:
                    self._tmp_mp4_path = tmp_mp4_path
                    self.returncode = None

                async def communicate(self):
                    with open(self._tmp_mp4_path, "wb") as fh:
                        fh.write(b"partial-mp4-data")
                    await asyncio.sleep(30.0)
                    return b"", b""

                def kill(self) -> None:
                    killed_flags.append(True)
                    self.returncode = -9

                async def wait(self) -> int:
                    return -9

            async def _fake_exec(*cmd, **kwargs):
                return _SlowFakeProc(str(cmd[-1]))

            out_mp4_timeout = os.path.join(timeout_dir, "001.mp4")
            with patch("plugins.jmcomic.image_decoder.asyncio.create_subprocess_exec", side_effect=_fake_exec):
                with self.assertRaises(RuntimeError) as ctx_timeout:
                    await convert_gif_bytes_to_mp4_async(
                        gif_bytes,
                        out_mp4_timeout,
                        ffmpeg_bin=fake_ffmpeg,
                        timeout=0.05,
                    )
            self.assertIn("超时", str(ctx_timeout.exception))
            self.assertEqual(len(killed_flags), 1)
            self.assertFalse(os.path.exists(out_mp4_timeout))
            self.assertEqual(os.listdir(timeout_dir), [])

            # 取消场景
            out_mp4_cancel = os.path.join(timeout_dir, "002.mp4")
            with patch("plugins.jmcomic.image_decoder.asyncio.create_subprocess_exec", side_effect=_fake_exec):
                task = asyncio.create_task(
                    convert_gif_bytes_to_mp4_async(
                        gif_bytes,
                        out_mp4_cancel,
                        ffmpeg_bin=fake_ffmpeg,
                        timeout=30.0,
                    )
                )
                await asyncio.sleep(0.05)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertEqual(len(killed_flags), 2)
            self.assertFalse(os.path.exists(out_mp4_cancel))
            self.assertEqual(os.listdir(timeout_dir), [])

            # 4) 无 FFmpeg 时自动降级原子保存 .gif；gif_to_mp4=False 同样保存 .gif
            fallback_dir = os.path.join(tmp, "gif_fallback")
            res_fb = await convert_gif_bytes_to_mp4_async(
                gif_bytes,
                os.path.join(fallback_dir, "001.mp4"),
                ffmpeg_bin=None,
            )
            self.assertFalse(res_fb.converted_from_gif)
            self.assertEqual(res_fb.media_type, "gif")
            self.assertTrue(res_fb.path.endswith(".gif"))
            self.assertTrue(os.path.isfile(res_fb.path))
            self.assertEqual(os.path.getsize(res_fb.path), len(gif_bytes))

            dec_no_mp4 = JmImageDecoder(max_workers=2, ffmpeg_bin=FFMPEG_BIN)
            try:
                res_raw_gif = await dec_no_mp4.process_and_save_image(
                    gif_bytes,
                    output_dir=fallback_dir,
                    stem="002",
                    filename_without_suffix="00002",
                    aid=aid,
                    scramble_id="",
                    gif_to_mp4=False,
                )
                self.assertEqual(res_raw_gif.media_type, "gif")
                self.assertTrue(res_raw_gif.path.endswith("002.gif"))
            finally:
                dec_no_mp4.close()

    async def test_04_multi_chapter_incremental_update_skips_completed_chapters(self) -> None:
        """连载多话本子增量追更：已有第 1~2 话，远端新增第 3 话时零重下旧话、仅补第 3 话。"""
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            db_path = os.path.join(tmp, "jmcomic.db")
            cfg = _base_cfg(lib, targets={"albums": ["60001"]}, crawler={"crawl_favorites": False})

            album_dir_name = format_album_dir("连载测试漫画", "60001")
            ch1_dir = os.path.join(lib, LOCAL_FAV_DIR_NAME, album_dir_name, "001_第1话")
            ch2_dir = os.path.join(lib, LOCAL_FAV_DIR_NAME, album_dir_name, "002_第2话")
            os.makedirs(ch1_dir, exist_ok=True)
            os.makedirs(ch2_dir, exist_ok=True)
            png_bytes = _make_png_bytes(24, 32)
            for d in (ch1_dir, ch2_dir):
                for p in ("001.webp", "002.webp"):
                    with open(os.path.join(d, p), "wb") as f:
                        f.write(png_bytes)

            # 写入已有 2 话的数据库状态
            db = MediaDatabase(db_path, library_root=lib, capabilities=_jm_caps())
            try:
                db.upsert_creator_profile(
                    {
                        "source": "jmcomic",
                        "handle": LOCAL_FAV_HANDLE,
                        "display_name": LOCAL_FAV_DIR_NAME,
                        "folder_rel_path": LOCAL_FAV_DIR_NAME,
                        "group_type": "favorites",
                    }
                )
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "jmcomic",
                            "creator_handle": LOCAL_FAV_HANDLE,
                            "work_id": "60001",
                            "title": "连载测试漫画",
                            "cover_rel_path": f"{LOCAL_FAV_DIR_NAME}/{album_dir_name}/001_第1话/001.webp",
                            "extra_metadata": {
                                "album_id": "60001",
                                "episode_count": 2,
                                "download_completed": True,
                                "chapters": [
                                    {"index": 1, "photo_id": "60001", "title": "第1话", "dir_name": "001_第1话", "page_count": 2, "completed": True},
                                    {"index": 2, "photo_id": "60002", "title": "第2话", "dir_name": "002_第2话", "page_count": 2, "completed": True},
                                ],
                            },
                            "media_files": [
                                {"media_index": 0, "rel_path": f"{LOCAL_FAV_DIR_NAME}/{album_dir_name}/001_第1话/001.webp", "media_type": "image", "file_size": len(png_bytes)},
                                {"media_index": 1, "rel_path": f"{LOCAL_FAV_DIR_NAME}/{album_dir_name}/001_第1话/002.webp", "media_type": "image", "file_size": len(png_bytes)},
                                {"media_index": 2, "rel_path": f"{LOCAL_FAV_DIR_NAME}/{album_dir_name}/002_第2话/001.webp", "media_type": "image", "file_size": len(png_bytes)},
                                {"media_index": 3, "rel_path": f"{LOCAL_FAV_DIR_NAME}/{album_dir_name}/002_第2话/002.webp", "media_type": "image", "file_size": len(png_bytes)},
                            ],
                        }
                    ]
                )
            finally:
                db.close_all()

            photo_calls: list[str] = []
            img_calls: list[str] = []

            class FakeClient:
                def get_album_detail(self, aid: str):
                    return _FakeAlbumDetail(
                        aid,
                        "连载测试漫画",
                        [
                            ("60001", 1, "第1话"),
                            ("60002", 2, "第2话"),
                            ("60003", 3, "第3话 新连载"),
                        ],
                    )

                def get_photo_detail(self, pid: str, **kwargs):
                    photo_calls.append(pid)
                    return _FakePhotoDetail(
                        pid,
                        [
                            ("00001", f"https://cdn.test/{pid}/1.png"),
                            ("00002", f"https://cdn.test/{pid}/2.png"),
                        ],
                    )

                def get_jm_image(self, url: str):
                    img_calls.append(url)
                    return _FakeImgResp(png_bytes, 200)

            events: list[tuple[str, dict]] = []
            adapter = JmClientAdapter(cfg, client=FakeClient())
            decoder = JmImageDecoder(max_workers=2, ffmpeg_bin=None)
            spider = JMComicSpider(
                cfg=cfg,
                db_path=db_path,
                plugin_dir=tmp,
                mode="update",
                adapter=adapter,
                decoder=decoder,
                emit_fn=lambda ev, data: events.append((ev, data)),
            )

            try:
                stats = await spider.run()
            finally:
                decoder.close()

            # 严禁重复拉取或重下第 1、2 话，仅下载第 3 话
            self.assertEqual(photo_calls, ["60003"])
            self.assertEqual(len(img_calls), 2)
            self.assertTrue(all("/60003/" in u for u in img_calls))
            self.assertEqual(stats["skipped"], 4)
            self.assertEqual(stats["downloaded"], 2)

            ch3_dir = os.path.join(lib, LOCAL_FAV_DIR_NAME, album_dir_name, "003_第3话 新连载")
            self.assertEqual(sorted(os.listdir(ch3_dir)), ["001.webp", "002.webp"])

            batch_items = [d["items"][0] for ev, d in events if ev == "works_batch"]
            final_work = batch_items[-1]
            self.assertTrue(final_work["extra_metadata"]["download_completed"])
            self.assertEqual(final_work["extra_metadata"]["episode_count"], 3)
            self.assertEqual(len(final_work["extra_metadata"]["chapters"]), 3)
            self.assertEqual([m["media_index"] for m in final_work["media_files"]], [0, 1, 2, 3, 4, 5])

    async def test_05_local_to_account_fav_atomic_move_and_db_creator_update(self) -> None:
        """同一本子先在本地收藏后被账号收藏：原子迁移目录、原地更新 works.creator_id 与路径且不重复回写本地收藏。"""
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            db_path = os.path.join(tmp, "jmcomic.db")
            album_dir_name = format_album_dir("迁移测试本", "70001")
            old_album_dir = os.path.join(lib, LOCAL_FAV_DIR_NAME, album_dir_name)
            os.makedirs(old_album_dir, exist_ok=True)
            png_bytes = _make_png_bytes(20, 20)
            for fn in ("001.webp", "002.webp"):
                with open(os.path.join(old_album_dir, fn), "wb") as f:
                    f.write(png_bytes)

            # 预写入本地收藏库记录
            db = MediaDatabase(db_path, library_root=lib, capabilities=_jm_caps())
            try:
                local_cid = db.upsert_creator_profile(
                    {
                        "source": "jmcomic",
                        "handle": LOCAL_FAV_HANDLE,
                        "display_name": LOCAL_FAV_DIR_NAME,
                        "folder_rel_path": LOCAL_FAV_DIR_NAME,
                        "group_type": "favorites",
                    }
                )
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "jmcomic",
                            "creator_handle": LOCAL_FAV_HANDLE,
                            "work_id": "70001",
                            "title": "迁移测试本",
                            "cover_rel_path": f"{LOCAL_FAV_DIR_NAME}/{album_dir_name}/001.webp",
                            "extra_metadata": {
                                "album_id": "70001",
                                "episode_count": 1,
                                "total_pages": 2,
                                "download_completed": True,
                            },
                            "media_files": [
                                {"media_index": 0, "rel_path": f"{LOCAL_FAV_DIR_NAME}/{album_dir_name}/001.webp", "media_type": "image", "file_size": len(png_bytes)},
                                {"media_index": 1, "rel_path": f"{LOCAL_FAV_DIR_NAME}/{album_dir_name}/002.webp", "media_type": "image", "file_size": len(png_bytes)},
                            ],
                        }
                    ]
                )
            finally:
                db.close_all()

            cfg = _base_cfg(
                lib,
                targets={"albums": ["70001"]},
                auth={"username": "tester", "password": "pw_move_test"},
                crawler={"crawl_favorites": True, "crawl_local_targets": True},
            )

            detail_calls: list[str] = []

            class FakeClient:
                def login(self, username: str, password: str):
                    return SimpleNamespace(res_data={"uid": "100", "username": username})

                def favorite_folder(self, page: int = 1, folder_id: str = "0", username: str = ""):
                    if folder_id == "0":
                        return _FakeFavPage(
                            [],
                            total=0,
                            page_count=1,
                            folder_list=[{"FID": "77", "name": "精选本子"}],
                        )
                    if folder_id == "77":
                        return _FakeFavPage([("70001", {"name": "迁移测试本"})], total=1, page_count=1)
                    return _FakeFavPage([], total=0, page_count=1)

                def get_album_detail(self, aid: str):
                    detail_calls.append(aid)
                    return _FakeAlbumDetail(aid, "迁移测试本", [(aid, 1, "第1话")])

            events: list[tuple[str, dict]] = []
            adapter = JmClientAdapter(cfg, client=FakeClient())
            decoder = JmImageDecoder(max_workers=2, ffmpeg_bin=None)
            spider = JMComicSpider(
                cfg=cfg,
                db_path=db_path,
                plugin_dir=tmp,
                mode="update",
                adapter=adapter,
                decoder=decoder,
                emit_fn=lambda ev, data: events.append((ev, data)),
            )

            try:
                stats = await spider.run()
            finally:
                decoder.close()

            # 旧目录已迁走，新目录完整保留，且单话已完整直接快跳不重下
            new_album_dir = os.path.join(lib, "精选本子", album_dir_name)
            self.assertFalse(os.path.exists(old_album_dir))
            self.assertEqual(sorted(os.listdir(new_album_dir)), ["001.webp", "002.webp"])
            self.assertEqual(detail_calls, [])
            self.assertEqual(stats["skipped"], 2)

            # 校验数据库：仍只有 1 条 works，creator_id 已原地更新为 fav_77，路径全部更新
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            try:
                work_rows = conn.execute("SELECT * FROM works WHERE source = 'jmcomic' AND work_id = '70001'").fetchall()
                self.assertEqual(len(work_rows), 1)
                w = work_rows[0]
                self.assertNotEqual(int(w["creator_id"]), local_cid)

                new_creator = conn.execute("SELECT * FROM creators WHERE id = ?", (w["creator_id"],)).fetchone()
                self.assertEqual(new_creator["handle"], "fav_77")
                self.assertEqual(new_creator["display_name"], "精选本子")
                self.assertEqual(int(new_creator["work_count"]), 1)

                old_creator = conn.execute("SELECT * FROM creators WHERE id = ?", (local_cid,)).fetchone()
                self.assertEqual(int(old_creator["work_count"]), 0)

                self.assertEqual(w["cover_rel_path"], f"精选本子/{album_dir_name}/001.webp")
                ex_meta = json.loads(w["extra_metadata_json"])
                self.assertEqual(ex_meta["fav_fid"], "77")

                mf_paths = [
                    r["rel_path"]
                    for r in conn.execute("SELECT rel_path FROM media_files WHERE work_id = ? ORDER BY media_index", (w["id"],)).fetchall()
                ]
                self.assertEqual(
                    mf_paths,
                    [f"精选本子/{album_dir_name}/001.webp", f"精选本子/{album_dir_name}/002.webp"],
                )
            finally:
                conn.close()

            # 补充验证：目标已存在同名目录时安全合并（绝不丢已下页面）
            dup_old = os.path.join(lib, LOCAL_FAV_DIR_NAME, format_album_dir("冲突合并本", "70002"))
            dup_new = os.path.join(lib, "精选本子", format_album_dir("冲突合并本", "70002"))
            os.makedirs(dup_old, exist_ok=True)
            os.makedirs(dup_new, exist_ok=True)
            with open(os.path.join(dup_old, "001.webp"), "wb") as f:
                f.write(b"page1-old")
            with open(os.path.join(dup_old, "002.webp"), "wb") as f:
                f.write(b"page2-larger-data")
            with open(os.path.join(dup_new, "002.webp"), "wb") as f:
                f.write(b"tiny")
            with open(os.path.join(dup_new, "003.webp"), "wb") as f:
                f.write(b"page3-existing")

            moved = reconcile_album_folder_moves(
                db_path,
                lib,
                {"70002": ("77", "精选本子", "精选本子")},
            )
            self.assertEqual(moved, 1)
            self.assertFalse(os.path.exists(dup_old))
            self.assertEqual(sorted(os.listdir(dup_new)), ["001.webp", "002.webp", "003.webp"])
            with open(os.path.join(dup_new, "002.webp"), "rb") as f:
                self.assertEqual(f.read(), b"page2-larger-data")

    async def test_06_stop_signal_mid_download_preserves_saved_and_cleans_part(self) -> None:
        """下载中途收到 STOP：已落盘页不丢失、未完成页不留 .part、且绝不误标 download_completed=true。"""
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            db_path = os.path.join(tmp, "jmcomic.db")
            cfg = _base_cfg(lib, crawler={"image_concurrency": 1})
            png_bytes = _make_png_bytes(24, 24)
            album_dir = os.path.join(lib, LOCAL_FAV_DIR_NAME, format_album_dir("中途停止测试", "80001"))

            stop_event = asyncio.Event()
            events: list[tuple[str, dict]] = []

            class FakeClient:
                def get_album_detail(self, aid: str):
                    return _FakeAlbumDetail(aid, "中途停止测试", [(aid, 1, "第1话")])

                def get_photo_detail(self, pid: str, **kwargs):
                    return _FakePhotoDetail(
                        pid,
                        [
                            ("00001", "https://cdn.test/p1.png"),
                            ("00002", "https://cdn.test/p2.png"),
                            ("00003", "https://cdn.test/p3.png"),
                        ],
                    )

                def get_jm_image(self, url: str):
                    if url.endswith("p1.png"):
                        return _FakeImgResp(png_bytes, 200)
                    # 第 2 页开始时模拟磁盘残留 .part 并触发 STOP
                    os.makedirs(album_dir, exist_ok=True)
                    with open(os.path.join(album_dir, "002.webp.999.part"), "wb") as fh:
                        fh.write(b"half-written")
                    stop_event.set()
                    return _FakeImgResp(png_bytes, 200)

            adapter = JmClientAdapter(cfg, client=FakeClient(), stop_event=stop_event)
            decoder = JmImageDecoder(max_workers=2, ffmpeg_bin=None)
            spider = JMComicSpider(
                cfg=cfg,
                db_path=db_path,
                plugin_dir=tmp,
                adapter=adapter,
                decoder=decoder,
                stop_event=stop_event,
                emit_fn=lambda ev, data: events.append((ev, data)),
            )

            try:
                with self.assertRaises(asyncio.CancelledError):
                    await download_single_album(
                        spider=spider,
                        adapter=adapter,
                        decoder=decoder,
                        album_id="80001",
                        fid="",
                        fav_name=LOCAL_FAV_DIR_NAME,
                        fav_dir=LOCAL_FAV_DIR_NAME,
                        is_local=True,
                        local_state=None,
                        disk_index={},
                        mode="update",
                        stop_event=stop_event,
                        emit_fn=spider.emit_fn,
                    )
            finally:
                decoder.close()

            # 第 1 页必须完整保留，所有 .part/.tmp 必须清理干净
            files = sorted(os.listdir(album_dir))
            self.assertIn("001.webp", files)
            self.assertGreater(os.path.getsize(os.path.join(album_dir, "001.webp")), 0)
            self.assertFalse(any(f.endswith(".part") or f.endswith(".tmp") for f in files))

            file_saved_events = [d for ev, d in events if ev == "file_saved"]
            self.assertGreaterEqual(len(file_saved_events), 1)
            self.assertTrue(file_saved_events[0]["rel_path"].endswith("001.webp"))

            batch_events = [d for ev, d in events if ev == "works_batch"]
            self.assertTrue(batch_events)
            last_work = batch_events[-1]["items"][0]
            self.assertFalse(last_work["extra_metadata"]["download_completed"])
            self.assertGreaterEqual(len(last_work["media_files"]), 1)

    async def test_07_rate_limit_429_backoff_and_auth_fail_fast_with_secret_redaction(self) -> None:
        """429 限流指数退避重试成功；账号密码错误不可重试快速失败；异常与日志零明文密码/Cookie。"""
        secret_pwd = "MySuperSecretPwd!987"
        secret_avs = "avs_secret_token_xyz789"
        cfg = _base_cfg(
            "",
            auth={
                "username": "demo_user",
                "password": secret_pwd,
                "cookies": f"AVS={secret_avs}; theme=dark",
            },
        )

        # 1) 429 限流退避重试
        rl_attempts = 0
        sleep_durations: list[float] = []

        class _RateLimitClient:
            def get_album_detail(self, aid: str):
                nonlocal rl_attempts
                rl_attempts += 1
                if rl_attempts < 3:
                    raise RuntimeError("HTTP 429 Too Many Requests")
                return _FakeAlbumDetail(aid, "限流恢复本", [(aid, 1, "第1话")])

        async def _record_sleep(seconds: float, stop_event=None) -> None:
            sleep_durations.append(seconds)

        adapter_rl = JmClientAdapter(
            cfg,
            client=_RateLimitClient(),
            max_app_retries=3,
            rate_limit_base_delay=0.2,
        )
        with patch("plugins.jmcomic.client_adapter._cancellable_sleep", side_effect=_record_sleep):
            detail = await adapter_rl.get_album_detail("12345")
        self.assertEqual(detail.name, "限流恢复本")
        self.assertEqual(rl_attempts, 3)
        self.assertEqual(len(sleep_durations), 2)
        # 指数退避：第 2 次基准 (0.4s) >= 第 1 次基准 (0.2s)
        self.assertGreaterEqual(sleep_durations[0], 0.2)
        self.assertGreaterEqual(sleep_durations[1], 0.4)

        # 超过最大重试次数后抛出 JmRateLimitError
        class _Always429Client:
            def get_jm_image(self, url: str):
                return _FakeImgResp(b"", 429)

        adapter_429 = JmClientAdapter(
            cfg,
            client=_Always429Client(),
            max_app_retries=1,
            rate_limit_base_delay=0.01,
        )
        with patch("plugins.jmcomic.client_adapter._cancellable_sleep", side_effect=_record_sleep):
            with self.assertRaises(JmRateLimitError):
                await adapter_429.download_image_bytes("https://cdn.test/img.webp")

        # 2) 账号密码错误不可重试快速失败 + 脱敏
        login_calls = 0

        class _BadAuthClient:
            def login(self, username: str, password: str):
                nonlocal login_calls
                login_calls += 1
                raise RuntimeError(f"Login failed: invalid password={password} Cookie: AVS={secret_avs}")

        adapter_auth = JmClientAdapter(cfg, client=_BadAuthClient(), max_app_retries=3)
        with self.assertRaises(JmAuthError) as ctx_auth:
            await adapter_auth.ensure_logged_in()
        # 严禁对鉴权失败发起重试
        self.assertEqual(login_calls, 1)
        err_text = str(ctx_auth.exception)
        self.assertNotIn(secret_pwd, err_text)
        self.assertNotIn(secret_avs, err_text)
        self.assertIn("[REDACTED]", err_text)

        # sync_collects 同样脱敏且不泄露凭据
        with self.assertRaises(RuntimeError) as ctx_sync:
            await sync_collects(
                cfg,
                Path(PROJECT_ROOT) / "plugins" / "jmcomic",
                client_factory=lambda _c: _BadAuthClient(),
            )
        self.assertNotIn(secret_pwd, str(ctx_sync.exception))
        self.assertNotIn(secret_avs, str(ctx_sync.exception))

        # Spider 登录失败写入日志时也不得泄露任何明文密码/Cookie
        with tempfile.TemporaryDirectory() as tmp:
            cfg_spider = _base_cfg(
                os.path.join(tmp, "lib"),
                auth=dict(cfg["auth"]),
                crawler={"crawl_favorites": True, "crawl_local_targets": False},
            )
            captured_logs: list[str] = []

            def _capture_error(source: str, category: str, msg: str, *args, **kwargs):
                captured_logs.append(f"{source}:{category}:{msg}")

            spider = JMComicSpider(
                cfg=cfg_spider,
                db_path=os.path.join(tmp, "jm.db"),
                plugin_dir=tmp,
                adapter=JmClientAdapter(cfg_spider, client=_BadAuthClient(), max_app_retries=2),
                decoder=JmImageDecoder(max_workers=1, ffmpeg_bin=None),
            )
            try:
                with patch.object(phanes_logger, "error", side_effect=_capture_error):
                    await spider.run()
            finally:
                spider.close()

            self.assertTrue(captured_logs)
            joined_logs = "\n".join(captured_logs)
            self.assertNotIn(secret_pwd, joined_logs)
            self.assertNotIn(secret_avs, joined_logs)
            self.assertEqual(redact_secrets(f"password={secret_pwd}; AVS={secret_avs}", cfg).count("[REDACTED]"), 2)

    def test_08_multi_plugin_core_hooks_zero_sys_modules_pollution(self) -> None:
        """全量 6 个插件（含 jmcomic）并行加载 core_hooks：sys.path 不变且同名模块零 sys.modules 污染。"""
        clear_hook_cache()
        sys_path_before = list(sys.path)
        sentinel_names = (
            "config",
            "parser",
            "spider",
            "chrome",
            "cdp_client",
            "client_adapter",
            "image_decoder",
            "fav_sync",
            "album_downloader",
        )
        had_before = {name: (name in sys.modules) for name in sentinel_names}

        plugin_ids = ("twitter", "pixiv", "ehentai", "douyin", "hunter", "jmcomic")
        loaded = {}
        for pid in plugin_ids:
            hooks = load_plugin_hooks_by_id(pid)
            self.assertIsNone(hooks.load_error, f"{pid} hook load failed: {hooks.load_error}")
            self.assertIsNotNone(hooks.module, f"{pid} hook module is None")
            self.assertEqual(hooks.module.__name__, f"plugins.{pid}.core_hooks")
            loaded[pid] = hooks

        jm = loaded["jmcomic"]
        for fn_name in ("normalize_config", "resolve_targets", "resolve_folder_role", "sync_collects", "unfavorite_work"):
            self.assertTrue(jm.has(fn_name), f"jmcomic core_hooks 缺少 {fn_name}")

        self.assertEqual(sys.path, sys_path_before)
        for name in sentinel_names:
            if not had_before[name]:
                self.assertNotIn(name, sys.modules, f"顶层同名模块 {name} 被污染进 sys.modules")

    def test_09_curl_cffi_postman_routes_trust_env_to_session_init(self) -> None:
        """PhanesCurlCffiPostman 应将 trust_env 传入 Session.__init__ 而非 Session.request，覆盖三种代理配置。"""
        from unittest.mock import patch
        from jmcomic import JmOption
        from plugins.jmcomic.client_adapter import PhanesCurlCffiPostman, build_jm_option_dict

        cases = [
            # (proxy, use_system_proxy, expected_trust_env, expected_proxies_mode)
            ("http://127.0.0.1:7890", True, False, {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}),
            ("", False, False, None),
            ("", True, True, "system"),
        ]

        for proxy, use_sys, expected_trust_env, expected_proxies in cases:
            cfg = _base_cfg("")
            cfg["network"]["proxy"] = proxy
            cfg["network"]["use_system_proxy"] = use_sys

            opt_dict = build_jm_option_dict(cfg)
            self.assertEqual(opt_dict["client"]["postman"]["type"], PhanesCurlCffiPostman.postman_key)
            self.assertEqual(opt_dict["client"]["postman"]["meta_data"]["trust_env"], expected_trust_env)
            if expected_proxies == "system":
                self.assertNotIn("proxies", opt_dict["client"]["postman"]["meta_data"])
            else:
                self.assertEqual(opt_dict["client"]["postman"]["meta_data"]["proxies"], expected_proxies)

            option = JmOption.construct(opt_dict)
            client = option.new_jm_client()
            postman = client.postman
            self.assertIsInstance(postman, PhanesCurlCffiPostman)

            captured: dict[str, Any] = {}

            class _FakeSession:
                def __init__(self, **kwargs: Any) -> None:
                    captured["init_kwargs"] = dict(kwargs)

                def __enter__(self) -> "_FakeSession":
                    return self

                def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
                    return None

                def request(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
                    if "trust_env" in kwargs:
                        raise TypeError("Session.request() got an unexpected keyword argument 'trust_env'")
                    captured["method"] = method
                    captured["url"] = url
                    captured["request_kwargs"] = dict(kwargs)
                    return {"ok": True}

            with patch("curl_cffi.requests.Session", _FakeSession):
                res_get = postman.get("https://example.invalid/setting", headers={"X-Test": "1"})
                self.assertEqual(res_get, {"ok": True})
                self.assertEqual(captured["method"], "GET")
                self.assertEqual(captured["init_kwargs"]["trust_env"], expected_trust_env)
                self.assertNotIn("trust_env", captured["request_kwargs"])
                if expected_proxies != "system":
                    self.assertEqual(captured["request_kwargs"]["proxies"], expected_proxies)
                self.assertEqual(captured["request_kwargs"]["headers"], {"X-Test": "1"})

                res_post = postman.post("https://example.invalid/login", data={"a": "1"})
                self.assertEqual(res_post, {"ok": True})
                self.assertEqual(captured["method"], "POST")
                self.assertEqual(captured["init_kwargs"]["trust_env"], expected_trust_env)
                self.assertNotIn("trust_env", captured["request_kwargs"])


if __name__ == "__main__":
    unittest.main()
