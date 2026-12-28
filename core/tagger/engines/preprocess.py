# @role: 常规图/长条漫/视频关键帧预处理与 2 线程低优先级 CPU 预取队列
"""图像/长条漫/视频多子向量预处理与 2 线程低优先级 Producer-Consumer 预取模块。"""

from __future__ import annotations

import atexit
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
import io
import os
import shutil
import subprocess
import threading
from typing import Any, Callable, Iterable, Iterator

import numpy as np
from PIL import Image, ImageFile, ImageOps

from ..models import ModelProfile
from .runtime import lower_current_thread_priority

# 严格拒绝静默吞掉截断损坏图，确保由上层记录 failed_count
ImageFile.LOAD_TRUNCATED_IMAGES = False

LONG_STRIP_ASPECT_RATIO: float = 2.5
LONG_STRIP_OVERLAP: float = 0.20
LONG_STRIP_MAX_SLICES: int = 5
VIDEO_MAX_KEYFRAMES: int = 3
VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v", ".ts", ".flv", ".wmv"})
ANIMATED_IMAGE_EXTENSIONS: frozenset[str] = frozenset({".gif", ".webp", ".apng"})


@dataclass
class PreparedMedia:
    """单条媒体预处理后的模型张量列表（保留独立 slice_index，不做向量平均）。"""

    path: str
    media_kind: str
    tensors: list[np.ndarray]
    slice_indices: list[int]
    orig_size: tuple[int, int]
    used_fallback_thumb: bool = False


@dataclass
class PrefetchItem:
    """预取队列单条输出（损坏图仅附带 error，不中断整批任务）。"""

    item: Any
    prepared: PreparedMedia | None
    error: Exception | None = None


def compute_long_strip_boxes(
    width: int,
    height: int,
    *,
    aspect_threshold: float = LONG_STRIP_ASPECT_RATIO,
    overlap: float = LONG_STRIP_OVERLAP,
    max_slices: int = LONG_STRIP_MAX_SLICES,
) -> list[tuple[int, int, int, int]]:
    """计算常规图或长条漫切片框：(x0, y0, x1, y1)。超长条按 20% 重叠最多切 5 段。"""
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid image dimensions: {width}x{height}")

    short_side, long_side = min(width, height), max(width, height)
    if (long_side / float(short_side)) <= aspect_threshold:
        return [(0, 0, width, height)]

    win = short_side
    max_pos = max(0, long_side - win)
    step = max(1, int(round(win * max(0.05, 1.0 - overlap))))
    starts: list[int] = []
    pos = 0
    while pos < max_pos:
        starts.append(pos)
        pos += step
    if not starts or starts[-1] != max_pos:
        starts.append(max_pos)

    cap = max(1, int(max_slices))
    if len(starts) > cap:
        starts = [0] if cap == 1 else [int(round(i * max_pos / float(cap - 1))) for i in range(cap)]

    uniq_starts = list(dict.fromkeys(starts))
    if height >= width:
        return [(0, y, width, min(height, y + win)) for y in uniq_starts]
    return [(x, 0, min(width, x + win), height) for x in uniq_starts]


def _flatten_to_rgb(image: Image.Image, bg_color: tuple[int, int, int]) -> Image.Image:
    im = ImageOps.exif_transpose(image)
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, bg_color)
        canvas.paste(rgba, mask=rgba.split()[3])
        return canvas
    return im.convert("RGB") if im.mode != "RGB" else im


def format_image_for_profile(image: Image.Image, profile: ModelProfile) -> np.ndarray:
    """按 ModelProfile 的尺寸、补边方式、通道序、归一化与张量布局输出 float32 张量。"""
    tw, th = int(profile.input_size[0]), int(profile.input_size[1])
    bg = (255, 255, 255) if profile.letterbox_mode == "pad_white" else (0, 0, 0)
    rgb = _flatten_to_rgb(image, bg)
    w, h = rgb.size

    if profile.letterbox_mode in ("pad_white", "pad_zero"):
        scale = min(tw / float(w), th / float(h))
        nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
        canvas = Image.new("RGB", (tw, th), bg)
        canvas.paste(rgb.resize((nw, nh), Image.Resampling.BICUBIC), ((tw - nw) // 2, (th - nh) // 2))
        work_im = canvas
    elif profile.letterbox_mode == "center_crop":
        scale = max(tw / float(w), th / float(h))
        nw, nh = max(tw, int(round(w * scale))), max(th, int(round(h * scale)))
        resized = rgb.resize((nw, nh), Image.Resampling.BICUBIC)
        work_im = resized.crop(((nw - tw) // 2, (nh - th) // 2, (nw - tw) // 2 + tw, (nh - th) // 2 + th))
    else:
        work_im = rgb.resize((tw, th), Image.Resampling.BICUBIC)

    raw = np.asarray(work_im, dtype=np.uint8)
    if profile.color_order == "BGR":
        raw = raw[..., ::-1]
    if profile.tensor_layout == "NCHW":
        raw = np.transpose(raw, (2, 0, 1))
    arr = np.array(raw, dtype=np.float32, order="C", copy=True)
    if profile.pixel_scale != 1.0:
        arr *= np.float32(profile.pixel_scale)
    mean_vals = np.asarray(profile.norm_mean, dtype=np.float32)
    if np.any(mean_vals != 0.0):
        mean = mean_vals.reshape(3, 1, 1) if profile.tensor_layout == "NCHW" else mean_vals.reshape(1, 1, 3)
        arr -= mean
    std_vals = np.asarray(profile.norm_std, dtype=np.float32)
    if np.any(std_vals != 1.0):
        std = std_vals.reshape(3, 1, 1) if profile.tensor_layout == "NCHW" else std_vals.reshape(1, 1, 3)
        arr /= std
    return arr


def _sample_indices(total: int, max_frames: int) -> list[int]:
    if total <= 1 or max_frames <= 1:
        return [0]
    if total <= max_frames:
        return list(range(total))
    if max_frames == 2:
        return [0, total - 1]
    return list(dict.fromkeys([0, total // 2, total - 1]))[:max_frames]


def extract_animated_image_frames(path: str, *, max_frames: int = VIDEO_MAX_KEYFRAMES) -> list[Image.Image]:
    """从静态图或 GIF/多帧 WebP 抽取关键帧（首/中/尾最多 3 帧），强制完整解码。"""
    frames: list[Image.Image] = []
    with Image.open(path) as im:
        n_frames = int(getattr(im, "n_frames", 1) or 1)
        if n_frames <= 1:
            im.load()
            return [im.copy()]
        for idx in _sample_indices(n_frames, max_frames):
            im.seek(idx)
            im.load()
            frames.append(im.convert("RGB").copy())
    return frames


def _extract_video_with_cv2(path: str, max_frames: int) -> list[Image.Image]:
    import cv2  # type: ignore[import-not-found]

    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        return []
    try:
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        frames: list[Image.Image] = []
        for idx in (_sample_indices(total, max_frames) if total > 0 else [0]):
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
            if ok and frame is not None:
                frames.append(Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)))
        return frames
    finally:
        cap.release()


def _extract_video_with_ffmpeg(path: str, max_frames: int, ffmpeg_bin: str = "ffmpeg") -> list[Image.Image]:
    exe = shutil.which(ffmpeg_bin)
    if not exe:
        return []
    kwargs: dict[str, Any] = {"capture_output": True, "timeout": 15, "check": False}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    duration = 0.0
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            cmd = [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path]
            probe = subprocess.run(cmd, text=True, **kwargs)
            if probe.returncode == 0 and probe.stdout.strip():
                duration = max(0.0, float(probe.stdout.strip()))
        except Exception:
            duration = 0.0

    if duration > 0.5 and max_frames >= 3:
        stamps = [0.0, duration * 0.5, max(0.0, duration - 0.25)]
    elif duration > 0.5 and max_frames == 2:
        stamps = [0.0, max(0.0, duration - 0.25)]
    else:
        stamps = [0.0]

    frames: list[Image.Image] = []
    for ts in stamps[:max_frames]:
        try:
            cmd = [exe, "-hide_banner", "-loglevel", "error", "-ss", f"{ts:.3f}", "-i", path, "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"]
            proc = subprocess.run(cmd, **kwargs)
            if proc.returncode == 0 and proc.stdout:
                with Image.open(io.BytesIO(proc.stdout)) as im:
                    im.load()
                    frames.append(im.convert("RGB").copy())
        except Exception:
            continue
    return frames


def extract_video_keyframes(
    path: str,
    *,
    max_frames: int = VIDEO_MAX_KEYFRAMES,
    fallback_thumb_path: str | None = None,
    ffmpeg_bin: str = "ffmpeg",
) -> tuple[list[Image.Image], bool]:
    """抽取视频首/中/尾关键帧（最多 3 帧）；失败时兜底复用封面缩略图。"""
    try:
        frames = _extract_video_with_cv2(path, max_frames)
    except Exception:
        frames = []
    if not frames:
        frames = _extract_video_with_ffmpeg(path, max_frames, ffmpeg_bin=ffmpeg_bin)
    if frames:
        return frames[:max_frames], False

    if fallback_thumb_path and os.path.isfile(fallback_thumb_path):
        with Image.open(fallback_thumb_path) as thumb:
            thumb.load()
            return [thumb.convert("RGB").copy()], True

    raise RuntimeError(f"Failed to decode video keyframes and no valid fallback thumb: {path}")


def prepare_media_inputs(
    path: str,
    profile: ModelProfile,
    *,
    fallback_thumb_path: str | None = None,
    max_slices: int = LONG_STRIP_MAX_SLICES,
    max_keyframes: int = VIDEO_MAX_KEYFRAMES,
) -> PreparedMedia:
    """将单条本地图像/长条漫/动图/视频预处理为 Profile 对应的张量列表与独立 slice_index。"""
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Media file not found: {path}")

    if os.path.splitext(path)[1].lower() in VIDEO_EXTENSIONS:
        frames, used_thumb = extract_video_keyframes(path, max_frames=max_keyframes, fallback_thumb_path=fallback_thumb_path)
        tensors = [format_image_for_profile(f, profile) for f in frames]
        return PreparedMedia(path, "video", tensors, list(range(len(tensors))), frames[0].size, used_thumb)

    with Image.open(path) as im:
        is_animated = bool(getattr(im, "is_animated", False))
        n_frames = int(getattr(im, "n_frames", 1) or 1)
        if is_animated and n_frames > 1:
            sampled = _sample_indices(n_frames, max_keyframes)
            if len(sampled) > 1:
                orig_size = im.size
                tensors: list[np.ndarray] = []
                for idx in sampled:
                    im.seek(idx)
                    im.load()
                    tensors.append(format_image_for_profile(im.convert("RGB"), profile))
                return PreparedMedia(path, "animated", tensors, list(range(len(tensors))), orig_size)

        orig_w, orig_h = im.size
        short_side, long_side = min(orig_w, orig_h), max(orig_w, orig_h)
        is_long_strip = short_side > 0 and (long_side / float(short_side)) > LONG_STRIP_ASPECT_RATIO
        tw, th = int(profile.input_size[0]), int(profile.input_size[1])
        draft_w, draft_h = max(1, tw * 2), max(1, th * 2)
        if (
            not is_long_strip
            and str(im.format or "").upper() == "JPEG"
            and (orig_w > draft_w or orig_h > draft_h)
        ):
            try:
                im.draft("RGB", (draft_w, draft_h))
            except Exception:
                pass
        im.load()
        boxes = compute_long_strip_boxes(orig_w, orig_h, max_slices=max_slices)
        if len(boxes) == 1:
            tensors = [format_image_for_profile(im, profile)]
            return PreparedMedia(path, "image", tensors, [0], (orig_w, orig_h))
        tensors = [format_image_for_profile(im.crop(b), profile) for b in boxes]
        return PreparedMedia(path, "long_strip", tensors, list(range(len(tensors))), (orig_w, orig_h))


_PREFETCH_POOL_LOCK = threading.Lock()
_PREFETCH_POOLS: dict[tuple[int, bool], ThreadPoolExecutor] = {}


def _get_prefetch_pool(num_workers: int, lower_priority: bool) -> ThreadPoolExecutor:
    workers_n = max(1, int(num_workers))
    lp = bool(lower_priority)
    key = (workers_n, lp)
    with _PREFETCH_POOL_LOCK:
        pool = _PREFETCH_POOLS.get(key)
        if pool is None or getattr(pool, "_shutdown", False):
            pool = ThreadPoolExecutor(
                max_workers=workers_n,
                thread_name_prefix=f"ai-prefetch-{workers_n}-{'lp' if lp else 'np'}",
                initializer=lower_current_thread_priority if lp else None,
            )
            _PREFETCH_POOLS[key] = pool
        return pool


def shutdown_prefetch_pool(*, wait: bool = False) -> None:
    """关闭并清空模块级持久化预取线程池（已在 atexit 注册）。"""
    with _PREFETCH_POOL_LOCK:
        pools = list(_PREFETCH_POOLS.values())
        _PREFETCH_POOLS.clear()
    for pool in pools:
        try:
            pool.shutdown(wait=wait, cancel_futures=True)
        except Exception:
            pass


atexit.register(shutdown_prefetch_pool)


class PrefetchStream:
    """基于持久化线程池与限长 Future 窗口的保序预取流（构造即预提交首批 futures，支持幂等 close）。"""

    def __init__(
        self,
        items: Iterable[Any],
        profile: ModelProfile,
        *,
        path_getter: Callable[[Any], str] = lambda x: str(x),
        thumb_getter: Callable[[Any], str | None] | None = None,
        num_workers: int = 2,
        max_queue_size: int = 8,
        lower_priority: bool = True,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.profile = profile
        self.model_id = str(getattr(profile, "model_id", "") or "")
        self._path_getter = path_getter
        self._thumb_getter = thumb_getter
        self._pool = _get_prefetch_pool(max(1, int(num_workers)), lower_priority)
        self._window_size = max(1, int(max_queue_size))
        self._stop_event = stop_event
        self._local_cancel = threading.Event()
        self._lock = threading.Lock()
        self._it = iter(items)
        self._exhausted = False
        self._closed = False
        self._pending: deque[tuple[Any, Future[PrefetchItem]]] = deque()
        self._fill_window()

    def _is_cancelled(self) -> bool:
        return self._local_cancel.is_set() or (self._stop_event is not None and self._stop_event.is_set())

    def _run_one(self, item: Any) -> PrefetchItem:
        if self._is_cancelled():
            return PrefetchItem(item=item, prepared=None, error=None)
        try:
            thumb = self._thumb_getter(item) if self._thumb_getter is not None else None
            prepared = prepare_media_inputs(self._path_getter(item), self.profile, fallback_thumb_path=thumb)
            return PrefetchItem(item=item, prepared=prepared, error=None)
        except Exception as exc:
            return PrefetchItem(item=item, prepared=None, error=exc)

    def _fill_window(self) -> None:
        with self._lock:
            while not self._exhausted and len(self._pending) < self._window_size:
                if self._closed or self._is_cancelled():
                    self._exhausted = True
                    break
                try:
                    item = next(self._it)
                except StopIteration:
                    self._exhausted = True
                    break
                try:
                    fut = self._pool.submit(self._run_one, item)
                except RuntimeError:
                    self._exhausted = True
                    break
                self._pending.append((item, fut))

    def close(self) -> None:
        """幂等取消未消费/未开始 futures 并置位本地取消标记（绝不挂起或修改调用方 stop_event）。"""
        self._local_cancel.set()
        with self._lock:
            self._closed = True
            self._exhausted = True
            futs = [fut for _, fut in self._pending]
            self._pending.clear()
        for fut in futs:
            fut.cancel()

    def __iter__(self) -> Iterator[PrefetchItem]:
        try:
            while True:
                if self._is_cancelled():
                    return
                with self._lock:
                    if not self._pending:
                        return
                    item, fut = self._pending[0]
                res: PrefetchItem | None = None
                while True:
                    if self._is_cancelled():
                        return
                    try:
                        res = fut.result(timeout=0.05)
                        break
                    except TimeoutError:
                        continue
                    except Exception as exc:
                        res = PrefetchItem(item=item, prepared=None, error=exc)
                        break
                with self._lock:
                    if self._pending and self._pending[0][1] is fut:
                        self._pending.popleft()
                if self._is_cancelled():
                    return
                self._fill_window()
                yield res
        finally:
            self.close()


def start_prefetch_stream(
    items: Iterable[Any],
    profile: ModelProfile,
    *,
    path_getter: Callable[[Any], str] = lambda x: str(x),
    thumb_getter: Callable[[Any], str | None] | None = None,
    num_workers: int = 2,
    max_queue_size: int = 8,
    lower_priority: bool = True,
    stop_event: threading.Event | None = None,
) -> PrefetchStream:
    """立即启动并返回限长 Future 窗口的保序预取流（构造时即预提交首批任务）。"""
    return PrefetchStream(
        items,
        profile,
        path_getter=path_getter,
        thumb_getter=thumb_getter,
        num_workers=num_workers,
        max_queue_size=max_queue_size,
        lower_priority=lower_priority,
        stop_event=stop_event,
    )


def iter_prefetched_media(
    items: Iterable[Any],
    profile: ModelProfile,
    *,
    path_getter: Callable[[Any], str] = lambda x: str(x),
    thumb_getter: Callable[[Any], str | None] | None = None,
    num_workers: int = 2,
    max_queue_size: int = 8,
    lower_priority: bool = True,
    stop_event: threading.Event | None = None,
) -> Iterator[PrefetchItem]:
    """基于持久化线程池与限长 Future 窗口的保序预取迭代器（重叠磁盘解码与 GPU 推理）。"""
    stream = start_prefetch_stream(
        items,
        profile,
        path_getter=path_getter,
        thumb_getter=thumb_getter,
        num_workers=num_workers,
        max_queue_size=max_queue_size,
        lower_priority=lower_priority,
        stop_event=stop_event,
    )
    try:
        yield from stream
    finally:
        stream.close()
