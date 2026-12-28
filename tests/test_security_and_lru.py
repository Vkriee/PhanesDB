"""安全加固（CORS/请求体限制）、缩略图 LRU 自动淘汰与迁移 003、拆包兼容性测试。"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.server import MAX_REQUEST_BODY_BYTES, PhanesDBCoreServer
from core.thumbs import ThumbnailService


def _load_migration_003():
    path = os.path.join(PROJECT_ROOT, "tools", "migrations", "003_thumbs_cache_lru.py")
    spec = importlib.util.spec_from_file_location("mig_003_test", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSecurityLruAndRefactor(unittest.TestCase):
    def test_cors_and_http_bounds(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                srv = PhanesDBCoreServer(
                    http_port=0,
                    ws_port=0,
                    auto_scan_on_start=False,
                    snapshot_path=os.path.join(tmp, "snap.json"),
                )
                await srv.start()
                try:
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    base = srv.base_url

                    def _fetch(req: urllib.request.Request):
                        try:
                            with opener.open(req, timeout=5) as resp:
                                return resp.status, dict(resp.headers.items())
                        except urllib.error.HTTPError as exc:
                            headers = dict(exc.headers.items()) if exc.headers else {}
                            code = exc.code
                            exc.close()
                            return code, headers

                    # 1. 无 Origin 直连正常返回 200 且不带 wildcard CORS
                    req_direct = urllib.request.Request(f"{base}/api/health", method="GET")
                    status, headers = await asyncio.to_thread(_fetch, req_direct)
                    self.assertEqual(status, 200)
                    self.assertIsNone(headers.get("Access-Control-Allow-Origin"))

                    # 2. 合法本机 Origin 返回 200 并回显 Origin
                    req_local = urllib.request.Request(
                        f"{base}/api/health",
                        headers={"Origin": "http://localhost:5173"},
                        method="GET",
                    )
                    status, headers = await asyncio.to_thread(_fetch, req_local)
                    self.assertEqual(status, 200)
                    self.assertEqual(headers.get("Access-Control-Allow-Origin"), "http://localhost:5173")
                    self.assertEqual(headers.get("Vary"), "Origin")

                    # 3. 外部恶意 Origin 拒绝返回 403 且不下发 CORS 头
                    req_evil = urllib.request.Request(
                        f"{base}/api/health",
                        headers={"Origin": "https://evil.example.com"},
                        method="GET",
                    )
                    status, headers = await asyncio.to_thread(_fetch, req_evil)
                    self.assertEqual(status, 403)
                    self.assertIsNone(headers.get("Access-Control-Allow-Origin"))

                    # 4. 非法 JSON 请求体返回 400
                    req_bad_json = urllib.request.Request(
                        f"{base}/api/settings",
                        data=b"{bad-json",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    status, _ = await asyncio.to_thread(_fetch, req_bad_json)
                    self.assertEqual(status, 400)

                    # 5. 超限 Content-Length 返回 413（通过裸 TCP 验证，无需发送 16MB 载荷）
                    reader, writer = await asyncio.open_connection(srv.host, srv.http_port)
                    try:
                        raw_req = (
                            f"POST /api/settings HTTP/1.1\r\n"
                            f"Host: {srv.host}:{srv.http_port}\r\n"
                            f"Content-Length: {MAX_REQUEST_BODY_BYTES + 1024}\r\n"
                            f"Connection: close\r\n\r\n"
                        ).encode("ascii")
                        writer.write(raw_req)
                        await writer.drain()
                        status_line = (await asyncio.wait_for(reader.readline(), timeout=5.0)).decode("latin-1")
                        self.assertIn("413", status_line)
                    finally:
                        writer.close()
                        await writer.wait_closed()
                finally:
                    await srv.stop()

        asyncio.run(_run())

    def test_thumbs_lru_eviction_and_migration_003(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "data")
            os.makedirs(data_dir, exist_ok=True)
            db_path = os.path.join(data_dir, "thumbs_cache.db")

            # 模拟旧版无 last_accessed_at 列的 thumbs_cache.db
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE cache_entries (
                    cache_key  TEXT PRIMARY KEY,
                    kind       TEXT NOT NULL,
                    data       BLOB NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT INTO cache_entries VALUES ('old_thumb', 'thumb', ?, 1000, 100)",
                (b"A" * 1000,),
            )
            conn.execute(
                "INSERT INTO cache_entries VALUES ('mid_thumb', 'thumb', ?, 1000, 200)",
                (b"B" * 1000,),
            )
            conn.execute(
                "INSERT INTO cache_entries VALUES ('new_thumb', 'thumb', ?, 1000, 300)",
                (b"C" * 1000,),
            )
            conn.execute(
                "INSERT INTO cache_entries VALUES ('avatar_1', 'avatar', ?, 2000, 50)",
                (b"V" * 2000,),
            )
            conn.commit()
            conn.close()

            # 执行迁移 003
            mig = _load_migration_003()
            res = mig.migrate(tmp)
            self.assertFalse(res["skipped"])
            self.assertTrue(res["added_column"])
            self.assertEqual(res["backfilled"], 4)

            # 再次执行应幂等跳过加列
            res2 = mig.migrate(tmp)
            self.assertFalse(res2["added_column"])

            # 通过 ThumbnailService 触发 LRU 淘汰：缩略图总量 3000B，上限设 2200B -> 淘汰至 <= 1870B
            svc = ThumbnailService(
                os.path.join(data_dir, "thumbs"),
                os.path.join(data_dir, "avatars"),
                cache_db_path=db_path,
                max_cache_mb=1,
            )
            try:
                ev = svc.enforce_cache_limit(max_bytes=2200)
                self.assertEqual(ev["evicted"], 2)
                # 最旧的两个 thumb 被淘汰，最新的 thumb 与 avatar 完整保留
                self.assertIsNone(svc._store.get("old_thumb"))
                self.assertIsNone(svc._store.get("mid_thumb"))
                self.assertEqual(svc._store.get("new_thumb"), b"C" * 1000)
                self.assertEqual(svc._store.get("avatar_1"), b"V" * 2000)
            finally:
                svc.close()

    def test_refactored_packages_exports(self):
        import core.db as db_pkg
        import core.routes as routes_pkg

        self.assertTrue(hasattr(db_pkg, "MediaDatabase"))
        self.assertTrue(hasattr(db_pkg, "MultiSourceDatabaseHub"))
        self.assertTrue(hasattr(db_pkg, "parse_search_query"))
        self.assertTrue(hasattr(routes_pkg, "dispatch_api_request"))

    def test_lifo_concurrency_gate_prioritizes_latest_and_prunes_aborted(self):
        from core.thumbs.service import _LifoConcurrencyGate

        async def _scenario():
            gate = _LifoConcurrencyGate(1)
            order: list[str] = []
            hold = asyncio.Event()
            aborted_flag = False

            async def worker(name: str, *, abort_fn=None, wait_hold: bool = False):
                async with gate.slot(abort_check=abort_fn):
                    order.append(name)
                    if wait_hold:
                        await hold.wait()

            t1 = asyncio.create_task(worker("first_active", wait_hold=True))
            await asyncio.sleep(0)
            t2 = asyncio.create_task(worker("old_waiting"))
            t3 = asyncio.create_task(worker("aborted_waiting", abort_fn=lambda: aborted_flag))
            t4 = asyncio.create_task(worker("newest_waiting"))
            await asyncio.sleep(0)

            # 模拟 t3 对应的旧页面连接已断开
            aborted_flag = True
            hold.set()

            results = await asyncio.gather(t1, t2, t3, t4, return_exceptions=True)
            self.assertIsInstance(results[2], asyncio.CancelledError)
            # LIFO：当前页最新请求 newest_waiting 必须先于 old_waiting 拿到槽位，且已断连任务不占用槽位
            self.assertEqual(order, ["first_active", "newest_waiting", "old_waiting"])
            self.assertEqual(gate._in_use, 0)

            # 验证槽位交接瞬间外部取消不泄漏并发名额
            hold2 = asyncio.Event()
            holder = asyncio.create_task(worker("holder2", wait_hold=True))
            await asyncio.sleep(0)
            victim = asyncio.create_task(worker("victim"))
            await asyncio.sleep(0)
            hold2.set()
            victim.cancel()
            await asyncio.gather(holder, victim, return_exceptions=True)
            self.assertEqual(gate._in_use, 0)

        asyncio.run(_scenario())


if __name__ == "__main__":
    unittest.main()
