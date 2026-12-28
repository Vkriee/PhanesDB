"""主题配置读写、非法色回退、原子写入故障注入、REST/WS 同步与迁移 028 幂等测试。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

from core import theme_config
from core.server import PhanesDBCoreServer


def _load_migration_028():
    mig_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "tools",
        "migrations",
        "028_theme_tokens_config.py",
    )
    spec = importlib.util.spec_from_file_location("phanes_mig_028_test", mig_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestThemeConfigAndFaultInjection(unittest.TestCase):
    def test_invalid_colors_dropped_while_valid_overrides_preserved(self) -> None:
        raw = {
            "version": 1,
            "preset": "dark",
            "seed": {
                "accent": "#INVALID",
                "neutral": "#112233",
                "mode": "unknown_mode",
            },
            "overrides": {
                "--bg-card": "#223344",
                "--accent": "not-a-color",
                "--text-primary": "javascript:alert(1)",
                "--border-subtle": "color-mix(in srgb, var(--pal-ink) 12%, transparent)",
                "--shadow-card": "0 8px 22px rgba(0, 0, 0, 0.4)",
                "--bad-inject": "#fff; body{display:none}",
                "invalid_key": "#ffffff",
            },
            "appBgOpacity": 1.5,
        }
        norm = theme_config.normalize_theme_config(raw)
        self.assertEqual(norm["preset"], "dark")
        self.assertEqual(norm["seed"]["accent"], "#f07197")  # 回退新版 dark 预设默认主色
        self.assertEqual(norm["seed"]["neutral"], "#112233")
        self.assertEqual(norm["seed"]["mode"], "dark")
        self.assertEqual(norm["appBgOpacity"], 1.0)
        self.assertEqual(
            norm["overrides"],
            {
                "--bg-card": "#223344",
                "--border-subtle": "color-mix(in srgb, var(--pal-ink) 12%, transparent)",
                "--shadow-card": "0 8px 22px rgba(0, 0, 0, 0.4)",
            },
        )

    def test_deprecated_presets_cleanly_switch_to_new_dark(self) -> None:
        self.assertEqual(set(theme_config.BUILTIN_PRESETS.keys()), {"dark", "light", "system"})
        for old_preset in ("fluent-dark", "spatial-dark", "contrast", "glass", "glass-light"):
            norm = theme_config.normalize_theme_config(
                {
                    "version": 1,
                    "preset": old_preset,
                    "seed": {"accent": "#60cdff", "neutral": "#1c1c1e", "mode": "dark"},
                    "overrides": {"--bg-card": "#010203"},
                    "appBgOpacity": 0.7,
                }
            )
            self.assertEqual(norm, theme_config.create_default_theme_config("dark"))

    def test_fault_injection_interrupted_write_keeps_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config", "theme.json")
            first = theme_config.save_theme_config(
                {
                    "version": 1,
                    "preset": "dark",
                    "seed": {"accent": "#ff00aa", "neutral": "#1a1a1d", "mode": "dark"},
                    "overrides": {"--bg-card": "#202024"},
                    "appBgOpacity": 1.0,
                },
                path=path,
            )
            self.assertEqual(first["seed"]["accent"], "#ff00aa")

            real_replace = os.replace

            def flaky_replace(src: str, dst: str) -> None:
                if dst == path:
                    raise OSError("simulated power loss during os.replace")
                real_replace(src, dst)

            with mock.patch("core.theme_config.os.replace", side_effect=flaky_replace):
                with self.assertRaises(OSError):
                    theme_config.save_theme_config(
                        {
                            "version": 1,
                            "preset": "light",
                            "seed": {"accent": "#00ff88", "neutral": "#f4f5f7", "mode": "light"},
                            "overrides": {},
                            "appBgOpacity": 1.0,
                        },
                        path=path,
                    )

            # 原文件完整保留，临时文件已清理
            loaded = theme_config.load_theme_config(path=path)
            self.assertEqual(loaded["seed"]["accent"], "#ff00aa")
            self.assertEqual(loaded["overrides"], {"--bg-card": "#202024"})
            leftovers = [f for f in os.listdir(os.path.dirname(path)) if f.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_fault_injection_corrupt_json_recovers_from_bak_then_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config", "theme.json")
            theme_config.save_theme_config(
                {
                    "version": 1,
                    "preset": "system",
                    "seed": {"accent": "#4cd7c4", "neutral": "#0e0e11", "mode": "dark"},
                    "overrides": {},
                    "appBgOpacity": 1.0,
                },
                path=path,
            )
            # 第二次写入生成 .bak（内容为第一次有效保存）
            theme_config.save_theme_config(
                {
                    "version": 1,
                    "preset": "light",
                    "seed": {"accent": "#ffa24d", "neutral": "#f4f5f7", "mode": "light"},
                    "overrides": {},
                    "appBgOpacity": 1.0,
                },
                path=path,
            )
            self.assertTrue(os.path.isfile(f"{path}.bak"))

            # 注入主文件截断损坏 → 应自动从 .bak 恢复
            with open(path, "w", encoding="utf-8") as f:
                f.write("{broken json")
            recovered = theme_config.load_theme_config(path=path)
            self.assertEqual(recovered["preset"], "system")
            self.assertEqual(recovered["seed"]["accent"], "#4cd7c4")

            # 连 .bak 一并损坏 → 应安全回退默认 dark 预设
            with open(f"{path}.bak", "w", encoding="utf-8") as f:
                f.write("not json at all")
            fallback = theme_config.load_theme_config(path=path)
            self.assertEqual(fallback, theme_config.create_default_theme_config())

    def test_fault_injection_future_version_falls_back_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config", "theme.json")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "version": 999,
                        "preset": "light",
                        "seed": {"accent": "#ff0000", "neutral": "#ffffff", "mode": "light"},
                        "overrides": {},
                        "appBgOpacity": 0.5,
                    },
                    f,
                )
            loaded = theme_config.load_theme_config(path=path)
            self.assertEqual(loaded["version"], theme_config.THEME_SCHEMA_VERSION)
            self.assertEqual(loaded["preset"], theme_config.DEFAULT_PRESET_ID)

    def test_migration_028_creates_backup_and_is_idempotent(self) -> None:
        mig = _load_migration_028()
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = os.path.join(tmp, "data", "app_settings.json")
            os.makedirs(os.path.dirname(settings_path), exist_ok=True)
            with open(settings_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "preferences": {
                            "theme": "frosted_glass",
                            "accent_color": "#ff80b5",
                            "bg_opacity": 0.65,
                        }
                    },
                    f,
                )

            res1 = mig.migrate(tmp)
            self.assertTrue(res1["migrated"])
            self.assertFalse(res1["skipped"])
            self.assertIsNotNone(res1["backup_dir"])
            self.assertTrue(os.path.isdir(res1["backup_dir"]))

            theme_path = os.path.join(tmp, "data", "config", "theme.json")
            self.assertTrue(os.path.isfile(theme_path))
            loaded = theme_config.load_theme_config(path=theme_path)
            # 废弃旧预设不再沿用旧色板，干净切换到新版 dark
            self.assertEqual(loaded["preset"], "dark")
            self.assertEqual(loaded["seed"]["accent"], "#f07197")
            self.assertEqual(loaded["appBgOpacity"], 1.0)

            # 修改 theme.json 后二次执行迁移，必须幂等跳过且不覆盖用户改动
            theme_config.save_theme_config(
                {**loaded, "seed": {**loaded["seed"], "accent": "#00ff99"}},
                path=theme_path,
            )
            res2 = mig.migrate(tmp)
            self.assertFalse(res2["migrated"])
            self.assertTrue(res2["skipped"])
            self.assertEqual(res2["reason"], "already_exists")
            self.assertEqual(
                theme_config.load_theme_config(path=theme_path)["seed"]["accent"],
                "#00ff99",
            )


class TestThemeHttpAndWsSync(unittest.TestCase):
    def test_rest_get_put_reset_and_ws_broadcast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            theme_path = os.path.join(tmp, "theme.json")
            broadcasts: list[dict] = []

            loop = asyncio.new_event_loop()
            server = PhanesDBCoreServer(http_port=0, ws_port=0, auto_scan_on_start=False)
            orig_broadcast = server.broadcast_sync

            def capture_broadcast(payload: dict) -> None:
                broadcasts.append(payload)
                orig_broadcast(payload)

            server.broadcast_sync = capture_broadcast  # type: ignore[method-assign]

            ready = threading.Event()

            def _run() -> None:
                asyncio.set_event_loop(loop)
                loop.run_until_complete(server.start())
                ready.set()
                loop.run_forever()

            t = threading.Thread(target=_run, daemon=True)
            t.start()
            self.assertTrue(ready.wait(timeout=10))

            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with mock.patch.object(theme_config, "THEME_CONFIG_PATH", theme_path):
                    # 1. GET /api/theme 默认值
                    with opener.open(f"{server.base_url}/api/theme", timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        data = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(data["preset"], "dark")

                    # 2. PUT /api/theme 保存并广播 theme_changed
                    put_payload = {
                        "version": 1,
                        "preset": "light",
                        "seed": {"accent": "#e11d48", "neutral": "#f5f2eb", "mode": "light"},
                        "overrides": {"--bg-card": "#ffffff", "--bad": "not-valid"},
                        "appBgOpacity": 1.0,
                    }
                    req = urllib.request.Request(
                        f"{server.base_url}/api/theme",
                        data=json.dumps(put_payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="PUT",
                    )
                    with opener.open(req, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        saved = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(saved["preset"], "light")
                        self.assertEqual(saved["seed"]["accent"], "#e11d48")
                        self.assertEqual(saved["overrides"], {"--bg-card": "#ffffff"})

                    # 3. POST /api/theme/reset 恢复默认并再次广播
                    reset_req = urllib.request.Request(
                        f"{server.base_url}/api/theme/reset",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with opener.open(reset_req, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        reset_res = json.loads(resp.read().decode("utf-8"))
                        self.assertTrue(reset_res["ok"])
                        self.assertEqual(reset_res["theme"]["preset"], "dark")

                    theme_events = [b for b in broadcasts if b.get("type") == "theme_changed"]
                    self.assertEqual(len(theme_events), 2)
                    self.assertGreater(theme_events[1]["version"], theme_events[0]["version"])
                    self.assertEqual(theme_events[0]["data"]["preset"], "light")
                    self.assertEqual(theme_events[1]["data"]["preset"], "dark")
            finally:
                fut = asyncio.run_coroutine_threadsafe(server.stop(), loop)
                fut.result(timeout=5)
                loop.call_soon_threadsafe(loop.stop)
                t.join(timeout=5)
                loop.close()


if __name__ == "__main__":
    unittest.main()
