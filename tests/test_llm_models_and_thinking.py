# @role: LLM `/models` 目录拉取、medium 思考档位、密钥边界与 nl-tags 覆盖路由离线单测
"""LLM 模型目录拉取、`medium` 思考强度、安全脱敏及 `/api/search/nl-tags` 覆盖透传单测。"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import httpx

from core.app_config import SECRET_MASK_SENTINEL, load_app_settings, save_app_settings
from core.llm.client import (
    VALID_REASONING_EFFORTS,
    AsyncLlmClient,
    build_reasoning_payload_fields,
    normalize_reasoning_effort,
)
from core.llm.models_catalog import (
    SUPPORTED_REASONING_EFFORTS,
    fetch_llm_models_catalog,
    parse_models_payload,
    resolve_models_request_config,
)
from core.nl_search import resolve_nl_search_config
from core.routes.library import handle_library_routes
from core.routes.system import handle_system_routes


class _FakeWriter:
    def is_closing(self) -> bool:
        return False


class _FakeCtx:
    """最小化 RequestContext 替身，供路由单测离线调用。"""

    def __init__(self, method: str, path: str, body_bytes: bytes = b"", server: object | None = None) -> None:
        self.method = method
        self.path = path
        self.body_bytes = body_bytes
        self.server = server
        self.writer = _FakeWriter()
        self.responses: list[tuple[int, object]] = []

    def q_str(self, key: str, default: str = "") -> str:
        return default

    def q_int(self, key: str, default: int = 0) -> int:
        return default

    def json_body(self) -> dict:
        if not self.body_bytes:
            return {}
        return json.loads(self.body_bytes.decode("utf-8"))

    async def send_json(self, payload: object, *, status: int = 200) -> None:
        self.responses.append((status, payload))


def _make_settings(
    *,
    llm_base: str = "https://api.openai.com/v1",
    llm_key: str = "sk-global-secret-123456",
    llm_model: str = "gpt-4o-mini",
    nl_base: str = "",
    nl_key: str = "",
    nl_model: str = "",
    llm_proxy: str | None = None,
    llm_use_sys_proxy: bool = True,
) -> dict:
    return {
        "plugins_global": {
            "llm": {
                "api_base": llm_base,
                "api_key": llm_key,
                "model": llm_model,
                "timeout_sec": 45,
                "reasoning_effort": "low",
                "use_system_proxy": llm_use_sys_proxy,
                "proxy": llm_proxy,
            },
            "nl_search": {
                "api_base": nl_base,
                "api_key": nl_key,
                "model": nl_model,
                "timeout_sec": None,
                "reasoning_effort": "",
                "use_system_proxy": None,
                "proxy": None,
                "extra_body": "",
            },
        }
    }


class TestMediumReasoningEffort(unittest.TestCase):
    def test_enum_and_payload_mapping(self) -> None:
        self.assertEqual(VALID_REASONING_EFFORTS, ("off", "low", "medium", "high", "max"))
        self.assertEqual(list(SUPPORTED_REASONING_EFFORTS), ["off", "low", "medium", "high", "max"])
        self.assertEqual(normalize_reasoning_effort("medium"), "medium")
        self.assertEqual(normalize_reasoning_effort("default"), "low")
        self.assertEqual(normalize_reasoning_effort(""), "low")
        self.assertEqual(normalize_reasoning_effort("bogus"), "low")
        self.assertEqual(normalize_reasoning_effort("default", default="default"), "low")
        self.assertEqual(
            build_reasoning_payload_fields("medium"),
            {"thinking": {"type": "enabled"}, "reasoning_effort": "medium"},
        )
        self.assertEqual(
            build_reasoning_payload_fields("default"),
            {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
        )
        self.assertEqual(
            build_reasoning_payload_fields(""),
            {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
        )
        self.assertEqual(build_reasoning_payload_fields("off"), {"thinking": {"type": "disabled"}})

    def test_app_config_persists_medium_and_strips_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "app_settings.json")
            save_app_settings(
                {
                    "plugins_global": {
                        "llm": {"reasoning_effort": "medium"},
                        "nl_search": {"reasoning_effort": "medium"},
                    }
                },
                path=cfg_path,
            )
            loaded = load_app_settings(path=cfg_path)
            self.assertEqual(loaded["plugins_global"]["llm"]["reasoning_effort"], "medium")
            self.assertEqual(loaded["plugins_global"]["nl_search"]["reasoning_effort"], "medium")

            save_app_settings(
                {
                    "plugins_global": {
                        "llm": {"reasoning_effort": "default"},
                        "nl_search": {"reasoning_effort": "default"},
                    }
                },
                path=cfg_path,
            )
            loaded2 = load_app_settings(path=cfg_path)
            self.assertEqual(loaded2["plugins_global"]["llm"]["reasoning_effort"], "low")
            self.assertEqual(loaded2["plugins_global"]["nl_search"]["reasoning_effort"], "")

    def test_client_sends_medium_and_strips_on_400(self) -> None:
        seen_payloads: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_payloads.append(body)
            if len(seen_payloads) == 1:
                return httpx.Response(400, json={"error": {"message": "unsupported parameter: reasoning_effort"}})
            return httpx.Response(
                200,
                json={
                    "model": "test-model",
                    "choices": [{"message": {"role": "assistant", "content": '{"ok": true}'}}],
                },
            )

        cfg = {
            "api_base": "https://api.example.com/v1",
            "api_key": "sk-test-secret-9999",
            "model": "test-model",
            "reasoning_effort": "medium",
        }
        client = AsyncLlmClient(cfg, transport=httpx.MockTransport(handler))
        resp = asyncio.run(client.chat_completion([{"role": "user", "content": "hi"}], json_mode=False))
        self.assertEqual(resp.content, '{"ok": true}')
        self.assertEqual(len(seen_payloads), 2)
        self.assertEqual(seen_payloads[0].get("thinking"), {"type": "enabled"})
        self.assertEqual(seen_payloads[0].get("reasoning_effort"), "medium")
        self.assertNotIn("thinking", seen_payloads[1])
        self.assertNotIn("reasoning_effort", seen_payloads[1])

    def test_resolve_nl_search_config_override_medium_and_model(self) -> None:
        settings = _make_settings()
        llm_cfg, _ = resolve_nl_search_config(
            settings=settings,
            override={"model": "custom-nl-model", "reasoning_effort": "medium"},
        )
        self.assertEqual(llm_cfg.model, "custom-nl-model")
        self.assertEqual(llm_cfg.reasoning_effort, "medium")


class TestModelsCatalogParsingAndSecurity(unittest.TestCase):
    def test_parse_openai_ollama_and_list_formats_dedup_sorted(self) -> None:
        openai_res = parse_models_payload(
            {
                "data": [
                    {"id": "gpt-4o", "owned_by": "openai"},
                    {"id": "gpt-4o", "owned_by": "ignored"},
                    {"id": " ", "owned_by": "empty"},
                    {"id": "claude-3.5", "owned_by": "anthropic"},
                ]
            }
        )
        self.assertEqual(
            openai_res,
            [
                {"id": "claude-3.5", "owned_by": "anthropic"},
                {"id": "gpt-4o", "owned_by": "openai"},
            ],
        )

        ollama_res = parse_models_payload(
            {
                "models": [
                    {"name": "qwen2.5:14b"},
                    {"id": "llama3:8b", "owned_by": "meta"},
                    {"id": "qwen2.5:14b", "owned_by": "ollama"},
                ]
            }
        )
        self.assertEqual(
            ollama_res,
            [
                {"id": "llama3:8b", "owned_by": "meta"},
                {"id": "qwen2.5:14b", "owned_by": "ollama"},
            ],
        )

        list_res = parse_models_payload(["zeta", {"name": "alpha"}, "alpha", 123, ""])
        self.assertEqual(list_res, [{"id": "alpha"}, {"id": "zeta"}])

    def test_url_normalization_no_double_models_and_hostname_safe(self) -> None:
        settings = _make_settings()
        cfg1 = resolve_models_request_config(
            {"scope": "llm", "api_base": "https://api.openai.com/v1///", "api_key": SECRET_MASK_SENTINEL},
            settings=settings,
        )
        self.assertEqual(cfg1.api_base, "https://api.openai.com/v1")
        self.assertEqual(cfg1.models_url, "https://api.openai.com/v1/models")
        self.assertEqual(cfg1.api_key, "sk-global-secret-123456")

        cfg2 = resolve_models_request_config(
            {"scope": "llm", "api_base": "https://api.openai.com/v1/models/", "api_key": SECRET_MASK_SENTINEL},
            settings=settings,
        )
        self.assertEqual(cfg2.api_base, "https://api.openai.com/v1")
        self.assertEqual(cfg2.models_url, "https://api.openai.com/v1/models")

        cfg_host = resolve_models_request_config(
            {"scope": "llm", "api_base": "http://models", "api_key": "sk-x"},
            settings=settings,
        )
        self.assertEqual(cfg_host.models_url, "http://models/models")

    def test_nl_search_never_leaks_keys_on_base_change(self) -> None:
        settings = _make_settings(
            llm_base="https://api.openai.com/v1",
            llm_key="sk-global-secret-123456",
            nl_base="https://api.deepseek.com/v1",
            nl_key="sk-nl-secret-654321",
        )
        # Same nl_search base restores saved nl_search.api_key
        same_nl = resolve_models_request_config(
            {"scope": "nl_search", "api_base": "https://api.deepseek.com/v1/", "api_key": SECRET_MASK_SENTINEL},
            settings=settings,
        )
        self.assertEqual(same_nl.api_key, "sk-nl-secret-654321")

        # Switching to another remote host must NOT inherit either nl_search.api_key or llm.api_key
        res_other_remote = asyncio.run(
            fetch_llm_models_catalog(
                {"scope": "nl_search", "api_base": "https://evil.example/v1", "api_key": SECRET_MASK_SENTINEL},
                settings=settings,
            )
        )
        self.assertFalse(res_other_remote["ok"])
        self.assertEqual(res_other_remote["error_code"], "missing_api_key")

        # Switching to loopback sends NO Authorization header
        seen_auth: list[str | None] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_auth.append(request.headers.get("authorization"))
            return httpx.Response(200, json={"data": [{"id": "local-qwen"}]})

        res_local = asyncio.run(
            fetch_llm_models_catalog(
                {"scope": "nl_search", "api_base": "http://127.0.0.1:11434/v1", "api_key": SECRET_MASK_SENTINEL},
                settings=settings,
                transport=httpx.MockTransport(handler),
            )
        )
        self.assertTrue(res_local["ok"])
        self.assertEqual(seen_auth, [None])

        # Matching global base may inherit global llm.api_key
        same_global = resolve_models_request_config(
            {"scope": "nl_search", "api_base": "https://api.openai.com/v1", "api_key": ""},
            settings=settings,
        )
        self.assertEqual(same_global.api_key, "sk-global-secret-123456")

        # saved_nl_base empty + saved_nl_key set: changing api_base must NOT leak saved_nl_key
        settings_empty_nl_base = _make_settings(
            llm_base="https://api.openai.com/v1",
            llm_key="sk-global-secret-123456",
            nl_base="",
            nl_key="sk-nl-only",
        )
        res_leak_guard = asyncio.run(
            fetch_llm_models_catalog(
                {"scope": "nl_search", "api_base": "https://evil.example/v1", "api_key": SECRET_MASK_SENTINEL},
                settings=settings_empty_nl_base,
            )
        )
        self.assertFalse(res_leak_guard["ok"])
        self.assertEqual(res_leak_guard["error_code"], "missing_api_key")

    def test_loopback_forces_proxy_none_and_trust_env_false(self) -> None:
        settings = _make_settings(llm_proxy="http://127.0.0.1:7890", llm_use_sys_proxy=True)
        captured_kwargs: list[dict] = []

        class _MockAsyncClient:
            def __init__(self, **kwargs) -> None:
                captured_kwargs.append(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return None

            async def get(self, url: str, headers: dict | None = None) -> httpx.Response:
                assert headers is not None
                assert "Authorization" not in headers
                return httpx.Response(200, json={"data": [{"id": "ollama-model"}]})

        with patch("core.llm.models_catalog.httpx.AsyncClient", _MockAsyncClient):
            res = asyncio.run(
                fetch_llm_models_catalog(
                    {
                        "scope": "nl_search",
                        "api_base": "http://localhost:11434/v1",
                        "api_key": "",
                        "use_system_proxy": True,
                        "proxy": "http://127.0.0.1:7890",
                    },
                    settings=settings,
                )
            )
        self.assertTrue(res["ok"])
        self.assertEqual(len(captured_kwargs), 1)
        self.assertIsNone(captured_kwargs[0].get("proxy"))
        self.assertIs(captured_kwargs[0].get("trust_env"), False)
        self.assertEqual(res["reasoning_efforts"], ["off", "low", "medium", "high", "max"])

    def test_fault_injection_and_secret_redaction(self) -> None:
        secret = "sk-super-secret-token-abcdef"
        settings = _make_settings(llm_key=secret)

        def _must_not_call(req: httpx.Request) -> httpx.Response:
            raise AssertionError(f"unexpected HTTP call to {req.url}")

        # Invalid URL schemes (must reject before any HTTP request)
        for bad_url in ("ftp://example.com/v1", "file:///etc/passwd", "not-a-url"):
            res = asyncio.run(
                fetch_llm_models_catalog(
                    {"scope": "llm", "api_base": bad_url, "api_key": secret},
                    settings=settings,
                    transport=httpx.MockTransport(_must_not_call),
                )
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["error_code"], "invalid_api_base")

        # Empty api_base when saved llm.api_base is also empty
        res_empty_base = asyncio.run(
            fetch_llm_models_catalog(
                {"scope": "llm", "api_base": "", "api_key": secret},
                settings=_make_settings(llm_base="", llm_key=secret),
                transport=httpx.MockTransport(_must_not_call),
            )
        )
        self.assertFalse(res_empty_base["ok"])
        self.assertEqual(res_empty_base["error_code"], "invalid_api_base")

        # Invalid scope
        res_scope = asyncio.run(fetch_llm_models_catalog({"scope": "unknown"}, settings=settings))
        self.assertFalse(res_scope["ok"])
        self.assertEqual(res_scope["error_code"], "invalid_scope")

        # 401 with secret echoed
        res_401 = asyncio.run(
            fetch_llm_models_catalog(
                {"scope": "llm"},
                settings=settings,
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(
                        401,
                        json={"error": {"message": f"Invalid Authorization: Bearer {secret} for key={secret}"}},
                    )
                ),
            )
        )
        self.assertFalse(res_401["ok"])
        self.assertEqual(res_401["error_code"], "auth_error")
        self.assertNotIn(secret, res_401["error"])
        self.assertIn("[REDACTED]", res_401["error"])

        # 404
        res_404 = asyncio.run(
            fetch_llm_models_catalog(
                {"scope": "llm"},
                settings=settings,
                transport=httpx.MockTransport(lambda req: httpx.Response(404, text="not found")),
            )
        )
        self.assertFalse(res_404["ok"])
        self.assertEqual(res_404["error_code"], "not_found")

        # 429 & 500
        res_429 = asyncio.run(
            fetch_llm_models_catalog(
                {"scope": "llm"},
                settings=settings,
                transport=httpx.MockTransport(lambda req: httpx.Response(429, text=f"rate limit {secret}")),
            )
        )
        self.assertEqual(res_429["error_code"], "rate_limit")
        self.assertNotIn(secret, res_429["error"])

        res_500 = asyncio.run(
            fetch_llm_models_catalog(
                {"scope": "llm"},
                settings=settings,
                transport=httpx.MockTransport(lambda req: httpx.Response(500, text="server boom")),
            )
        )
        self.assertEqual(res_500["error_code"], "upstream_error")

        # Read timeout with secret in exception
        def _raise_timeout(req: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout(f"timeout carrying {secret}")

        res_to = asyncio.run(
            fetch_llm_models_catalog(
                {"scope": "llm"},
                settings=settings,
                transport=httpx.MockTransport(_raise_timeout),
            )
        )
        self.assertFalse(res_to["ok"])
        self.assertEqual(res_to["error_code"], "read_timeout")
        self.assertNotIn(secret, res_to["error"])

        # Dirty JSON / unsupported shape / empty list
        res_dirty = asyncio.run(
            fetch_llm_models_catalog(
                {"scope": "llm"},
                settings=settings,
                transport=httpx.MockTransport(lambda req: httpx.Response(200, text="<html>oops</html>")),
            )
        )
        self.assertEqual(res_dirty["error_code"], "invalid_response")

        res_shape = asyncio.run(
            fetch_llm_models_catalog(
                {"scope": "llm"},
                settings=settings,
                transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"unexpected": True})),
            )
        )
        self.assertEqual(res_shape["error_code"], "invalid_response")

        res_empty = asyncio.run(
            fetch_llm_models_catalog(
                {"scope": "llm"},
                settings=settings,
                transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"data": []})),
            )
        )
        self.assertEqual(res_empty["error_code"], "empty_models")


class TestRoutesIntegration(unittest.TestCase):
    def test_system_route_llm_models(self) -> None:
        fake_res = {
            "ok": True,
            "api_base": "https://api.openai.com/v1",
            "models": [{"id": "gpt-4o-mini"}],
            "reasoning_efforts": list(SUPPORTED_REASONING_EFFORTS),
            "elapsed_ms": 12,
        }
        ctx = _FakeCtx("POST", "/api/llm/models", json.dumps({"scope": "llm"}).encode("utf-8"))
        with patch("core.routes.system.fetch_llm_models_catalog", return_value=fake_res) as mock_fetch:
            handled = asyncio.run(handle_system_routes(ctx))
        self.assertTrue(handled)
        self.assertEqual(ctx.responses, [(200, fake_res)])
        mock_fetch.assert_called_once_with({"scope": "llm"})

        bad_ctx = _FakeCtx("POST", "/api/llm/models", b"{not-json")
        handled_bad = asyncio.run(handle_system_routes(bad_ctx))
        self.assertTrue(handled_bad)
        self.assertEqual(bad_ctx.responses[0][0], 400)
        self.assertEqual(bad_ctx.responses[0][1]["error_code"], "invalid_json")

    def test_library_route_nl_tags_passes_override(self) -> None:
        calls: list[dict] = []

        class _FakeResult:
            def to_dict(self) -> dict:
                return {"ok": True, "model": "override-model"}

        class _FakeNlService:
            async def translate_query(self, raw_q, *, source=None, cancel_event=None, config_override=None):
                calls.append({"query": raw_q, "source": source, "config_override": config_override})
                return _FakeResult()

        class _FakeServer:
            nl_tag_search = _FakeNlService()

        body = json.dumps(
            {
                "query": "黑丝白毛",
                "source": "pixiv",
                "model": "  override-model  ",
                "reasoning_effort": "MEDIUM",
            }
        ).encode("utf-8")
        ctx = _FakeCtx("POST", "/api/search/nl-tags", body, server=_FakeServer())
        handled = asyncio.run(handle_library_routes(ctx))
        self.assertTrue(handled)
        self.assertEqual(ctx.responses[0][0], 200)
        self.assertEqual(
            calls[0]["config_override"],
            {"model": "override-model", "reasoning_effort": "medium"},
        )

        # Empty model & invalid reasoning_effort should pass config_override=None
        body2 = json.dumps({"query": "猫娘", "model": "   ", "reasoning_effort": "turbo"}).encode("utf-8")
        ctx2 = _FakeCtx("POST", "/api/search/nl-tags", body2, server=_FakeServer())
        handled2 = asyncio.run(handle_library_routes(ctx2))
        self.assertTrue(handled2)
        self.assertIsNone(calls[1]["config_override"])


if __name__ == "__main__":
    unittest.main()
