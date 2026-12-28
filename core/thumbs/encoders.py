"""WebP 缩略图与画师头像编码器 (core/thumbs/encoders.py)。"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import shutil
import subprocess
import tempfile
import time
from typing import Callable


_FFMPEG_BIN_UNSET = object()
_ffmpeg_bin_cache: str | None | object = _FFMPEG_BIN_UNSET


def get_ffmpeg_bin() -> str | None:
    """惰性定位并缓存本机 ffmpeg 可执行文件路径（避免模块导入期扫描 PATH）。"""
    global _ffmpeg_bin_cache
    if _ffmpeg_bin_cache is _FFMPEG_BIN_UNSET:
        _ffmpeg_bin_cache = shutil.which("ffmpeg")
    return _ffmpeg_bin_cache  # type: ignore[return-value]


def _resolve_ffmpeg_bin() -> str | None:
    if "FFMPEG_BIN" in globals():
        return globals()["FFMPEG_BIN"]
    return get_ffmpeg_bin()


def __getattr__(name: str) -> str | None:
    if name == "FFMPEG_BIN":
        return get_ffmpeg_bin()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _thumb_cache_key(
    full_path: str,
    target_height: int,
    *,
    file_size: int | None = None,
    file_mtime: int | None = None,
) -> str:
    norm = os.path.normcase(os.path.abspath(full_path))
    if file_size and file_size > 0 and file_mtime and file_mtime > 0:
        sig = f"{norm}|{int(file_size)}|{int(file_mtime)}|h{target_height}"
    else:
        try:
            st = os.stat(full_path)
            sig = f"{norm}|{st.st_size}|{int(st.st_mtime)}|h{target_height}"
        except OSError:
            sig = f"{norm}|h{target_height}"
    return hashlib.blake2b(sig.encode("utf-8"), digest_size=14).hexdigest()


def _encode_image_thumb_bytes_sync(src_path: str, target_height: int = 420) -> bytes:
    from PIL import Image, ImageFile, ImageOps

    ImageFile.LOAD_TRUNCATED_IMAGES = True
    Image.MAX_IMAGE_PIXELS = None

    with Image.open(src_path) as im:
        orig_w, orig_h = im.size
        if orig_h > target_height * 2:
            scale_hint = max(1, orig_h // (target_height * 2))
            try:
                im.draft("RGB", (max(1, orig_w // scale_hint), max(1, orig_h // scale_hint)))
            except Exception:
                pass

        im = ImageOps.exif_transpose(im)
        if getattr(im, "is_animated", False):
            im.seek(0)

        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if "A" in im.mode else "RGB")

        w, h = im.size
        if w <= 0 or h <= 0:
            w, h = 420, 420

        new_h = min(h, target_height)
        new_w = max(1, int(round(w * (new_h / h))))
        max_w = target_height * 4
        if new_w > max_w:
            new_h = max(1, int(round(new_h * (max_w / new_w))))
            new_w = max_w

        if (new_w, new_h) != (w, h):
            im = im.resize((new_w, new_h), Image.Resampling.BILINEAR)

        buf = io.BytesIO()
        im.save(buf, format="WEBP", quality=82, method=1)
        return buf.getvalue()


def _encode_video_fallback_poster_bytes(width: int = 640, height: int = 360) -> bytes:
    from PIL import Image, ImageDraw

    h = 420
    w = max(220, min(960, int(round(h * (width / max(1, height))))))
    im = Image.new("RGB", (w, h), (30, 32, 38))
    draw = ImageDraw.Draw(im)
    cx, cy = w // 2, h // 2
    r = min(w, h) // 7
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(48, 52, 62), outline=(120, 128, 145), width=2)
    tri = [
        (cx - r // 3, cy - r // 2),
        (cx - r // 3, cy + r // 2),
        (cx + r // 2, cy),
    ]
    draw.polygon(tri, fill=(235, 238, 245))
    buf = io.BytesIO()
    im.save(buf, format="WEBP", quality=82)
    return buf.getvalue()


def _encode_video_thumb_bytes_sync(
    src_path: str,
    target_height: int = 420,
    fallback_w: int = 1280,
    fallback_h: int = 720,
) -> bytes:
    ffmpeg_bin = _resolve_ffmpeg_bin()
    if ffmpeg_bin:
        fd, tmp_path = tempfile.mkstemp(prefix="phanes_vthumb_", suffix=".webp")
        os.close(fd)
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            for seek_pos in ("0.15", "0.0"):
                cmd = [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-ss",
                    seek_pos,
                    "-i",
                    src_path,
                    "-frames:v",
                    "1",
                    "-vf",
                    f"scale=-2:'min({target_height},ih)'",
                    "-vcodec",
                    "libwebp",
                    "-lossless",
                    "0",
                    "-q:v",
                    "82",
                    tmp_path,
                ]
                proc = subprocess.run(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8,
                    check=False,
                    creationflags=creationflags,
                )
                if proc.returncode == 0 and os.path.isfile(tmp_path) and os.path.getsize(tmp_path) > 0:
                    with open(tmp_path, "rb") as f:
                        data = f.read()
                    if data:
                        return data
        except Exception:
            pass
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    return _encode_video_fallback_poster_bytes(fallback_w, fallback_h)


def _is_aborted(abort_check: Callable[[], bool] | None) -> bool:
    if abort_check is None:
        return False
    try:
        return bool(abort_check())
    except Exception:
        return False


async def _terminate_subprocess_safely(
    proc: asyncio.subprocess.Process,
    wait_task: asyncio.Task[int],
) -> None:
    """Windows 清理顺序铁律：先 kill 并等待进程退出释放文件句柄，再删除临时文件。"""
    if proc.returncode is None:
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass
    if not wait_task.done():
        try:
            await asyncio.wait_for(asyncio.shield(wait_task), timeout=1.5)
        except Exception:
            pass
    if not wait_task.done():
        wait_task.cancel()
        try:
            await wait_task
        except BaseException:
            pass
    elif not wait_task.cancelled():
        try:
            wait_task.exception()
        except Exception:
            pass


async def _encode_video_thumb_bytes_async(
    src_path: str,
    target_height: int = 420,
    fallback_w: int = 1280,
    fallback_h: int = 720,
    *,
    abort_check: Callable[[], bool] | None = None,
    attempt_timeout: float = 4.5,
    poll_interval: float = 0.05,
) -> bytes:
    """异步可取消视频缩略图编码：不占线程池，支持 50ms 轮询 abort_check 秒杀 ffmpeg。"""
    if _is_aborted(abort_check):
        raise asyncio.CancelledError()
    ffmpeg_bin = _resolve_ffmpeg_bin()
    if not ffmpeg_bin:
        return _encode_video_fallback_poster_bytes(fallback_w, fallback_h)

    fd, tmp_path = tempfile.mkstemp(prefix="phanes_vthumb_", suffix=".webp")
    os.close(fd)
    step_interval = max(0.005, float(poll_interval))
    per_attempt_timeout = max(0.05, float(attempt_timeout))
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        for seek_pos in ("0.15", "0.0"):
            if _is_aborted(abort_check):
                raise asyncio.CancelledError()
            cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                seek_pos,
                "-i",
                src_path,
                "-frames:v",
                "1",
                "-vf",
                f"scale=-2:'min({target_height},ih)'",
                "-vcodec",
                "libwebp",
                "-lossless",
                "0",
                "-q:v",
                "82",
                tmp_path,
            ]
            proc: asyncio.subprocess.Process | None = None
            wait_task: asyncio.Task[int] | None = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    creationflags=creationflags,
                )
                wait_task = asyncio.create_task(proc.wait())
                deadline = time.monotonic() + per_attempt_timeout
                timed_out = False
                while not wait_task.done():
                    if _is_aborted(abort_check):
                        raise asyncio.CancelledError()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    done, _ = await asyncio.wait(
                        {wait_task}, timeout=min(step_interval, remaining)
                    )
                    if done:
                        break
                if timed_out or proc.returncode is None:
                    await _terminate_subprocess_safely(proc, wait_task)
                    continue
                if _is_aborted(abort_check):
                    raise asyncio.CancelledError()
                if (
                    proc.returncode == 0
                    and os.path.isfile(tmp_path)
                    and os.path.getsize(tmp_path) > 0
                ):
                    with open(tmp_path, "rb") as f:
                        data = f.read()
                    if data:
                        return data
            except asyncio.CancelledError:
                if proc is not None and wait_task is not None:
                    await _terminate_subprocess_safely(proc, wait_task)
                raise
            except Exception:
                if proc is not None and wait_task is not None:
                    await _terminate_subprocess_safely(proc, wait_task)
                continue
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    if _is_aborted(abort_check):
        raise asyncio.CancelledError()
    return _encode_video_fallback_poster_bytes(fallback_w, fallback_h)


def _encode_square_avatar_bytes_sync(src: str | bytes, size: int = 160) -> bytes:
    from PIL import Image, ImageOps

    opener = io.BytesIO(src) if isinstance(src, (bytes, bytearray)) else src
    with Image.open(opener) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGB")
        w, h = im.size
        side = min(w, h)
        left = max(0, (w - side) // 2)
        top = max(0, min(h - side, int((h - side) * 0.2)))
        cropped = im.crop((left, top, left + side, top + side)).resize(
            (size, size), Image.Resampling.LANCZOS
        )
        buf = io.BytesIO()
        cropped.save(buf, format="WEBP", quality=86)
        return buf.getvalue()
