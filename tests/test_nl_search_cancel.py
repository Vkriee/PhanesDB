# @role: LLM 非流式请求 stream 字段剔除、即时 cancel_event 取消与 nl-tags 断连检测离线单测
"""LLM 请求体 `stream` 剔除、挂起请求即时取消与 `/api/search/nl-tags` 断连检测单测。"""

from __future__ import annotations

import asyncio
import json
import time
import unittest

import httpx

from core.llm.client import AsyncLlmClient, LlmConfig
from core.routes.library import handle_library_routes


class _FakeWriter:
    def is_closing(self) -> bool:
        return False


class _DisconnectableCtx:
    """支持独立模拟 `writer.is_closing() == False` 而 `is_disconnected() == True` 的上下文替身。"""

    def __init__(self, method: str, path: str, body_bytes: bytes, server: object) -> None:
        self.method = method
        self.path = path
        self.body_bytes = body_bytes
        self.server = server
        self.writer = _FakeWriter()
        self.disconnected = False
        self.responses: list[tuple[int, object]] = []

    def is_disconnected(self) -> bool:
        return self.disconnected

    def q_str(self, key: str, default: str = "") -> str:
        return default

    def q_int(self, key: str, default: int = 0) -> int:
        return default

    def json_body(self) -> dict:
        return json.loads(self.body_bytes.decode("utf-8")) if self.body_bytes else {}

    async def send_json(self, payload: object, *, status: int = 200) -> None:
        self.responses.append((status, payload))


def _local_cfg() -> LlmConfig:
    return LlmConfig(
        api_base="http://127.0.0.1:11434/v1",
        api_key="",
        model="qwen2.5:7b",
        connect_timeout_sec=2.0,
        timeout_sec=10.0,
        max_retries=0,
        reasoning_effort="off",
    )


class TestNlSearchCancel(unittest.TestCase):
    def test_extra_body_strips_stream_fields_and_preserves_others(self) -> None:
        captured: list[dict] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "model": "qwen2.5:7b",
                    "choices": [{"message": {"role": "assistant", "content": '["cat"]'}, "finish_reason": "stop"}],
                    "usage": {"total_tokens": 5},
                },
            )

        async def _run() -> None:
            transport = httpx.MockTransport(_handler)
            cancel_ev = asyncio.Event()
            async with AsyncLlmClient(_local_cfg(), transport=transport) as client:
                resp = await client.chat_completion(
                    [{"role": "user", "content": "cat"}],
                    json_mode=False,
                    temperature=0.0,
                    cancel_event=cancel_ev,
                    extra_body={
                        "stream": True,
                        "stream_options": {"include_usage": True},
                        "temperature": 0.2,
                        "enable_thinking": False,
                        "model": "evil-override",
                    },
                )
            self.assertEqual(resp.content, '["cat"]')
            # post 先完成后，不应残留 cancel_task
            current = asyncio.current_task()
            pending = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
            self.assertEqual(pending, [])

        asyncio.run(_run())
        self.assertEqual(len(captured), 1)
        payload = captured[0]
        self.assertNotIn("stream", payload)
        self.assertNotIn("stream_options", payload)
        self.assertEqual(payload["temperature"], 0.2)
        self.assertIs(payload["enable_thinking"], False)
        self.assertEqual(payload["model"], "qwen2.5:7b")

    def test_hanging_post_cancelled_promptly_without_task_leak(self) -> None:
        post_started = asyncio.Event()
        post_cancelled = False

        async def _hanging_handler(request: httpx.Request) -> httpx.Response:
            nonlocal post_cancelled
            post_started.set()
            try:
                await asyncio.sleep(60.0)
            except asyncio.CancelledError:
                post_cancelled = True
                raise
            return httpx.Response(200, json={})

        async def _run() -> tuple[float, bool, list[asyncio.Task]]:
            cancel_ev = asyncio.Event()
            transport = httpx.MockTransport(_hanging_handler)
            async with AsyncLlmClient(_local_cfg(), transport=transport) as client:
                req_task = asyncio.create_task(
                    client.chat_completion(
                        [{"role": "user", "content": "hang"}],
                        json_mode=False,
                        cancel_event=cancel_ev,
                    )
                )
                await asyncio.wait_for(post_started.wait(), timeout=1.0)
                t0 = time.perf_counter()
                cancel_ev.set()
                with self.assertRaises(asyncio.CancelledError):
                    await req_task
                elapsed = time.perf_counter() - t0
                await asyncio.sleep(0)
                current = asyncio.current_task()
                leaked = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
                return elapsed, post_cancelled, leaked

        elapsed, was_cancelled, leaked = asyncio.run(_run())
        self.assertTrue(was_cancelled)
        self.assertLess(elapsed, 0.2)
        self.assertEqual(leaked, [])

    def test_preset_cancel_event_skips_http_call(self) -> None:
        called = False

        def _handler(request: httpx.Request) -> httpx.Response:
            nonlocal called
            called = True
            return httpx.Response(200, json={})

        async def _run() -> None:
            cancel_ev = asyncio.Event()
            cancel_ev.set()
            async with AsyncLlmClient(_local_cfg(), transport=httpx.MockTransport(_handler)) as client:
                with self.assertRaises(asyncio.CancelledError):
                    await client.chat_completion(
                        [{"role": "user", "content": "skip"}],
                        json_mode=False,
                        cancel_event=cancel_ev,
                    )

        asyncio.run(_run())
        self.assertFalse(called)

    def test_nl_tags_route_detects_disconnect_when_writer_not_closing(self) -> None:
        seen_cancel_events: list[asyncio.Event] = []
        started = asyncio.Event()

        class _FakeNlService:
            async def translate_query(self, raw_q, *, source=None, cancel_event=None, config_override=None):
                assert cancel_event is not None
                seen_cancel_events.append(cancel_event)
                started.set()
                await asyncio.wait_for(cancel_event.wait(), timeout=2.0)
                raise asyncio.CancelledError()

        class _FakeServer:
            nl_tag_search = _FakeNlService()

        async def _run() -> tuple[bool, float]:
            body = json.dumps({"query": "黑丝白毛"}).encode("utf-8")
            ctx = _DisconnectableCtx("POST", "/api/search/nl-tags", body, server=_FakeServer())
            route_task = asyncio.create_task(handle_library_routes(ctx))
            await asyncio.wait_for(started.wait(), timeout=1.0)
            self.assertFalse(ctx.writer.is_closing())
            t0 = time.perf_counter()
            ctx.disconnected = True
            handled = await asyncio.wait_for(route_task, timeout=1.0)
            elapsed = time.perf_counter() - t0
            self.assertFalse(ctx.writer.is_closing())
            self.assertEqual(ctx.responses, [])
            return handled, elapsed

        handled, elapsed = asyncio.run(_run())
        self.assertTrue(handled)
        self.assertEqual(len(seen_cancel_events), 1)
        self.assertTrue(seen_cancel_events[0].is_set())
        self.assertLess(elapsed, 0.6)


if __name__ == "__main__":
    unittest.main()
