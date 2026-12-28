"""tools/lint_arch.py 架构门禁与故障注入单测。"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tools import gen_code_map, lint_arch  # noqa: E402


def _make_valid_repo(root: Path) -> None:
    """构造一个完全通过 lint_arch 全部 4 项检查的最小合成仓库。"""
    rules_dir = root / ".agents" / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    (rules_dir / "AGENTS.md").write_text("# Agents Core Rules\n", encoding="utf-8")

    (root / "core").mkdir(parents=True, exist_ok=True)
    (root / "core" / "sample.py").write_text(
        '"""示例核心模块。"""\n\n\ndef resolve(source: str) -> str:\n    return source\n',
        encoding="utf-8",
    )

    (root / "ui" / "src").mkdir(parents=True, exist_ok=True)
    (root / "ui" / "src" / "sample.ts").write_text(
        "// @role: 示例前端模块\nexport const ok = (s: string) => s === 'hunter'\n",
        encoding="utf-8",
    )

    gen_code_map.sync_code_maps(root, check_only=False)


class TestLintArchRealRepo(unittest.TestCase):
    """验证真实仓库 0 报错通过架构门禁。"""

    def test_real_repo_passes_lint_with_zero_errors_and_warnings(self) -> None:
        root = Path(PROJECT_ROOT)
        passed, issues = lint_arch.run_lint(root, strict_roles=True)
        errors = [i for i in issues if i.severity == "error"]
        warnings = [i for i in issues if i.severity == "warning"]
        self.assertTrue(passed, f"Unexpected lint failures: {[i.format_line() for i in issues]}")
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_real_repo_cli_exit_zero(self) -> None:
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = lint_arch.main(["--root", PROJECT_ROOT])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIn("[lint_arch] OK:", buf.getvalue())

    def test_discover_site_ids_includes_plugins_and_excludes_hunter(self) -> None:
        sites = lint_arch.discover_site_ids(Path(PROJECT_ROOT))
        for expected in ("twitter", "pixiv", "douyin", "ehentai", "jmcomic"):
            self.assertIn(expected, sites)
        self.assertNotIn("hunter", sites)


class TestLintArchFaultInjection(unittest.TestCase):
    """故障注入测试：验证各类架构违规 100% 被拦截且无误报。"""

    def test_valid_synthetic_repo_passes_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_valid_repo(root)
            passed, issues = lint_arch.run_lint(root, strict_roles=True, baseline={})
            self.assertTrue(passed, [i.format_line() for i in issues])
            self.assertEqual(issues, [])

    def test_fault_python_site_branch_and_fallback_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_valid_repo(root)

            # 合法注释、docstring、以及一等内置子系统 hunter 不得误报
            (root / "core" / "clean.py").write_text(
                '"""讨论 twitter / pixiv 的纯注释模块。"""\n\n'
                "# source == 'douyin' in comment should be ignored\n"
                'def ok(source: str) -> bool:\n'
                '    return source == "hunter"\n',
                encoding="utf-8",
            )
            # 违规：显式站点分支与静默回退
            (root / "core" / "bad_branch.py").write_text(
                '"""违规分支示例。"""\n\n'
                'def handle(source: str) -> str:\n'
                '    if source == "twitter":\n'
                '        return "x"\n'
                '    if source in ("pixiv", "douyin"):\n'
                '        return "y"\n'
                '    return source or "ehentai"\n',
                encoding="utf-8",
            )
            (root / "core" / "bad_ternary.py").write_text(
                '"""违规三元回退示例。"""\n\n'
                'def fallback(source: str) -> str:\n'
                '    return source if source else "jmcomic"\n',
                encoding="utf-8",
            )

            issues = lint_arch.check_site_hardcoding(root, baseline={})
            error_paths = {i.path for i in issues if i.severity == "error" and i.rule == "site-hardcoding"}
            self.assertEqual(error_paths, {"core/bad_branch.py", "core/bad_ternary.py"})

    def test_fault_python_syntax_error_falls_back_to_regex_and_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_valid_repo(root)
            (root / "core" / "broken.py").write_text(
                '"""语法损坏但包含违规代码。"""\n'
                'from plugins.twitter import core_hooks\n'
                'def oops(source:\n'
                '    if source == "pixiv":\n'
                '        return source or "twitter"\n',
                encoding="utf-8",
            )
            issues = lint_arch.check_site_hardcoding(root, baseline={})
            rules = {i.rule for i in issues if i.severity == "error"}
            self.assertIn("core-import-plugins", rules)
            self.assertIn("site-hardcoding", rules)

    def test_fault_core_import_plugins_blocked_without_baseline_exemption(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_valid_repo(root)
            (root / "core" / "reverse_dep.py").write_text(
                '"""反向依赖插件模块。"""\n'
                "import plugins.douyin.core_hooks\n"
                "from plugins.pixiv import spider\n",
                encoding="utf-8",
            )
            # 即使 baseline 给了高配额，反向导入仍必须阻断
            issues = lint_arch.check_site_hardcoding(root, baseline={"core/reverse_dep.py": 99})
            imp_errors = [i for i in issues if i.rule == "core-import-plugins"]
            self.assertEqual(len(imp_errors), 2)

    def test_fault_ui_site_hardcoding_blocked_while_comments_styles_hunter_exempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_valid_repo(root)

            # 合法：注释、Vue <style>、hunter 目录与 hunter 判断
            (root / "ui" / "src" / "Safe.vue").write_text(
                "<!-- @role: 合规组件 -->\n"
                "<template>\n"
                "  <!-- source === 'twitter' 注释不误报 -->\n"
                "  <div v-if=\"source === 'hunter'\">ok</div>\n"
                "</template>\n"
                "<script setup lang=\"ts\">\n"
                "// const x = src === 'douyin'\n"
                "/* const y = src || 'pixiv' */\n"
                "const url = 'https://example.com//not-a-comment'\n"
                "</script>\n"
                "<style scoped>\n"
                ".site-pill.pixiv { color: blue; }\n"
                ".site-pill.douyin { color: red; }\n"
                "</style>\n",
                encoding="utf-8",
            )
            (root / "ui" / "src" / "components" / "hunter").mkdir(parents=True, exist_ok=True)
            (root / "ui" / "src" / "components" / "hunter" / "HunterPanel.vue").write_text(
                "<!-- @role: Hunter 子系统面板 -->\n"
                "<script setup lang=\"ts\">\n"
                "const ignored = source === 'pixiv'\n"
                "</script>\n",
                encoding="utf-8",
            )

            # 违规：TS 回退、数组 includes、Vue 模板分支
            (root / "ui" / "src" / "bad.ts").write_text(
                "// @role: 违规工具\n"
                "export const a = (s?: string) => s ?? 'twitter'\n"
                "export const b = (s: string) => ['ehentai', 'jmcomic'].includes(s)\n",
                encoding="utf-8",
            )
            (root / "ui" / "src" / "Bad.vue").write_text(
                "<!-- @role: 违规组件 -->\n"
                "<template>\n"
                "  <span v-if=\"item.source === 'douyin'\">dy</span>\n"
                "</template>\n",
                encoding="utf-8",
            )

            issues = lint_arch.check_site_hardcoding(root, baseline={})
            error_paths = {i.path for i in issues if i.severity == "error"}
            self.assertEqual(error_paths, {"ui/src/bad.ts", "ui/src/Bad.vue"})

    def test_fault_dynamic_new_plugin_id_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_valid_repo(root)
            plugin_dir = root / "plugins" / "bilibili"
            plugin_dir.mkdir(parents=True, exist_ok=True)
            (plugin_dir / "manifest.json").write_text(
                json.dumps({"id": "bilibili", "name": "Bilibili"}),
                encoding="utf-8",
            )
            (root / "core" / "bili_leak.py").write_text(
                '"""泄漏新站点分支。"""\n\n'
                'def check(src: str) -> bool:\n'
                '    return src == "bilibili"\n',
                encoding="utf-8",
            )
            issues = lint_arch.check_site_hardcoding(root, baseline={})
            self.assertTrue(
                any(i.rule == "site-hardcoding" and i.path == "core/bili_leak.py" for i in issues)
            )

    def test_baseline_ratchet_blocks_growth_and_reports_tightenable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_valid_repo(root)
            legacy_file = root / "core" / "legacy.py"

            # 1) 恰好命中 1 处（等于基线 1）→ 放行且无 info
            legacy_file.write_text(
                '"""历史遗留文件。"""\ndef f(s: str) -> bool:\n    return s == "pixiv"\n',
                encoding="utf-8",
            )
            issues_eq = lint_arch.check_site_hardcoding(root, baseline={"core/legacy.py": 1})
            self.assertEqual(issues_eq, [])

            # 2) 新增至 2 处（超过基线 1）→ 报错阻断
            legacy_file.write_text(
                '"""历史遗留文件。"""\ndef f(s: str) -> bool:\n    return s == "pixiv" or s == "twitter"\n',
                encoding="utf-8",
            )
            issues_over = lint_arch.check_site_hardcoding(root, baseline={"core/legacy.py": 1})
            self.assertTrue(any(i.severity == "error" and i.rule == "site-hardcoding" for i in issues_over))

            # 3) 清理为 0 处（小于基线 1）→ 提示可收紧基线（仅 info，不阻断）
            legacy_file.write_text('"""已清理。"""\ndef f(s: str) -> bool:\n    return bool(s)\n', encoding="utf-8")
            issues_under = lint_arch.check_site_hardcoding(root, baseline={"core/legacy.py": 1})
            self.assertEqual(len(issues_under), 1)
            self.assertEqual(issues_under[0].severity, "info")
            self.assertEqual(issues_under[0].rule, "baseline-tightenable")

    def test_fault_rules_dir_extra_file_missing_and_oversize_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_valid_repo(root)

            # 1) 注入多余规则文件
            extra = root / ".agents" / "rules" / "bloat.md"
            extra.write_text("# Should not be here\n", encoding="utf-8")
            issues = lint_arch.check_rules_dir(root)
            self.assertTrue(any(i.rule == "rules-dir-extra" and i.path == ".agents/rules/bloat.md" for i in issues))
            extra.unlink()

            # 2) 超体积 AGENTS.md (> 8 KB)
            agents = root / ".agents" / "rules" / "AGENTS.md"
            agents.write_text("x" * (lint_arch.RULES_MAX_BYTES + 1), encoding="utf-8")
            issues = lint_arch.check_rules_dir(root)
            self.assertTrue(any(i.rule == "rules-agents-size" for i in issues))

            # 3) 缺失 AGENTS.md
            agents.unlink()
            issues = lint_arch.check_rules_dir(root)
            self.assertTrue(any(i.rule == "rules-agents-missing" for i in issues))

    def test_fault_code_map_drift_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_valid_repo(root)
            # 新增源码文件但故意不刷新 docs/generated/file_index.md
            (root / "core" / "added.py").write_text('"""新增模块。"""\n', encoding="utf-8")
            passed, issues = lint_arch.run_lint(root, baseline={})
            self.assertFalse(passed)
            self.assertTrue(any(i.rule == "code-map-drift" for i in issues))

    def test_fault_missing_role_warns_by_default_and_blocks_in_strict_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_valid_repo(root)
            (root / "core" / "no_doc.py").write_text("x = 1\n", encoding="utf-8")
            (root / "ui" / "src" / "no_role.ts").write_text("export const v = 1\n", encoding="utf-8")
            gen_code_map.sync_code_maps(root, check_only=False)

            passed_default, issues_default = lint_arch.run_lint(root, strict_roles=False, baseline={})
            self.assertTrue(passed_default)
            missing_paths = {i.path for i in issues_default if i.rule == "missing-role"}
            self.assertEqual(missing_paths, {"core/no_doc.py", "ui/src/no_role.ts"})

            passed_strict, _ = lint_arch.run_lint(root, strict_roles=True, baseline={})
            self.assertFalse(passed_strict)


def _make_theme_registry_repo(root: Path) -> None:
    """在合成仓库中补充最小 tokens.css 与 tokenRegistry.ts 单一真相源。"""
    _make_valid_repo(root)
    (root / "ui" / "src" / "styles").mkdir(parents=True, exist_ok=True)
    (root / "ui" / "src" / "styles" / "tokens.css").write_text(
        ":root {\n"
        "  --seed-accent: #60cdff;\n"
        "  --seed-neutral: #1c1c1e;\n"
        "  --app-bg-opacity: 1;\n"
        "  --font-scale: 1;\n"
        "  --accent: var(--seed-accent);\n"
        "  --text-primary: #ffffff;\n"
        "  --status-purple: #a855f7;\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "ui" / "src" / "theme").mkdir(parents=True, exist_ok=True)
    (root / "ui" / "src" / "theme" / "tokenRegistry.ts").write_text(
        "// @role: 合成测试注册表\n"
        "export const TOKEN_REGISTRY = [\n"
        "  { name: '--accent', derive: 'var(--seed-accent)' },\n"
        "  { name: '--text-primary', derive: '#ffffff' },\n"
        "  { name: '--status-purple', derive: '#a855f7' },\n"
        "]\n",
        encoding="utf-8",
    )


class TestLintColorsFaultInjection(unittest.TestCase):
    """颜色硬编码与 var(--x) 注册表门禁故障注入测试。"""

    def test_fault_hardcoded_colors_blocked_across_ui_plugins_and_host(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_theme_registry_repo(root)

            (root / "ui" / "src" / "BadCard.vue").write_text(
                "<!-- @role: 违规组件 -->\n"
                "<template>\n"
                '  <div style="color: #ff00aa" :style="{ backgroundColor: \'red\' }">x</div>\n'
                "</template>\n"
                "<script setup lang=\"ts\">\n"
                "const badgeColor = 'white'\n"
                "const stroke = '#123456'\n"
                "</script>\n"
                "<style scoped>\n"
                ".a { color: rgba(10, 20, 30, 0.5); background: hsl(200, 50%, 50%); border-color: oklch(0.7 0.1 200); }\n"
                "</style>\n",
                encoding="utf-8",
            )
            (root / "ui" / "src" / "bad.css").write_text(".x { color: white; }\n", encoding="utf-8")
            (root / "ui" / "index.html").write_text(
                '<html><body style="background:#000000"></body></html>\n',
                encoding="utf-8",
            )
            plugin_dir = root / "plugins" / "demo"
            plugin_dir.mkdir(parents=True, exist_ok=True)
            (plugin_dir / "panel.css").write_text(".p { border: 1px solid #abcdef; }\n", encoding="utf-8")
            (plugin_dir / "manifest.json").write_text(
                json.dumps({"id": "demo", "badge_color": "#ff5500"}),
                encoding="utf-8",
            )
            (root / "host").mkdir(parents=True, exist_ok=True)
            (root / "host" / "NativeWin.cs").write_text(
                "// @role: 合成宿主\n"
                "using System.Drawing;\n"
                "class W {\n"
                "  Color a = Color.FromArgb(25, 25, 25);\n"
                "  Color b = Color.White;\n"
                "  uint acrylicTint = 0x01000000u;\n"
                "}\n",
                encoding="utf-8",
            )

            issues = lint_arch.check_hardcoded_colors(root)
            bad_paths = {i.path for i in issues if i.severity == "error" and i.rule == "hardcoded-color"}
            self.assertEqual(
                bad_paths,
                {
                    "ui/src/BadCard.vue",
                    "ui/src/bad.css",
                    "ui/index.html",
                    "plugins/demo/panel.css",
                    "plugins/demo/manifest.json",
                    "host/NativeWin.cs",
                },
            )

    def test_safe_keywords_whitelists_and_dynamic_serializers_not_flagged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_theme_registry_repo(root)

            # 定义处白名单（presets、host/ThemeDefaults.cs）与测试文件允许字面量色
            presets_dir = root / "ui" / "src" / "theme" / "presets"
            presets_dir.mkdir(parents=True, exist_ok=True)
            (presets_dir / "custom.ts").write_text("// @role: 预设\nexport const ACCENT = '#60cdff'\n", encoding="utf-8")
            tests_dir = root / "ui" / "src" / "theme" / "__tests__"
            tests_dir.mkdir(parents=True, exist_ok=True)
            (tests_dir / "sample.test.ts").write_text("export const c = '#ff00ff'\n", encoding="utf-8")

            (root / "host").mkdir(parents=True, exist_ok=True)
            (root / "host" / "ThemeDefaults.cs").write_text(
                "// @role: 出厂默认色\nclass D { Color bg = Color.FromArgb(25, 25, 25); }\n",
                encoding="utf-8",
            )
            (root / "host" / "Parser.cs").write_text(
                "// @role: 动态解析器\nclass P { Color From(int r, int g, int b) { return Color.FromArgb(255, r, g, b); } }\n",
                encoding="utf-8",
            )

            # 合法 CSS 关键字、已注册 token（含 purple 后缀）、动态模板序列化器
            (root / "ui" / "src" / "Clean.vue").write_text(
                "<!-- @role: 合规组件 -->\n"
                "<template>\n"
                "  <svg><path fill=\"currentColor\" stroke=\"none\" /></svg>\n"
                "</template>\n"
                "<script setup lang=\"ts\">\n"
                "const fmt = (r: number, g: number, b: number, a: number) => `rgba(${r}, ${g}, ${b}, ${a})`\n"
                "</script>\n"
                "<style scoped>\n"
                ".ok {\n"
                "  color: inherit;\n"
                "  background: transparent;\n"
                "  border-color: color-mix(in srgb, var(--status-purple) 20%, transparent);\n"
                "}\n"
                "</style>\n",
                encoding="utf-8",
            )

            issues = lint_arch.check_hardcoded_colors(root)
            self.assertEqual(issues, [], [i.format_line() for i in issues])

    def test_zero_baseline_blocks_any_hardcoded_color_and_invalid_plugin_badge_tone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_theme_registry_repo(root)
            (root / "host").mkdir(parents=True, exist_ok=True)
            target = root / "host" / "Legacy.cs"

            # 1) 零基线模式：哪怕仅有 1 处硬编码色也立即报错阻断（不再存在 COLOR_BASELINE 豁免）
            self.assertFalse(hasattr(lint_arch, "COLOR_BASELINE"))
            target.write_text("// @role: 旧宿主\nclass L { Color a = Color.FromArgb(1, 2, 3); }\n", encoding="utf-8")
            issues_hit = lint_arch.check_hardcoded_colors(root)
            self.assertTrue(any(i.severity == "error" and i.rule == "hardcoded-color" for i in issues_hit))

            # 2) 清理后归零通过
            target.write_text("// @role: 已迁\nclass L {}\n", encoding="utf-8")
            self.assertEqual(lint_arch.check_hardcoded_colors(root), [])

            # 3) 插件 manifest.json 使用非法 badge_tone 或插件 UI 引用未注册 var(--x) 均报错阻断
            plugin_dir = root / "plugins" / "demo"
            plugin_dir.mkdir(parents=True, exist_ok=True)
            (plugin_dir / "manifest.json").write_text(
                json.dumps({"id": "demo", "badge_tone": "neon-pink"}),
                encoding="utf-8",
            )
            (plugin_dir / "widget.css").write_text(".w { color: var(--plugin-private-color); }\n", encoding="utf-8")
            issues_plugin = lint_arch.check_hardcoded_colors(root)
            rules = {(i.path, i.rule) for i in issues_plugin if i.severity == "error"}
            self.assertIn(("plugins/demo/manifest.json", "invalid-plugin-badge-tone"), rules)
            self.assertIn(("plugins/demo/widget.css", "unknown-css-var"), rules)

    def test_fault_unknown_css_var_blocked_while_registered_and_local_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_theme_registry_repo(root)

            # 合法：已注册 token + 系统变量 + 本文件局部定义动态变量
            (root / "ui" / "src" / "GoodVars.vue").write_text(
                "<!-- @role: 合法变量 -->\n"
                "<template>\n"
                "  <div :style=\"{ '--prog': '50%' }\">ok</div>\n"
                "</template>\n"
                "<style scoped>\n"
                ".a {\n"
                "  color: var(--text-primary);\n"
                "  opacity: var(--app-bg-opacity);\n"
                "  font-size: calc(14px * var(--font-scale));\n"
                "  width: var(--prog);\n"
                "}\n"
                "</style>\n",
                encoding="utf-8",
            )
            # 违规：拼写错误与废弃 --*-rgb 变量
            (root / "ui" / "src" / "TypoVars.vue").write_text(
                "<!-- @role: 拼写错误变量 -->\n"
                "<style scoped>\n"
                ".bad { color: var(--text-primry); background: var(--glass-bg-rgb); }\n"
                "</style>\n",
                encoding="utf-8",
            )

            issues = lint_arch.check_css_var_references(root)
            unknown_paths = [i.path for i in issues if i.rule == "unknown-css-var"]
            self.assertEqual(unknown_paths, ["ui/src/TypoVars.vue"])
            self.assertIn("--text-primry", issues[0].message)
            self.assertIn("--glass-bg-rgb", issues[0].message)

    def test_fault_tokens_css_and_registry_mismatch_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_theme_registry_repo(root)

            # tokens.css 多写一个未登记 token，registry 多登记一个未写入 css 的 token
            (root / "ui" / "src" / "styles" / "tokens.css").write_text(
                ":root {\n"
                "  --seed-accent: #60cdff;\n"
                "  --accent: var(--seed-accent);\n"
                "  --orphan-css-token: #112233;\n"
                "}\n",
                encoding="utf-8",
            )
            issues = lint_arch.check_css_var_references(root)
            mismatch = [i for i in issues if i.rule == "token-registry-mismatch"]
            self.assertEqual(len(mismatch), 2)
            joined = "\n".join(i.message for i in mismatch)
            self.assertIn("--orphan-css-token", joined)
            self.assertIn("--text-primary", joined)

    def test_fault_plugin_static_json_colors_blocked_and_runtime_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_theme_registry_repo(root)

            plugin_dir = root / "plugins" / "demo"
            (plugin_dir / "data").mkdir(parents=True, exist_ok=True)
            (plugin_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "id": "demo",
                        "badge_tone": "accent",
                        "schema_file": "custom_schema.json",
                        "default_config_file": "defaults/custom.json",
                    }
                ),
                encoding="utf-8",
            )
            (plugin_dir / "config_schema.json").write_text(
                json.dumps({"accent": "#ff00aa", "overlay": "rgba(1,2,3,0.5)"}),
                encoding="utf-8",
            )
            (plugin_dir / "default_config.json").write_text(
                json.dumps({"theme_tint": "#112233"}),
                encoding="utf-8",
            )
            (plugin_dir / "custom_schema.json").write_text(
                json.dumps({"badge": "#445566"}),
                encoding="utf-8",
            )
            (plugin_dir / "defaults").mkdir(parents=True, exist_ok=True)
            (plugin_dir / "defaults" / "custom.json").write_text(
                json.dumps({"border": "#778899"}),
                encoding="utf-8",
            )
            # 运行态配置与 data 缓存严禁误报
            (plugin_dir / "config.json").write_text(
                json.dumps({"user_color": "#deadbe"}),
                encoding="utf-8",
            )
            (plugin_dir / "data" / "cache.json").write_text(
                json.dumps({"cached_color": "#beef00"}),
                encoding="utf-8",
            )
            # 越界路径与指向 config.json/data/ 的自定义声明不得被扫描
            outside = root / "plugins" / "outside.json"
            outside.write_text(json.dumps({"leak": "#abcdef"}), encoding="utf-8")

            issues = lint_arch.check_hardcoded_colors(root)
            bad_paths = {i.path for i in issues if i.severity == "error" and i.rule == "hardcoded-color"}
            self.assertEqual(
                bad_paths,
                {
                    "plugins/demo/config_schema.json",
                    "plugins/demo/default_config.json",
                    "plugins/demo/custom_schema.json",
                    "plugins/demo/defaults/custom.json",
                },
            )

            # 校验 manifest 越界 / 指向 runtime config / 指向 data 目录时仍不扫
            (plugin_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "id": "demo",
                        "badge_tone": "accent",
                        "schema_file": "../outside.json",
                        "default_config_file": "config.json",
                    }
                ),
                encoding="utf-8",
            )
            for rel_clean in (
                "config_schema.json",
                "default_config.json",
                "custom_schema.json",
                "defaults/custom.json",
            ):
                (plugin_dir / rel_clean).write_text(json.dumps({"ok": True}), encoding="utf-8")
            self.assertEqual(lint_arch.check_hardcoded_colors(root), [])

            # 指向 data/ 同样不得被扫描
            (plugin_dir / "manifest.json").write_text(
                json.dumps({"id": "demo", "schema_file": "data/cache.json"}),
                encoding="utf-8",
            )
            self.assertEqual(lint_arch.check_hardcoded_colors(root), [])


if __name__ == "__main__":
    unittest.main()
