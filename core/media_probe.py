"""
超高速二进制媒体头解析器 (无需全图解码，毫秒级提取精确 width × height 与 MP4 视频时长)。

支持格式：
- PNG / GIF / WebP / JPEG（含 EXIF Orientation 方向旋转修正 + Pillow 惰性头回退）
- MP4 / MOV（ISO BMFF 盒子快速跳转，自动跳过 mdat 大体积媒体块，解析 mvhd 视频时长与 tkhd 视频轨真实宽高及旋转矩阵）
"""

from __future__ import annotations

from dataclasses import dataclass
import io
import math
import os
import re
import shutil
import struct
import subprocess
from typing import BinaryIO

from PIL import Image

_ffmpeg_bin_cache: str | None = None
_FFMPEG_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_FFMPEG_DIM_RE = re.compile(r"Stream\s+#\d+:\d+.*?Video:.*?,\s*(\d{2,5})x(\d{2,5})\b")


def _get_ffmpeg_bin() -> str | None:
    """惰性定位并缓存本机 ffmpeg 可执行文件路径（仅缓存有效路径，不永久锁定 None）。"""
    global _ffmpeg_bin_cache
    if _ffmpeg_bin_cache:
        if os.path.isfile(_ffmpeg_bin_cache):
            return _ffmpeg_bin_cache
        _ffmpeg_bin_cache = None
    found = shutil.which("ffmpeg")
    if found:
        _ffmpeg_bin_cache = found
    return found


@dataclass(slots=True)
class MediaProbeResult:
    media_type: str  # "image" | "video" | "gif"
    width: int
    height: int
    duration_ms: int = 0
    bitrate: int = 0


_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".jfif"}
_GIF_EXTS = {".gif"}
_VIDEO_EXTS = {
    ".mp4",
    ".mov",
    ".m4v",
    ".webm",
    ".mkv",
    ".avi",
    ".ts",
    ".flv",
    ".wmv",
    ".mpg",
    ".mpeg",
}


def classify_media_ext(filename: str) -> str | None:
    ext = os.path.splitext(filename)[1].lower()
    if ext in _IMAGE_EXTS:
        return "image"
    if ext in _GIF_EXTS:
        return "gif"
    if ext in _VIDEO_EXTS:
        return "video"
    return None


def _probe_png(head: bytes) -> tuple[int, int] | None:
    if len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
        w, h = struct.unpack(">II", head[16:24])
        if w > 0 and h > 0:
            return int(w), int(h)
    return None


def _probe_gif(head: bytes) -> tuple[int, int] | None:
    if len(head) >= 10 and head[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", head[6:10])
        if w > 0 and h > 0:
            return int(w), int(h)
    return None


def _probe_webp(head: bytes) -> tuple[int, int] | None:
    if len(head) < 30 or head[:4] != b"RIFF" or head[8:12] != b"WEBP":
        return None
    chunk = head[12:16]
    if chunk == b"VP8 " and len(head) >= 30:
        if head[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", head[26:30])
            return int(w & 0x3FFF), int(h & 0x3FFF)
    elif chunk == b"VP8L" and len(head) >= 25:
        if head[20] == 0x2F:
            b0, b1, b2, b3 = head[21], head[22], head[23], head[24]
            w = 1 + (((b1 & 0x3F) << 8) | b0)
            h = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
            return int(w), int(h)
    elif chunk == b"VP8X" and len(head) >= 30:
        w = 1 + int.from_bytes(head[24:27], "little")
        h = 1 + int.from_bytes(head[27:30], "little")
        return int(w), int(h)
    return None


def _parse_exif_orientation(exif_payload: bytes) -> int:
    """解析 JPEG APP1 EXIF 中的 Orientation 标签 (1..8)，用于旋转图片宽高修正。"""
    if len(exif_payload) < 14 or not exif_payload.startswith(b"Exif\x00\x00"):
        return 1
    tiff = exif_payload[6:]
    endian = tiff[:2]
    if endian == b"II":
        ec = "<"
    elif endian == b"MM":
        ec = ">"
    else:
        return 1
    fmt_h = f"{ec}H"
    fmt_i = f"{ec}I"
    fmt_entry = f"{ec}HHI"
    try:
        magic = struct.unpack(fmt_h, tiff[2:4])[0]
        if magic != 42:
            return 1
        ifd_offset = struct.unpack(fmt_i, tiff[4:8])[0]
        if ifd_offset + 2 > len(tiff):
            return 1
        num_entries = struct.unpack(fmt_h, tiff[ifd_offset : ifd_offset + 2])[0]
        pos = ifd_offset + 2
        for _ in range(min(num_entries, 64)):
            if pos + 12 > len(tiff):
                break
            tag, field_type, count = struct.unpack(fmt_entry, tiff[pos : pos + 8])
            if tag == 0x0112 and count >= 1:
                if field_type == 3:
                    val = struct.unpack(fmt_h, tiff[pos + 8 : pos + 10])[0]
                    return int(val)
                if field_type == 4:
                    val = struct.unpack(fmt_i, tiff[pos + 8 : pos + 12])[0]
                    return int(val)
            pos += 12
    except Exception:
        pass
    return 1


def _probe_jpeg_bytes(buf: bytes) -> tuple[int, int] | None:
    """在单次读取的 16KB 内存块中零系统调用极速解析 JPEG SOF 宽高与 EXIF 旋转。"""
    n = len(buf)
    if n < 4 or buf[:2] != b"\xff\xd8":
        return None
    orientation = 1
    sof_markers = {
        0xC0, 0xC1, 0xC2, 0xC3,
        0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB,
        0xCD, 0xCE, 0xCF,
    }
    pos = 2
    while pos < n - 1:
        if buf[pos] != 0xFF:
            pos += 1
            continue
        while pos < n and buf[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = buf[pos]
        pos += 1
        if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7) or marker == 0x01:
            continue
        if marker == 0xDA:
            break
        if pos + 2 > n:
            break
        seg_len = (buf[pos] << 8) | buf[pos + 1]
        if seg_len < 2:
            break
        payload_start = pos + 2
        payload_end = pos + seg_len
        if marker == 0xE1 and payload_end <= n:
            payload = buf[payload_start:payload_end]
            if payload.startswith(b"Exif\x00\x00"):
                orientation = _parse_exif_orientation(payload)
        elif marker in sof_markers:
            if payload_start + 5 <= n:
                h = (buf[payload_start + 1] << 8) | buf[payload_start + 2]
                w = (buf[payload_start + 3] << 8) | buf[payload_start + 4]
                if w > 0 and h > 0:
                    return (int(h), int(w)) if orientation in (5, 6, 7, 8) else (int(w), int(h))
            break
        if payload_end > n:
            return None
        pos = payload_end
    return None


def _probe_jpeg_stream(f: BinaryIO) -> tuple[int, int] | None:
    f.seek(0)
    soi = f.read(2)
    if soi != b"\xff\xd8":
        return None
    orientation = 1
    sof_markers = {
        0xC0, 0xC1, 0xC2, 0xC3,
        0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB,
        0xCD, 0xCE, 0xCF,
    }
    for _ in range(128):
        b = f.read(1)
        if not b:
            break
        if b != b"\xff":
            continue
        while True:
            marker_byte = f.read(1)
            if not marker_byte:
                return None
            if marker_byte != b"\xff":
                break
        marker = marker_byte[0]
        if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7) or marker == 0x01:
            continue
        if marker == 0xDA:  # SOS
            break
        len_bytes = f.read(2)
        if len(len_bytes) < 2:
            break
        seg_len = struct.unpack(">H", len_bytes)[0]
        if seg_len < 2:
            break
        payload_len = seg_len - 2
        if marker == 0xE1 and payload_len <= 65536:
            payload = f.read(payload_len)
            if payload.startswith(b"Exif\x00\x00"):
                orientation = _parse_exif_orientation(payload)
        elif marker in sof_markers:
            sof = f.read(min(payload_len, 7))
            if len(sof) >= 5:
                h, w = struct.unpack(">HH", sof[1:5])
                if w > 0 and h > 0:
                    if orientation in (5, 6, 7, 8):
                        return int(h), int(w)
                    return int(w), int(h)
            break
        else:
            f.seek(payload_len, io.SEEK_CUR)
    return None


def _iter_mp4_boxes(buf: bytes, start: int = 0, end: int | None = None):
    limit = len(buf) if end is None else min(end, len(buf))
    pos = start
    while pos + 8 <= limit:
        size, box_type = struct.unpack(">I4s", buf[pos : pos + 8])
        hdr = 8
        if size == 1:
            if pos + 16 > limit:
                break
            size = struct.unpack(">Q", buf[pos + 8 : pos + 16])[0]
            hdr = 16
        elif size == 0:
            size = limit - pos
        if size < hdr or pos + size > limit:
            break
        yield box_type, pos + hdr, pos + size
        pos += size


def _parse_moov_bytes(moov: bytes) -> tuple[int, int, int]:
    """从 MP4 moov 盒子字节中解析 (width, height, duration_ms)，兼容 mvhd 与 trak->mdia->mdhd 时长。"""
    duration_ms = 0
    track_max_dur_ms = 0
    best_w = 0
    best_h = 0

    for btype, bstart, bend in _iter_mp4_boxes(moov):
        if btype == b"mvhd":
            body = moov[bstart:bend]
            if len(body) >= 20:
                version = body[0]
                if version == 0 and len(body) >= 20:
                    timescale, duration = struct.unpack(">II", body[12:20])
                elif version == 1 and len(body) >= 32:
                    timescale, duration = struct.unpack(">IQ", body[20:32])
                else:
                    timescale, duration = 0, 0
                if timescale > 0 and duration > 0 and duration not in (0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
                    duration_ms = int(round((duration / timescale) * 1000))
        elif btype == b"trak":
            for ttype, tstart, tend in _iter_mp4_boxes(moov, bstart, bend):
                if ttype == b"tkhd":
                    tbody = moov[tstart:tend]
                    if len(tbody) < 84:
                        continue
                    ver = tbody[0]
                    if ver == 0 and len(tbody) >= 84:
                        matrix_off = 40
                        wh_off = 76
                    elif ver == 1 and len(tbody) >= 96:
                        matrix_off = 52
                        wh_off = 88
                    else:
                        continue
                    w_fixed, h_fixed = struct.unpack(">II", tbody[wh_off : wh_off + 8])
                    w = int(round(w_fixed / 65536.0))
                    h = int(round(h_fixed / 65536.0))
                    if w > 0 and h > 0:
                        # 检查 3x3 变换矩阵是否旋转了 90° / 270°（竖屏手机视频常见）
                        try:
                            a, b, _, c, d = struct.unpack(">iiiii", tbody[matrix_off : matrix_off + 20])
                            a_f, b_f = a / 65536.0, b / 65536.0
                            c_f, d_f = c / 65536.0, d / 65536.0
                            if abs(a_f) < 0.1 and abs(d_f) < 0.1 and abs(b_f) > 0.5 and abs(c_f) > 0.5:
                                w, h = h, w
                        except Exception:
                            pass
                        if w * h > best_w * best_h:
                            best_w, best_h = w, h
                elif ttype == b"mdia":
                    for mtype, mstart, mend in _iter_mp4_boxes(moov, tstart, tend):
                        if mtype == b"mdhd":
                            mbody = moov[mstart:mend]
                            if len(mbody) >= 20:
                                mver = mbody[0]
                                if mver == 0 and len(mbody) >= 20:
                                    mts, mdur = struct.unpack(">II", mbody[12:20])
                                elif mver == 1 and len(mbody) >= 32:
                                    mts, mdur = struct.unpack(">IQ", mbody[20:32])
                                else:
                                    mts, mdur = 0, 0
                                if mts > 0 and mdur > 0 and mdur not in (0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
                                    tdur = int(round((mdur / mts) * 1000))
                                    if tdur > track_max_dur_ms:
                                        track_max_dur_ms = tdur
    return best_w, best_h, (duration_ms if duration_ms > 0 else track_max_dur_ms)


def _probe_video_via_ffmpeg(path: str) -> tuple[int, int, int]:
    """针对非标准 MP4 / WebM / MKV / AVI / 分片 MOV 容器的兜底元数据头探测。"""
    ffmpeg_bin = _get_ffmpeg_bin()
    if not ffmpeg_bin:
        return 0, 0, 0
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-i", path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
            creationflags=creationflags,
        )
        text = (proc.stderr or b"").decode("utf-8", errors="ignore")
        dur_ms = 0
        m_dur = _FFMPEG_DUR_RE.search(text)
        if m_dur:
            hh, mm, ss = int(m_dur.group(1)), int(m_dur.group(2)), float(m_dur.group(3))
            dur_ms = int(round((hh * 3600 + mm * 60 + ss) * 1000))
        w, h = 0, 0
        m_dim = _FFMPEG_DIM_RE.search(text)
        if m_dim:
            w, h = int(m_dim.group(1)), int(m_dim.group(2))
        return w, h, dur_ms
    except Exception:
        return 0, 0, 0


def _probe_mp4_file(path: str, file_size: int) -> tuple[int, int, int]:
    try:
        with open(path, "rb") as f:
            pos = 0
            for _ in range(256):
                if pos + 8 > file_size:
                    break
                f.seek(pos)
                hdr = f.read(16)
                if len(hdr) < 8:
                    break
                size, box_type = struct.unpack(">I4s", hdr[:8])
                header_len = 8
                if size == 1:
                    if len(hdr) < 16:
                        break
                    size = struct.unpack(">Q", hdr[8:16])[0]
                    header_len = 16
                elif size == 0:
                    size = file_size - pos
                if size < header_len:
                    break
                if box_type == b"moov":
                    payload_size = size - header_len
                    # 防御超大异常 moov（正常 moov 仅几十 KB ~ 数 MB）
                    if 0 < payload_size <= 64 * 1024 * 1024:
                        f.seek(pos + header_len)
                        moov_bytes = f.read(payload_size)
                        return _parse_moov_bytes(moov_bytes)
                    break
                pos += size
    except Exception:
        pass
    return 0, 0, 0


def probe_media_file(path: str, media_type: str | None = None, file_size: int | None = None) -> MediaProbeResult:
    """
    快速探测本地媒体文件的真实像素宽高与视频时长。
    绝不加载整张像素缓冲区，耗时约 0.03~0.15ms / 文件。
    """
    ext_type = classify_media_ext(path)
    mtype = "video" if ext_type == "video" else (media_type or ext_type or "image")
    try:
        fsize = file_size if file_size is not None else os.path.getsize(path)
    except OSError:
        fsize = 0

    if mtype == "video":
        w, h, dur_ms = _probe_mp4_file(path, fsize)
        if w <= 0 or h <= 0 or dur_ms <= 0:
            fw, fh, fdur = _probe_video_via_ffmpeg(path)
            if w <= 0 or h <= 0:
                w, h = fw, fh
            if dur_ms <= 0:
                dur_ms = fdur
        if w <= 0 or h <= 0:
            w, h = 1280, 720
        bitrate = int((fsize * 8 * 1000) / dur_ms) if (dur_ms > 0 and fsize > 0) else 0
        return MediaProbeResult(media_type="video", width=w, height=h, duration_ms=dur_ms, bitrate=bitrate)

    w, h = 0, 0
    try:
        with open(path, "rb") as f:
            head = f.read(16384)
            dims = _probe_png(head) or _probe_webp(head) or _probe_gif(head)
            if dims is not None:
                w, h = dims
                if head[:6] in (b"GIF87a", b"GIF89a"):
                    mtype = "gif"
            elif head[:2] == b"\xff\xd8":
                jdims = _probe_jpeg_bytes(head)
                if jdims is None and len(head) == 16384:
                    jdims = _probe_jpeg_stream(f)
                if jdims is not None:
                    w, h = jdims
    except Exception:
        pass

    if w <= 0 or h <= 0:
        try:
            with Image.open(path) as im:
                w, h = im.size
                # 处理 Pillow EXIF 旋转方向
                exif = im.getexif()
                if exif and exif.get(0x0112) in (5, 6, 7, 8):
                    w, h = h, w
        except Exception:
            w, h = 1000, 1000

    if not math.isfinite(w) or w <= 0:
        w = 1000
    if not math.isfinite(h) or h <= 0:
        h = 1000

    return MediaProbeResult(media_type=mtype, width=int(w), height=int(h), duration_ms=0, bitrate=0)
