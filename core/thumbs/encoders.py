"""WebP 缩略图与画师头像编码器 (core/thumbs/encoders.py)。"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import shutil
import subprocess
import tempfile
import time
from typing import Callable

logger = logging.getLogger(__name__)

_ffmpeg_bin_cache: str | None = None
_STDERR_TAIL_LIMIT = 4096


def get_ffmpeg_bin() -> str | None:
    """惰性定位并缓存本机 ffmpeg 可执行文件路径（仅缓存有效路径，避免永久锁定 None）。"""
    global _ffmpeg_bin_cache
    if _ffmpeg_bin_cache:
        if os.path.isfile(_ffmpeg_bin_cache):
            return _ffmpeg_bin_cache
        _ffmpeg_bin_cache = None
    found = shutil.which("ffmpeg")
    if found:
        _ffmpeg_bin_cache = found
    return found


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


def _build_video_thumb_attempts(
    ffmpeg_bin: str,
    src_path: str,
    target_height: int,
    webp_tmp_path: str,
    png_tmp_path: str,
) -> list[tuple[str, list[str], str, float]]:
    h = max(16, int(target_height))
    vf_webp = (
        f"scale=-2:'min({h},ih)':flags=fast_bilinear,"
        "pad=ceil(iw/2)*2:ceil(ih/2)*2,format=yuv420p"
    )
    vf_png = f"scale=-2:'min({h},ih)',format=rgb24"
    base = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y"]
    return [
        (
            "seek_webp",
            [
                *base,
                "-ss",
                "0.15",
                "-i",
                src_path,
                "-map",
                "0:v:0",
                "-an",
                "-sn",
                "-dn",
                "-frames:v",
                "1",
                "-vf",
                vf_webp,
                "-pix_fmt",
                "yuv420p",
                "-vcodec",
                "libwebp",
                "-lossless",
                "0",
                "-q:v",
                "82",
                webp_tmp_path,
            ],
            webp_tmp_path,
            6.0,
        ),
        (
            "first_frame_webp",
            [
                *base,
                "-i",
                src_path,
                "-map",
                "0:v:0",
                "-an",
                "-sn",
                "-dn",
                "-frames:v",
                "1",
                "-vf",
                vf_webp,
                "-pix_fmt",
                "yuv420p",
                "-vcodec",
                "libwebp",
                "-lossless",
                "0",
                "-q:v",
                "82",
                webp_tmp_path,
            ],
            webp_tmp_path,
            8.0,
        ),
        (
            "first_frame_png",
            [
                *base,
                "-i",
                src_path,
                "-map",
                "0:v:0",
                "-an",
                "-sn",
                "-dn",
                "-frames:v",
                "1",
                "-vf",
                vf_png,
                "-vcodec",
                "png",
                png_tmp_path,
            ],
            png_tmp_path,
            8.0,
        ),
    ]


def _convert_png_file_to_webp_bytes(png_path: str) -> bytes:
    from PIL import Image

    with Image.open(png_path) as im:
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGB")
        buf = io.BytesIO()
        im.save(buf, format="WEBP", quality=82, method=1)
        return buf.getvalue()


def _safe_remove_file(path: str) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _decode_stderr_tail(data: bytes | bytearray | None) -> str:
    if not data:
        return ""
    tail = bytes(data[-_STDERR_TAIL_LIMIT:])
    return tail.decode("utf-8", errors="ignore").strip()


def _encode_video_thumb_with_status_sync(
    src_path: str,
    target_height: int = 420,
    fallback_w: int = 1280,
    fallback_h: int = 720,
) -> tuple[bytes, bool]:
    ffmpeg_bin = _resolve_ffmpeg_bin()
    if ffmpeg_bin:
        fd, webp_tmp_path = tempfile.mkstemp(prefix="phanes_vthumb_", suffix=".webp")
        os.close(fd)
        png_tmp_path = ""
        last_stage = ""
        last_rc: int | str | None = None
        last_stderr = ""
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            placeholder_png = "__lazy_png__"
            attempts = _build_video_thumb_attempts(
                ffmpeg_bin, src_path, target_height, webp_tmp_path, placeholder_png
            )
            for stage, cmd, out_path, stage_timeout in attempts:
                last_stage = stage
                if out_path == placeholder_png:
                    pfd, png_tmp_path = tempfile.mkstemp(prefix="phanes_vthumb_", suffix=".png")
                    os.close(pfd)
                    out_path = png_tmp_path
                    cmd = [*cmd[:-1], png_tmp_path]
                else:
                    try:
                        with open(out_path, "wb"):
                            pass
                    except OSError:
                        pass
                try:
                    proc = subprocess.run(
                        cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        timeout=stage_timeout,
                        check=False,
                        creationflags=creationflags,
                    )
                    last_rc = proc.returncode
                    last_stderr = _decode_stderr_tail(proc.stderr)
                    if proc.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
                        if stage == "first_frame_png":
                            data = _convert_png_file_to_webp_bytes(out_path)
                        else:
                            with open(out_path, "rb") as f:
                                data = f.read()
                        if data:
                            return data, False
                except Exception as exc:
                    last_rc = type(exc).__name__
                    last_stderr = str(exc)
                    continue
            logger.warning(
                "video thumb sync extraction failed for %s (stage=%s, rc=%s, stderr=%s)",
                src_path,
                last_stage,
                last_rc,
                last_stderr[:500],
            )
        finally:
            _safe_remove_file(webp_tmp_path)
            _safe_remove_file(png_tmp_path)

    return _encode_video_fallback_poster_bytes(fallback_w, fallback_h), True


def _encode_video_thumb_bytes_sync(
    src_path: str,
    target_height: int = 420,
    fallback_w: int = 1280,
    fallback_h: int = 720,
) -> bytes:
    data, _is_fallback = _encode_video_thumb_with_status_sync(
        src_path, target_height, fallback_w, fallback_h
    )
    return data


def _is_aborted(abort_check: Callable[[], bool] | None) -> bool:
    if abort_check is None:
        return False
    try:
        return bool(abort_check())
    except Exception:
        return False


async def _read_stderr_tail(stream: asyncio.StreamReader | None) -> bytearray:
    buf = bytearray()
    if stream is None:
        return buf
    try:
        while True:
            chunk = await stream.read(1024)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > _STDERR_TAIL_LIMIT * 2:
                del buf[:-_STDERR_TAIL_LIMIT]
    except Exception:
        pass
    return buf


async def _terminate_subprocess_safely(
    proc: asyncio.subprocess.Process,
    wait_task: asyncio.Task[int],
    stderr_task: asyncio.Task[bytearray] | None = None,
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
    if stderr_task is not None:
        if not stderr_task.done():
            stderr_task.cancel()
            try:
                await asyncio.wait_for(stderr_task, timeout=0.25)
            except BaseException:
                pass
        elif not stderr_task.cancelled():
            try:
                stderr_task.exception()
            except Exception:
                pass


async def _encode_video_thumb_with_status_async(
    src_path: str,
    target_height: int = 420,
    fallback_w: int = 1280,
    fallback_h: int = 720,
    *,
    abort_check: Callable[[], bool] | None = None,
    attempt_timeout: float | None = None,
    poll_interval: float = 0.05,
) -> tuple[bytes, bool]:
    """异步可取消三级视频缩略图编码：不占线程池，支持 50ms 轮询 abort_check 秒杀 ffmpeg。"""
    if _is_aborted(abort_check):
        raise asyncio.CancelledError()
    ffmpeg_bin = _resolve_ffmpeg_bin()
    if not ffmpeg_bin:
        logger.warning("video thumb skipped: ffmpeg not found for %s", src_path)
        return _encode_video_fallback_poster_bytes(fallback_w, fallback_h), True

    fd, webp_tmp_path = tempfile.mkstemp(prefix="phanes_vthumb_", suffix=".webp")
    os.close(fd)
    png_tmp_path = ""
    step_interval = max(0.005, float(poll_interval))
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    last_stage = ""
    last_rc: int | str | None = None
    last_stderr = ""
    loop = asyncio.get_running_loop()
    try:
        placeholder_png = "__lazy_png__"
        attempts = _build_video_thumb_attempts(
            ffmpeg_bin, src_path, target_height, webp_tmp_path, placeholder_png
        )
        for stage, cmd, out_path, default_timeout in attempts:
            if _is_aborted(abort_check):
                raise asyncio.CancelledError()
            last_stage = stage
            per_attempt_timeout = (
                max(0.05, float(attempt_timeout))
                if attempt_timeout is not None
                else default_timeout
            )
            if out_path == placeholder_png:
                pfd, png_tmp_path = tempfile.mkstemp(prefix="phanes_vthumb_", suffix=".png")
                os.close(pfd)
                out_path = png_tmp_path
                cmd = [*cmd[:-1], png_tmp_path]
            else:
                try:
                    with open(out_path, "wb"):
                        pass
                except OSError:
                    pass
            proc: asyncio.subprocess.Process | None = None
            wait_task: asyncio.Task[int] | None = None
            stderr_task: asyncio.Task[bytearray] | None = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                    creationflags=creationflags,
                )
                wait_task = asyncio.create_task(proc.wait())
                stderr_task = asyncio.create_task(_read_stderr_tail(proc.stderr))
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
                    last_rc = "timeout"
                    await _terminate_subprocess_safely(proc, wait_task, stderr_task)
                    continue
                if _is_aborted(abort_check):
                    raise asyncio.CancelledError()
                try:
                    err_tail = await asyncio.wait_for(stderr_task, timeout=0.3)
                    last_stderr = _decode_stderr_tail(err_tail)
                except Exception:
                    if not stderr_task.done():
                        stderr_task.cancel()
                        try:
                            await stderr_task
                        except BaseException:
                            pass
                last_rc = proc.returncode
                if (
                    proc.returncode == 0
                    and os.path.isfile(out_path)
                    and os.path.getsize(out_path) > 0
                ):
                    if stage == "first_frame_png":
                        data = await loop.run_in_executor(
                            None, _convert_png_file_to_webp_bytes, out_path
                        )
                    else:
                        with open(out_path, "rb") as f:
                            data = f.read()
                    if data:
                        return data, False
            except asyncio.CancelledError:
                if proc is not None and wait_task is not None:
                    await _terminate_subprocess_safely(proc, wait_task, stderr_task)
                raise
            except Exception as exc:
                last_rc = type(exc).__name__
                last_stderr = str(exc)
                if proc is not None and wait_task is not None:
                    await _terminate_subprocess_safely(proc, wait_task, stderr_task)
                continue
        logger.warning(
            "video thumb async extraction failed for %s (stage=%s, rc=%s, stderr=%s)",
            src_path,
            last_stage,
            last_rc,
            last_stderr[:500],
        )
    finally:
        _safe_remove_file(webp_tmp_path)
        _safe_remove_file(png_tmp_path)

    if _is_aborted(abort_check):
        raise asyncio.CancelledError()
    return _encode_video_fallback_poster_bytes(fallback_w, fallback_h), True


async def _encode_video_thumb_bytes_async(
    src_path: str,
    target_height: int = 420,
    fallback_w: int = 1280,
    fallback_h: int = 720,
    *,
    abort_check: Callable[[], bool] | None = None,
    attempt_timeout: float | None = None,
    poll_interval: float = 0.05,
) -> bytes:
    data, _is_fallback = await _encode_video_thumb_with_status_async(
        src_path,
        target_height,
        fallback_w,
        fallback_h,
        abort_check=abort_check,
        attempt_timeout=attempt_timeout,
        poll_interval=poll_interval,
    )
    return data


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
