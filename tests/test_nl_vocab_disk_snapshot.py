"""
@role: AI 自然语言搜图词库磁盘快照存储模块离线单元测试
"""

from __future__ import annotations

import ast
import json
import logging
import os
import tempfile
import unittest
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import patch

from core.nl_search import vocab_snapshot_store as store


@dataclass(frozen=True)
class _FakeVocabEntry:
    name: str
    count: int
    translated_name: str = ""
    category: str = ""


class TestNlVocabDiskSnapshot(unittest.TestCase):
    def test_module_does_not_import_vocab(self) -> None:
        src_path = os.path.abspath(store.__file__)
        with open(src_path, "r", encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename=src_path)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn("vocab", node.module.split("."))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name, "core.nl_search.vocab")

    def test_save_and_load_roundtrip_empty_and_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            snap_path = os.path.join(tmpdir, "nested", "nl_vocab_snapshot.json")
            th_sig = (("general", 0.35), ("character", 0.85))
            sig_full = [["pixiv", 1024, 100, 64, 101]]
            sig_scoped = [["twitter", 2048, 200, 0, 0]]

            obj_entries = [
                _FakeVocabEntry("1girl", 42, "1个女孩", "general"),
                _FakeVocabEntry("hatsune_miku", 15, "初音未来", "character"),
                _FakeVocabEntry("", 99, "空名应被过滤", "general"),
                _FakeVocabEntry("zero_tag", 0, "零计数应被过滤", "general"),
            ]
            ok_full = store.save_vocab_disk_snapshot(
                snap_path,
                scope_key="",
                th_sig=th_sig,
                vocab_mtime_ns=123456,
                db_disk_sig=sig_full,
                entries=obj_entries,
            )
            self.assertTrue(ok_full)

            tuple_entries = [
                ("cat_ears", 7, "猫耳", "general"),
                ("blue_sky", 3, "蓝天", "general"),
                ("neg_count", -2, "负数", "general"),
            ]
            ok_scoped = store.save_vocab_disk_snapshot(
                snap_path,
                scope_key="twitter",
                th_sig=th_sig,
                vocab_mtime_ns=789012,
                db_disk_sig=sig_scoped,
                entries=tuple_entries,
            )
            self.assertTrue(ok_scoped)

            loaded_full = store.load_vocab_disk_snapshot(
                snap_path,
                scope_key="",
                expected_th_sig=(("general", 0.35004), ("character", 0.84996)),
            )
            self.assertIsNotNone(loaded_full)
            assert loaded_full is not None
            self.assertEqual(
                loaded_full["entries"],
                [
                    ("1girl", 42, "1个女孩", "general"),
                    ("hatsune_miku", 15, "初音未来", "character"),
                ],
            )
            self.assertEqual(loaded_full["db_disk_sig"], sig_full)
            self.assertEqual(loaded_full["vocab_mtime_ns"], 123456)
            self.assertGreater(loaded_full["saved_at"], 0.0)

            loaded_scoped = store.load_vocab_disk_snapshot(
                snap_path,
                scope_key="twitter",
                expected_th_sig=th_sig,
            )
            self.assertIsNotNone(loaded_scoped)
            assert loaded_scoped is not None
            self.assertEqual(
                loaded_scoped["entries"],
                [("cat_ears", 7, "猫耳", "general"), ("blue_sky", 3, "蓝天", "general")],
            )
            self.assertEqual(loaded_scoped["db_disk_sig"], sig_scoped)
            self.assertEqual(loaded_scoped["vocab_mtime_ns"], 789012)

            # 无残留 tmp 文件
            self.assertEqual(os.listdir(os.path.dirname(snap_path)), ["nl_vocab_snapshot.json"])

    def test_multi_scope_pruning_keeps_full_library_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            snap_path = os.path.join(tmpdir, "nl_vocab_snapshot.json")
            th_sig = (("general", 0.35),)
            sample = [("tag_a", 5, "标签A", "general")]

            # 写入时间递增："" 最旧，s1..s3 依次更新
            times = iter([100.0, 200.0, 300.0, 400.0])
            with patch.object(store.time, "time", side_effect=lambda: next(times)):
                self.assertTrue(
                    store.save_vocab_disk_snapshot(
                        snap_path,
                        scope_key="",
                        th_sig=th_sig,
                        vocab_mtime_ns=1,
                        db_disk_sig=None,
                        entries=sample,
                        max_scopes=3,
                    )
                )
                for key in ("s1", "s2", "s3"):
                    self.assertTrue(
                        store.save_vocab_disk_snapshot(
                            snap_path,
                            scope_key=key,
                            th_sig=th_sig,
                            vocab_mtime_ns=1,
                            db_disk_sig=None,
                            entries=sample,
                            max_scopes=3,
                        )
                    )

            with open(snap_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            scopes = set(raw["scopes"].keys())
            self.assertEqual(scopes, {"", "s2", "s3"})

    def test_compute_db_disk_signature_with_wal_and_memory_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_a = os.path.join(tmpdir, "a.db")
            db_b = os.path.join(tmpdir, "b.db")
            with open(db_a, "wb") as f:
                f.write(b"a" * 32)
            with open(db_b, "wb") as f:
                f.write(b"b" * 64)

            dbs = [
                ("src_b", SimpleNamespace(db_path=db_b)),
                ("src_a", SimpleNamespace(db_path=db_a)),
            ]
            sig1 = store.compute_db_disk_signature(dbs)
            self.assertIsNotNone(sig1)
            assert sig1 is not None
            # 按 src 排序
            self.assertEqual([row[0] for row in sig1], ["src_a", "src_b"])
            self.assertEqual(sig1[0][1], 32)
            self.assertEqual((sig1[0][3], sig1[0][4]), (0, 0))
            self.assertEqual(sig1[1][1], 64)

            # 创建 -wal 文件后签名应变化
            wal_a = f"{db_a}-wal"
            with open(wal_a, "wb") as f:
                f.write(b"w" * 128)
            sig2 = store.compute_db_disk_signature(dbs)
            self.assertIsNotNone(sig2)
            assert sig2 is not None
            self.assertEqual(sig2[0][3], 128)
            self.assertGreater(sig2[0][4], 0)
            self.assertNotEqual(sig1, sig2)

            # 内存库与无路径对象均返回 None
            self.assertIsNone(
                store.compute_db_disk_signature([("mem", SimpleNamespace(db_path=":memory:"))])
            )
            self.assertIsNone(
                store.compute_db_disk_signature([("none_obj", SimpleNamespace())])
            )
            self.assertIsNone(
                store.compute_db_disk_signature(
                    [("missing", SimpleNamespace(db_path=os.path.join(tmpdir, "no.db")))]
                )
            )
            self.assertIsNone(
                store.compute_db_disk_signature(
                    [("src_a", SimpleNamespace(db_path=db_a)), ("mem", SimpleNamespace(db_path=":memory:"))]
                )
            )

    def test_fault_injection_load_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            th_sig = (("general", 0.35),)

            # 1) 缺失文件
            missing = os.path.join(tmpdir, "missing.json")
            self.assertIsNone(
                store.load_vocab_disk_snapshot(missing, scope_key="", expected_th_sig=th_sig)
            )

            # 2) 空文件
            empty = os.path.join(tmpdir, "empty.json")
            with open(empty, "w", encoding="utf-8") as f:
                f.write("")
            self.assertIsNone(
                store.load_vocab_disk_snapshot(empty, scope_key="", expected_th_sig=th_sig)
            )

            # 3) 损坏 JSON
            corrupt = os.path.join(tmpdir, "corrupt.json")
            with open(corrupt, "w", encoding="utf-8") as f:
                f.write("{broken json")
            self.assertIsNone(
                store.load_vocab_disk_snapshot(corrupt, scope_key="", expected_th_sig=th_sig)
            )

            # 4) 版本不匹配
            bad_ver = os.path.join(tmpdir, "bad_ver.json")
            with open(bad_ver, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "version": store.VOCAB_SNAPSHOT_VERSION + 99,
                        "scopes": {
                            "": {
                                "ai_thresholds": [["general", 0.35]],
                                "entries": [["tag", 1, "", "general"]],
                            }
                        },
                    },
                    f,
                )
            self.assertIsNone(
                store.load_vocab_disk_snapshot(bad_ver, scope_key="", expected_th_sig=th_sig)
            )

            # 5) 阈值签名不匹配
            valid = os.path.join(tmpdir, "valid.json")
            self.assertTrue(
                store.save_vocab_disk_snapshot(
                    valid,
                    scope_key="",
                    th_sig=th_sig,
                    vocab_mtime_ns=10,
                    db_disk_sig=None,
                    entries=[("tag", 2, "标签", "general")],
                )
            )
            self.assertIsNone(
                store.load_vocab_disk_snapshot(
                    valid, scope_key="", expected_th_sig=(("general", 0.5),)
                )
            )

            # 6) 清洗后 entries 为空
            bad_entries = os.path.join(tmpdir, "bad_entries.json")
            with open(bad_entries, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "version": store.VOCAB_SNAPSHOT_VERSION,
                        "scopes": {
                            "": {
                                "ai_thresholds": [["general", 0.35]],
                                "entries": [["", 5, "", ""], ["ok", 0, "", ""], ["bad_row"]],
                            }
                        },
                    },
                    f,
                )
            self.assertIsNone(
                store.load_vocab_disk_snapshot(bad_entries, scope_key="", expected_th_sig=th_sig)
            )

    def test_fault_injection_replace_error_cleans_tmp_and_preserves_existing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            snap_path = os.path.join(tmpdir, "nl_vocab_snapshot.json")
            th_sig = (("general", 0.35),)

            self.assertTrue(
                store.save_vocab_disk_snapshot(
                    snap_path,
                    scope_key="",
                    th_sig=th_sig,
                    vocab_mtime_ns=11,
                    db_disk_sig=[["pixiv", 10, 20, 0, 0]],
                    entries=[("original_tag", 9, "原标签", "general")],
                )
            )

            with patch.object(store.os, "replace", side_effect=OSError("disk full")):
                ok = store.save_vocab_disk_snapshot(
                    snap_path,
                    scope_key="",
                    th_sig=th_sig,
                    vocab_mtime_ns=22,
                    db_disk_sig=[["pixiv", 30, 40, 0, 0]],
                    entries=[("new_tag", 100, "新标签", "general")],
                )
            self.assertFalse(ok)
            # 临时文件已被清理
            self.assertEqual(os.listdir(tmpdir), ["nl_vocab_snapshot.json"])

            # 已有快照未被污染
            loaded = store.load_vocab_disk_snapshot(
                snap_path, scope_key="", expected_th_sig=th_sig
            )
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded["entries"], [("original_tag", 9, "原标签", "general")])
            self.assertEqual(loaded["vocab_mtime_ns"], 11)

    def test_log_vocab_build_timings_levels(self) -> None:
        test_logger = logging.getLogger("test.nl_vocab.timings")
        with self.assertLogs(test_logger, level="DEBUG") as cm:
            store.log_vocab_build_timings(
                test_logger,
                scope_key="",
                mode="rebuild",
                entry_count=120,
                total_ms=420.5,
                phases_ms={"scan": 300.1, "dict": 120.4},
                slow_threshold_ms=300.0,
            )
            store.log_vocab_build_timings(
                test_logger,
                scope_key="pixiv",
                mode="snapshot",
                entry_count=120,
                total_ms=12.3,
                phases_ms={"load": 12.3},
                slow_threshold_ms=300.0,
            )
        self.assertEqual(len(cm.output), 2)
        self.assertIn("INFO:", cm.output[0])
        self.assertIn("mode=rebuild", cm.output[0])
        self.assertIn("scope=*", cm.output[0])
        self.assertIn("scan=300.1ms", cm.output[0])
        self.assertIn("DEBUG:", cm.output[1])
        self.assertIn("mode=snapshot", cm.output[1])
        self.assertIn("scope=pixiv", cm.output[1])


if __name__ == "__main__":
    unittest.main()
