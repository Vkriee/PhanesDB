"""
Pixiv Ugoira 动图转码模块 (plugins/pixiv/ugoira.py)。

职责：
- 将 Pixiv Ugoira ZIP 帧包 + 延迟表转为高清 MP4（本机 FFmpeg，自动偶数宽高补齐）
- 系统无 FFmpeg 时自动回退为 GIF
- 异步版本支持超时/取消时立即 kill FFmpeg 子进程并清理 `.part.mp4` 临时文件
"""

from __future__ import annotations

import asyncio
from io import BytesIO
import os
import subprocess
import tempfile
from typing import Any
import zipfile

from PIL import Image

from core.thumbs import FFMPEG_BIN


def _safe_remove(path: str) -> None:
    if os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _prepare_frames_concat(zip_bytes: bytes, frames: list[dict[str, Any]], tmpdir: str) -> str:
    with zipfile.ZipFile(BytesIO(zip_bytes)) as zf:
        zf.extractall(tmpdir)
    concat_path = os.path.join(tmpdir, "frames.txt")
    with open(concat_path, "w", encoding="utf-8") as cf:
        for idx, fr in enumerate(frames):
            fpath = os.path.join(tmpdir, fr["file"]).replace("\\", "/")
            dur_sec = max(0.01, float(fr.get("delay") or 40) / 1000.0)
            cf.write(f"file '{fpath}'\n")
            cf.write(f"duration {dur_sec:.4f}\n")
            if idx == len(frames) - 1:
                cf.write(f"file '{fpath}'\n")
    return concat_path


def _build_ffmpeg_cmd(ffmpeg_bin: str, concat_path: str, tmp_mp4: str) -> list[str]:
    return [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        concat_path,
        "-vf",
        "pad=ceil(iw/2)*2:ceil(ih/2)*2",
        "-fps_mode",
        "vfr",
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


def convert_ugoira_zip_to_mp4(
    zip_bytes: bytes,
    frames: list[dict[str, Any]],
    output_mp4: str,
    ffmpeg_bin: str | None = FFMPEG_BIN,
) -> str:
    """
    将 Pixiv Ugoira zip + frames 延迟信息转为高清 MP4（若系统无 ffmpeg 则回退为 GIF）。
    """
    if not frames:
        raise ValueError("Ugoira frames 为空")
    os.makedirs(os.path.dirname(os.path.abspath(output_mp4)), exist_ok=True)

    if not ffmpeg_bin or not os.path.isfile(ffmpeg_bin):
        gif_path = os.path.splitext(output_mp4)[0] + ".gif"
        tmp_gif = f"{gif_path}.{os.getpid()}.part"
        with zipfile.ZipFile(BytesIO(zip_bytes)) as zf:
            imgs = [Image.open(BytesIO(zf.read(f["file"]))).convert("RGBA") for f in frames]
            durs = [max(20, int(f.get("delay") or 40)) for f in frames]
            imgs[0].save(
                tmp_gif,
                format="GIF",
                save_all=True,
                append_images=imgs[1:],
                duration=durs,
                loop=0,
            )
        os.replace(tmp_gif, gif_path)
        return gif_path

    tmp_mp4 = f"{output_mp4}.{os.getpid()}.part.mp4"
    with tempfile.TemporaryDirectory(prefix="ugoira_") as tmpdir:
        concat_path = _prepare_frames_concat(zip_bytes, frames, tmpdir)
        cmd = _build_ffmpeg_cmd(ffmpeg_bin, concat_path, tmp_mp4)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=120,
                check=False,
                creationflags=creationflags,
            )
            if proc.returncode != 0 or not os.path.isfile(tmp_mp4) or os.path.getsize(tmp_mp4) == 0:
                err_msg = proc.stderr.decode("utf-8", errors="ignore").strip()
                raise RuntimeError(f"FFmpeg 合成 Ugoira MP4 失败: {err_msg or proc.returncode}")
        except BaseException:
            _safe_remove(tmp_mp4)
            raise

    os.replace(tmp_mp4, output_mp4)
    return output_mp4


async def convert_ugoira_zip_to_mp4_async(
    zip_bytes: bytes,
    frames: list[dict[str, Any]],
    output_mp4: str,
    ffmpeg_bin: str | None = FFMPEG_BIN,
    timeout: float = 120.0,
) -> str:
    """
    异步版本：将 Pixiv Ugoira zip + frames 延迟信息转为高清 MP4，
    支持超时/取消时立即 kill ffmpeg 子进程并清理临时 .part.mp4。
    """
    if not frames:
        raise ValueError("Ugoira frames 为空")
    if not ffmpeg_bin or not os.path.isfile(ffmpeg_bin):
        return await asyncio.to_thread(convert_ugoira_zip_to_mp4, zip_bytes, frames, output_mp4, None)

    os.makedirs(os.path.dirname(os.path.abspath(output_mp4)), exist_ok=True)
    tmp_mp4 = f"{output_mp4}.{os.getpid()}.{id(frames)}.part.mp4"

    with tempfile.TemporaryDirectory(prefix="ugoira_") as tmpdir:
        concat_path = await asyncio.to_thread(_prepare_frames_concat, zip_bytes, frames, tmpdir)
        cmd = _build_ffmpeg_cmd(ffmpeg_bin, concat_path, tmp_mp4)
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
                raise RuntimeError(f"FFmpeg 合成 Ugoira MP4 超时 ({timeout:.0f}s)") from exc
            raise
        except BaseException:
            _safe_remove(tmp_mp4)
            raise

        if proc.returncode != 0 or not os.path.isfile(tmp_mp4) or os.path.getsize(tmp_mp4) == 0:
            err_msg = (stderr_bytes or b"").decode("utf-8", errors="ignore").strip()
            _safe_remove(tmp_mp4)
            raise RuntimeError(f"FFmpeg 合成 Ugoira MP4 失败: {err_msg or proc.returncode}")

    os.replace(tmp_mp4, output_mp4)
    return output_mp4
