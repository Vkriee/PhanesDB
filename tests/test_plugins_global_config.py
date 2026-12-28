"""Cats 插件全局配置、方案 A 继承覆盖与迁移 025 离线单元测试。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

from core.app_config import (
    SECRET_MASK_SENTINEL,
    load_app_settings,
    mask_app_settings_for_display,
    mask_plugins_global_for_display,
    reset_app_settings,
    update_app_settings,
)
from core.plugin_manager.models import ManagedPlugin
from core.plugin_sdk import (
    apply_global_plugin_fallback,
    load_plugin_config,
    load_plugins_global_config,
    resolve_plugin_library_path,
)


def _load_migration_025():
    mod_path = Path(__file__).resolve().parent.parent / "tools" / "migrations" / "025_plugins_global_inheritance.py"
    spec = importlib.util.spec_from_file_location("mig_025", mod_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestPluginsGlobalConfigAndInheritance(unittest.TestCase):
    def test_app_settings_plugins_global_normalization_and_reset(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            settings_file = tmp_path / "app_settings.json"
            loaded = load_app_settings(str(settings_file))
            pg = loaded["plugins_global"]
            self.assertEqual(pg["hidden_plugins"], [])
            self.assertEqual(pg["paths"]["library_root"], "")
            self.assertEqual(pg["chrome"]["chrome_debug_addr"], "127.0.0.1:9222")
            self.assertEqual(pg["chrome"]["chrome_profile"], "")
            self.assertIs(pg["chrome"]["stub_browser_images"], True)
            self.assertIs(pg["chrome"]["block_browser_videos"], True)
            self.assertEqual(pg["network"]["concurrency_per_host"], 6)
            self.assertEqual(pg["network"]["connect_timeout"], 10.0)
            self.assertEqual(pg["network"]["read_timeout"], 30.0)
            self.assertEqual(pg["network"]["retry_times"], 3)
            self.assertIsNone(pg["network"]["proxy"])

            updated = update_app_settings(
                {
                    "plugins_global": {
                        "hidden_plugins": ["ehentai", "ehentai", " ", "hunter"],
                        "paths": {"library_root": str(tmp_path / "GlobalLib")},
                        "chrome": {
                            "chrome_debug_addr": "127.0.0.1:9333",
                            "chrome_profile": "Profile 2",
                            "stub_browser_images": False,
                        },
                        "network": {
                            "concurrency_per_host": 99,
                            "connect_timeout": 1.0,
                            "read_timeout": 500.0,
                            "retry_times": -5,
                            "proxy": "  http://127.0.0.1:7890  ",
                        },
                    }
                },
                str(settings_file),
            )
            upg = updated["plugins_global"]
            self.assertEqual(upg["hidden_plugins"], ["ehentai", "hunter"])
            self.assertEqual(upg["chrome"]["chrome_debug_addr"], "127.0.0.1:9333")
            self.assertEqual(upg["chrome"]["chrome_profile"], "Profile 2")
            self.assertIs(upg["chrome"]["stub_browser_images"], False)

            bad_prof = update_app_settings(
                {"plugins_global": {"chrome": {"chrome_profile": "../Default"}}},
                str(settings_file),
            )
            self.assertEqual(bad_prof["plugins_global"]["chrome"]["chrome_profile"], "")
            self.assertEqual(upg["network"]["concurrency_per_host"], 32)
            self.assertEqual(upg["network"]["connect_timeout"], 2.0)
            self.assertEqual(upg["network"]["read_timeout"], 180.0)
            self.assertEqual(upg["network"]["retry_times"], 0)
            self.assertEqual(upg["network"]["proxy"], "http://127.0.0.1:7890")

            # 重置所有配置应恢复默认网络/Chrome/隐藏状态，但保留全局媒体库根目录避免断链
            reset = reset_app_settings(str(settings_file))
            rpg = reset["plugins_global"]
            self.assertEqual(rpg["hidden_plugins"], [])
            self.assertEqual(rpg["chrome"]["chrome_debug_addr"], "127.0.0.1:9222")
            self.assertEqual(rpg["chrome"]["chrome_profile"], "")
            self.assertIsNone(rpg["network"]["proxy"])
            self.assertEqual(rpg["paths"]["library_root"], str(tmp_path / "GlobalLib"))

    def test_scheme_a_inheritance_and_single_plugin_override(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            data_dir = tmp_path / "data"
            data_dir.mkdir(parents=True)
            global_lib = tmp_path / "MyGlobalMedia"
            (data_dir / "app_settings.json").write_text(
                json.dumps(
                    {
                        "plugins_global": {
                            "paths": {"library_root": str(global_lib)},
                            "chrome": {
                                "chrome_debug_addr": "127.0.0.1:9444",
                                "chrome_profile": "Profile 2",
                                "stub_browser_images": False,
                                "block_browser_videos": False,
                            },
                            "network": {
                                "concurrency_per_host": 12,
                                "connect_timeout": 15.0,
                                "read_timeout": 45.0,
                                "retry_times": 5,
                                "proxy": "http://127.0.0.1:7897",
                            },
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            pdir = tmp_path / "plugins" / "demo"
            pdir.mkdir(parents=True)
            manifest = {
                "id": "demo",
                "source": "demo",
                "name": "Demo",
                "default_library_dir": "PhanesDBDB/demo",
                "modes": [{"id": "update", "title": "增量"}],
            }
            (pdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (pdir / "default_config.json").write_text(
                json.dumps(
                    {
                        "run_mode": "update",
                        "paths": {"library_path": ""},
                        "browser": {
                            "chrome_debug_addr": "",
                            "stub_browser_images": None,
                            "block_browser_videos": None,
                        },
                        "downloader": {
                            "concurrency": 8,
                            "concurrency_per_host": None,
                            "connect_timeout": None,
                            "read_timeout": None,
                            "retry_times": None,
                            "proxy": None,
                        },
                    }
                ),
                encoding="utf-8",
            )

            # 1. 未覆盖时全部继承全局
            loaded_global = load_plugins_global_config(str(tmp_path))
            self.assertEqual(loaded_global["chrome"]["chrome_debug_addr"], "127.0.0.1:9444")

            eff = load_plugin_config(str(pdir), project_root=str(tmp_path))
            self.assertEqual(eff["browser"]["chrome_debug_addr"], "127.0.0.1:9444")
            self.assertEqual(eff["browser"]["chrome_profile"], "Profile 2")
            self.assertIs(eff["browser"]["stub_browser_images"], False)
            self.assertIs(eff["browser"]["block_browser_videos"], False)
            self.assertEqual(eff["downloader"]["concurrency_per_host"], 12)
            self.assertEqual(eff["downloader"]["connect_timeout"], 15.0)
            self.assertEqual(eff["downloader"]["read_timeout"], 45.0)
            self.assertEqual(eff["downloader"]["retry_times"], 5)
            self.assertEqual(eff["downloader"]["proxy"], "http://127.0.0.1:7897")

            resolved_lib = resolve_plugin_library_path(
                str(pdir), eff, manifest=manifest, project_root=str(tmp_path)
            )
            self.assertEqual(os.path.normcase(resolved_lib), os.path.normcase(str(global_lib / "demo")))

            # 2. ManagedPlugin 保存无关字段时不能把全局值写死进 config.json
            mp = ManagedPlugin(str(pdir), manifest, project_root=str(tmp_path))
            mp.save_config({"run_mode": "traverse"})
            raw_after_save = mp.load_raw_config()
            self.assertEqual(raw_after_save["browser"]["chrome_debug_addr"], "")
            self.assertIsNone(raw_after_save["browser"]["stub_browser_images"])
            self.assertIsNone(raw_after_save["downloader"]["concurrency_per_host"])
            self.assertIsNone(raw_after_save["downloader"]["proxy"])

            # 3. 单插件显式覆盖应优先于全局
            custom_lib = tmp_path / "CustomDemo"
            mp.save_config(
                {
                    "paths": {"library_path": str(custom_lib)},
                    "browser": {"chrome_debug_addr": "127.0.0.1:9555", "stub_browser_images": True},
                    "downloader": {"concurrency_per_host": 3, "proxy": "http://127.0.0.1:10809"},
                }
            )
            eff2 = mp.load_config(resolve_global=True)
            self.assertEqual(eff2["browser"]["chrome_debug_addr"], "127.0.0.1:9555")
            self.assertIs(eff2["browser"]["stub_browser_images"], True)
            self.assertIs(eff2["browser"]["block_browser_videos"], False)
            self.assertEqual(eff2["downloader"]["concurrency_per_host"], 3)
            self.assertEqual(eff2["downloader"]["read_timeout"], 45.0)
            self.assertEqual(eff2["downloader"]["proxy"], "http://127.0.0.1:10809")
            self.assertEqual(os.path.normcase(mp.get_library_path()), os.path.normcase(str(custom_lib)))

            # 4. 清空覆盖即刻恢复跟随全局
            mp.save_config(
                {
                    "paths": {"library_path": ""},
                    "browser": {"chrome_debug_addr": "", "stub_browser_images": None},
                    "downloader": {"concurrency_per_host": None, "proxy": None},
                }
            )
            eff3 = mp.load_config(resolve_global=True)
            self.assertEqual(eff3["browser"]["chrome_debug_addr"], "127.0.0.1:9444")
            self.assertIs(eff3["browser"]["stub_browser_images"], False)
            self.assertEqual(eff3["downloader"]["concurrency_per_host"], 12)
            self.assertEqual(eff3["downloader"]["proxy"], "http://127.0.0.1:7897")
            self.assertEqual(
                os.path.normcase(mp.get_library_path()), os.path.normcase(str(global_lib / "demo"))
            )

    def test_apply_global_fallback_does_not_create_downloader_for_hunter(self):
        hunter_cfg = {"browser": {"chrome_debug_addr": ""}, "vlm": {"model": "gpt-4o-mini"}}
        res = apply_global_plugin_fallback(
            hunter_cfg,
            {
                "chrome": {"chrome_debug_addr": "127.0.0.1:9229"},
                "network": {"concurrency_per_host": 9, "proxy": "http://127.0.0.1:7890"},
            },
        )
        self.assertEqual(res["browser"]["chrome_debug_addr"], "127.0.0.1:9229")
        self.assertNotIn("downloader", res)

    def test_migration_025_converts_old_defaults_and_preserves_custom_overrides(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            tw_dir = tmp_path / "plugins" / "twitter"
            dy_dir = tmp_path / "plugins" / "douyin"
            tw_dir.mkdir(parents=True)
            dy_dir.mkdir(parents=True)

            (tw_dir / "config.json").write_text(
                json.dumps(
                    {
                        "browser": {
                            "chrome_debug_addr": "127.0.0.1:9222",
                            "stub_browser_images": True,
                            "block_browser_videos": True,
                        },
                        "downloader": {
                            "concurrency": 12,
                            "concurrency_per_host": 6,
                            "connect_timeout": 10.0,
                            "read_timeout": 30.0,
                            "retry_times": 3,
                            "proxy": None,
                        },
                    }
                ),
                encoding="utf-8",
            )
            (dy_dir / "config.json").write_text(
                json.dumps(
                    {
                        "browser": {
                            "chrome_debug_addr": "127.0.0.1:9333",
                            "stub_browser_images": False,
                            "block_browser_videos": True,
                        },
                        "downloader": {
                            "concurrency": 8,
                            "concurrency_per_host": 2,
                            "proxy": "http://127.0.0.1:8888",
                        },
                    }
                ),
                encoding="utf-8",
            )

            mig = _load_migration_025()
            res1 = mig.migrate(str(tmp_path))
            self.assertIs(res1["skipped"], False)
            self.assertEqual(res1["migrated"], 2)
            self.assertTrue(res1["backup_dir"] and os.path.isdir(res1["backup_dir"]))

            tw_after = json.loads((tw_dir / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(tw_after["browser"]["chrome_debug_addr"], "")
            self.assertIsNone(tw_after["browser"]["stub_browser_images"])
            self.assertIsNone(tw_after["browser"]["block_browser_videos"])
            self.assertIsNone(tw_after["downloader"]["concurrency_per_host"])
            self.assertIsNone(tw_after["downloader"]["connect_timeout"])
            self.assertIsNone(tw_after["downloader"]["read_timeout"])
            self.assertIsNone(tw_after["downloader"]["retry_times"])

            dy_after = json.loads((dy_dir / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(dy_after["browser"]["chrome_debug_addr"], "127.0.0.1:9333")
            self.assertIs(dy_after["browser"]["stub_browser_images"], False)
            self.assertIsNone(dy_after["browser"]["block_browser_videos"])
            self.assertEqual(dy_after["downloader"]["concurrency_per_host"], 2)
            self.assertEqual(dy_after["downloader"]["proxy"], "http://127.0.0.1:8888")

            res2 = mig.migrate(str(tmp_path))
            self.assertIs(res2["skipped"], True)
            self.assertEqual(res2["migrated"], 0)
            self.assertIsNone(res2["backup_dir"])

    def test_plugins_global_llm_normalization_masking_and_sentinel_restore(self):
        with tempfile.TemporaryDirectory() as td:
            settings_file = Path(td) / "app_settings.json"
            loaded = load_app_settings(str(settings_file))
            llm = loaded["plugins_global"]["llm"]
            self.assertEqual(llm["api_base"], "https://api.openai.com/v1")
            self.assertEqual(llm["api_key"], "")
            self.assertEqual(llm["model"], "gpt-4o-mini")
            self.assertEqual(llm["timeout_sec"], 45)

            # 1. 保存全局语言模型配置与非法超时/空白值故障注入
            updated = update_app_settings(
                {
                    "plugins_global": {
                        "llm": {
                            "api_base": "  https://api.deepseek.com/v1  ",
                            "api_key": "sk-global-secret-xyz",
                            "model": "deepseek-chat",
                            "timeout_sec": 999,
                        }
                    }
                },
                str(settings_file),
            )
            self.assertEqual(updated["plugins_global"]["llm"]["api_base"], "https://api.deepseek.com/v1")
            self.assertEqual(updated["plugins_global"]["llm"]["api_key"], "sk-global-secret-xyz")
            self.assertEqual(updated["plugins_global"]["llm"]["model"], "deepseek-chat")
            self.assertEqual(updated["plugins_global"]["llm"]["timeout_sec"], 180)

            # 2. 脱敏输出不得泄露明文，且不得原地污染原对象
            masked_settings = mask_app_settings_for_display(updated)
            self.assertEqual(masked_settings["plugins_global"]["llm"]["api_key"], SECRET_MASK_SENTINEL)
            self.assertEqual(updated["plugins_global"]["llm"]["api_key"], "sk-global-secret-xyz")
            masked_pg = mask_plugins_global_for_display(updated["plugins_global"])
            self.assertEqual(masked_pg["llm"]["api_key"], SECRET_MASK_SENTINEL)

            # 3. 故障注入：前端回传脱敏占位符或非法 timeout_sec 时不得覆盖真实密钥且必须钳制/回退
            after_sentinel = update_app_settings(
                {
                    "plugins_global": {
                        "llm": {
                            "api_key": SECRET_MASK_SENTINEL,
                            "model": "deepseek-reasoner",
                            "timeout_sec": "not-a-number",
                        }
                    }
                },
                str(settings_file),
            )
            self.assertEqual(after_sentinel["plugins_global"]["llm"]["api_key"], "sk-global-secret-xyz")
            self.assertEqual(after_sentinel["plugins_global"]["llm"]["model"], "deepseek-reasoner")
            self.assertEqual(after_sentinel["plugins_global"]["llm"]["timeout_sec"], 45)

            # 4. 显式清空 api_key 应真正清除，清空 api_base/model 回退默认值
            cleared = update_app_settings(
                {"plugins_global": {"llm": {"api_key": "", "api_base": "  ", "model": ""}}},
                str(settings_file),
            )
            self.assertEqual(cleared["plugins_global"]["llm"]["api_key"], "")
            self.assertEqual(cleared["plugins_global"]["llm"]["api_base"], "https://api.openai.com/v1")
            self.assertEqual(cleared["plugins_global"]["llm"]["model"], "gpt-4o-mini")
            self.assertEqual(mask_app_settings_for_display(cleared)["plugins_global"]["llm"]["api_key"], "")

    def test_plugins_global_llm_fallback_for_vlm_and_llm_sections(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            data_dir = tmp_path / "data"
            data_dir.mkdir(parents=True)
            (data_dir / "app_settings.json").write_text(
                json.dumps(
                    {
                        "plugins_global": {
                            "llm": {
                                "api_base": "https://global.llm.local/v1",
                                "api_key": "sk-global-real-key",
                                "model": "global-model-v1",
                                "timeout_sec": 65,
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )

            # 通用 llm 区块与哈基米 vlm 区块均自动继承全局真实配置（非脱敏掩码）
            pdir = tmp_path / "plugins" / "demo_llm"
            pdir.mkdir(parents=True)
            manifest = {"id": "demo_llm", "source": "demo_llm", "name": "DemoLLM", "modes": []}
            (pdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (pdir / "default_config.json").write_text(
                json.dumps(
                    {
                        "vlm": {"api_base": "", "api_key": "", "model": "", "timeout_sec": None},
                        "llm": {"api_base": "", "api_key": "", "model": "", "timeout_sec": None},
                    }
                ),
                encoding="utf-8",
            )
            mp = ManagedPlugin(str(pdir), manifest, project_root=str(tmp_path))
            eff = mp.load_config(resolve_global=True)
            for sec in ("vlm", "llm"):
                self.assertEqual(eff[sec]["api_base"], "https://global.llm.local/v1")
                self.assertEqual(eff[sec]["api_key"], "sk-global-real-key")
                self.assertEqual(eff[sec]["model"], "global-model-v1")
                self.assertEqual(eff[sec]["timeout_sec"], 65)

            # 单插件显式覆盖优先于全局
            mp.save_config({"vlm": {"model": "custom-model", "timeout_sec": 90}})
            eff_override = mp.load_config(resolve_global=True)
            self.assertEqual(eff_override["vlm"]["api_base"], "https://global.llm.local/v1")
            self.assertEqual(eff_override["vlm"]["api_key"], "sk-global-real-key")
            self.assertEqual(eff_override["vlm"]["model"], "custom-model")
            self.assertEqual(eff_override["vlm"]["timeout_sec"], 90)

            # 清空覆盖后恢复跟随全局
            mp.save_config({"vlm": {"model": "", "timeout_sec": None}})
            eff_restored = mp.load_config(resolve_global=True)
            self.assertEqual(eff_restored["vlm"]["model"], "global-model-v1")
            self.assertEqual(eff_restored["vlm"]["timeout_sec"], 65)

            # 故障注入：全局 timeout_sec 为非法值时应回退 45
            bad_fallback = apply_global_plugin_fallback(
                {"vlm": {"api_base": "", "api_key": "", "model": "", "timeout_sec": None}},
                {"llm": {"api_base": "", "api_key": "", "model": "", "timeout_sec": "bad"}},
            )
            self.assertEqual(bad_fallback["vlm"]["api_base"], "https://api.openai.com/v1")
            self.assertEqual(bad_fallback["vlm"]["model"], "gpt-4o-mini")
            self.assertEqual(bad_fallback["vlm"]["timeout_sec"], 45)

    def test_hunter_schema_and_default_config_use_merged_global_llm(self):
        repo_root = Path(__file__).resolve().parent.parent
        default_cfg = json.loads((repo_root / "plugins" / "hunter" / "default_config.json").read_text(encoding="utf-8"))
        vlm = default_cfg["vlm"]
        self.assertEqual(vlm["api_base"], "")
        self.assertEqual(vlm["api_key"], "")
        self.assertEqual(vlm["model"], "")
        self.assertIsNone(vlm["timeout_sec"])
        self.assertNotIn("chat_model", vlm)

        schema = json.loads((repo_root / "plugins" / "hunter" / "config_schema.json").read_text(encoding="utf-8"))
        vlm_fields = {}
        for page in schema.get("pages", []):
            for sec in page.get("sections", []):
                if sec.get("id") == "vlm_api":
                    for fld in sec.get("fields", []):
                        vlm_fields[fld["key"]] = fld
        self.assertEqual(
            set(vlm_fields.keys()),
            {"vlm.api_base", "vlm.api_key", "vlm.model", "vlm.timeout_sec", "vlm.use_system_proxy", "vlm.proxy"},
        )
        self.assertNotIn("vlm.chat_model", vlm_fields)
        for key, expected_global in (
            ("vlm.api_base", "llm.api_base"),
            ("vlm.api_key", "llm.api_key"),
            ("vlm.model", "llm.model"),
            ("vlm.timeout_sec", "llm.timeout_sec"),
        ):
            self.assertEqual(vlm_fields[key].get("global_key"), expected_global)
            self.assertIs(vlm_fields[key].get("hide_reset_global"), True)
        self.assertEqual(vlm_fields["vlm.use_system_proxy"].get("global_key"), "llm.use_system_proxy")
        self.assertEqual(vlm_fields["vlm.proxy"].get("global_key"), "llm.proxy")

    def test_system_settings_routes_mask_global_llm_api_key_in_http_and_ws(self):
        from core.routes import RequestContext
        from core.routes.system import handle_system_routes

        with tempfile.TemporaryDirectory() as td:
            settings_file = Path(td) / "app_settings.json"
            broadcasts: list[dict] = []
            responses: list[dict] = []

            async def _fake_send_json(writer, payload, status=200, keep_alive=False, cors_origin=None):
                responses.append(payload)

            srv = types.SimpleNamespace(
                settings={},
                plugin_manager=types.SimpleNamespace(plugins={}),
                db=types.SimpleNamespace(),
                broadcast_sync=lambda payload: broadcasts.append(payload),
                schedule_bootstrap_snapshot_refresh=lambda: None,
                _send_json=_fake_send_json,
            )

            async def _call(method: str, path: str, body: dict | None = None) -> dict:
                responses.clear()
                ctx = RequestContext(
                    server=srv,
                    method=method,
                    path=path,
                    qs={},
                    headers={},
                    body_bytes=json.dumps(body).encode("utf-8") if body is not None else b"",
                    writer=None,  # type: ignore[arg-type]
                    keep_alive=False,
                )
                handled = await handle_system_routes(ctx)
                self.assertTrue(handled)
                self.assertEqual(len(responses), 1)
                return responses[0]

            with (
                patch("core.routes.system.load_app_settings", side_effect=lambda: load_app_settings(str(settings_file))),
                patch("core.routes.system.update_app_settings", side_effect=lambda p: update_app_settings(p, str(settings_file))),
                patch("core.routes.system.reset_app_settings", side_effect=lambda: reset_app_settings(str(settings_file))),
                patch("core.routes.system.reconcile_autostart_setting", side_effect=lambda s: s),
                patch("core.routes.system.set_autostart_enabled", return_value=False),
            ):
                post_res = asyncio.run(
                    _call(
                        "POST",
                        "/api/settings",
                        {"plugins_global": {"llm": {"api_key": "sk-http-ws-secret", "model": "qwen-max"}}},
                    )
                )
                self.assertEqual(post_res["plugins_global"]["llm"]["api_key"], SECRET_MASK_SENTINEL)
                self.assertNotIn("sk-http-ws-secret", json.dumps(post_res, ensure_ascii=False))
                self.assertNotIn("sk-http-ws-secret", json.dumps(broadcasts, ensure_ascii=False))
                self.assertEqual(broadcasts[-1]["type"], "plugins_global_updated")
                self.assertEqual(broadcasts[-1]["data"]["llm"]["api_key"], SECRET_MASK_SENTINEL)

                get_res = asyncio.run(_call("GET", "/api/settings"))
                self.assertEqual(get_res["plugins_global"]["llm"]["api_key"], SECRET_MASK_SENTINEL)

                # 磁盘真值保持明文，供插件直接读取
                disk_real = load_app_settings(str(settings_file))
                self.assertEqual(disk_real["plugins_global"]["llm"]["api_key"], "sk-http-ws-secret")

                # 提交脱敏占位符修改其他字段时保留真实密钥
                post_res2 = asyncio.run(
                    _call(
                        "POST",
                        "/api/settings",
                        {"plugins_global": {"llm": {"api_key": SECRET_MASK_SENTINEL, "timeout_sec": 75}}},
                    )
                )
                self.assertEqual(post_res2["plugins_global"]["llm"]["api_key"], SECRET_MASK_SENTINEL)
                self.assertEqual(load_app_settings(str(settings_file))["plugins_global"]["llm"]["api_key"], "sk-http-ws-secret")
                self.assertEqual(load_app_settings(str(settings_file))["plugins_global"]["llm"]["timeout_sec"], 75)


if __name__ == "__main__":
    unittest.main()
