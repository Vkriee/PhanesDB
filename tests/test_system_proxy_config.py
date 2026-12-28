"""全局与各插件系统代理配置、LLM 独立代理及故障注入单测。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from core.app_config import _normalize_plugins_global, get_default_app_settings
from core.cookie_sync import sync_site_cookies
from core.creeper import Downloader, settings as creeper_settings
from core.llm.client import AsyncLlmClient, resolve_llm_config
from core.plugin_sdk import (
    apply_global_plugin_fallback,
    build_httpx_proxy_kwargs,
    resolve_llm_proxy_settings,
    resolve_plugin_proxy_settings,
)
from core.thumbs.service import _resolve_avatar_proxy_kwargs_sync
from core import updater
from plugins.jmcomic.client_adapter import build_jm_option_dict
from plugins.jmcomic.config import apply_jmcomic_network_fallback

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _collect_schema_fields(schema: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for page in schema.get("pages") or []:
        for sec in page.get("sections") or []:
            for field in sec.get("fields") or []:
                if isinstance(field, dict) and field.get("key"):
                    out[str(field["key"])] = field
    return out


class TestSystemProxyConfig(unittest.TestCase):
    def test_default_app_settings_has_use_system_proxy_enabled(self):
        defaults = get_default_app_settings()
        pg = defaults["plugins_global"]
        self.assertIs(pg["network"]["use_system_proxy"], True)
        self.assertIsNone(pg["network"]["proxy"])
        self.assertIs(pg["llm"]["use_system_proxy"], True)
        self.assertIsNone(pg["llm"]["proxy"])

    def test_normalize_plugins_global_fault_injection_dirty_values(self):
        # 缺失字段回退 True
        norm_empty = _normalize_plugins_global({})
        self.assertIs(norm_empty["network"]["use_system_proxy"], True)
        self.assertIs(norm_empty["llm"]["use_system_proxy"], True)
        self.assertIsNone(norm_empty["llm"]["proxy"])

        # 字符串脏值与空白代理规范化
        norm_dirty = _normalize_plugins_global(
            {
                "network": {"use_system_proxy": "false", "proxy": "   "},
                "llm": {"use_system_proxy": "garbage_val", "proxy": " http://127.0.0.1:7891 "},
            }
        )
        self.assertIs(norm_dirty["network"]["use_system_proxy"], False)
        self.assertIsNone(norm_dirty["network"]["proxy"])
        self.assertIs(norm_dirty["llm"]["use_system_proxy"], True)
        self.assertEqual(norm_dirty["llm"]["proxy"], "http://127.0.0.1:7891")

    def test_all_six_plugins_declare_use_system_proxy_default_null_and_schema_global_key(self):
        expected = {
            "twitter": ("downloader", "downloader.use_system_proxy"),
            "pixiv": ("downloader", "downloader.use_system_proxy"),
            "ehentai": ("downloader", "downloader.use_system_proxy"),
            "douyin": ("downloader", "downloader.use_system_proxy"),
            "hunter": ("downloader", "downloader.use_system_proxy"),
            "jmcomic": ("network", "network.use_system_proxy"),
        }
        for plugin_id, (section, schema_key) in expected.items():
            plugin_dir = PROJECT_ROOT / "plugins" / plugin_id
            default_cfg = json.loads((plugin_dir / "default_config.json").read_text(encoding="utf-8"))
            self.assertIn(section, default_cfg, f"{plugin_id} missing {section}")
            self.assertIn("use_system_proxy", default_cfg[section], f"{plugin_id} missing use_system_proxy")
            self.assertIsNone(default_cfg[section]["use_system_proxy"], f"{plugin_id} should default to null")

            schema = json.loads((plugin_dir / "config_schema.json").read_text(encoding="utf-8"))
            fields = _collect_schema_fields(schema)
            self.assertIn(schema_key, fields, f"{plugin_id} schema missing {schema_key}")
            self.assertEqual(fields[schema_key].get("global_key"), "network.use_system_proxy")
            self.assertEqual(fields[schema_key].get("type"), "boolean")

        # LLM 独立代理字段校验（jmcomic + hunter）
        jm_fields = _collect_schema_fields(
            json.loads((PROJECT_ROOT / "plugins" / "jmcomic" / "config_schema.json").read_text(encoding="utf-8"))
        )
        self.assertEqual(jm_fields["llm.use_system_proxy"].get("global_key"), "llm.use_system_proxy")
        self.assertEqual(jm_fields["llm.proxy"].get("global_key"), "llm.proxy")

        hunter_fields = _collect_schema_fields(
            json.loads((PROJECT_ROOT / "plugins" / "hunter" / "config_schema.json").read_text(encoding="utf-8"))
        )
        self.assertEqual(hunter_fields["vlm.use_system_proxy"].get("global_key"), "llm.use_system_proxy")
        self.assertEqual(hunter_fields["vlm.proxy"].get("global_key"), "llm.proxy")

    def test_plugin_proxy_inheritance_and_override_matrix(self):
        global_on = {"network": {"use_system_proxy": True, "proxy": None}}
        global_off = {"network": {"use_system_proxy": False, "proxy": None}}

        # 跟随全局开启
        self.assertEqual(
            resolve_plugin_proxy_settings({"downloader": {"use_system_proxy": None, "proxy": None}}, global_on),
            (None, True),
        )
        # 跟随全局关闭
        self.assertEqual(
            resolve_plugin_proxy_settings({"downloader": {"use_system_proxy": None, "proxy": None}}, global_off),
            (None, False),
        )
        # 全局开，单插件显式关闭（强制直连）
        self.assertEqual(
            resolve_plugin_proxy_settings({"downloader": {"use_system_proxy": False, "proxy": None}}, global_on),
            (None, False),
        )
        # 全局关，单插件显式开启
        self.assertEqual(
            resolve_plugin_proxy_settings({"downloader": {"use_system_proxy": True, "proxy": None}}, global_off),
            (None, True),
        )
        # apply_global_plugin_fallback 同样保留单插件覆盖
        eff = apply_global_plugin_fallback(
            {"downloader": {"use_system_proxy": False, "proxy": None}},
            global_cfg=global_on,
        )
        self.assertIs(eff["downloader"]["use_system_proxy"], False)

    def test_build_httpx_proxy_kwargs_priority_and_loopback_guard(self):
        # 显式代理优先且强制 trust_env=False（防环境代理冲突）
        self.assertEqual(
            build_httpx_proxy_kwargs("http://127.0.0.1:7890", True),
            {"proxy": "http://127.0.0.1:7890", "trust_env": False},
        )
        # 无代理 + 开启系统代理 -> trust_env=True
        self.assertEqual(build_httpx_proxy_kwargs(None, True), {"trust_env": True})
        # 无代理 + 关闭系统代理 -> trust_env=False（强制直连）
        self.assertEqual(build_httpx_proxy_kwargs(None, False), {"trust_env": False})
        # 本机回环始终强制直连，无视显式代理和系统代理开关
        self.assertEqual(
            build_httpx_proxy_kwargs("http://127.0.0.1:7890", True, is_loopback=True),
            {"trust_env": False},
        )

    def test_downloader_respects_use_system_proxy_even_with_env_proxy(self):
        orig_proxy = creeper_settings.proxy
        orig_use_sys = creeper_settings.use_system_proxy
        try:
            with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:9999", "HTTP_PROXY": "http://127.0.0.1:9999"}):
                creeper_settings.proxy = None
                creeper_settings.use_system_proxy = False
                dl_direct = Downloader()
                self.assertIs(dl_direct._trust_env, False)
                asyncio.run(dl_direct.aclose())

                creeper_settings.use_system_proxy = True
                dl_sys = Downloader()
                self.assertIs(dl_sys._trust_env, True)
                asyncio.run(dl_sys.aclose())

                creeper_settings.proxy = "http://127.0.0.1:7890"
                dl_explicit = Downloader()
                self.assertIs(dl_explicit._trust_env, False)
                asyncio.run(dl_explicit.aclose())
        finally:
            creeper_settings.proxy = orig_proxy
            creeper_settings.use_system_proxy = orig_use_sys

    def test_llm_client_independent_proxy_and_loopback_bypass(self):
        app_settings = {
            "plugins_global": {
                "network": {"use_system_proxy": False, "proxy": "http://127.0.0.1:7890"},
                "llm": {
                    "api_base": "https://api.example.com/v1",
                    "api_key": "sk-test-1234567890",
                    "model": "gpt-4o-mini",
                    "use_system_proxy": False,
                    "proxy": None,
                },
            }
        }
        # LLM 不受 network.proxy 影响，独立遵循 llm.use_system_proxy=False
        cfg_direct = resolve_llm_config(settings=app_settings)
        self.assertIsNone(cfg_direct.proxy)
        self.assertIs(cfg_direct.use_system_proxy, False)
        client_direct = AsyncLlmClient(cfg_direct)
        http_cli = client_direct._build_http_client(read_timeout=15.0)
        self.assertIs(http_cli._trust_env, False)
        asyncio.run(http_cli.aclose())

        # LLM 回环地址即使显式配置 llm.proxy 也必须强制直连
        cfg_local = resolve_llm_config(
            override={
                "api_base": "http://127.0.0.1:11434/v1",
                "api_key": "",
                "model": "qwen2.5",
                "proxy": "http://127.0.0.1:7890",
                "use_system_proxy": True,
            },
            settings=app_settings,
        )
        client_local = AsyncLlmClient(cfg_local)
        local_http = client_local._build_http_client(read_timeout=15.0)
        self.assertIs(local_http._trust_env, False)
        asyncio.run(local_http.aclose())

        # resolve_llm_proxy_settings 独立继承测试
        self.assertEqual(
            resolve_llm_proxy_settings({"use_system_proxy": True}, global_cfg=app_settings["plugins_global"]),
            (None, True),
        )

    def test_jmcomic_build_option_dict_proxy_modes(self):
        global_off = {"network": {"use_system_proxy": False, "proxy": None}}
        eff_direct = apply_jmcomic_network_fallback(
            {"network": {"use_system_proxy": None, "proxy": None}},
            global_cfg=global_off,
        )
        opt_direct = build_jm_option_dict(eff_direct)
        md_direct = opt_direct["client"]["postman"]["meta_data"]
        self.assertIsNone(md_direct["proxies"])
        self.assertIs(md_direct["trust_env"], False)

        eff_explicit = apply_jmcomic_network_fallback(
            {"network": {"use_system_proxy": True, "proxy": "http://127.0.0.1:7890"}},
            global_cfg=global_off,
        )
        opt_explicit = build_jm_option_dict(eff_explicit)
        md_explicit = opt_explicit["client"]["postman"]["meta_data"]
        self.assertEqual(md_explicit["proxies"], {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"})
        self.assertIs(md_explicit["trust_env"], False)

    def test_sync_site_cookies_backward_compat_and_use_system_proxy_forwarding(self):
        captured: list[dict] = []

        async def legacy_verify(cookie_str: str, proxy: str | None = None, meta: dict | None = None):
            captured.append({"kind": "legacy", "proxy": proxy})
            return {"logged_in": True}

        async def modern_verify(
            cookie_str: str,
            proxy: str | None = None,
            meta: dict | None = None,
            *,
            use_system_proxy: bool = True,
        ):
            captured.append({"kind": "modern", "proxy": proxy, "use_system_proxy": use_system_proxy})
            return {"logged_in": True}

        with patch("core.cookie_sync.extract_cookies_from_cdp", return_value=[]):
            asyncio.run(
                sync_site_cookies(
                    "mock_legacy",
                    ["example.com"],
                    proxy=None,
                    use_system_proxy=False,
                    hooks={"verify_cookies_online": legacy_verify},
                )
            )
            asyncio.run(
                sync_site_cookies(
                    "mock_modern",
                    ["example.com"],
                    proxy=None,
                    use_system_proxy=False,
                    hooks={"verify_cookies_online": modern_verify},
                )
            )

        self.assertEqual(captured[0], {"kind": "legacy", "proxy": None})
        self.assertEqual(captured[1], {"kind": "modern", "proxy": None, "use_system_proxy": False})

    def test_updater_smart_http_respects_global_use_system_proxy(self):
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.read.return_value = b"003f0123456789abcdef0123456789abcdef01234567 refs/heads/main\n"
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        fake_opener = MagicMock()
        fake_opener.open.return_value = fake_resp

        with (
            patch("core.updater._run_git") as mock_git,
            patch("core.plugin_sdk.resolve_plugin_proxy_settings", return_value=(None, False)),
            patch("urllib.request.ProxyHandler") as mock_ph,
            patch("urllib.request.build_opener", return_value=fake_opener),
        ):
            mock_git.side_effect = [
                MagicMock(returncode=0, stdout="https://github.com/example/repo.git\n"),
                MagicMock(returncode=1, stdout=""),
            ]
            sha = updater._probe_remote_sha_smart_http(
                "git",
                str(PROJECT_ROOT),
                "main",
            )
            self.assertEqual(sha, "0123456789abcdef0123456789abcdef01234567")
            mock_ph.assert_called_once_with({})

    def test_thumbs_avatar_proxy_resolves_plugin_or_global_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 未知插件名安全回退全局配置
            with patch(
                "core.thumbs.service.resolve_plugin_proxy_settings",
                return_value=(None, False),
            ) as mock_resolve:
                kw = _resolve_avatar_proxy_kwargs_sync("nonexistent_plugin_xyz")
                self.assertEqual(kw, {"trust_env": False})
                mock_resolve.assert_called_once()
            # 路径穿越字符被拒绝，不触发目录拼接
            with patch(
                "core.thumbs.service.resolve_plugin_proxy_settings",
                return_value=("http://127.0.0.1:7890", True),
            ):
                kw_trav = _resolve_avatar_proxy_kwargs_sync("../evil")
                self.assertEqual(kw_trav, {"proxy": "http://127.0.0.1:7890", "trust_env": False})


if __name__ == "__main__":
    unittest.main()
