# @role: 视频关键帧高速抽取（纯 Python MP4 时长解析 + 单次 ffmpeg 多点 MJPEG 管道）
"""视频关键帧抽取模块：纯 Python MP4/MOV moov/mvhd 时长扫描与单次 ffmpeg concat MJPEG 管道。"""

from __future__ import annotations

import io
import math
import os
import shutil
import struct
import subprocess
import threading
from typing import Any

from PIL import Image

_DEFAULT_BINS: frozenset[str] = frozenset({"ffmpeg", "ffprobe"})
_BIN_CACHE_LOCK = threading.Lock()
_BIN_CACHE: dict[str, str] = {}

_MP4_TOP_LEVEL_TYPES: frozenset[bytes] = frozenset(
    {b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"pnot", b"uuid", b"styp", b"pdin", b"meta"}
)
_MAX_BOX_SCAN = 10000
_JPEG_SOI = b"\xff\xd8"
_JPEG_EOI = b"\xff\xd9"


def _subprocess_kwargs(timeout_s: float, *, text: bool = False) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"capture_output": True, "timeout": timeout_s, "check": False}
    if text:
        kwargs["text"] = True
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kwargs


def _resolve_bin(name: str) -> str | None:
    """解析可执行文件路径；默认名带存在性自愈缓存，自定义名称不污染默认缓存。"""
    key = str(name or "").strip()
    if not key:
        return None
    if key not in _DEFAULT_BINS:
        return shutil.which(key)
    with _BIN_CACHE_LOCK:
        cached = _BIN_CACHE.get(key)
        if cached and os.path.isfile(cached):
            return cached
        _BIN_CACHE.pop(key, None)
    resolved = shutil.which(key)
    if resolved:
        with _BIN_CACHE_LOCK:
            _BIN_CACHE[key] = resolved
    return resolved


def _read_box_header(fp: io.BufferedReader, offset: int, limit: int) -> tuple[bytes, int, int] | None:
    if offset < 0 or offset + 8 > limit:
        return None
    fp.seek(offset)
    hdr = fp.read(8)
    if len(hdr) < 8:
        return None
    size, box_type = struct.unpack(">I4s", hdr)
    hdr_len = 8
    if size == 1:
        if offset + 16 > limit:
            return None
        ext = fp.read(8)
        if len(ext) < 8:
            return None
        (size,) = struct.unpack(">Q", ext)
        hdr_len = 16
    elif size == 0:
        size = limit - offset
    if size < hdr_len or offset + size > limit:
        return None
    return box_type, hdr_len, size


def _parse_mvhd_duration(fp: io.BufferedReader, body_offset: int, body_len: int) -> float:
    if body_len < 20:
        return 0.0
    fp.seek(body_offset)
    data = fp.read(min(body_len, 32))
    if len(data) < 20:
        return 0.0
    version = data[0]
    if version == 0:
        timescale, duration = struct.unpack(">II", data[12:20])
        if duration == 0xFFFFFFFF:
            return 0.0
    elif version == 1:
        if len(data) < 32:
            return 0.0
        timescale, duration = struct.unpack(">IQ", data[20:32])
        if duration == 0xFFFFFFFFFFFFFFFF:
            return 0.0
    else:
        return 0.0
    if timescale <= 0:
        return 0.0
    val = duration / float(timescale)
    return val if (math.isfinite(val) and val > 0.0) else 0.0


def _probe_mp4_duration_fast(path: str) -> float:
    """纯 Python 顺序扫描 MP4/M4V/MOV 顶层 box 定位 moov/mvhd 获取时长（秒）；失败返回 0.0。"""
    try:
        with open(path, "rb") as fp:
            file_size = os.fstat(fp.fileno()).st_size
            if file_size < 16:
                return 0.0
            offset = 0
            for idx in range(_MAX_BOX_SCAN):
                if offset >= file_size:
                    break
                parsed = _read_box_header(fp, offset, file_size)
                if parsed is None:
                    break
                box_type, hdr_len, box_size = parsed
                if idx == 0 and box_type not in _MP4_TOP_LEVEL_TYPES:
                    return 0.0
                if box_type == b"moov":
                    moov_end = offset + box_size
                    sub_off = offset + hdr_len
                    for _ in range(_MAX_BOX_SCAN):
                        if sub_off >= moov_end:
                            break
                        sub = _read_box_header(fp, sub_off, moov_end)
                        if sub is None:
                            break
                        sub_type, sub_hdr, sub_size = sub
                        if sub_type == b"mvhd":
                            return _parse_mvhd_duration(fp, sub_off + sub_hdr, sub_size - sub_hdr)
                        nxt_sub = sub_off + sub_size
                        if nxt_sub <= sub_off:
                            break
                        sub_off = nxt_sub
                    return 0.0
                nxt = offset + box_size
                if nxt <= offset:
                    break
                offset = nxt
    except Exception:
        return 0.0
    return 0.0


def _probe_duration_ffprobe(path: str, timeout_s: float = 5.0) -> float:
    """当纯 Python MP4 解析返回 0 时，回退调用 ffprobe 获取视频时长（秒）。"""
    ffprobe = _resolve_bin("ffprobe")
    if not ffprobe:
        return 0.0
    try:
        cmd = [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            path,
        ]
        probe = subprocess.run(cmd, **_subprocess_kwargs(timeout_s, text=True))
        if probe.returncode == 0 and probe.stdout and probe.stdout.strip():
            val = float(probe.stdout.strip())
            if math.isfinite(val) and val > 0.0:
                return val
    except Exception:
        return 0.0
    return 0.0


def _decode_mjpeg_stream(raw: bytes) -> list[Image.Image]:
    """按 SOI/EOI 切分拼接 MJPEG 字节流并解码为 RGB Image，安全跳过损坏片段。"""
    if not raw:
        return []
    frames: list[Image.Image] = []
    pos = 0
    total = len(raw)
    while pos < total:
        start = raw.find(_JPEG_SOI, pos)
        if start < 0:
            break
        end = raw.find(_JPEG_EOI, start + 2)
        if end < 0:
            break
        next_soi = raw.find(_JPEG_SOI, start + 2)
        if next_soi != -1 and next_soi < end:
            pos = next_soi
            continue
        chunk = raw[start : end + 2]
        pos = end + 2
        try:
            with Image.open(io.BytesIO(chunk)) as im:
                im.load()
                frames.append(im.convert("RGB").copy())
        except Exception:
            continue
    return frames


def extract_video_with_ffmpeg(
    path: str,
    max_frames: int = 3,
    *,
    ffmpeg_bin: str = "ffmpeg",
    target_size: int = 512,
    timeout_s: float = 8.0,
    fallback_timeout_s: float = 5.0,
) -> list[Image.Image]:
    """单次 ffmpeg 多输入 seek+concat 抽取关键帧并按 MJPEG 管道返回；失败时单帧兜底一次。"""
    if max_frames <= 0:
        return []
    exe = _resolve_bin(ffmpeg_bin)
    if not exe:
        return []

    duration = _probe_mp4_duration_fast(path)
    if duration <= 0.0 and max_frames >= 2:
        duration = _probe_duration_ffprobe(path, timeout_s=5.0)

    if duration > 0.5 and max_frames >= 3:
        stamps = [0.0, duration * 0.5, max(0.0, duration * 0.85)]
    elif duration > 0.5 and max_frames == 2:
        stamps = [0.0, max(0.0, duration * 0.85)]
    else:
        stamps = [0.0]

    t = max(64, int(target_size))
    frames: list[Image.Image] = []
    try:
        cmd: list[str] = [exe, "-hide_banner", "-loglevel", "error", "-threads", "2"]
        for ts in stamps:
            cmd.extend(["-noaccurate_seek", "-ss", f"{ts:.3f}", "-i", path])
        filters = [
            f"[{i}:v:0]trim=end_frame=1,scale={t}:{t}:force_original_aspect_ratio=decrease:flags=fast_bilinear,setsar=1,setpts=PTS-STARTPTS[v{i}]"
            for i in range(len(stamps))
        ]
        if len(stamps) > 1:
            inputs_cat = "".join(f"[v{i}]" for i in range(len(stamps)))
            filters.append(f"{inputs_cat}concat=n={len(stamps)}:v=1:a=0,setpts=N/TB[out]")
            map_label = "[out]"
        else:
            map_label = "[v0]"
        cmd.extend(
            [
                "-filter_complex",
                ";".join(filters),
                "-map",
                map_label,
                "-an",
                "-sn",
                "-dn",
                "-fps_mode",
                "vfr",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-q:v",
                "3",
                "pipe:1",
            ]
        )
        proc = subprocess.run(cmd, **_subprocess_kwargs(timeout_s))
        if proc.returncode == 0 and proc.stdout:
            frames = _decode_mjpeg_stream(proc.stdout)
    except Exception:
        frames = []

    if not frames:
        try:
            fb_cmd = [
                exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-threads",
                "2",
                "-noaccurate_seek",
                "-i",
                path,
                "-an",
                "-sn",
                "-dn",
                "-frames:v",
                "1",
                "-vf",
                f"scale={t}:{t}:force_original_aspect_ratio=decrease:flags=fast_bilinear,setsar=1",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-q:v",
                "3",
                "pipe:1",
            ]
            fb_proc = subprocess.run(fb_cmd, **_subprocess_kwargs(fallback_timeout_s))
            if fb_proc.returncode == 0 and fb_proc.stdout:
                frames = _decode_mjpeg_stream(fb_proc.stdout)
        except Exception:
            frames = []

    return frames[:max_frames]
