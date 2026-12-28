"""离线测试：tools/gen_code_map.py 架构索引生成与漂移校验（含故障注入与边界场景）。"""

from __future__ import annotations

import os
from pathlib import Path
import re
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tools import gen_code_map  # noqa: E402


class TestGenCodeMapRealRepo(unittest.TestCase):
    """验证真实仓库生成结果与 --check 同步状态。"""

    def test_plugin_matrix_covers_all_plugins_and_reexported_hooks(self) -> None:
        md = gen_code_map.generate_plugin_matrix(Path(PROJECT_ROOT))
        for pid in ("douyin", "ehentai", "hunter", "jmcomic", "pixiv", "twitter"):
            self.assertIn(f"| `{pid}` |", md)

        douyin_line = next(line for line in md.splitlines() if line.startswith("| `douyin` |"))
        for hook in ("unfavorite_work", "move_favorite_work", "list_favorite_folders", "sync_collects"):
            self.assertIn(f"`{hook}`", douyin_line)
        # 全大写常量不应被误列为 Hook 函数
        self.assertNotIn("DEFAULT_DOUYIN_PENDING_MOVE_PATH", douyin_line)
        self.assertNotIn("DEFAULT_DOUYIN_PENDING_QUEUE_PATH", douyin_line)

    def test_routes_index_covers_all_five_dispatch_patterns(self) -> None:
        md = gen_code_map.generate_routes_index(Path(PROJECT_ROOT))
        expected_snippets = [
            # 1) 字面量 + 单/多 method
            "| `GET` | `/api/bootstrap` |",
            "| `GET/HEAD` | `/api/app-icon` |",
            # 2) 字面量 + 内嵌 method 分支
            "| `GET` | `/api/settings` |",
            "| `POST` | `/api/settings` |",
            # 3) 守卫 method != "POST" + ctx.path
            "| `POST` | `/api/internal/ratelimit/acquire` |",
            "| `POST` | `/api/internal/ratelimit/backoff` |",
            # 4) 顶层正则 + 多 method
            r"| `GET/HEAD` | `/api/thumb/(\d+)(?:/(\d+))?` |",
            # 5) 正则 + 内嵌多 method / action 子路由分发
            r"| `GET` | `/api/works/(\d+)` |",
            r"| `DELETE` | `/api/works/(\d+)` |",
            r"| `PATCH` | `/api/plugins/hunter/sessions/([^/]+)` |",
            r"| `GET` | `/api/plugins/hunter/sessions/([^/]+)/messages` |",
            r"| `POST` | `/api/plugins/hunter/sessions/([^/]+)/stop` |",
        ]
        for snippet in expected_snippets:
            self.assertIn(snippet, md)

    def test_ui_wiring_handles_arrow_fn_and_paired_slots(self) -> None:
        md = gen_code_map.generate_ui_wiring(Path(PROJECT_ROOT))
        m_header = re.search(r"Tracked components: \*\*5\*\* \| Mounts: \*\*(\d+)\*\*", md)
        self.assertIsNotNone(m_header, f"unexpected ui_wiring header:\n{md[:240]}")
        mount_count = int(m_header.group(1))
        table_rows = [line for line in md.splitlines() if line.startswith("| `")]
        self.assertGreaterEqual(mount_count, 11)
        self.assertEqual(mount_count, len(table_rows))

        # WorkFolderHeader 包含 `@select-creator="(cid, src) => ..."`，不得在 `=>` 处截断后续事件
        wfh_line = next(line for line in md.splitlines() if line.startswith("| `WorkFolderHeader` |"))
        self.assertIn("`@select-creator`", wfh_line)
        self.assertIn("`@search-tag`", wfh_line)
        self.assertIn("`@update:target-row-height`", wfh_line)

        # TrashView 的 JustifiedGrid 含双标签且带具名插槽的挂载行
        trash_lines = [line for line in md.splitlines() if "ui/src/components/TrashView.vue:" in line]
        self.assertTrue(trash_lines)
        self.assertTrue(
            any(
                "`paired`" in line and "`#cell-top-left`" in line and "`disable-context-menu`" in line
                for line in trash_lines
            ),
            f"paired TrashView JustifiedGrid row not found in: {trash_lines}",
        )

    def test_file_index_covers_real_repo_without_missing_roles_or_runtime_dirs(self) -> None:
        md = gen_code_map.generate_file_index(Path(PROJECT_ROOT))
        self.assertIn("Missing role: **0**", md)

        for expected_file in (
            "| `app_host.py` |",
            "| `core/db/hub.py` |",
            "| `ui/src/App.vue` |",
            "| `host/PhanesDBHost.cs` |",
            "| `plugins/douyin/core_hooks.py` |",
            "| `tools/code_map_indexers.py` |",
            "| `tests/test_gen_code_map.py` |",
        ):
            self.assertIn(expected_file, md)

        # 运行期与构建产物目录不得进入源码索引（仅检查 File 列，避免误伤职责摘要中的路径示例）
        indexed_paths = [
            line.split("`", 2)[1]
            for line in md.splitlines()
            if line.startswith("| `")
        ]
        for forbidden in ("webview2_data/", "ui/dist/", "__pycache__/", "plugins/douyin/data/"):
            hits = [p for p in indexed_paths if forbidden in p]
            self.assertEqual(hits, [], f"forbidden runtime path indexed: {hits}")

        # 冗余尾缀路径 (app_host.py) 已被清洗
        app_host_line = next(line for line in md.splitlines() if line.startswith("| `app_host.py` |"))
        self.assertNotIn("(app_host.py)", app_host_line)

    def test_contracts_toc_covers_all_contracts_with_valid_line_ranges(self) -> None:
        root = Path(PROJECT_ROOT)
        md = gen_code_map.generate_contracts_toc(root)
        self.assertIn("Contracts: **5**", md)

        row_re = re.compile(r"^\| `(docs/contracts/[^:`]+):L(\d+)-L(\d+)` \| `(##+)` \| (.+) \|$")
        matched_files: set[str] = set()
        for line in md.splitlines():
            m = row_re.match(line)
            if not m:
                continue
            rel, start_s, end_s, hashes, _title = m.groups()
            matched_files.add(rel)
            start, end = int(start_s), int(end_s)
            src_lines = (root / rel).read_text(encoding="utf-8").splitlines()
            self.assertGreaterEqual(start, 1)
            self.assertLessEqual(start, end)
            self.assertLessEqual(end, len(src_lines))
            self.assertTrue(
                src_lines[start - 1].startswith(f"{hashes} "),
                f"{rel}:L{start} should start with {hashes!r}, got {src_lines[start - 1]!r}",
            )

        self.assertEqual(
            matched_files,
            {
                "docs/contracts/README.md",
                "docs/contracts/frontend-backend-api.md",
                "docs/contracts/host-multiwindow-ipc.md",
                "docs/contracts/plugin-protocol.md",
                "docs/contracts/storage-config-media.md",
            },
        )

    def test_cli_check_passes_on_real_repo(self) -> None:
        rc = gen_code_map.main(["--root", PROJECT_ROOT, "--check"])
        self.assertEqual(rc, 0)


class TestGenCodeMapFaultInjection(unittest.TestCase):
    """故障注入与边界场景测试（临时合成仓库）。"""

    def test_malformed_manifest_and_syntax_error_files_degrade_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1) 畸形 manifest.json
            bad_manifest_dir = root / "plugins" / "broken_json"
            bad_manifest_dir.mkdir(parents=True)
            (bad_manifest_dir / "manifest.json").write_text("{not valid json", encoding="utf-8")

            # 2) 合法 manifest + 语法错误的 core_hooks.py
            bad_hook_dir = root / "plugins" / "broken_hook"
            bad_hook_dir.mkdir(parents=True)
            (bad_hook_dir / "manifest.json").write_text(
                '{"scan_mode": "flat", "supports_online_unfavorite": true}',
                encoding="utf-8",
            )
            (bad_hook_dir / "core_hooks.py").write_text("def broken(:\n    pass\n", encoding="utf-8")

            # 3) 语法错误的路由文件 + 正常路由文件
            routes_dir = root / "core" / "routes"
            routes_dir.mkdir(parents=True)
            (routes_dir / "bad.py").write_text("async def x(:\n", encoding="utf-8")
            (routes_dir / "good.py").write_text(
                "async def handle_good(ctx):\n"
                "    if ctx.path == '/api/ping' and ctx.method == 'GET':\n"
                "        return True\n",
                encoding="utf-8",
            )

            plugin_md = gen_code_map.generate_plugin_matrix(root)
            self.assertIn("| `broken_json` | `INVALID_JSON` |", plugin_md)
            self.assertIn("`SYNTAX_ERROR(L1)`", plugin_md)

            routes_md = gen_code_map.generate_routes_index(root)
            self.assertIn("| `GET` | `/api/ping` | `core/routes/good.py:L2` | `handle_good` |", routes_md)
            self.assertIn("core/routes/bad.py: SYNTAX_ERROR(L1)", routes_md)

    def test_vue_parser_edge_cases_comments_kebab_quotes_and_directives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vue_file = root / "ui" / "src" / "components" / "EdgeView.vue"
            vue_file.parent.mkdir(parents=True)
            vue_file.write_text(
                "<template>\n"
                "  <div>\n"
                "    <!--\n"
                "      <JustifiedGrid :fake-prop=\"1\" @fake-event=\"noop\" />\n"
                "    -->\n"
                "    <work-context-menu\n"
                "      v-if=\"open\"\n"
                "      v-model:visible=\"open\"\n"
                "      v-bind=\"extraProps\"\n"
                "      :label=\"a > b ? 'x > y' : 'z'\"\n"
                "      v-on:close=\"() => handleClose()\"\n"
                "      @pick=\"(v) => v > 0 && emit('pick', v)\"\n"
                "      compact\n"
                "    />\n"
                "  </div>\n"
                "</template>\n",
                encoding="utf-8",
            )

            ui_md = gen_code_map.generate_ui_wiring(
                root, target_components=("JustifiedGrid", "WorkContextMenu")
            )
            # 注释中的假组件必须被忽略
            self.assertIn("| `JustifiedGrid` | *(unmounted)* |", ui_md)
            self.assertNotIn("fake-prop", ui_md)

            # kebab-case 归一化 + 行号精确（L6）+ 引号内 `>`/`=>` 不截断
            wcm_line = next(line for line in ui_md.splitlines() if line.startswith("| `WorkContextMenu` |"))
            self.assertIn("`ui/src/components/EdgeView.vue:L6`", wcm_line)
            self.assertIn("`v-if`", wcm_line)
            for prop in ("v-model:visible", "v-bind", "label", "compact"):
                self.assertIn(f"`{prop}`", wcm_line)
            for evt in ("@close", "@pick"):
                self.assertIn(f"`{evt}`", wcm_line)

    def test_check_mode_detects_missing_and_drift_and_sync_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) 初始缺失文件 -> --check 返回 1
            self.assertEqual(gen_code_map.main(["--root", str(root), "--check"]), 1)

            # 2) 生成 -> 返回 0 且 --check 返回 0
            self.assertEqual(gen_code_map.main(["--root", str(root)]), 0)
            self.assertEqual(gen_code_map.main(["--root", str(root), "--check"]), 0)

            # 3) 幂等性：无变化时 sync_code_maps 返回空变更列表
            ok, changed = gen_code_map.sync_code_maps(root, check_only=False)
            self.assertTrue(ok)
            self.assertEqual(changed, [])

            # 4) 手动篡改产生漂移 -> --check 返回 1 -> 重新生成恢复 0
            for drifted_name in ("routes_index.md", "file_index.md", "contracts_toc.md"):
                target = root / "docs" / "generated" / drifted_name
                target.write_text("# drifted\n", encoding="utf-8")
                self.assertEqual(gen_code_map.main(["--root", str(root), "--check"]), 1)
                self.assertEqual(gen_code_map.main(["--root", str(root)]), 0)
                self.assertEqual(gen_code_map.main(["--root", str(root), "--check"]), 0)

    def test_file_index_role_priority_thresholds_exemptions_and_fault_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir(parents=True)
            (root / "tools" / "file_roles_legacy.json").write_text(
                '{"core/doc_win.py": "旧描述", "ui/src/legacy_only.ts": "兜底角色摘要"}',
                encoding="utf-8",
            )

            # 1) Python docstring 优先于 legacy，且清洗尾部路径后缀
            (root / "core").mkdir(parents=True)
            (root / "core" / "doc_win.py").write_text(
                '"""核心调度模块 (core/doc_win.py)。"""\n' + "x = 1\n" * 510,
                encoding="utf-8",
            )
            # 2) 语法错误 Python 文件优雅降级并命中 # @role
            (root / "core" / "broken_syntax.py").write_text(
                "# @role: 故障降级注释\ndef broken(:\n",
                encoding="utf-8",
            )
            # 3) TS @role + 超 700 行红标；legacy 回退；无角色文件
            (root / "ui" / "src").mkdir(parents=True)
            (root / "ui" / "src" / "huge.ts").write_text(
                "// @role: 超大前端逻辑模块\n" + "export const a = 1;\n" * 710,
                encoding="utf-8",
            )
            (root / "ui" / "src" / "legacy_only.ts").write_text("export const b = 2;\n", encoding="utf-8")
            (root / "ui" / "src" / "no_role.ts").write_text("export const c = 3;\n", encoding="utf-8")
            # 4) Vue <script> 超 300 行黄标 + <!-- @role -->
            (root / "ui" / "src" / "HeavyScript.vue").write_text(
                "<!-- @role: 重脚本组件 -->\n<template><div /></template>\n<script setup lang=\"ts\">\n"
                + "const n = 1;\n" * 305
                + "</script>\n",
                encoding="utf-8",
            )
            # 5) 豁免项：tests/ 与 host/*.cs 不标黄红
            (root / "tests").mkdir(parents=True)
            (root / "tests" / "test_huge.py").write_text(
                '"""超大测试文件。"""\n' + "pass\n" * 800,
                encoding="utf-8",
            )
            (root / "host").mkdir(parents=True)
            (root / "host" / "PhanesDBHost.cs").write_text(
                "// @role: 桌面宿主\n" + "// line\n" * 900,
                encoding="utf-8",
            )
            # 6) 运行期忽略目录必须被排除
            (root / "host" / "webview2_data").mkdir(parents=True)
            (root / "host" / "webview2_data" / "leak.js").write_text("alert(1);\n", encoding="utf-8")

            md = gen_code_map.generate_file_index(root)
            self.assertIn("Missing role: **1**", md)
            self.assertIn("| `core/doc_win.py` | 511 🟡 | 核心调度模块 |", md)
            self.assertIn("| `core/broken_syntax.py` | 2 | 故障降级注释 |", md)
            self.assertIn("| `ui/src/huge.ts` | 711 🔴 | 超大前端逻辑模块 |", md)
            self.assertIn("| `ui/src/legacy_only.ts` | 1 | 兜底角色摘要 |", md)
            self.assertIn("| `ui/src/no_role.ts` | 1 | - |", md)
            self.assertIn("| `ui/src/HeavyScript.vue` | 309 (s:305) 🟡 | 重脚本组件 |", md)
            self.assertIn("| `tests/test_huge.py` | 801 | 超大测试文件 |", md)
            self.assertIn("| `host/PhanesDBHost.cs` | 901 | 桌面宿主 |", md)
            self.assertNotIn("webview2_data", md)

            # 7) 畸形 file_roles_legacy.json 优雅降级不崩溃
            (root / "tools" / "file_roles_legacy.json").write_text("{broken json", encoding="utf-8")
            md_degraded = gen_code_map.generate_file_index(root)
            self.assertIn("| `ui/src/legacy_only.ts` | 1 | - |", md_degraded)

    def test_file_index_long_role_and_newline_stripping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "core").mkdir(parents=True)
            (root / "ui" / "src").mkdir(parents=True)

            # 1) 60 字单行摘要（>30 且 ≤120）应完整保留无截断
            role_60 = "负责异步下载队列调度与重试退避控制并向前端推送实时进度状态以确保大库并发场景下稳定不阻塞"
            self.assertGreater(len(role_60), 30)
            self.assertLessEqual(len(role_60), 120)
            (root / "core" / "long_ok.py").write_text(
                f'"""{role_60}。"""\npass\n',
                encoding="utf-8",
            )

            # 2) 超 120 字摘要应干净截断为省略号
            role_over = "超长模块说明" * 25
            (root / "core" / "too_long.py").write_text(
                f'"""{role_over}。"""\npass\n',
                encoding="utf-8",
            )

            # 3) 多行折行首段 + 空行后续段落（含 \r\n 与 \u2028）：仅合并首段且去除全部换行符
            (root / "core" / "wrapped.py").write_text(
                '"""第一行中文职责说明\r\n第二行补充说明\u2028末尾关键字\n\n用法：\n- 不应出现的正文\n"""\npass\n',
                encoding="utf-8",
                newline="",
            )

            # 4) Vue 多行 <!-- @role: ... --> 注释也应提取并压成单行
            (root / "ui" / "src" / "MultiRole.vue").write_text(
                "<!-- @role: 沉浸式画廊卡片\n与批量选择操作栏组件 -->\n<template><div /></template>\n",
                encoding="utf-8",
            )

            md = gen_code_map.generate_file_index(root)
            rows = [line for line in md.splitlines() if line.startswith("| `")]
            self.assertEqual(len(rows), 4)
            self.assertIn(f"| `core/long_ok.py` | 2 | {role_60} |", md)

            too_long_row = next(r for r in rows if r.startswith("| `core/too_long.py` |"))
            self.assertTrue(too_long_row.endswith("… |"))

            wrapped_row = next(r for r in rows if r.startswith("| `core/wrapped.py` |"))
            self.assertIn("第一行中文职责说明第二行补充说明", wrapped_row)
            self.assertIn("末尾关键字", wrapped_row)
            self.assertNotIn("不应出现的正文", wrapped_row)
            for ch in ("\r", "\n", "\u2028", "\u2029"):
                self.assertNotIn(ch, wrapped_row)

            vue_row = next(r for r in rows if r.startswith("| `ui/src/MultiRole.vue` |"))
            self.assertIn("沉浸式画廊卡片与批量选择操作栏组件", vue_row)

    def test_contracts_toc_ignores_fenced_headings_and_handles_missing_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 缺失 docs/contracts/ 目录时优雅降级
            empty_md = gen_code_map.generate_contracts_toc(root)
            self.assertIn("Contracts: **0** | Sections: **0**", empty_md)

            contracts_dir = root / "docs" / "contracts"
            contracts_dir.mkdir(parents=True)
            (contracts_dir / "sample.md").write_text(
                "# Sample\n"
                "\n"
                "## 一、真实章节 | 含竖线\n"
                "正文\n"
                "```markdown\n"
                "## 假章节（代码块内）\n"
                "### 假子节\n"
                "```\n"
                "### 1. 子节 A\n"
                "内容 A\n"
                "\n"
                "~~~\n"
                "## 波浪围栏假章节\n"
                "~~~\n"
                "## 二、末尾章节\n"
                "结尾\n",
                encoding="utf-8",
            )

            toc = gen_code_map.generate_contracts_toc(root)
            self.assertIn("Contracts: **1** | Sections: **3**", toc)
            self.assertIn(r"| `docs/contracts/sample.md:L3-L14` | `##` | 一、真实章节 \| 含竖线 |", toc)
            self.assertIn("| `docs/contracts/sample.md:L9-L14` | `###` | 1. 子节 A |", toc)
            self.assertIn("| `docs/contracts/sample.md:L15-L16` | `##` | 二、末尾章节 |", toc)
            self.assertNotIn("假章节", toc)
            self.assertNotIn("波浪围栏", toc)


if __name__ == "__main__":
    unittest.main()
