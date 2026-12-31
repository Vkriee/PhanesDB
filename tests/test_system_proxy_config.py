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
from core.llm.client import AsyncLlmClient, LlmConfig, resolve_llm_config
from core.nl_search.agent import NlTagSearchService
from core.proxy_env import (build_subprocess_proxy_env, load_global_network_proxy_settings, read_system_proxies)
from core.plugin_sdk import (apply_global_plugin_fallback, build_httpx_proxy_kwargs, resolve_llm_proxy_settings,
  resolve_plugin_proxy_settings)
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
      {"network": {"use_system_proxy": "false", "proxy": "   "},
        "llm": {"use_system_proxy": "garbage_val", "proxy": " http://127.0.0.1:7891 "}}
    )
    self.assertIs(norm_dirty["network"]["use_system_proxy"], False)
    self.assertIsNone(norm_dirty["network"]["proxy"])
    self.assertIs(norm_dirty["llm"]["use_system_proxy"], True)
    self.assertEqual(norm_dirty["llm"]["proxy"], "http://127.0.0.1:7891")

  def test_all_six_plugins_declare_use_system_proxy_default_null_and_schema_global_key(self):
    expected = {"twitter": ("downloader", "downloader.use_system_proxy"),
      "pixiv": ("downloader", "downloader.use_system_proxy"), "ehentai": ("downloader", "downloader.use_system_proxy"),
      "douyin": ("downloader", "downloader.use_system_proxy"), "hunter": ("downloader", "downloader.use_system_proxy"),
      "jmcomic": ("network", "network.use_system_proxy")}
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
      json.loads((PROJECT_ROOT / "plugins" / "jmcomic" / "config_schema.json").read_text(encoding="utf-8")))
    self.assertEqual(jm_fields["llm.use_system_proxy"].get("global_key"), "llm.use_system_proxy")
    self.assertEqual(jm_fields["llm.proxy"].get("global_key"), "llm.proxy")

    hunter_fields = _collect_schema_fields(
      json.loads((PROJECT_ROOT / "plugins" / "hunter" / "config_schema.json").read_text(encoding="utf-8")))
    self.assertEqual(hunter_fields["vlm.use_system_proxy"].get("global_key"), "llm.use_system_proxy")
    self.assertEqual(hunter_fields["vlm.proxy"].get("global_key"), "llm.proxy")

  def test_plugin_proxy_inheritance_and_override_matrix(self):
    global_on = {"network": {"use_system_proxy": True, "proxy": None}}
    global_off = {"network": {"use_system_proxy": False, "proxy": None}}

    # 跟随全局开启
    self.assertEqual(
      resolve_plugin_proxy_settings({"downloader": {"use_system_proxy": None, "proxy": None}}, global_on), (None, True))
    # 跟随全局关闭
    self.assertEqual(
      resolve_plugin_proxy_settings({"downloader": {"use_system_proxy": None, "proxy": None}}, global_off),
      (None, False))
    # 全局开，单插件显式关闭（强制直连）
    self.assertEqual(
      resolve_plugin_proxy_settings({"downloader": {"use_system_proxy": False, "proxy": None}}, global_on),
      (None, False))
    # 全局关，单插件显式开启
    self.assertEqual(
      resolve_plugin_proxy_settings({"downloader": {"use_system_proxy": True, "proxy": None}}, global_off),
      (None, True))
    # apply_global_plugin_fallback 同样保留单插件覆盖
    eff = apply_global_plugin_fallback({"downloader": {"use_system_proxy": False, "proxy": None}}, global_cfg=global_on)
    self.assertIs(eff["downloader"]["use_system_proxy"], False)

  def test_build_httpx_proxy_kwargs_priority_and_loopback_guard(self):
    # 显式代理优先且强制 trust_env=False（防环境代理冲突）
    self.assertEqual(build_httpx_proxy_kwargs("http://127.0.0.1:7890", True),
      {"proxy": "http://127.0.0.1:7890", "trust_env": False})
    # 无代理 + 开启系统代理 -> trust_env=True
    self.assertEqual(build_httpx_proxy_kwargs(None, True), {"trust_env": True})
    # 无代理 + 关闭系统代理 -> trust_env=False（强制直连）
    self.assertEqual(build_httpx_proxy_kwargs(None, False), {"trust_env": False})
    # 本机回环始终强制直连，无视显式代理和系统代理开关
    self.assertEqual(build_httpx_proxy_kwargs("http://127.0.0.1:7890", True, is_loopback=True), {"trust_env": False})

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
      "plugins_global": {"network": {"use_system_proxy": False, "proxy": "http://127.0.0.1:7890"},
        "llm": {"api_base": "https://api.example.com/v1", "api_key": "sk-test-1234567890", "model": "gpt-4o-mini", "use_system_proxy": False, "proxy": None}}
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
      override={"api_base": "http://127.0.0.1:11434/v1", "api_key": "", "model": "qwen2.5", "proxy": "http://127.0.0.1:7890", "use_system_proxy": True},
      settings=app_settings)
    client_local = AsyncLlmClient(cfg_local)
    local_http = client_local._build_http_client(read_timeout=15.0)
    self.assertIs(local_http._trust_env, False)
    asyncio.run(local_http.aclose())

    # resolve_llm_proxy_settings 独立继承测试
    self.assertEqual(resolve_llm_proxy_settings({"use_system_proxy": True}, global_cfg=app_settings["plugins_global"]),
      (None, True))

  def test_jmcomic_build_option_dict_proxy_modes(self):
    global_off = {"network": {"use_system_proxy": False, "proxy": None}}
    eff_direct = apply_jmcomic_network_fallback({"network": {"use_system_proxy": None, "proxy": None}},
      global_cfg=global_off)
    opt_direct = build_jm_option_dict(eff_direct)
    md_direct = opt_direct["client"]["postman"]["meta_data"]
    self.assertIsNone(md_direct["proxies"])
    self.assertIs(md_direct["trust_env"], False)

    eff_explicit = apply_jmcomic_network_fallback(
      {"network": {"use_system_proxy": True, "proxy": "http://127.0.0.1:7890"}}, global_cfg=global_off)
    opt_explicit = build_jm_option_dict(eff_explicit)
    md_explicit = opt_explicit["client"]["postman"]["meta_data"]
    self.assertEqual(md_explicit["proxies"], {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"})
    self.assertIs(md_explicit["trust_env"], False)

  def test_sync_site_cookies_backward_compat_and_use_system_proxy_forwarding(self):
    captured: list[dict] = []

    async def legacy_verify(cookie_str: str, proxy: str | None = None, meta: dict | None = None):
      captured.append({"kind": "legacy", "proxy": proxy})
      return {"logged_in": True}

    async def modern_verify(cookie_str: str, proxy: str | None = None, meta: dict | None = None, *,
      use_system_proxy: bool = True):
      captured.append({"kind": "modern", "proxy": proxy, "use_system_proxy": use_system_proxy})
      return {"logged_in": True}

    with patch("core.cookie_sync.extract_cookies_from_cdp", return_value=[]):
      asyncio.run(
        sync_site_cookies("mock_legacy", ["example.com"], proxy=None, use_system_proxy=False,
          hooks={"verify_cookies_online": legacy_verify})
      )
      asyncio.run(
        sync_site_cookies("mock_modern", ["example.com"], proxy=None, use_system_proxy=False,
          hooks={"verify_cookies_online": modern_verify})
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

    with (patch("core.updater._run_git") as mock_git,
      patch("core.plugin_sdk.resolve_plugin_proxy_settings", return_value=(None, False)),
      patch("urllib.request.ProxyHandler") as mock_ph, patch("urllib.request.build_opener", return_value=fake_opener)):
      mock_git.side_effect = [MagicMock(returncode=0, stdout="https://github.com/example/repo.git\n"),
        MagicMock(returncode=1, stdout="")]
      sha = updater._probe_remote_sha_smart_http("git", str(PROJECT_ROOT), "main")
      self.assertEqual(sha, "0123456789abcdef0123456789abcdef01234567")
      mock_ph.assert_called_once_with({})

  def test_thumbs_avatar_proxy_resolves_plugin_or_global_fallback(self):
    with tempfile.TemporaryDirectory() as tmp:
      # 未知插件名安全回退全局配置
      with patch("core.thumbs.service.resolve_plugin_proxy_settings", return_value=(None, False)) as mock_resolve:
        kw = _resolve_avatar_proxy_kwargs_sync("nonexistent_plugin_xyz")
        self.assertEqual(kw, {"trust_env": False})
        mock_resolve.assert_called_once()
      # 路径穿越字符被拒绝，不触发目录拼接
      with patch("core.thumbs.service.resolve_plugin_proxy_settings", return_value=("http://127.0.0.1:7890", True)):
        kw_trav = _resolve_avatar_proxy_kwargs_sync("../evil")
        self.assertEqual(kw_trav, {"proxy": "http://127.0.0.1:7890", "trust_env": False})

  def test_proxy_env_reads_system_proxies_and_registry_fallback_with_no_proxy(self):
    with patch("core.proxy_env.urllib.request.getproxies",
      return_value={"http": "127.0.0.1:7890", "https": "127.0.0.1:7890", "no": "localhost,127.0.0.1"}):
      env = build_subprocess_proxy_env({}, proxy=None, use_system_proxy=True)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "npm_config_proxy", "npm_config_https_proxy"):
      self.assertEqual(env.get(key), "http://127.0.0.1:7890")
    self.assertEqual(env.get("NO_PROXY"), "localhost,127.0.0.1")
    self.assertEqual(env.get("no_proxy"), "localhost,127.0.0.1")

    # 仅设 NO_PROXY 时 Python getproxies() 会短路跳过注册表，需补读注册表
    with (patch("core.proxy_env.urllib.request.getproxies", return_value={"no": "localhost"}),
      patch("core.proxy_env.urllib.request.getproxies_registry", return_value={"http": "http://127.0.0.1:10809", "https": "http://127.0.0.1:10809"}, create=True)):
      merged = read_system_proxies()
    self.assertEqual(merged.get("http"), "http://127.0.0.1:10809")
    self.assertEqual(merged.get("https"), "http://127.0.0.1:10809")
    self.assertEqual(merged.get("no"), "localhost")

  def test_proxy_env_explicit_direct_and_corrupted_settings_fault_injection(self):
    base = {"HTTP_PROXY": "http://old:1", "HTTPS_PROXY": "http://old:1", "ALL_PROXY": "socks5://old:2",
      "all_proxy": "socks5://old:2", "npm_config_proxy": "http://old:1", "npm_config_https_proxy": "http://old:1"}
    explicit_env = build_subprocess_proxy_env(base, proxy="127.0.0.1:8888", use_system_proxy=False)
    self.assertNotIn("ALL_PROXY", explicit_env)
    self.assertNotIn("all_proxy", explicit_env)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "npm_config_proxy", "npm_config_https_proxy"):
      self.assertEqual(explicit_env.get(key), "http://127.0.0.1:8888")

    direct_env = build_subprocess_proxy_env(base, proxy=None, use_system_proxy=False)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "npm_config_proxy",
      "npm_config_https_proxy"):
      self.assertNotIn(key, direct_env)
    self.assertEqual(direct_env.get("NO_PROXY"), "*")
    self.assertEqual(direct_env.get("no_proxy"), "*")

    # 故障注入：损坏的 app_settings.json 安全回退 (None, True)
    with tempfile.TemporaryDirectory() as tmp:
      data_dir = Path(tmp) / "data"
      data_dir.mkdir(parents=True, exist_ok=True)
      (data_dir / "app_settings.json").write_text("{broken json", encoding="utf-8")
      self.assertEqual(load_global_network_proxy_settings(tmp), (None, True))

  def test_nl_search_pool_syncs_system_proxy_only_when_enabled(self):
    class _FakeClient:
      def __init__(self) -> None:
        self.closed = False

      async def __aenter__(self):
        return self

      async def aclose(self) -> None:
        self.closed = True

    created: list[_FakeClient] = []

    def _factory(_cfg: LlmConfig) -> _FakeClient:
      cli = _FakeClient()
      created.append(cli)
      return cli

    remote_cfg = LlmConfig(api_base="https://api.example.com/v1", api_key="sk-test", model="test-model",
      use_system_proxy=True, proxy=None)

    async def _run_dynamic_sync() -> None:
      svc = NlTagSearchService(MagicMock(), client_factory=_factory)  # type: ignore[arg-type]
      # 1. 代理从无 -> 无：复用同一客户端
      with patch("core.proxy_env.urllib.request.getproxies", return_value={}):
        e1, l1 = await svc._acquire_pooled_client(remote_cfg)
        await svc._release_pooled_client(e1, l1)
        e2, l2 = await svc._acquire_pooled_client(remote_cfg)
        await svc._release_pooled_client(e2, l2)
      self.assertIs(e1.client, e2.client)
      self.assertEqual(len(created), 1)
      self.assertFalse(created[0].closed)

      # 2. 无 -> 有：淘汰旧客户端并重建
      with patch("core.proxy_env.urllib.request.getproxies",
        return_value={"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}):
        e3, l3 = await svc._acquire_pooled_client(remote_cfg)
        await svc._release_pooled_client(e3, l3)
      self.assertEqual(len(created), 2)
      self.assertTrue(created[0].closed)

      # 3. 切换端口：淘汰并重建
      with patch("core.proxy_env.urllib.request.getproxies",
        return_value={"http": "http://127.0.0.1:10809", "https": "http://127.0.0.1:10809"}):
        e4, l4 = await svc._acquire_pooled_client(remote_cfg)
        await svc._release_pooled_client(e4, l4)
      self.assertEqual(len(created), 3)
      self.assertTrue(created[1].closed)

      # 4. 有 -> 无：淘汰并重建
      with patch("core.proxy_env.urllib.request.getproxies", return_value={}):
        e5, l5 = await svc._acquire_pooled_client(remote_cfg)
        await svc._release_pooled_client(e5, l5)
      self.assertEqual(len(created), 4)
      self.assertTrue(created[2].closed)

      # 5. 故障注入：getproxies 抛 OSError 安全回退 ()，复用无代理客户端
      with patch("core.proxy_env.urllib.request.getproxies", side_effect=OSError("registry fail")):
        e6, l6 = await svc._acquire_pooled_client(remote_cfg)
        await svc._release_pooled_client(e6, l6)
      self.assertIs(e5.client, e6.client)
      self.assertEqual(len(created), 4)
      await svc.aclose()

    asyncio.run(_run_dynamic_sync())

    # 三种豁免场景：关闭跟随系统代理、显式代理、本机回环均不探测系统代理且不重建
    exempt_cases = [
      LlmConfig(api_base="https://api.example.com/v1", api_key="sk-test", model="m", use_system_proxy=False, proxy=None),
      LlmConfig(api_base="https://api.example.com/v1", api_key="sk-test", model="m", use_system_proxy=True, proxy="http://127.0.0.1:7891"),
      LlmConfig(api_base="http://127.0.0.1:11434/v1", api_key="", model="m", use_system_proxy=True, proxy=None)]

    async def _run_exempt(cfg: LlmConfig) -> None:
      local_created: list[_FakeClient] = []
      svc = NlTagSearchService(
        MagicMock(),
        client_factory=lambda _c: (local_created.append(_FakeClient()) or local_created[-1]),  # type: ignore[arg-type,return-value]
      )
      with patch("core.nl_search.agent.get_system_proxy_fingerprint") as mock_fp:
        with patch("core.proxy_env.urllib.request.getproxies", return_value={"http": "http://127.0.0.1:7890"}):
          e1, l1 = await svc._acquire_pooled_client(cfg)
          await svc._release_pooled_client(e1, l1)
        with patch("core.proxy_env.urllib.request.getproxies", return_value={"http": "http://127.0.0.1:9999"}):
          e2, l2 = await svc._acquire_pooled_client(cfg)
          await svc._release_pooled_client(e2, l2)
        mock_fp.assert_not_called()
      self.assertIs(e1.client, e2.client)
      self.assertEqual(len(local_created), 1)
      await svc.aclose()

    for case_cfg in exempt_cases:
      asyncio.run(_run_exempt(case_cfg))

  def test_updater_and_tools_inject_proxy_env_into_subprocesses(self):
    # 1. core/updater._run_git: use_proxy=True 注入代理，False 不注入
    with (patch("core.updater.subprocess.run") as mock_sub,
      patch("core.plugin_sdk.resolve_plugin_proxy_settings", return_value=(None, True)),
      patch("core.proxy_env.urllib.request.getproxies", return_value={"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}),
      patch.dict(os.environ, {}, clear=True)):
      mock_sub.return_value = MagicMock(returncode=0, stdout="", stderr="")
      updater._run_git("git", str(PROJECT_ROOT), ["status"], use_proxy=False)
      self.assertNotIn("HTTPS_PROXY", mock_sub.call_args.kwargs["env"])

      updater._run_git("git", str(PROJECT_ROOT), ["ls-remote", "origin"], use_proxy=True)
      proxied_env = mock_sub.call_args.kwargs["env"]
      self.assertEqual(proxied_env.get("HTTPS_PROXY"), "http://127.0.0.1:7890")
      self.assertEqual(proxied_env.get("HTTP_PROXY"), "http://127.0.0.1:7890")

    # 2. check_for_updates_sync 回退 ls-remote 与 _bg_fetch_and_enrich_sync fetch 均传 use_proxy=True
    with (
      patch("core.updater.get_local_repo_info", return_value={"is_git_repo": True, "git_available": True, "branch": "main", "local_full_commit": "aaa"}),
      patch("core.updater.find_git_executable", return_value="git"),
      patch("core.updater._probe_remote_sha_smart_http", return_value=None),
      patch("core.updater._run_git", return_value=MagicMock(returncode=0, stdout="bbb refs/heads/main\n", stderr="")) as mock_rg):
      updater.check_for_updates_sync(str(PROJECT_ROOT))
      ls_calls = [c for c in mock_rg.call_args_list if c.args[2][0] == "ls-remote"]
      self.assertEqual(len(ls_calls), 1)
      self.assertIs(ls_calls[0].kwargs.get("use_proxy"), True)

    with (patch("core.updater.find_git_executable", return_value="git"),
      patch("core.updater._run_git", return_value=MagicMock(returncode=1, stdout="", stderr="")) as mock_rg):
      updater._bg_fetch_and_enrich_sync(str(PROJECT_ROOT), "main")
      fetch_calls = [c for c in mock_rg.call_args_list if c.args[2][0] == "fetch"]
      self.assertEqual(len(fetch_calls), 1)
      self.assertIs(fetch_calls[0].kwargs.get("use_proxy"), True)

    # 3. tools/apply_update._run_cmd 透传 env
    from tools import apply_update, bootstrap

    sentinel_env = {"HTTPS_PROXY": "http://127.0.0.1:7890"}
    fake_proc = MagicMock(stdout=MagicMock(__iter__=lambda self: iter(["ok\n"])))
    fake_proc.wait.return_value = 0
    with patch("tools.apply_update.subprocess.Popen", return_value=fake_proc) as mock_sub:
      apply_update._run_cmd(["git", "fetch"], str(PROJECT_ROOT), env=sentinel_env)
      self.assertIs(mock_sub.call_args.kwargs.get("env"), sentinel_env)

    # 4. tools/bootstrap: pip install (含回退 PyPI) 与 npm install/ci 传 proxy env，npm run build 保持 None
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      (root / "requirements.txt").write_text("httpx\n", encoding="utf-8")
      (root / "ui").mkdir(parents=True, exist_ok=True)
      (root / "ui" / "package-lock.json").write_text("{}", encoding="utf-8")
      pip_calls: list[dict] = []

      def _fake_pip_run_cmd(cmd, cwd, **kwargs):
        pip_calls.append({"cmd": cmd, "env": kwargs.get("env")})
        if len(pip_calls) == 1:
          raise RuntimeError("mirror down")

      with (patch("tools.bootstrap.ensure_venv", return_value="python"),
        patch("tools.bootstrap._venv_has_required_modules", return_value=False),
        patch("tools.bootstrap._build_proxy_env", return_value=sentinel_env),
        patch("tools.bootstrap._find_installed_packages", return_value=[]),
        patch("tools.bootstrap._run_cmd", side_effect=_fake_pip_run_cmd)):
        bootstrap.sync_python_requirements(str(root), force=True)
      self.assertEqual(len(pip_calls), 2)
      self.assertIs(pip_calls[0]["env"], sentinel_env)
      self.assertIs(pip_calls[1]["env"], sentinel_env)

      npm_calls: list[dict] = []
      with (patch("tools.bootstrap.find_npm_executable", return_value="npm.cmd"),
        patch("tools.bootstrap._build_proxy_env", return_value=sentinel_env),
        patch("tools.bootstrap._run_cmd", side_effect=lambda cmd, cwd, **kw: npm_calls.append({"cmd": cmd, "env": kw.get("env")}))):
        bootstrap.ensure_frontend_built(str(root), force_install=True, force_build=True)
      self.assertEqual(len(npm_calls), 2)
      self.assertEqual(npm_calls[0]["cmd"][1], "ci")
      self.assertIs(npm_calls[0]["env"], sentinel_env)
      self.assertEqual(npm_calls[1]["cmd"][1:3], ["run", "build"])
      self.assertIsNone(npm_calls[1]["env"])

if __name__ == "__main__":
  unittest.main()
