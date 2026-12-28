"""阶段 4 宿主出厂默认色生成、漂移门禁、编译器联动与插件主题契约测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from tools import gen_host_theme_defaults as host_gen
from tools import host_compiler, lint_arch, lint_colors

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _seed_minimal_theme_workspace(root: Path) -> None:
    """构造最小临时仓库（含真实默认预设与 tokenRegistry.ts，用于故障注入测试）。"""
    preset_dst = root / host_gen.DEFAULT_PRESET_REL
    reg_dst = root / host_gen.TOKEN_REGISTRY_REL
    preset_dst.parent.mkdir(parents=True, exist_ok=True)
    reg_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(PROJECT_ROOT / host_gen.DEFAULT_PRESET_REL, preset_dst)
    shutil.copyfile(PROJECT_ROOT / host_gen.TOKEN_REGISTRY_REL, reg_dst)
    (root / "host").mkdir(parents=True, exist_ok=True)


class HostThemeDefaultsTests(unittest.TestCase):
    def test_repo_host_theme_defaults_matches_frontend_preset_exact_values(self) -> None:
        data = host_gen.compute_host_theme_defaults(PROJECT_ROOT)
        self.assertEqual(data.preset_id, "dark")
        self.assertTrue(data.is_dark_mode)
        # 与 ui/src/theme/__tests__/engine.test.ts 断言的新版纯深黑预合成 6 色逐字节一致
        self.assertEqual(data.window_bg, (9, 9, 11))
        self.assertEqual(data.tray_bg, (14, 14, 17))
        self.assertEqual(data.tray_border, (33, 33, 36))
        self.assertEqual(data.tray_hover, (26, 26, 29))
        self.assertEqual(data.tray_fg, (243, 243, 243))
        self.assertEqual(data.tray_danger, (239, 68, 68))

        up_to_date, target = host_gen.generate_host_theme_defaults(PROJECT_ROOT, check=True)
        self.assertTrue(up_to_date, f"{target} 与默认预设不同步")
        self.assertEqual(lint_colors.check_host_theme_defaults_drift(PROJECT_ROOT), [])

    def test_fault_missing_or_corrupt_preset_raises_without_writing_corrupt_cs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_minimal_theme_workspace(root)

            # 故障注入 1：默认预设缺失
            (root / host_gen.DEFAULT_PRESET_REL).unlink()
            with self.assertRaises(FileNotFoundError):
                host_gen.generate_host_theme_defaults(root, check=False)
            self.assertFalse((root / host_gen.HOST_THEME_DEFAULTS_REL).exists())

            # 故障注入 2：默认预设 JSON 损坏
            (root / host_gen.DEFAULT_PRESET_REL).write_text("{broken json", encoding="utf-8")
            with self.assertRaises(json.JSONDecodeError):
                host_gen.generate_host_theme_defaults(root, check=False)
            self.assertFalse((root / host_gen.HOST_THEME_DEFAULTS_REL).exists())

            # 故障注入 3：种子色非法
            (root / host_gen.DEFAULT_PRESET_REL).write_text(
                json.dumps({"id": "dark", "seed": {"accent": "not-a-hex", "neutral": "#0e0e11", "mode": "dark"}}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                host_gen.generate_host_theme_defaults(root, check=False)
            self.assertFalse((root / host_gen.HOST_THEME_DEFAULTS_REL).exists())

    def test_fault_host_defaults_drift_detected_and_atomic_regeneration_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_minimal_theme_workspace(root)

            # 1) 缺失 ThemeDefaults.cs → 门禁直接报错
            issues_missing = lint_colors.check_host_theme_defaults_drift(root)
            self.assertEqual(len(issues_missing), 1)
            self.assertEqual(issues_missing[0].rule, "host-theme-defaults-drift")

            # 2) 生成后门禁通过且无残留 .tmp 文件
            ok, target = host_gen.generate_host_theme_defaults(root, check=False)
            self.assertTrue(ok)
            self.assertTrue(target.is_file())
            self.assertFalse(target.with_suffix(".cs.tmp").exists())
            self.assertEqual(lint_colors.check_host_theme_defaults_drift(root), [])

            # 3) 手工篡改常量色 → 立即被门禁拦截
            tampered = target.read_text(encoding="utf-8").replace("9, 9, 11", "255, 0, 255")
            target.write_text(tampered, encoding="utf-8")
            ok_after_tamper, _ = host_gen.generate_host_theme_defaults(root, check=True)
            self.assertFalse(ok_after_tamper)
            issues_drift = lint_colors.check_host_theme_defaults_drift(root)
            self.assertEqual(len(issues_drift), 1)
            self.assertEqual(issues_drift[0].rule, "host-theme-defaults-drift")

            # 4) 重新生成恢复一致且幂等
            host_gen.generate_host_theme_defaults(root, check=False)
            self.assertEqual(lint_colors.check_host_theme_defaults_drift(root), [])

    def test_host_compiler_includes_theme_defaults_in_csc_sources_and_regenerates_if_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_minimal_theme_workspace(root)
            host_dir = root / "host"
            (host_dir / "PhanesDBHost.cs").write_text("namespace PhanesDB { class Entry {} }\n", encoding="utf-8")
            (host_dir / "phanesdb.ico").write_bytes(b"ico")
            (host_dir / "Microsoft.Web.WebView2.Core.dll").write_bytes(b"dll")

            captured_cmds: list[list[str]] = []

            def _fake_run_cmd(cmd: list[str], cwd: str, **kwargs) -> None:
                captured_cmds.append(list(cmd))
                (host_dir / "PhanesDBHost.exe").write_bytes(b"exe")

            with (
                mock.patch.object(host_compiler, "find_csc_executable", return_value="csc.exe"),
                mock.patch.object(host_compiler, "ensure_app_icon", return_value=str(host_dir / "phanesdb.ico")),
                mock.patch.object(host_compiler, "_run_cmd", side_effect=_fake_run_cmd),
            ):
                out = host_compiler.compile_host_executable(str(root), force=False)
                self.assertTrue(out.endswith("PhanesDBHost.exe"))
                self.assertTrue((host_dir / "ThemeDefaults.cs").is_file())
                self.assertEqual(len(captured_cmds), 1)
                cmd = captured_cmds[0]
                self.assertIn("/codepage:65001", cmd)
                self.assertIn(str(host_dir / "PhanesDBHost.cs"), cmd)
                self.assertIn(str(host_dir / "ThemeDefaults.cs"), cmd)

                # 二次调用且无文件更新 → 跳过重编
                host_compiler.compile_host_executable(str(root), force=False)
                self.assertEqual(len(captured_cmds), 1)

                # 若 ThemeDefaults.cs mtime 晚于 exe → 触发重编
                newer = os.path.getmtime(host_dir / "PhanesDBHost.exe") + 10.0
                os.utime(host_dir / "ThemeDefaults.cs", (newer, newer))
                host_compiler.compile_host_executable(str(root), force=False)
                self.assertEqual(len(captured_cmds), 2)

    def test_all_repo_plugins_and_host_pass_zero_baseline_color_lint(self) -> None:
        issues = lint_arch.check_hardcoded_colors(PROJECT_ROOT)
        self.assertEqual(issues, [], [i.format_line() for i in issues])

        plugins_dir = PROJECT_ROOT / "plugins"
        manifests = sorted(plugins_dir.glob("*/manifest.json"))
        self.assertGreaterEqual(len(manifests), 6)
        for mf in manifests:
            data = json.loads(mf.read_text(encoding="utf-8"))
            if "badge_tone" in data:
                self.assertIn(data["badge_tone"], lint_colors.ALLOWED_PLUGIN_BADGE_TONES, str(mf))


if __name__ == "__main__":
    unittest.main()
