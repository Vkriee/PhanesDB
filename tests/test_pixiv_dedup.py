"""Pixiv PID 去重索引两阶段加载、mtime_ns 缓存、并发合并与故障注入单测。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from typing import Any
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from plugins.pixiv import plugin_runner as pixiv_runner
from plugins.pixiv.dedup import _CACHE_VERSION, PixivDedupIndex


def _touch_file(path: str, data: bytes = b"img") -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


class TestPixivDedupIndex(unittest.IsolatedAsyncioTestCase):
    def test_cold_start_build_uid_map_cross_dir_reuse_and_record_saved_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            cache_path = os.path.join(tmp, "cache", "dedup_index_cache.json")

            a_dir = os.path.join(lib, "Alice(1001)")
            b_dir = os.path.join(lib, "Bob(2002)")
            c_dir = os.path.join(lib, "MiscNoUid")
            _touch_file(os.path.join(a_dir, "111_p0.jpg"))
            _touch_file(os.path.join(a_dir, "111_p1.png"))
            _touch_file(os.path.join(a_dir, "222.mp4"))
            _touch_file(os.path.join(a_dir, "333_p0.jpg.part"))  # 临时文件应忽略
            _touch_file(os.path.join(a_dir, "cover.jpg"))  # 非数字开头应预筛跳过
            _touch_file(os.path.join(b_dir, "444_p0.webp"))
            _touch_file(os.path.join(c_dir, "555_p0.gif"))

            dedup = PixivDedupIndex(cache_path=cache_path)
            self.assertFalse(hasattr(dedup, "folder_pids"))

            stats = dedup.load(lib)
            self.assertTrue(dedup.index_ready)
            self.assertTrue(stats["cache_saved"])
            self.assertEqual(stats["cache_hits"], 0)
            self.assertEqual(stats["rescanned_dirs"], 3)
            self.assertEqual(dedup.uid_to_folder["1001"], "Alice(1001)")
            self.assertEqual(dedup.uid_to_folder["2002"], "Bob(2002)")
            self.assertIn("111", dedup.pid_files)
            self.assertIn("222", dedup.pid_files)
            self.assertIn("444", dedup.pid_files)
            self.assertIn("555", dedup.pid_files)
            self.assertNotIn("333", dedup.pid_files)
            self.assertTrue(os.path.isfile(cache_path))
            self.assertFalse(os.path.exists(f"{cache_path}.tmp"))

            # 跨目录复用查询：在 Bob 目录查 Alice 的 111 多页图与 222 动图
            res_multi = dedup.check_work_in_dir("111", b_dir, page_count=2, is_ugoira=False)
            self.assertFalse(res_multi["complete_in_target"])
            self.assertEqual(len(res_multi["reusable_files"]), 2)

            res_ugo = dedup.check_work_in_dir("222", b_dir, page_count=1, is_ugoira=True)
            self.assertFalse(res_ugo["complete_in_target"])
            self.assertEqual(len(res_ugo["reusable_files"]), 1)

            # target_dir 直接命中
            res_hit = dedup.check_work_in_dir("444", b_dir, page_count=1, is_ugoira=False)
            self.assertTrue(res_hit["complete_in_target"])
            self.assertEqual(len(res_hit["existing_target_files"]), 1)

            # 运行时 record_saved_file 可立即被跨目录查询命中
            new_fp = _touch_file(os.path.join(b_dir, "777_p0.jpg"))
            dedup.record_saved_file("777", new_fp, "Bob(2002)")
            res_new = dedup.check_work_in_dir("777", a_dir, page_count=1, is_ugoira=False)
            self.assertFalse(res_new["complete_in_target"])
            self.assertEqual(res_new["reusable_files"], [new_fp])

    def test_warm_start_cache_hit_skips_unchanged_dirs_and_skips_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            cache_path = os.path.join(tmp, "dedup_index_cache.json")
            _touch_file(os.path.join(lib, "Alice(1)", "100_p0.jpg"))
            _touch_file(os.path.join(lib, "Bob(2)", "200_p0.png"))

            d1 = PixivDedupIndex(cache_path=cache_path)
            s1 = d1.load(lib)
            self.assertTrue(s1["cache_saved"])
            cache_mtime_before = os.stat(cache_path).st_mtime_ns

            time.sleep(0.02)
            d2 = PixivDedupIndex(cache_path=cache_path)
            with mock.patch.object(
                PixivDedupIndex,
                "_scan_dir_files",
                wraps=PixivDedupIndex._scan_dir_files,
            ) as scan_spy:
                s2 = d2.load(lib)

            scan_spy.assert_not_called()
            self.assertEqual(s2["cache_hits"], 2)
            self.assertEqual(s2["rescanned_dirs"], 0)
            self.assertEqual(s2["removed_dirs"], 0)
            self.assertFalse(s2["cache_saved"])
            self.assertEqual(os.stat(cache_path).st_mtime_ns, cache_mtime_before)
            self.assertIn("100", d2.pid_files)
            self.assertIn("200", d2.pid_files)

    def test_incremental_rescan_modified_new_deleted_and_nested_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            cache_path = os.path.join(tmp, "dedup_index_cache.json")
            a_dir = os.path.join(lib, "Alice(1)")
            b_dir = os.path.join(lib, "Bob(2)")
            c_dir = os.path.join(lib, "Carol(3)")
            _touch_file(os.path.join(a_dir, "101_p0.jpg"))
            _touch_file(os.path.join(b_dir, "201_p0.jpg"))

            d1 = PixivDedupIndex(cache_path=cache_path)
            d1.load(lib)

            # 修改 Alice（新增文件并显式推进 mtime_ns 避免文件系统时间粒度相同）
            old_a_mtime = os.stat(a_dir).st_mtime_ns
            _touch_file(os.path.join(a_dir, "102_p0.jpg"))
            os.utime(a_dir, ns=(old_a_mtime + 10_000_000, old_a_mtime + 10_000_000))

            # 新增 Carol（含嵌套子目录）
            _touch_file(os.path.join(c_dir, "sub", "301_p0.png"))

            # 删除 Bob
            os.remove(os.path.join(b_dir, "201_p0.jpg"))
            os.rmdir(b_dir)

            scanned_paths: list[str] = []
            orig_scan = PixivDedupIndex._scan_dir_files

            def _tracking_scan(dp: str):
                scanned_paths.append(os.path.basename(dp))
                return orig_scan(dp)

            d2 = PixivDedupIndex(cache_path=cache_path)
            with mock.patch.object(PixivDedupIndex, "_scan_dir_files", side_effect=_tracking_scan):
                s2 = d2.load(lib)

            self.assertEqual(sorted(scanned_paths), ["Alice(1)", "Carol(3)"])
            self.assertEqual(s2["cache_hits"], 0)
            self.assertEqual(s2["rescanned_dirs"], 2)
            self.assertEqual(s2["removed_dirs"], 1)
            self.assertTrue(s2["cache_saved"])
            self.assertIn("102", d2.pid_files)
            self.assertIn("301", d2.pid_files)
            self.assertNotIn("201", d2.pid_files)

            # 再次加载：Alice 应命中缓存，仅 Carol 因 has_subdirs=True 继续复扫保障子目录变更可见
            scanned_paths.clear()
            d3 = PixivDedupIndex(cache_path=cache_path)
            with mock.patch.object(PixivDedupIndex, "_scan_dir_files", side_effect=_tracking_scan):
                s3 = d3.load(lib)
            self.assertEqual(scanned_paths, ["Carol(3)"])
            self.assertEqual(s3["cache_hits"], 1)
            self.assertIn("301", d3.pid_files)

    def test_fault_injection_corrupt_version_missing_fields_and_lib_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            cache_path = os.path.join(tmp, "dedup_index_cache.json")
            _touch_file(os.path.join(lib, "Alice(1)", "101_p0.jpg"))

            bad_payloads = [
                "{not-valid-json",
                json.dumps(["unexpected", "list"]),
                json.dumps({"version": _CACHE_VERSION + 99, "library_path": lib, "dirs": {}}),
                json.dumps({"version": _CACHE_VERSION, "library_path": lib}),  # 缺 dirs
                json.dumps({"version": _CACHE_VERSION, "library_path": os.path.join(tmp, "other_lib"), "dirs": {}}),
            ]

            for idx, payload in enumerate(bad_payloads):
                with self.subTest(case=idx):
                    with open(cache_path, "w", encoding="utf-8") as fh:
                        fh.write(payload)

                    dedup = PixivDedupIndex(cache_path=cache_path)
                    stats = dedup.load(lib)
                    self.assertTrue(stats["cache_saved"])
                    self.assertEqual(stats["cache_hits"], 0)
                    self.assertEqual(stats["rescanned_dirs"], 1)
                    self.assertIn("101", dedup.pid_files)

                    with open(cache_path, "r", encoding="utf-8") as fh:
                        healed = json.load(fh)
                    self.assertEqual(healed["version"], _CACHE_VERSION)
                    self.assertIn("Alice(1)", healed["dirs"])

    def test_background_load_merges_runtime_record_saved_file_and_cancel_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            cache_path = os.path.join(tmp, "dedup_index_cache.json")
            a_dir = os.path.join(lib, "Alice(1)")
            b_dir = os.path.join(lib, "Bob(2)")
            _touch_file(os.path.join(a_dir, "101_p0.jpg"))
            _touch_file(os.path.join(b_dir, "201_p0.jpg"))

            dedup = PixivDedupIndex(cache_path=cache_path)
            top_dirs = dedup.load_top_level(lib)
            self.assertEqual(dedup.uid_to_folder["1"], "Alice(1)")
            self.assertEqual(dedup.pid_files, {})

            scan_started = threading.Event()
            allow_finish = threading.Event()
            orig_scan = PixivDedupIndex._scan_dir_files

            def _slow_scan(dp: str):
                scan_started.set()
                allow_finish.wait(timeout=3.0)
                return orig_scan(dp)

            bg_result: dict[str, Any] = {}

            def _worker() -> None:
                bg_result.update(
                    dedup.load_background(
                        lib,
                        top_dirs=top_dirs,
                        cache_path=cache_path,
                        max_workers=2,
                    )
                )

            with mock.patch.object(PixivDedupIndex, "_scan_dir_files", side_effect=_slow_scan):
                th = threading.Thread(target=_worker)
                th.start()
                self.assertTrue(scan_started.wait(timeout=2.0))

                # 在后台扫描期间写入新下载文件（模拟 spider 并发下载）
                rt_file = _touch_file(os.path.join(a_dir, "999_p0.jpg"))
                dedup.record_saved_file("999", rt_file, "Alice(1)")

                # 同时模拟并发读查询无竞态异常
                check_res = dedup.check_work_in_dir("999", b_dir, page_count=1, is_ugoira=False)
                self.assertEqual(check_res["reusable_files"], [rt_file])

                allow_finish.set()
                th.join(timeout=3.0)

            self.assertFalse(bg_result.get("cancelled"))
            self.assertTrue(dedup.index_ready)
            # 后台扫描完成后，旧文件与运行时新记录必须同时存在
            self.assertIn("101", dedup.pid_files)
            self.assertIn("201", dedup.pid_files)
            self.assertIn("999", dedup.pid_files)
            self.assertEqual(dedup.pid_files["999"]["999_p0.jpg"], rt_file)

            # cancel_event 已置位时，不应落盘缓存或覆盖现有 pid_files
            cancel_path = os.path.join(tmp, "cancelled_cache.json")
            ev = threading.Event()
            ev.set()
            res_cancel = dedup.load_background(lib, top_dirs=top_dirs, cache_path=cancel_path, cancel_event=ev)
            self.assertTrue(res_cancel["cancelled"])
            self.assertFalse(os.path.exists(cancel_path))

    async def test_single_creator_mode_scans_only_top_level_and_target_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = os.path.join(tmp, "lib")
            cache_path = os.path.join(tmp, "cache.json")
            _touch_file(os.path.join(lib, "Alice(111)", "1001_p0.jpg"))
            _touch_file(os.path.join(lib, "Bob(222)", "2001_p0.jpg"))
            _touch_file(os.path.join(lib, "Carol(333)", "3001_p0.jpg"))

            scanned_dirs: list[str] = []
            orig_scan = PixivDedupIndex._scan_dir_files

            def _tracking_scan(dp: str):
                scanned_dirs.append(os.path.basename(dp))
                return orig_scan(dp)

            captured_dedup: list[PixivDedupIndex] = []

            class _FakeDownloader:
                is_closed = False

                async def aclose(self) -> None:
                    self.is_closed = True

            class _FakeEngine:
                def __init__(self, downloader=None):
                    self.downloader = downloader

                async def run(self, spiders, max_concurrent_spiders=1):
                    for sp in spiders:
                        captured_dedup.append(sp.dedup)

            cfg = {
                "paths": {"library_path": lib},
                "auth": {"cookies": "PHPSESSID=999_secret", "uid": "999"},
                "targets": {"crawl_my_bookmarks": False, "artist_uids": []},
                "crawler": {"api_delay": 0.1},
                "downloader": {},
            }
            args = argparse.Namespace(mode="update", single_creator="222", max_pages=None)
            with (
                mock.patch.object(pixiv_runner, "_load_cfg", return_value=cfg),
                mock.patch.object(pixiv_runner, "DEFAULT_DEDUP_CACHE_PATH", cache_path),
                mock.patch.object(pixiv_runner, "Downloader", side_effect=lambda **_kw: _FakeDownloader()),
                mock.patch.object(pixiv_runner, "Engine", _FakeEngine),
                mock.patch.object(pixiv_runner, "emit_event"),
                mock.patch.object(PixivDedupIndex, "_scan_dir_files", side_effect=_tracking_scan),
            ):
                await pixiv_runner._run_round(args, "update", 1)

            # 仅扫描了目标画师 Bob(222)，未扫描 Alice(111) / Carol(333)，也未写缓存文件
            self.assertEqual(scanned_dirs, ["Bob(222)"])
            self.assertFalse(os.path.exists(cache_path))
            self.assertEqual(len(captured_dedup), 1)
            d = captured_dedup[0]
            self.assertEqual(d.uid_to_folder["111"], "Alice(111)")
            self.assertEqual(d.uid_to_folder["222"], "Bob(222)")
            self.assertIn("2001", d.pid_files)
            self.assertNotIn("1001", d.pid_files)
            self.assertNotIn("3001", d.pid_files)


if __name__ == "__main__":
    unittest.main()
