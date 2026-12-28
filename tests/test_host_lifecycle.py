"""桌面宿主单实例互斥锁与优雅退出协议离线测试。"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
import uuid
from pathlib import Path
from unittest import mock

PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.db.database import MediaDatabase  # noqa: E402
from core.host_lifecycle import (  # noqa: E402
    SingleInstanceMutex,
    build_instance_mutex_name,
    graceful_shutdown_host,
)
from core.server.lifecycle import _LifecycleMixin  # noqa: E402
from core.server.prewarm import _PrewarmAndScanMixin  # noqa: E402


class _FakeStdin:
    def __init__(self, on_write=None) -> None:
        self.writes: list[bytes] = []
        self.drained = 0
        self._on_write = on_write

    def write(self, data: bytes) -> None:
        self.writes.append(data)
        if self._on_write is not None:
            self._on_write(data)

    async def drain(self) -> None:
        self.drained += 1


class _FakeHostProc:
    def __init__(self, *, exit_on_cmd: bool = True) -> None:
        self.returncode: int | None = None
        self.terminated = False
        self._done = asyncio.Event()

        def _on_write(data: bytes) -> None:
            if exit_on_cmd and data == b"EXIT\n":
                self.returncode = 0
                self._done.set()

        self.stdin = _FakeStdin(on_write=_on_write)

    async def wait(self) -> int:
        await self._done.wait()
        return int(self.returncode or 0)

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 1
        self._done.set()


class TestHostLifecycle(unittest.TestCase):
    def test_build_instance_mutex_name_normalized(self):
        with tempfile.TemporaryDirectory() as td:
            p1 = os.path.join(td, "PhanesDB")
            p2 = os.path.join(td, "phanesdb", ".")
            n1 = build_instance_mutex_name(p1)
            n2 = build_instance_mutex_name(p2)
            self.assertTrue(n1.startswith("Local\\PhanesDB_App_"))
            if os.name == "nt":
                self.assertEqual(n1, n2)

    def test_single_instance_mutex_acquire_contention_and_claim(self):
        name = f"Local\\PhanesDB_Test_{uuid.uuid4().hex[:12]}"
        acquired_ev = threading.Event()
        release_ev = threading.Event()
        released_ev = threading.Event()
        holder_result: list[bool] = []

        def _holder():
            m1 = SingleInstanceMutex(name=name)
            try:
                holder_result.append(m1.acquire())
                acquired_ev.set()
                release_ev.wait(timeout=5.0)
            finally:
                m1.release()
                released_ev.set()

        th = threading.Thread(target=_holder, daemon=True)
        th.start()
        self.assertTrue(acquired_ev.wait(timeout=3.0))
        self.assertEqual(holder_result, [True])

        m2 = SingleInstanceMutex(name=name)
        try:
            if os.name == "nt":
                # 跨线程/跨进程争用同一命名互斥锁：持锁期间应判定已占用且无法抢占
                self.assertFalse(m2.acquire())
                self.assertFalse(m2.try_claim(0))
                # 原持有线程释放后，等待方应能成功接管所有权
                release_ev.set()
                self.assertTrue(released_ev.wait(timeout=3.0))
                self.assertTrue(m2.try_claim(500))
            else:
                release_ev.set()
                self.assertTrue(m2.acquire())
        finally:
            release_ev.set()
            m2.release()
            th.join(timeout=3.0)

    def test_graceful_shutdown_host_prefers_stdin_exit(self):
        async def _run():
            proc = _FakeHostProc(exit_on_cmd=True)
            await graceful_shutdown_host(proc, timeout_sec=1.0)
            self.assertEqual(proc.stdin.writes, [b"EXIT\n"])
            self.assertEqual(proc.stdin.drained, 1)
            self.assertFalse(proc.terminated)
            self.assertEqual(proc.returncode, 0)

        asyncio.run(_run())

    def test_graceful_shutdown_host_falls_back_to_terminate_on_timeout(self):
        async def _run():
            proc = _FakeHostProc(exit_on_cmd=False)
            await graceful_shutdown_host(proc, timeout_sec=0.2)
            self.assertEqual(proc.stdin.writes, [b"EXIT\n"])
            self.assertTrue(proc.terminated)
            self.assertEqual(proc.returncode, 1)

        asyncio.run(_run())

    def test_graceful_shutdown_host_skips_already_exited(self):
        async def _run():
            proc = _FakeHostProc(exit_on_cmd=False)
            proc.returncode = 0
            await graceful_shutdown_host(proc, timeout_sec=0.2)
            self.assertEqual(proc.stdin.writes, [])
            self.assertFalse(proc.terminated)
            await graceful_shutdown_host(None, timeout_sec=0.2)

        asyncio.run(_run())

    def test_db_close_all_interrupts_slow_sqlite_query(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "slow_interrupt.db")
            db = MediaDatabase(db_path)
            started_ev = threading.Event()
            worker_exc: list[BaseException] = []

            def _slow_query():
                conn = db._get_conn()
                started_ev.set()
                try:
                    conn.execute(
                        "WITH RECURSIVE r(x) AS ("
                        "SELECT 1 UNION ALL SELECT x + 1 FROM r WHERE x < 50000000"
                        ") SELECT sum(x) FROM r"
                    ).fetchone()
                except BaseException as exc:
                    worker_exc.append(exc)

            th = threading.Thread(target=_slow_query, daemon=True)
            th.start()
            self.assertTrue(started_ev.wait(timeout=3.0))
            time.sleep(0.05)

            t0 = time.monotonic()
            db.close_all()
            close_elapsed = time.monotonic() - t0
            th.join(timeout=3.0)

            self.assertFalse(th.is_alive(), "慢 SQLite 查询未被 close_all() 及时中断")
            self.assertLess(close_elapsed, 2.0, f"close_all() 耗时过长: {close_elapsed:.2f}s")
            self.assertTrue(
                any(isinstance(e, sqlite3.OperationalError) for e in worker_exc),
                f"预期工作线程收到中断异常，实际: {worker_exc!r}",
            )

    def test_lifecycle_stop_closes_vocab_before_db_and_times_out_hanging_close_all(self):
        class _DummyServer(_LifecycleMixin):
            pass

        events: list[str] = []
        release_ev = threading.Event()

        srv = _DummyServer()
        srv._stop_event = threading.Event()
        srv._scan_lock = asyncio.Lock()
        srv._http_writers = set()
        srv._http_server = None
        srv._ws_clients = set()
        srv._ws_server = None
        srv._bootstrap_snapshot_dirty = False

        async def _noop_async():
            return None

        srv.plugin_manager = types.SimpleNamespace(shutdown_all=_noop_async)
        srv.cdp_hub = types.SimpleNamespace(stop=_noop_async)
        srv.flush_dirty_bootstrap_snapshot = _noop_async
        srv.thumbs = types.SimpleNamespace(close=lambda: events.append("thumbs.close"))
        srv.nl_tag_search = types.SimpleNamespace(
            vocab_index=types.SimpleNamespace(close=lambda: events.append("vocab.close"))
        )

        def _hanging_close_all():
            events.append("db.close_all")
            release_ev.wait(timeout=5.0)

        srv.db = types.SimpleNamespace(close_all=_hanging_close_all)

        async def _run():
            ticks = 0
            stop_done = asyncio.Event()

            async def _heartbeat():
                nonlocal ticks
                while not stop_done.is_set():
                    ticks += 1
                    await asyncio.sleep(0.03)

            hb_task = asyncio.create_task(_heartbeat())
            t0 = time.monotonic()
            try:
                with mock.patch("core.server.lifecycle._CLOSE_TIMEOUT_SEC", 0.2):
                    await asyncio.wait_for(srv.stop(), timeout=2.0)
            finally:
                elapsed = time.monotonic() - t0
                stop_done.set()
                await hb_task
                release_ev.set()
            return ticks, elapsed

        ticks, elapsed = asyncio.run(_run())
        self.assertEqual(events, ["vocab.close", "thumbs.close", "db.close_all"])
        self.assertGreaterEqual(ticks, 2, "db.close_all() 卡住期间事件循环疑似被阻塞")
        self.assertLess(elapsed, 1.5, f"lifecycle.stop() 未按超时及时返回: {elapsed:.2f}s")

    def test_prewarm_ensures_covering_index_before_cold_vocab_snapshot(self):
        class _DummyPrewarm(_PrewarmAndScanMixin):
            pass

        def _run_case(*, hydrate_hit: bool, with_lifecycle_helper: bool) -> list[str]:
            events: list[str] = []
            srv = _DummyPrewarm()
            srv._stop_event = threading.Event()

            async def _fake_bootstrap(_sort_by: str):
                return {"initial_gallery": {"items": []}}

            async def _fake_prewarm_files(*a, **kw):
                return 0

            async def _fake_cleanup_backups(**_kw):
                return {}

            srv._build_live_bootstrap_data = _fake_bootstrap
            srv._cleanup_expired_migration_backups_safe = _fake_cleanup_backups
            srv.thumbs = types.SimpleNamespace(
                prewarm_files=_fake_prewarm_files,
                enforce_cache_limit=lambda: 0,
            )

            def _ensure_sub_db_idx():
                events.append("sub_db.ensure_ai_vocab_covering_index")
                return False

            srv.db = types.SimpleNamespace(
                query_gallery_creators=lambda **kw: {},
                all_dbs=lambda: [("twitter", types.SimpleNamespace(ensure_ai_vocab_covering_index=_ensure_sub_db_idx))],
            )

            def _hydrate(**_kw):
                events.append("hydrate_from_disk")
                return hydrate_hit

            def _get_snapshot(**_kw):
                events.append("get_snapshot")
                return object()

            srv.nl_tag_search = types.SimpleNamespace(
                vocab_index=types.SimpleNamespace(
                    hydrate_from_disk=_hydrate,
                    get_snapshot=_get_snapshot,
                )
            )
            if with_lifecycle_helper:
                async def _ensure_helper():
                    events.append("ensure_indexes")
                    return {"twitter": False}

                srv._ensure_ai_vocab_covering_indexes_safe = _ensure_helper

            fake_dict = types.SimpleNamespace(get_stats=lambda: {})
            fake_cfg = {"ui_state": {"gallery_sort_by": "works_desc"}, "preferences": {"restore_last_session": False}}
            with (
                mock.patch("core.server.prewarm.load_app_settings", return_value=fake_cfg),
                mock.patch("core.server.prewarm.default_tag_dict", return_value=fake_dict),
            ):
                asyncio.run(srv.run_background_prewarm(delay_sec=0.0))
            return events

        self.assertEqual(
            _run_case(hydrate_hit=False, with_lifecycle_helper=True),
            ["hydrate_from_disk", "ensure_indexes", "get_snapshot"],
        )
        self.assertEqual(
            _run_case(hydrate_hit=False, with_lifecycle_helper=False),
            ["hydrate_from_disk", "sub_db.ensure_ai_vocab_covering_index", "get_snapshot"],
        )
        self.assertEqual(
            _run_case(hydrate_hit=True, with_lifecycle_helper=True),
            ["hydrate_from_disk"],
        )


if __name__ == "__main__":
    unittest.main()
