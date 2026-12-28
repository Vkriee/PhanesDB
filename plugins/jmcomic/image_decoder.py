"""JMComic 图像魔数校验、高画质解混淆与 GIF 转 MP4 模块 (plugins/jmcomic/image_decoder.py)。

职责：
1. 魔数校验：拦截 0 字节响应与 HTML/文本错误页，严禁坏图落盘
2. 静态图解混淆：按 `scramble_id` + `JmImageTool.get_num` / `decode_image` 在有界线程池重组还原，
   支持高画质 WebP（quality=95）、无损 PNG、高画质 JPG（quality=95），严格 `.part` + `os.replace` 原子落盘
3. GIF 动图转码：复用 `core.thumbs.FFMPEG_BIN`，`asyncio.Semaphore(2)` 并发限流异步转码高清 MP4，
   取消/超时立杀子进程并清理 `.part.mp4`；无 FFmpeg 或关闭开关时自动降级原子保存原 `.gif`
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
import os
import subprocess
import tempfile
import threading
import uuid
from typing import Any

from jmcomic import JmImageTool
from PIL import Image

from core.thumbs import FFMPEG_BIN

_SUPPORTED_IMAGE_FORMATS = ("webp", "png", "jpg")


class InvalidImageDataError(ValueError):
    """响应字节未通过图像魔数或完整性校验（通常为 HTML 拦截页或截断包）。"""


@dataclass(slots=True)
class ImageDecodeResult:
    path: str
    media_type: str  # "image" | "gif" | "video"
    file_size: int
    width: int
    height: int
    converted_from_gif: bool = False


def _safe_remove(path: str) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def detect_image_format(data: bytes) -> str | None:
    """依据文件头魔数识别图像格式；返回 'jpeg' | 'png' | 'webp' | 'gif'，无效返回 None。"""
    if not data or len(data) < 12:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def _compute_scramble_num(scramble_id: Any, aid: Any, filename_without_suffix: str) -> int:
    if scramble_id is None or str(scramble_id).strip() == "":
        return 0
    try:
        return int(JmImageTool.get_num(scramble_id, aid, filename_without_suffix))
    except Exception:
        return 0


def _atomic_write_bytes(data: bytes, target_path: str) -> int:
    os.makedirs(os.path.dirname(os.path.abspath(target_path)), exist_ok=True)
    tmp_path = f"{target_path}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.part"
    try:
        with open(tmp_path, "wb") as f:
            f.write(data)
            f.flush()
        size = os.path.getsize(tmp_path)
        if size <= 0:
            raise InvalidImageDataError("写入目标文件后字节数为 0")
        os.replace(tmp_path, target_path)
        return int(size)
    except BaseException:
        _safe_remove(tmp_path)
        raise


def _probe_gif_dimensions(raw_bytes: bytes) -> tuple[int, int]:
    try:
        with Image.open(BytesIO(raw_bytes)) as img:
            return int(img.width), int(img.height)
    except Exception:
        return 0, 0


def _decode_and_save_static_sync(
    raw_bytes: bytes,
    *,
    output_dir: str,
    stem: str,
    filename_without_suffix: str,
    aid: str,
    scramble_id: str,
    image_format: str = "webp",
    webp_quality: int = 95,
) -> ImageDecodeResult:
    fmt = detect_image_format(raw_bytes)
    if fmt is None:
        raise InvalidImageDataError("响应数据未通过图像魔数校验（可能为空包或 HTML 拦截页）")
    if fmt == "gif":
        raise InvalidImageDataError("静态图管线收到 GIF 数据，应路由至动图管线")

    out_fmt = str(image_format or "webp").strip().lower()
    if out_fmt not in _SUPPORTED_IMAGE_FORMATS:
        out_fmt = "webp"
    quality = max(60, min(100, int(webp_quality or 95)))
    ext = "jpg" if out_fmt == "jpg" else out_fmt
    target_path = os.path.join(output_dir, f"{stem}.{ext}")
    os.makedirs(os.path.abspath(output_dir), exist_ok=True)

    num = _compute_scramble_num(scramble_id, aid, filename_without_suffix)

    try:
        img_src = Image.open(BytesIO(raw_bytes))
        img_src.load()
    except Exception as exc:
        raise InvalidImageDataError(f"图像解码失败或数据已损坏: {exc}") from exc

    img_final: Image.Image | None = None
    tmp_path = f"{target_path}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.part"
    try:
        if num > 0:
            if img_src.mode not in ("RGB", "RGBA"):
                converted = img_src.convert("RGB")
                img_src.close()
                img_src = converted
            img_final = JmImageTool.decode_image(num, img_src)
        else:
            img_final = img_src

        if out_fmt == "jpg":
            if img_final.mode != "RGB":
                rgb_img = img_final.convert("RGB")
                if img_final is not img_src:
                    img_final.close()
                img_final = rgb_img
        elif out_fmt == "webp":
            if img_final.mode not in ("RGB", "RGBA"):
                rgb_img = img_final.convert("RGB")
                if img_final is not img_src:
                    img_final.close()
                img_final = rgb_img
        elif out_fmt == "png":
            if img_final.mode not in ("RGB", "RGBA", "L", "LA"):
                rgb_img = img_final.convert("RGBA")
                if img_final is not img_src:
                    img_final.close()
                img_final = rgb_img

        width, height = int(img_final.width), int(img_final.height)
        if width <= 0 or height <= 0:
            raise InvalidImageDataError("图像宽高无效")

        if out_fmt == "webp":
            img_final.save(tmp_path, format="WEBP", quality=quality, method=4)
        elif out_fmt == "png":
            img_final.save(tmp_path, format="PNG")
        else:
            img_final.save(tmp_path, format="JPEG", quality=quality, subsampling=0)

        if not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) <= 0:
            raise InvalidImageDataError("保存后图像文件为空")

        file_size = int(os.path.getsize(tmp_path))
        os.replace(tmp_path, target_path)
        return ImageDecodeResult(
            path=target_path,
            media_type="image",
            file_size=file_size,
            width=width,
            height=height,
            converted_from_gif=False,
        )
    except BaseException:
        _safe_remove(tmp_path)
        raise
    finally:
        if img_final is not None and img_final is not img_src:
            try:
                img_final.close()
            except Exception:
                pass
        try:
            img_src.close()
        except Exception:
            pass


def _build_gif_to_mp4_cmd(ffmpeg_bin: str, input_gif: str, tmp_mp4: str) -> list[str]:
    return [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        input_gif,
        "-vf",
        "pad=ceil(iw/2)*2:ceil(ih/2)*2",
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        "-crf",
        "18",
        tmp_mp4,
    ]


async def convert_gif_bytes_to_mp4_async(
    gif_bytes: bytes,
    output_mp4: str,
    *,
    ffmpeg_bin: str | None = FFMPEG_BIN,
    timeout: float = 120.0,
) -> ImageDecodeResult:
    """
    将 GIF 原始字节通过本机 FFmpeg 异步转码为高清 MP4（偶数宽高补齐 + faststart）；
    - 无 FFmpeg 时自动降级原子保存为同目录 `.gif`
    - 遇取消或超时立即 kill FFmpeg 子进程并清理 `.part.mp4`
    """
    if detect_image_format(gif_bytes) != "gif":
        raise InvalidImageDataError("GIF 动图数据未通过魔数校验")

    width, height = await asyncio.to_thread(_probe_gif_dimensions, gif_bytes)
    out_dir = os.path.dirname(os.path.abspath(output_mp4))
    os.makedirs(out_dir, exist_ok=True)

    if not ffmpeg_bin or not os.path.isfile(ffmpeg_bin):
        gif_path = os.path.splitext(output_mp4)[0] + ".gif"
        fsize = await asyncio.to_thread(_atomic_write_bytes, gif_bytes, gif_path)
        return ImageDecodeResult(
            path=gif_path,
            media_type="gif",
            file_size=fsize,
            width=width,
            height=height,
            converted_from_gif=False,
        )

    tmp_mp4 = f"{output_mp4}.{os.getpid()}.{uuid.uuid4().hex[:6]}.part.mp4"
    with tempfile.TemporaryDirectory(prefix="jm_gif_") as tmpdir:
        tmp_gif = os.path.join(tmpdir, "input.gif")
        await asyncio.to_thread(_atomic_write_bytes, gif_bytes, tmp_gif)
        cmd = _build_gif_to_mp4_cmd(ffmpeg_bin, tmp_gif, tmp_mp4)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=creationflags,
        )
        try:
            _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            _safe_remove(tmp_mp4)
            if isinstance(exc, asyncio.TimeoutError):
                raise RuntimeError(f"FFmpeg 转换 GIF 为 MP4 超时 ({timeout:.0f}s)") from exc
            raise
        except BaseException:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            _safe_remove(tmp_mp4)
            raise

        if proc.returncode != 0 or not os.path.isfile(tmp_mp4) or os.path.getsize(tmp_mp4) <= 0:
            err_msg = (stderr_bytes or b"").decode("utf-8", errors="ignore").strip()
            _safe_remove(tmp_mp4)
            raise RuntimeError(f"FFmpeg 转换 GIF 为 MP4 失败: {err_msg or proc.returncode}")

    file_size = int(os.path.getsize(tmp_mp4))
    os.replace(tmp_mp4, output_mp4)
    even_w = width + (width % 2) if width > 0 else 0
    even_h = height + (height % 2) if height > 0 else 0
    return ImageDecodeResult(
        path=output_mp4,
        media_type="video",
        file_size=file_size,
        width=even_w,
        height=even_h,
        converted_from_gif=True,
    )


class JmImageDecoder:
    """带有限线程池与 FFmpeg 并发上限 (2) 的图像解混淆与动图转码器。"""

    def __init__(
        self,
        *,
        max_workers: int = 4,
        ffmpeg_concurrency: int = 2,
        ffmpeg_bin: str | None = FFMPEG_BIN,
        ffmpeg_timeout: float = 120.0,
    ) -> None:
        workers = max(1, min(8, int(max_workers or 4)))
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="jm-img")
        self._ffmpeg_sem = asyncio.Semaphore(max(1, int(ffmpeg_concurrency or 2)))
        self._ffmpeg_bin = ffmpeg_bin
        self._ffmpeg_timeout = max(5.0, float(ffmpeg_timeout or 120.0))

    async def process_and_save_image(
        self,
        raw_bytes: bytes,
        *,
        output_dir: str,
        stem: str,
        filename_without_suffix: str,
        aid: str,
        scramble_id: str,
        image_format: str = "webp",
        webp_quality: int = 95,
        gif_to_mp4: bool = True,
    ) -> ImageDecodeResult:
        """校验魔数并自动路由：静态图走解混淆原子保存，GIF 走限流 FFmpeg 转 MP4 或降级保存。"""
        fmt = detect_image_format(raw_bytes)
        if fmt is None:
            raise InvalidImageDataError("响应数据未通过图像魔数校验（可能为空包或 HTML 拦截页）")

        if fmt == "gif":
            if gif_to_mp4:
                output_mp4 = os.path.join(output_dir, f"{stem}.mp4")
                async with self._ffmpeg_sem:
                    return await convert_gif_bytes_to_mp4_async(
                        raw_bytes,
                        output_mp4,
                        ffmpeg_bin=self._ffmpeg_bin,
                        timeout=self._ffmpeg_timeout,
                    )
            gif_path = os.path.join(output_dir, f"{stem}.gif")
            width, height = await asyncio.to_thread(_probe_gif_dimensions, raw_bytes)
            fsize = await asyncio.to_thread(_atomic_write_bytes, raw_bytes, gif_path)
            return ImageDecodeResult(
                path=gif_path,
                media_type="gif",
                file_size=fsize,
                width=width,
                height=height,
                converted_from_gif=False,
            )

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor,
            lambda: _decode_and_save_static_sync(
                raw_bytes,
                output_dir=output_dir,
                stem=stem,
                filename_without_suffix=filename_without_suffix,
                aid=aid,
                scramble_id=scramble_id,
                image_format=image_format,
                webp_quality=webp_quality,
            ),
        )

    def close(self) -> None:
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
