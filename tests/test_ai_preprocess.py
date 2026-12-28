# @role: 图像/长条漫/视频预处理、2 线程预取与多切片 Tagger/Face 引擎单元测试
"""Phase 3 预处理、长条漫切片、损坏图容错、2 线程预取及 Tagger/Face 推理单测。"""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np
from PIL import Image

from core.tagger.engines.face import (
    OnnxFaceEngine,
    decode_scrfd_outputs,
    nms_boxes,
)
from core.tagger.engines.preprocess import (
    PreparedMedia,
    compute_long_strip_boxes,
    extract_animated_image_frames,
    format_image_for_profile,
    iter_prefetched_media,
    prepare_media_inputs,
    shutdown_prefetch_pool,
)
from core.tagger.engines.tagger import OnnxTaggerEngine, TagLabelSpec
from core.tagger.models import ModelProfile, get_model_profile


class _FakeSession:
    def __init__(self, fn, input_name: str = "input") -> None:
        self._fn = fn
        self._input_name = input_name

    def get_inputs(self):
        return [SimpleNamespace(name=self._input_name)]

    def run(self, _output_names, feed):
        return self._fn(feed)


class TestAiPreprocessAndEngines(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = self._tmp.name

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_long_strip_slicing_800x12000_and_overlap(self) -> None:
        # 800x12000 超长条漫：严格限制最多 5 段正方形切片
        boxes = compute_long_strip_boxes(800, 12000)
        self.assertEqual(len(boxes), 5)
        self.assertEqual(boxes[0], (0, 0, 800, 800))
        self.assertEqual(boxes[-1], (0, 11200, 800, 12000))
        for x0, y0, x1, y1 in boxes:
            self.assertEqual(x1 - x0, 800)
            self.assertEqual(y1 - y0, 800)

        # 800x2400（长宽比 3.0 > 2.5）：步长 640（20% 重叠），共 4 段
        boxes_mid = compute_long_strip_boxes(800, 2400)
        self.assertEqual(boxes_mid, [(0, 0, 800, 800), (0, 640, 800, 1440), (0, 1280, 800, 2080), (0, 1600, 800, 2400)])

        # 常规图（<= 2.5）：不切片
        self.assertEqual(compute_long_strip_boxes(1000, 2500), [(0, 0, 1000, 2500)])

        # 横向长图（12000x800）：同样最多 5 段
        h_boxes = compute_long_strip_boxes(12000, 800)
        self.assertEqual(len(h_boxes), 5)
        self.assertEqual(h_boxes[0], (0, 0, 800, 800))
        self.assertEqual(h_boxes[-1], (11200, 0, 12000, 800))

    def test_profile_driven_format_wd14_and_rgb_nchw(self) -> None:
        # 纯红图 (R=255, G=0, B=0) 校验通道序、布局与归一化
        im = Image.new("RGB", (200, 100), (255, 0, 0))

        wd_profile = get_model_profile("wd-eva02-large-v3")
        wd_tensor = format_image_for_profile(im, wd_profile)
        self.assertEqual(wd_tensor.shape, (448, 448, 3))  # NHWC
        self.assertEqual(wd_tensor.dtype, np.float32)
        # 顶部为白边 pad_white (255, 255, 255)
        self.assertTrue(np.allclose(wd_tensor[0, 0], [255.0, 255.0, 255.0], atol=1.0))
        # 中心为纯红按 BGR -> (0, 0, 255)
        self.assertTrue(np.allclose(wd_tensor[224, 224], [0.0, 0.0, 255.0], atol=1.0))

        rgb_profile = ModelProfile(
            model_id="custom-rgb-nchw",
            display_name="Custom RGB NCHW",
            family="tagger_danbooru",
            tier="balanced",
            min_vram_gb=4.0,
            input_size=(384, 384),
            color_order="RGB",
            tensor_layout="NCHW",
            letterbox_mode="resize_stretch",
            pixel_scale=1.0 / 255.0,
            norm_mean=(0.5, 0.5, 0.5),
            norm_std=(0.5, 0.5, 0.5),
        )
        rgb_tensor = format_image_for_profile(im, rgb_profile)
        self.assertEqual(rgb_tensor.shape, (3, 384, 384))  # NCHW
        # RGB 归一化至 [-1, 1] -> (1.0, -1.0, -1.0)
        self.assertTrue(np.allclose(rgb_tensor[:, 192, 192], [1.0, -1.0, -1.0], atol=1e-3))

    def test_prepare_long_strip_animated_gif_and_video_fallback(self) -> None:
        wd_profile = get_model_profile("wd-swinv2-tagger-v3")

        # 1. 长条漫实际文件预处理
        strip_path = os.path.join(self.tmpdir, "strip.png")
        Image.new("RGB", (800, 12000), (10, 20, 30)).save(strip_path)
        prep_strip = prepare_media_inputs(strip_path, wd_profile)
        self.assertEqual(prep_strip.media_kind, "long_strip")
        self.assertEqual(len(prep_strip.tensors), 5)
        self.assertEqual(prep_strip.slice_indices, [0, 1, 2, 3, 4])

        # 2. 多帧 GIF 抽取首/中/尾 3 帧
        gif_path = os.path.join(self.tmpdir, "anim.gif")
        frames = [Image.new("RGB", (64, 64), (i * 30, 10, 10)) for i in range(7)]
        frames[0].save(gif_path, save_all=True, append_images=frames[1:], duration=50, loop=0)
        prep_gif = prepare_media_inputs(gif_path, wd_profile)
        self.assertEqual(prep_gif.media_kind, "animated")
        self.assertEqual(len(prep_gif.tensors), 3)
        self.assertEqual(prep_gif.slice_indices, [0, 1, 2])

        # 3. 损坏视频兜底复用封面缩略图
        bad_mp4 = os.path.join(self.tmpdir, "broken.mp4")
        with open(bad_mp4, "wb") as f:
            f.write(b"not-a-valid-mp4-stream")
        thumb_path = os.path.join(self.tmpdir, "thumb.jpg")
        Image.new("RGB", (128, 128), (0, 200, 0)).save(thumb_path)

        prep_vid = prepare_media_inputs(bad_mp4, wd_profile, fallback_thumb_path=thumb_path)
        self.assertEqual(prep_vid.media_kind, "video")
        self.assertTrue(prep_vid.used_fallback_thumb)
        self.assertEqual(len(prep_vid.tensors), 1)

        with self.assertRaises(RuntimeError):
            prepare_media_inputs(bad_mp4, wd_profile, fallback_thumb_path=None)

    def test_corrupted_truncated_image_isolated_in_prefetch(self) -> None:
        profile = get_model_profile("wd-swinv2-tagger-v3")
        good1 = os.path.join(self.tmpdir, "good1.jpg")
        good2 = os.path.join(self.tmpdir, "good2.jpg")
        trunc = os.path.join(self.tmpdir, "truncated.jpg")

        Image.new("RGB", (256, 256), (120, 60, 30)).save(good1, format="JPEG", quality=95)
        Image.new("RGB", (256, 256), (30, 60, 120)).save(good2, format="JPEG", quality=95)
        with open(good1, "rb") as f:
            raw = f.read()
        with open(trunc, "wb") as f:
            f.write(raw[: max(32, len(raw) // 4)])

        results = list(iter_prefetched_media([good1, trunc, good2], profile, num_workers=2, max_queue_size=4))
        by_path = {r.item: r for r in results}
        self.assertEqual(len(results), 3)
        self.assertIsNone(by_path[good1].error)
        self.assertIsNotNone(by_path[good1].prepared)
        self.assertIsNone(by_path[good2].error)
        self.assertIsNotNone(by_path[good2].prepared)
        self.assertIsNone(by_path[trunc].prepared)
        self.assertIsNotNone(by_path[trunc].error)

    def test_tagger_multislice_max_reduction_and_store_thresholds(self) -> None:
        profile = get_model_profile("wd-eva02-large-v3")
        labels = [
            TagLabelSpec("general", "rating"),
            TagLabelSpec("sensitive", "rating"),
            TagLabelSpec("questionable", "rating"),
            TagLabelSpec("explicit", "rating"),
            TagLabelSpec("1girl", "general"),
            TagLabelSpec("solo", "general"),
            TagLabelSpec("low_conf_tag", "general"),
            TagLabelSpec("hatsune_miku", "character"),
            TagLabelSpec("low_char", "character"),
        ]

        # 3 个切片：仅第 2 个切片命中 hatsune_miku (0.91)，第 3 个切片命中 explicit (0.88)
        slice_outputs = np.array(
            [
                [0.80, 0.10, 0.05, 0.05, 0.90, 0.40, 0.20, 0.10, 0.50],
                [0.70, 0.20, 0.05, 0.05, 0.50, 0.36, 0.30, 0.91, 0.65],
                [0.10, 0.05, 0.10, 0.88, 0.40, 0.10, 0.34, 0.12, 0.40],
            ],
            dtype=np.float32,
        )
        sess = _FakeSession(lambda _feed: [slice_outputs])
        engine = OnnxTaggerEngine(profile, session=sess, labels=labels)
        tensors = [np.zeros((448, 448, 3), dtype=np.float32) for _ in range(3)]
        res = engine.predict_tensors(tensors)

        self.assertEqual(res.slice_count, 3)
        self.assertAlmostEqual(res.rating_probs["explicit"], 0.88, places=5)
        tag_map = {t.name: (t.namespace, t.score) for t in res.tags}
        # 存宽门槛 general >= 0.35, character >= 0.70
        self.assertIn("1girl", tag_map)
        self.assertIn("solo", tag_map)  # 0.40 >= 0.35（存宽落库）
        self.assertIn("hatsune_miku", tag_map)  # 0.91 >= 0.70
        self.assertNotIn("low_conf_tag", tag_map)  # 0.34 < 0.35
        self.assertNotIn("low_char", tag_map)  # 0.65 < 0.70

    def test_tagger_community_apply_sigmoid_profile(self) -> None:
        comm_profile = ModelProfile(
            model_id="community-tagger-v1",
            display_name="Community Tagger",
            family="tagger_danbooru",
            tier="balanced",
            min_vram_gb=4.0,
            input_size=(224, 224),
            color_order="RGB",
            tensor_layout="NCHW",
            letterbox_mode="resize_stretch",
            norm_mean=(0.5, 0.5, 0.5),
            norm_std=(0.5, 0.5, 0.5),
            apply_sigmoid=True,
            store_thresholds={"general": 0.50, "character": 0.70},
            default_thresholds={"general": 0.60, "character": 0.85},
        )
        labels = [TagLabelSpec("general", "rating"), TagLabelSpec("cat", "general"), TagLabelSpec("dog", "general")]
        logits = np.array([[2.0, 3.0, -3.0]], dtype=np.float32)
        engine = OnnxTaggerEngine(comm_profile, session=_FakeSession(lambda _f: [logits]), labels=labels)
        res = engine.predict_tensors([np.zeros((3, 224, 224), dtype=np.float32)])
        self.assertEqual([t.name for t in res.tags], ["cat"])
        self.assertGreater(res.tags[0].score, 0.9)

    def test_face_detection_nms_and_scrfd_decode(self) -> None:
        # 1. NMS 过滤重叠框
        boxes = np.array([[10, 10, 110, 110], [12, 12, 112, 112], [200, 200, 300, 300]], dtype=np.float32)
        scores = np.array([0.95, 0.80, 0.90], dtype=np.float32)
        self.assertEqual(nms_boxes(boxes, scores, iou_threshold=0.4), [0, 2])

        img = Image.new("RGB", (640, 640), (180, 140, 120))

        # 2. SCRFD 9 路解码与 OnnxFaceEngine.detect_faces
        strides = (8, 16, 32)
        det_outputs: list[np.ndarray] = []
        counts = [(640 // s) * (640 // s) * 2 for s in strides]
        for idx, cnt in enumerate(counts):
            sc = np.zeros((cnt, 1), dtype=np.float32)
            if idx == 2:
                sc[10, 0] = 0.92
            det_outputs.append(sc)
        for idx, cnt in enumerate(counts):
            bb = np.zeros((cnt, 4), dtype=np.float32)
            if idx == 2:
                bb[10] = [2.0, 2.0, 2.0, 2.0]  # *32 => 128x128 框
            det_outputs.append(bb)
        for idx, cnt in enumerate(counts):
            kp = np.zeros((cnt, 10), dtype=np.float32)
            if idx == 2:
                kp[10] = [-0.6, -0.5, 0.6, -0.5, 0.0, 0.0, -0.5, 0.6, 0.5, 0.6]
            det_outputs.append(kp)

        dets = decode_scrfd_outputs(det_outputs, input_size=(640, 640), scale=1.0, score_thresh=0.5)
        self.assertEqual(len(dets), 1)
        self.assertAlmostEqual(dets[0].score, 0.92, places=4)

        face_profile = get_model_profile("buffalo_l")
        det_sess = _FakeSession(lambda _f: det_outputs)
        face_engine = OnnxFaceEngine(face_profile, detector_session=det_sess)
        res = face_engine.detect_faces(img)
        self.assertEqual(len(res), 1)
        self.assertAlmostEqual(res[0].score, 0.92, places=4)

    def test_prefetch_reuses_persistent_threads_and_preserves_order(self) -> None:
        profile = get_model_profile("wd-swinv2-tagger-v3")
        lock = threading.Lock()
        first_threads: set[int] = set()
        second_threads: set[int] = set()
        thread_names: set[str] = set()
        active_set = first_threads

        def _fake_prepare(path: str, _profile: ModelProfile, fallback_thumb_path=None) -> PreparedMedia:
            idx = int(path)
            # 让靠前的项解码更慢，验证输出仍严格保序
            if idx % 3 == 0:
                time.sleep(0.03)
            with lock:
                active_set.add(threading.get_ident())
                thread_names.add(threading.current_thread().name)
            return PreparedMedia(path=path, media_kind="image", tensors=[], slice_indices=[], orig_size=(1, 1))

        self.addCleanup(lambda: shutdown_prefetch_pool(wait=True))
        with mock.patch("core.tagger.engines.preprocess.prepare_media_inputs", side_effect=_fake_prepare):
            out1 = [r.item for r in iter_prefetched_media(range(6), profile, num_workers=2, max_queue_size=4, lower_priority=False)]
            active_set = second_threads
            out2 = [r.item for r in iter_prefetched_media(range(6), profile, num_workers=2, max_queue_size=4, lower_priority=False)]

        self.assertEqual(out1, [0, 1, 2, 3, 4, 5])
        self.assertEqual(out2, [0, 1, 2, 3, 4, 5])
        self.assertTrue(first_threads)
        self.assertTrue(first_threads.intersection(second_threads), f"expected thread reuse, got {first_threads} vs {second_threads}")
        self.assertTrue(all(name.startswith("ai-prefetch-") for name in thread_names), f"unexpected thread names: {thread_names}")

        shutdown_prefetch_pool(wait=True)
        with mock.patch("core.tagger.engines.preprocess.prepare_media_inputs", side_effect=_fake_prepare):
            out3 = [r.item for r in iter_prefetched_media(range(3), profile, num_workers=2, max_queue_size=2, lower_priority=False)]
        self.assertEqual(out3, [0, 1, 2])

    def test_prefetch_early_break_and_stop_event_exit_quickly(self) -> None:
        profile = get_model_profile("wd-swinv2-tagger-v3")
        lock = threading.Lock()
        started: list[int] = []

        def _slow_prepare(path: str, _profile: ModelProfile, fallback_thumb_path=None) -> PreparedMedia:
            idx = int(path)
            with lock:
                started.append(idx)
            time.sleep(0.05)
            return PreparedMedia(path=path, media_kind="image", tensors=[], slice_indices=[], orig_size=(1, 1))

        self.addCleanup(lambda: shutdown_prefetch_pool(wait=True))
        with mock.patch("core.tagger.engines.preprocess.prepare_media_inputs", side_effect=_slow_prepare):
            t0 = time.monotonic()
            got: list[int] = []
            for res in iter_prefetched_media(range(20), profile, num_workers=2, max_queue_size=4, lower_priority=False):
                got.append(res.item)
                break
            elapsed_break = time.monotonic() - t0
            self.assertEqual(got, [0])
            self.assertLess(elapsed_break, 0.5)
            # 等待已在途任务收口后确认未启动的后续项已被取消
            shutdown_prefetch_pool(wait=True)
            self.assertLess(len(started), 10)

        started.clear()
        stop_ev = threading.Event()
        timer = threading.Timer(0.05, stop_ev.set)
        gate = threading.Event()

        def _blocking_prepare(path: str, _profile: ModelProfile, fallback_thumb_path=None) -> PreparedMedia:
            idx = int(path)
            with lock:
                started.append(idx)
            gate.wait(timeout=1.5)
            return PreparedMedia(path=path, media_kind="image", tensors=[], slice_indices=[], orig_size=(1, 1))

        with mock.patch("core.tagger.engines.preprocess.prepare_media_inputs", side_effect=_blocking_prepare):
            timer.start()
            t1 = time.monotonic()
            try:
                stopped_items = list(
                    iter_prefetched_media(range(10), profile, num_workers=2, max_queue_size=4, lower_priority=False, stop_event=stop_ev)
                )
            finally:
                timer.cancel()
                gate.set()
            elapsed_stop = time.monotonic() - t1

        self.assertEqual(stopped_items, [])
        self.assertLess(elapsed_stop, 0.5)
        self.assertLess(len(started), 10)

    def test_static_large_jpeg_draft_fast_path_and_long_strip_untouched(self) -> None:
        wd_profile = get_model_profile("wd-swinv2-tagger-v3")
        large_jpg = os.path.join(self.tmpdir, "large.jpg")
        strip_jpg = os.path.join(self.tmpdir, "strip.jpg")
        Image.new("RGB", (2400, 1800), (180, 60, 30)).save(large_jpg, format="JPEG", quality=90)
        Image.new("RGB", (800, 3000), (30, 120, 200)).save(strip_jpg, format="JPEG", quality=90)

        from PIL import JpegImagePlugin

        draft_calls: list[tuple[str | None, tuple[int, int] | None]] = []
        orig_draft = JpegImagePlugin.JpegImageFile.draft

        def _spy_draft(self_im: Image.Image, mode: str | None, size: tuple[int, int] | None):
            draft_calls.append((mode, size))
            return orig_draft(self_im, mode, size)

        with mock.patch.object(JpegImagePlugin.JpegImageFile, "draft", new=_spy_draft):
            prep_large = prepare_media_inputs(large_jpg, wd_profile)
        self.assertEqual(prep_large.media_kind, "image")
        self.assertEqual(prep_large.orig_size, (2400, 1800))
        self.assertEqual(len(prep_large.tensors), 1)
        self.assertEqual(prep_large.tensors[0].shape, (448, 448, 3))
        self.assertEqual(prep_large.tensors[0].dtype, np.float32)
        self.assertTrue(prep_large.tensors[0].flags.c_contiguous)
        self.assertIn(("RGB", (896, 896)), draft_calls)

        draft_calls.clear()
        with mock.patch.object(JpegImagePlugin.JpegImageFile, "draft", new=_spy_draft):
            prep_strip = prepare_media_inputs(strip_jpg, wd_profile)
        self.assertEqual(draft_calls, [])
        self.assertEqual(prep_strip.media_kind, "long_strip")
        self.assertEqual(prep_strip.orig_size, (800, 3000))
        self.assertEqual(len(prep_strip.tensors), 5)
        for tensor in prep_strip.tensors:
            self.assertEqual(tensor.shape, (448, 448, 3))
            self.assertEqual(tensor.dtype, np.float32)
            self.assertTrue(tensor.flags.c_contiguous)

        # 确认 extract_animated_image_frames 仍返回可用副本（未随 with 块关闭）
        static_frames = extract_animated_image_frames(large_jpg)
        self.assertEqual(len(static_frames), 1)
        self.assertEqual(static_frames[0].size, (2400, 1800))
        self.assertEqual(static_frames[0].getpixel((0, 0))[0] > 100, True)

        # 验证 BGR/NCHW 优化后数值与基线一致
        grad_arr = np.zeros((16, 20, 3), dtype=np.uint8)
        grad_arr[..., 0] = 200
        grad_arr[..., 1] = 100
        grad_arr[..., 2] = 50
        grad_im = Image.fromarray(grad_arr, mode="RGB")
        prof = ModelProfile(
            model_id="bgr-nchw-norm",
            display_name="BGR NCHW Norm",
            family="tagger_danbooru",
            tier="balanced",
            min_vram_gb=4.0,
            input_size=(20, 16),
            color_order="BGR",
            tensor_layout="NCHW",
            letterbox_mode="resize_stretch",
            pixel_scale=1.0 / 255.0,
            norm_mean=(0.485, 0.456, 0.406),
            norm_std=(0.229, 0.224, 0.225),
        )
        actual = format_image_for_profile(grad_im, prof)
        expected = np.asarray(grad_im, dtype=np.float32)[..., ::-1]
        expected = expected * np.float32(1.0 / 255.0)
        expected = (expected - np.array([0.485, 0.456, 0.406], dtype=np.float32)) / np.array([0.229, 0.224, 0.225], dtype=np.float32)
        expected = np.ascontiguousarray(np.transpose(expected, (2, 0, 1)))
        self.assertEqual(actual.shape, expected.shape)
        self.assertEqual(actual.dtype, np.float32)
        self.assertTrue(actual.flags.c_contiguous)
        self.assertTrue(np.allclose(actual, expected, atol=1e-6))

    def test_tagger_decode_probs_vectorized_matches_baseline(self) -> None:
        profile = get_model_profile("wd-eva02-large-v3")
        labels = [
            TagLabelSpec("general", "rating"),
            TagLabelSpec("sensitive", "rating"),
            TagLabelSpec("questionable", "rating"),
            TagLabelSpec("explicit", "rating"),
        ]
        for i in range(10857):
            if i == 5000:
                labels.append(TagLabelSpec("explicit", "rating"))
            elif i % 10 == 0:
                labels.append(TagLabelSpec(f"char_{i:05d}", "character"))
            else:
                labels.append(TagLabelSpec(f"tag_{i:05d}", "general"))

        engine = OnnxTaggerEngine(profile, session=_FakeSession(lambda _f: [np.zeros((1, len(labels)), dtype=np.float32)]), labels=labels)

        def _baseline(probs: np.ndarray, *, gen_th: float, char_th: float, top_k: int = 50):
            rating_probs: dict[str, float] = {}
            tags = []
            limit = min(len(labels), int(probs.shape[0]))
            for idx in range(limit):
                spec = labels[idx]
                score = float(probs[idx])
                if spec.category == "rating":
                    rating_probs[spec.name.lower()] = score
                    continue
                th = char_th if spec.category == "character" else gen_th
                if score >= th:
                    tags.append((spec.name, spec.category, score))
            tags.sort(key=lambda t: (-t[2], t[0]))
            if top_k > 0:
                tags = tags[:top_k]
            for rname in ("general", "sensitive", "questionable", "explicit"):
                rating_probs.setdefault(rname, 0.0)
            return tags, rating_probs

        rng = np.random.default_rng(42)
        probs = rng.random(len(labels), dtype=np.float32) * np.float32(0.45)
        probs[10] = np.float32(0.35)  # float32 边界：float(np.float32(0.35)) < 0.35
        probs[14] = np.float32(0.70)  # character 边界
        probs[100] = np.float32(0.95)
        probs[5004] = np.float32(0.82)  # 中部 rating 覆盖

        for th_cfg in ({"general": 0.35, "character": 0.70}, {"general": 0.80, "character": 0.30}):
            res = engine._decode_probs(probs, slice_count=2, top_k=50, store_thresholds=th_cfg)
            exp_tags, exp_ratings = _baseline(probs, gen_th=th_cfg["general"], char_th=th_cfg["character"], top_k=50)
            self.assertEqual([(t.name, t.namespace, t.score) for t in res.tags], exp_tags)
            self.assertEqual(res.rating_probs, exp_ratings)
            self.assertEqual(res.slice_count, 2)

        # 全低于阈值边界
        low_probs = np.full(len(labels), 0.05, dtype=np.float32)
        low_probs[0] = np.float32(0.91)
        res_low = engine._decode_probs(low_probs, slice_count=1, top_k=50)
        self.assertEqual(res_low.tags, [])
        self.assertAlmostEqual(res_low.rating_probs["general"], 0.91, places=5)
        self.assertAlmostEqual(res_low.rating_probs["sensitive"], 0.05, places=5)

        # 截断概率向量短于词表
        short_probs = np.array([0.8, 0.2], dtype=np.float32)
        res_short = engine._decode_probs(short_probs, slice_count=1, top_k=50)
        exp_short_tags, exp_short_ratings = _baseline(short_probs, gen_th=0.35, char_th=0.70, top_k=50)
        self.assertEqual([(t.name, t.namespace, t.score) for t in res_short.tags], exp_short_tags)
        self.assertEqual(res_short.rating_probs, exp_short_ratings)


if __name__ == "__main__":
    unittest.main()
