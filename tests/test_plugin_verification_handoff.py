"""通用人工验证交接（verification_required / RESUME）离线单测。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core.db import MediaDatabase
from core.plugin_manager import DEFAULT_INSTANCE_ID, PluginManager
from core.plugin_manager.models import make_default_status
from core.routes.context import RequestContext
from core.routes.plugins import handle_plugin_routes
from core.thumbs import ThumbnailService


class _FakeStdin:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def write(self, data: bytes) -> None:
        self.lines.append(data.decode("utf-8"))

    async def drain(self) -> None:
        return None


class _FakeStdout:
    def __init__(self, lines: list[bytes] | None = None) -> None:
        self._lines = list(lines or [])

    async def readline(self) -> bytes:
        if self._lines:
            return self._lines.pop(0)
        return b""


class _FakeProc:
    def __init__(self, *, pid: int = 12345, returncode: int | None = None, stdout_lines: list[bytes] | None = None) -> None:
        self.pid = pid
        self.returncode = returncode
        self.stdin = _FakeStdin()
        self.stdout = _FakeStdout(stdout_lines)
        self.stderr = _FakeStdout()

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9


class _FakeWriter:
    def is_closing(self) -> bool:
        return False


class _FakeServer:
    def __init__(self, plugin_manager: PluginManager) -> None:
        self.plugin_manager = plugin_manager
        self.broadcasts: list[dict] = []
        self.responses: list[tuple[int, dict]] = []
        self.settings: dict = {}

    def broadcast_sync(self, msg: dict) -> None:
        self.broadcasts.append(msg)

    async def _send_json(self, writer, payload, *, status=200, keep_alive=False, cors_origin=None) -> None:
        self.responses.append((status, payload))


class TestPluginVerificationHandoff(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.plugins_root = os.path.join(self.root, "plugins")
        self.plugin_dir = os.path.join(self.plugins_root, "demo_site")
        os.makedirs(self.plugin_dir, exist_ok=True)

        with open(os.path.join(self.plugin_dir, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "id": "demo_site",
                    "source": "demo_site",
                    "name": "示例站点",
                    "version": "1.0.0",
                    "supports_cookie_sync": True,
                    "modes": [{"id": "update", "title": "增量"}],
                },
                f,
                ensure_ascii=False,
            )
        with open(os.path.join(self.plugin_dir, "default_config.json"), "w", encoding="utf-8") as f:
            json.dump(
                {"run_mode": "update", "auth": {"cookies": "secret_session_tok=xyz12345"}},
                f,
                ensure_ascii=False,
            )
        with open(os.path.join(self.plugin_dir, "config_schema.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "plugin_id": "demo_site",
                    "pages": [
                        {
                            "id": "auth",
                            "title": "认证",
                            "sections": [
                                {
                                    "id": "s1",
                                    "title": "凭证",
                                    "fields": [{"key": "auth.cookies", "type": "secret_text", "label": "Cookies"}],
                                }
                            ],
                        }
                    ],
                },
                f,
                ensure_ascii=False,
            )

        self.db = MediaDatabase(os.path.join(self.root, "test.db"))
        self.thumbs = ThumbnailService(
            os.path.join(self.root, "thumbs"),
            os.path.join(self.root, "avatars"),
            cache_db_path=os.path.join(self.root, "thumbs_cache.db"),
        )
        self.ws_events: list[dict] = []
        self.pm = PluginManager(
            self.plugins_root,
            self.db,
            self.thumbs,
            broadcast_cb=self.ws_events.append,
        )
        self.pm.discover_plugins()
        self.plugin = self.pm.get_plugin("demo_site")
        self.inst = self.plugin.get_instance(DEFAULT_INSTANCE_ID)

    async def asyncTearDown(self) -> None:
        await self.pm.shutdown_all()
        self.db.close_all()
        if hasattr(self.thumbs, "close"):
            self.thumbs.close()
        elif hasattr(self.thumbs, "_store") and hasattr(self.thumbs._store, "close"):
            self.thumbs._store.close()
        self._tmp.cleanup()

    def _make_ctx(self, method: str, path: str, body: dict | None = None) -> tuple[_FakeServer, RequestContext]:
        srv = _FakeServer(self.pm)
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        ctx = RequestContext(
            server=srv,  # type: ignore[arg-type]
            method=method,
            path=path,
            qs={},
            headers={},
            body_bytes=raw,
            writer=_FakeWriter(),  # type: ignore[arg-type]
            keep_alive=False,
        )
        return srv, ctx

    def test_default_status_includes_explicit_null_verification(self) -> None:
        st = make_default_status()
        self.assertIn("verification", st)
        self.assertIsNone(st["verification"])

    async def test_verification_required_sets_status_keeps_running_and_sanitizes_url(self) -> None:
        self.inst.status["state"] = "running"

        await self.pm._handle_plugin_event(
            self.plugin,
            self.inst,
            {
                "type": "verification_required",
                "data": {
                    "url": "javascript:alert(1)",
                    "message": "请完成浏览器验证",
                    "reason": "challenge",
                },
            },
        )
        self.assertEqual(self.inst.status["state"], "running")
        self.assertEqual(
            self.inst.status["verification"],
            {
                "required": True,
                "url": "",
                "message": "请完成浏览器验证",
                "reason": "challenge",
                "supports_cookie_sync": True,
            },
        )
        self.assertTrue(any(e["type"] == "plugin_status" for e in self.ws_events))
        self.assertTrue(any(entry["level"] == "WARN" for entry in self.inst.logs))

        # Valid https URL is preserved, non-http schemes stripped
        for bad_url in ("data:text/html,hi", "file:///etc/passwd", "https://"):
            await self.pm._handle_plugin_event(
                self.plugin,
                self.inst,
                {"type": "verification_required", "data": {"url": bad_url}},
            )
            self.assertEqual(self.inst.status["verification"]["url"], "")

        await self.pm._handle_plugin_event(
            self.plugin,
            self.inst,
            {"type": "verification_required", "data": {"url": "https://example.com/verify", "supports_cookie_sync": False}},
        )
        self.assertEqual(self.inst.status["verification"]["url"], "https://example.com/verify")
        self.assertFalse(self.inst.status["verification"]["supports_cookie_sync"])

    async def test_status_heartbeat_preserves_verification_unless_explicit(self) -> None:
        self.inst.status["state"] = "running"
        ver = {
            "required": True,
            "url": "https://example.com/verify",
            "message": "等待验证",
            "reason": "captcha",
            "supports_cookie_sync": True,
        }
        self.inst.status["verification"] = ver

        await self.pm._handle_plugin_event(
            self.plugin,
            self.inst,
            {"type": "status", "data": {"elapsed": 12.5, "state": "running"}},
        )
        self.assertEqual(self.inst.status["verification"], ver)

        await self.pm._handle_plugin_event(
            self.plugin,
            self.inst,
            {"type": "status", "data": {"verification": None}},
        )
        self.assertIn("verification", self.inst.status)
        self.assertIsNone(self.inst.status["verification"])

    async def test_process_exit_and_stop_plugin_explicitly_clear_verification(self) -> None:
        proc = _FakeProc(returncode=None)
        self.inst.process = proc  # type: ignore[assignment]
        self.inst.status["state"] = "running"
        self.inst.status["verification"] = {"required": True, "url": "", "message": "x", "reason": "", "supports_cookie_sync": True}

        await self.pm._read_stdout_loop(self.plugin, self.inst, proc)  # type: ignore[arg-type]
        self.assertIn("verification", self.inst.status)
        self.assertIsNone(self.inst.status["verification"])
        self.assertEqual(self.inst.status["state"], "stopped")

        # stop_plugin early-stopped path
        self.inst.process = None
        self.inst.status["verification"] = {"required": True, "url": "", "message": "stale", "reason": "", "supports_cookie_sync": False}
        st = await self.pm.stop_plugin("demo_site")
        self.assertIn("verification", st)
        self.assertIsNone(st["verification"])

        # stop_plugin fallback cleanup path (when reader_task didn't clear inst.process)
        proc2 = _FakeProc(returncode=None)
        self.inst.process = proc2  # type: ignore[assignment]
        self.inst.reader_task = None
        self.inst.stderr_task = None
        self.inst.status["state"] = "running"
        self.inst.status["verification"] = {"required": True, "url": "", "message": "active", "reason": "", "supports_cookie_sync": False}
        st2 = await self.pm.stop_plugin("demo_site", timeout=0.5)
        self.assertIn("verification", st2)
        self.assertIsNone(st2["verification"])

    async def test_resume_plugin_without_cookie_sync(self) -> None:
        proc = _FakeProc(returncode=None)
        self.inst.process = proc  # type: ignore[assignment]
        self.inst.status["state"] = "running"
        self.inst.status["verification"] = {"required": True, "url": "", "message": "verify", "reason": "", "supports_cookie_sync": True}

        res = await self.pm.resume_plugin("demo_site", sync_cookies=False)
        self.assertTrue(res["ok"])
        self.assertFalse(res["synced_cookies"])
        self.assertIsNone(res["plugin"])
        self.assertIn("verification", self.inst.status)
        self.assertIsNone(self.inst.status["verification"])
        self.assertEqual(proc.stdin.lines, ["RESUME\n"])
        self.assertTrue(any(e["type"] == "plugin_status" and e["data"].get("verification") is None for e in self.ws_events))

    async def test_resume_plugin_sync_failure_preserves_verification_and_redacts_secrets(self) -> None:
        proc = _FakeProc(returncode=None)
        self.inst.process = proc  # type: ignore[assignment]
        self.inst.status["state"] = "running"
        ver = {"required": True, "url": "https://example.com/v", "message": "verify", "reason": "", "supports_cookie_sync": True}
        self.inst.status["verification"] = ver

        # Fault injection 1: raises with plaintext secret & Bearer token
        self.pm.sync_plugin_cookies = AsyncMock(  # type: ignore[method-assign]
            side_effect=RuntimeError("boom secret_session_tok=xyz12345 Bearer super_secret_token")
        )
        res = await self.pm.resume_plugin("demo_site", sync_cookies=True)
        self.assertFalse(res["ok"])
        self.assertFalse(res["synced_cookies"])
        self.assertNotIn("xyz12345", res["error"])
        self.assertNotIn("super_secret_token", res["error"])
        self.assertEqual(self.inst.status["verification"], ver)
        self.assertEqual(proc.stdin.lines, [])

        # Fault injection 2: returns ok=False
        self.pm.sync_plugin_cookies = AsyncMock(  # type: ignore[method-assign]
            return_value={"ok": False, "error": "chrome_offline"}
        )
        res2 = await self.pm.resume_plugin("demo_site", sync_cookies=True)
        self.assertFalse(res2["ok"])
        self.assertFalse(res2["synced_cookies"])
        self.assertEqual(self.inst.status["verification"], ver)
        self.assertEqual(proc.stdin.lines, [])

    async def test_resume_plugin_sync_success_updates_clears_and_resumes(self) -> None:
        proc = _FakeProc(returncode=None)
        self.inst.process = proc  # type: ignore[assignment]
        self.inst.status["state"] = "running"
        self.inst.status["verification"] = {"required": True, "url": "", "message": "verify", "reason": "", "supports_cookie_sync": True}

        self.pm.sync_plugin_cookies = AsyncMock(  # type: ignore[method-assign]
            return_value={"ok": True, "status_text": "已登录", "plugin": {"id": "demo_site"}}
        )
        res = await self.pm.resume_plugin("demo_site", sync_cookies=True)
        self.assertTrue(res["ok"])
        self.assertTrue(res["synced_cookies"])
        self.assertIsNotNone(res["plugin"])
        self.assertIsNone(res["plugin"]["status"]["verification"])
        self.assertIsNone(self.inst.status["verification"])
        self.assertEqual(proc.stdin.lines, ["RESUME\n"])

    async def test_route_resume_wiring_and_status_codes(self) -> None:
        # 404 unknown plugin
        srv, ctx = self._make_ctx("POST", "/api/plugins/unknown/resume", {})
        handled = await handle_plugin_routes(ctx)
        self.assertTrue(handled)
        self.assertEqual(srv.responses[0][0], 404)

        # 409 when not running
        self.inst.process = None
        srv, ctx = self._make_ctx("POST", "/api/plugins/demo_site/resume", {"sync_cookies": False})
        await handle_plugin_routes(ctx)
        self.assertEqual(srv.responses[0][0], 409)
        self.assertFalse(srv.responses[0][1]["ok"])

        # 502 when sync_cookies fails
        proc = _FakeProc(returncode=None)
        self.inst.process = proc  # type: ignore[assignment]
        self.inst.status["state"] = "running"
        self.inst.status["verification"] = {"required": True, "url": "", "message": "v", "reason": "", "supports_cookie_sync": True}
        self.pm.sync_plugin_cookies = AsyncMock(side_effect=RuntimeError("sync failed"))  # type: ignore[method-assign]
        srv, ctx = self._make_ctx("POST", "/api/plugins/demo_site/resume", {"sync_cookies": True})
        await handle_plugin_routes(ctx)
        self.assertEqual(srv.responses[0][0], 502)
        self.assertEqual(srv.broadcasts, [])
        self.assertEqual(proc.stdin.lines, [])

        # 200 when sync succeeds + broadcasts plugin_updated
        self.pm.sync_plugin_cookies = AsyncMock(return_value={"ok": True})  # type: ignore[method-assign]
        srv, ctx = self._make_ctx("POST", "/api/plugins/demo_site/resume", {"sync_cookies": True})
        await handle_plugin_routes(ctx)
        self.assertEqual(srv.responses[0][0], 200)
        self.assertTrue(srv.responses[0][1]["ok"])
        self.assertTrue(any(b.get("type") == "plugin_updated" for b in srv.broadcasts))
        self.assertEqual(proc.stdin.lines, ["RESUME\n"])


if __name__ == "__main__":
    unittest.main()
