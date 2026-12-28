"""离线测试：tools/ctx.py 瘦身检索与运行时探针 CLI（含真实仓库与故障注入/边界场景）。"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tools import ctx  # noqa: E402


class TestCtxRealRepo(unittest.TestCase):
    """验证 tools/ctx.py 在真实仓库下的检索准确度与输出稳定性。"""

    def setUp(self) -> None:
        self.root = Path(PROJECT_ROOT)

    def test_ui_text_finds_exact_chinese_copy_without_dist(self) -> None:
        out, code = ctx.format_ui_text_output(self.root, "取消收藏", limit=40)
        self.assertEqual(code, 0)
        self.assertIn("ui/src/components/grid/WorkContextMenu.vue:", out)
        self.assertIn("[ui-text] query='取消收藏'", out)
        # 绝不扫入 ui/dist 或 data 目录
        self.assertNotIn("ui/dist/", out)
        self.assertNotIn("data/", out)

    def test_symbol_lists_definition_before_references(self) -> None:
        out, code = ctx.format_symbol_output(
            self.root,
            "resolve_creator_folder_capabilities",
            scope="core",
            limit=40,
        )
        self.assertEqual(code, 0)
        lines = out.splitlines()
        def_idx = next(i for i, l in enumerate(lines) if l.startswith("[DEFINITIONS]"))
        ref_idx = next(i for i, l in enumerate(lines) if l.startswith("[REFERENCES]"))
        self.assertLess(def_idx, ref_idx)
        self.assertIn("core/routes/work_actions.py:", lines[def_idx + 1])

    def test_component_extracts_work_context_menu_and_arrow_fn_events(self) -> None:
        out_wcm, code_wcm = ctx.format_component_output(self.root, "WorkContextMenu", limit=40)
        self.assertEqual(code_wcm, 0)
        self.assertIn("ui/src/components/JustifiedGrid.vue:", out_wcm)
        self.assertIn(":folder-hints=", out_wcm)
        self.assertIn(":hide-work-actions=", out_wcm)
        self.assertIn("@close=", out_wcm)

        # WorkFolderHeader 包含箭头函数 `@select-creator="(cid, src) => ..."`，不得截断后续事件
        out_wfh, code_wfh = ctx.format_component_output(self.root, "WorkFolderHeader", limit=80)
        self.assertEqual(code_wfh, 0)
        self.assertIn("@select-creator=", out_wfh)
        self.assertIn("@search-tag=", out_wfh)
        self.assertIn("@update:target-row-height=", out_wfh)

    def test_probe_role_real_plugins_and_json_mode(self) -> None:
        # ehentai favcat=0 属于收藏夹，且支持在线取消收藏与移动收藏夹
        out, code = ctx.format_probe_role_output(
            self.root,
            "ehentai",
            fields=["favcat=0"],
            as_json=True,
        )
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertEqual(data["source"], "ehentai")
        self.assertTrue(data["capabilities"]["is_likes_folder"])
        self.assertTrue(data["capabilities"]["supports_online_unfavorite"])
        self.assertTrue(data["capabilities"]["supports_move_favorite"])
        self.assertIn("resolve_folder_role", data["hooks"])

        # work 模式映射 WorkDetail 字段
        out_work, code_work = ctx.format_probe_role_output(
            self.root,
            "ehentai",
            fields=["creator_favcat=0"],
            work_mode=True,
            as_json=True,
        )
        self.assertEqual(code_work, 0)
        work_data = json.loads(out_work)
        self.assertTrue(work_data["capabilities"]["is_likes_folder"])
        self.assertEqual(work_data["mode"], "work")


class TestCtxFaultInjectionAndBoundaries(unittest.TestCase):
    """故障注入与边界场景：忽略目录、二进制跳过、截断上限、定义优先、注释/箭头函数与脱敏。"""

    def test_ignores_forbidden_dirs_and_binary_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 合法命中
            (root / "ui" / "src").mkdir(parents=True)
            (root / "ui" / "src" / "App.vue").write_text(
                "<template><button>唯一目标文案</button></template>\n",
                encoding="utf-8",
            )
            # 必须忽略的目录与二进制文件
            for rel in (
                "data/cache.json",
                "ui/dist/bundle.js",
                "ui/src/node_modules/pkg/index.js",
                "plugins/demo/data/state.json",
                "core/__pycache__/mod.py",
            ):
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("唯一目标文案 def TargetSym(): pass\n", encoding="utf-8")

            # 含 NUL 字节的伪装 .ts 二进制文件不得崩溃或命中
            (root / "ui" / "src" / "corrupt.ts").write_bytes(
                b"\x00\x01\x02" + "唯一目标文案".encode("utf-8")
            )

            shown, total = ctx.search_ui_text(root, "唯一目标文案", limit=40)
            self.assertEqual(total, 1)
            self.assertEqual(len(shown), 1)
            self.assertTrue(shown[0].startswith("ui/src/App.vue:1 |"))

            # symbol 检索也不得扫入 plugins/*/data/ 或 __pycache__/ 或 data/
            (root / "core").mkdir(parents=True, exist_ok=True)
            (root / "core" / "ok.py").write_text("def TargetSym():\n    return 1\n", encoding="utf-8")
            sym_res = ctx.search_symbol(root, "TargetSym", scope="all", limit=40)
            self.assertEqual(sym_res["def_total"], 1)
            self.assertEqual(sym_res["ref_total"], 0)

    def test_output_truncation_and_definition_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "core").mkdir(parents=True)
            # 构造 1 处定义 + 60 处引用，默认 limit=10 时定义必须排在首位不被引用淹没
            ref_lines = "\n".join(f"x_{i} = hot_helper({i})" for i in range(60))
            (root / "core" / "a_refs.py").write_text(ref_lines + "\n", encoding="utf-8")
            (root / "core" / "z_def.py").write_text(
                "# hot_helper comment should not be def\ndef hot_helper(n):\n    return n\n",
                encoding="utf-8",
            )

            out, code = ctx.format_symbol_output(root, "hot_helper", scope="core", limit=10)
            self.assertEqual(code, 0)
            self.assertIn("[DEFINITIONS] (1/1)", out)
            self.assertIn("core/z_def.py:2 | def hot_helper(n):", out)
            self.assertIn("[REFERENCES] (9/61)", out)
            self.assertIn("truncated=52", out)

    def test_component_ignores_html_comments_handles_kebab_and_slots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ui" / "src").mkdir(parents=True)
            (root / "ui" / "src" / "Demo.vue").write_text(
                """<template>
  <!--
  <FancyPanel :fake="1" @ghost="noop" />
  -->
  <fancy-panel
    v-if="ready"
    class="ignored-noise"
    :title="a > b ? 'hi' : 'lo'"
    @pick="(id, src) => onPick(id, src)"
    @close="onClose"
  >
    <template #toolbar><span>btn</span></template>
  </fancy-panel>
</template>
""",
                encoding="utf-8",
            )
            blocks = ctx.extract_component_blocks(root, "FancyPanel")
            self.assertEqual(len(blocks), 1)
            blk = blocks[0]
            self.assertEqual(blk["line"], 5)
            self.assertEqual(blk["slots"], ["toolbar"])
            attr_strs = [a for _, a in blk["attrs"]]
            self.assertTrue(any(s.startswith("v-if=") for s in attr_strs))
            self.assertTrue(any(s.startswith(":title=") for s in attr_strs))
            self.assertTrue(any(s.startswith("@pick=") for s in attr_strs))
            self.assertTrue(any(s.startswith("@close=") for s in attr_strs))
            # 默认过滤 class 降噪
            self.assertFalse(any(s.startswith("class=") for s in attr_strs))

    def test_error_handling_and_redaction(self) -> None:
        root = Path(PROJECT_ROOT)

        # 1) 非法正则返回退出码 2
        out_re, code_re = ctx.format_ui_text_output(root, "[unclosed", use_regex=True)
        self.assertEqual(code_re, 2)
        self.assertIn("ERROR", out_re)

        # 2) 非法 scope 返回退出码 2
        out_sc, code_sc = ctx.format_symbol_output(root, "foo", scope="nonexistent")
        self.assertEqual(code_sc, 2)
        self.assertIn("ERROR", out_sc)

        # 3) 未知插件明确报错并返回可用插件列表
        out_unk, code_unk = ctx.format_probe_role_output(root, "no_such_plugin")
        self.assertEqual(code_unk, 2)
        self.assertIn("available:", out_unk)

        # 4) 坏 JSON 明确提示改用 -f / @file.json
        out_bad, code_bad = ctx.format_probe_role_output(root, "twitter", "{handle:likes}")
        self.assertEqual(code_bad, 2)
        self.assertIn("-f key=value", out_bad)

        # 5) 支持 @payload.json 文件传入，并验证敏感键脱敏函数
        with tempfile.TemporaryDirectory() as tmp:
            payload_file = Path(tmp) / "creator.json"
            payload_file.write_text(json.dumps({"favcat": 0}), encoding="utf-8")
            out_file, code_file = ctx.format_probe_role_output(
                root,
                "ehentai",
                f"@{payload_file}",
                as_json=True,
            )
            self.assertEqual(code_file, 0)
            self.assertTrue(json.loads(out_file)["capabilities"]["is_likes_folder"])

        sanitized = ctx._sanitize_value(
            {"is_likes_folder": True, "cookie": "secret_val", "nested": {"api_key": "k123"}}
        )
        self.assertEqual(sanitized["cookie"], "***REDACTED***")
        self.assertEqual(sanitized["nested"]["api_key"], "***REDACTED***")
        self.assertTrue(sanitized["is_likes_folder"])


class TestCtxFileIndex(unittest.TestCase):
    """验证 tools/ctx.py file 子命令在真实仓库与故障/边界场景下的行为。"""

    def setUp(self) -> None:
        self.root = Path(PROJECT_ROOT)

    def test_real_repo_query_scope_red_and_cli(self) -> None:
        out, code = ctx.format_file_index_output(self.root, "回收站")
        self.assertEqual(code, 0)
        self.assertIn("ui/src/api/trashFolders.ts |", out)
        self.assertIn("[file]", out)

        out_re, code_re = ctx.format_file_index_output(
            self.root,
            "trash|回收站",
            scope="core,ui",
            use_regex=True,
        )
        self.assertEqual(code_re, 0)
        row_lines = [l for l in out_re.splitlines() if not l.startswith("[file]")]
        self.assertTrue(row_lines)
        for line in row_lines:
            self.assertTrue(line.startswith(("core/", "ui/")), f"unexpected scope line: {line}")

        out_red, code_red = ctx.format_file_index_output(self.root, red_only=True)
        self.assertEqual(code_red, 0)
        red_rows = [l for l in out_red.splitlines() if not l.startswith("[file]")]
        self.assertTrue(red_rows)
        self.assertTrue(any(l.startswith("tools/ctx.py |") for l in red_rows))
        for line in red_rows:
            self.assertIn("🔴", line.split(" | ", 2)[1])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ctx.main(["file", "--red", "--limit", "5"])
        self.assertEqual(rc, 0)
        self.assertIn("shown=5", buf.getvalue())

    def test_fault_injection_limits_and_escaped_pipe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) 缺失 file_index.md
            out_miss, code_miss = ctx.format_file_index_output(root, "foo")
            self.assertEqual(code_miss, 1)
            self.assertIn("gen_code_map.py", out_miss)

            # 2) 非法正则 / 非法 scope / 空过滤条件
            out_re, code_re = ctx.format_file_index_output(root, "[unclosed", use_regex=True)
            self.assertEqual(code_re, 2)
            self.assertIn("ERROR", out_re)

            out_sc, code_sc = ctx.format_file_index_output(root, "foo", scope="bogus")
            self.assertEqual(code_sc, 2)
            self.assertIn("ERROR", out_sc)

            out_empty, code_empty = ctx.format_file_index_output(root, "")
            self.assertEqual(code_empty, 2)
            self.assertIn("ERROR", out_empty)

            # 3) 写入合成索引验证转义竖线与截断计数
            idx_file = root / "docs" / "generated" / "file_index.md"
            idx_file.parent.mkdir(parents=True)
            idx_file.write_text(
                "\n".join(
                    [
                        "# Repository File & Line Index",
                        "| File | Lines | Role |",
                        "| :--- | :---: | :--- |",
                        r"| `core/alpha.py` | 100 | 左半段 \| 右半段关键字 |",
                        "| `core/beta.py` | 550 🟡 | 警告模块 |",
                        "| `core/gamma.py` | 800 🔴 | 巨石模块 |",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            out_pipe, code_pipe = ctx.format_file_index_output(root, "右半段关键字")
            self.assertEqual(code_pipe, 0)
            self.assertIn("core/alpha.py | 100 | 左半段 | 右半段关键字", out_pipe)

            out_lim, code_lim = ctx.format_file_index_output(root, "", scope="core", limit=2)
            self.assertEqual(code_lim, 0)
            self.assertIn("total=3 shown=2 (truncated=1)", out_lim)


class TestCtxOutline(unittest.TestCase):
    """验证 tools/ctx.py outline 子命令对 Python/Vue/TS/C#/Markdown 及故障边界的处理。"""

    def setUp(self) -> None:
        self.root = Path(PROJECT_ROOT)

    def test_real_repo_python_vue_ts_csharp_and_cli(self) -> None:
        # 1) Python
        out_py, code_py = ctx.format_outline_output(self.root, "tools/ctx.py") if hasattr(ctx, "format_outline_output") else __import__("tools.ctx_outline", fromlist=["format_outline_output"]).format_outline_output(self.root, "tools/ctx.py")
        self.assertEqual(code_py, 0)
        self.assertIn("def build_parser", out_py)
        self.assertIn("def main", out_py)
        self.assertIn("lang=python", out_py)

        # 2) Vue SFC
        from tools.ctx_outline import format_outline_output

        out_vue, code_vue = format_outline_output(self.root, "ui/src/components/TrashView.vue")
        self.assertEqual(code_vue, 0)
        self.assertIn("block <template>", out_vue)
        self.assertIn("block <script", out_vue)
        self.assertIn("block <style", out_vue)
        self.assertIn("lang=vue", out_vue)

        # 3) TypeScript
        out_ts, code_ts = format_outline_output(self.root, "ui/src/api.ts")
        self.assertEqual(code_ts, 0)
        self.assertIn("lang=ts/js", out_ts)
        self.assertRegex(out_ts, r"L\d+-L\d+ \| (fn|interface|type) ")

        # 4) C#
        out_cs, code_cs = format_outline_output(self.root, "host/PhanesDBHost.cs")
        self.assertEqual(code_cs, 0)
        self.assertIn("lang=csharp", out_cs)
        self.assertRegex(out_cs, r"L\d+-L\d+ \| class ")

        # 5) CLI 入口
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ctx.main(["outline", "tools/ctx_file_index.py"])
        self.assertEqual(rc, 0)
        self.assertIn("format_file_index_output", buf.getvalue())

    def test_fault_injection_braces_filter_and_limit(self) -> None:
        from tools.ctx_outline import format_outline_output

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1) 缺失文件 -> 1
            out_miss, code_miss = format_outline_output(root, "nope.py")
            self.assertEqual(code_miss, 1)
            self.assertIn("ERROR", out_miss)

            # 2) 二进制文件 -> 2
            img = root / "pic.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")
            out_bin, code_bin = format_outline_output(root, "pic.png")
            self.assertEqual(code_bin, 2)
            self.assertIn("binary", out_bin)

            # 3) 非法正则 -> 2
            py_ok = root / "sample.py"
            py_ok.write_text("def a():\n    return 1\n\ndef b():\n    return 2\n\ndef c():\n    return 3\n", encoding="utf-8")
            out_re, code_re = format_outline_output(root, "sample.py", filter_query="[bad", use_regex=True)
            self.assertEqual(code_re, 2)
            self.assertIn("invalid regex", out_re)

            # 4) --limit 截断与 --filter
            out_lim, code_lim = format_outline_output(root, "sample.py", limit=2)
            self.assertEqual(code_lim, 0)
            self.assertIn("total=3 shown=2 (truncated=1)", out_lim)

            out_flt, code_flt = format_outline_output(root, "sample.py", filter_query="b")
            self.assertEqual(code_flt, 0)
            self.assertIn("def b", out_flt)
            self.assertNotIn("def a", out_flt)

            # 5) Python 语法错误降级 -> 0
            py_bad = root / "broken.py"
            py_bad.write_text("class Broken:\n    def oops(:\n        pass\n", encoding="utf-8")
            out_bad, code_bad = format_outline_output(root, "broken.py")
            self.assertEqual(code_bad, 0)
            self.assertIn("python(fallback)", out_bad)
            self.assertIn("class Broken", out_bad)
            self.assertIn("method oops", out_bad)

            # 6) TS 字符串含花括号不影响起止行计算
            ts_file = root / "braces.ts"
            ts_file.write_text(
                "\n".join(
                    [
                        "export function first() {",
                        '  const s = "}}}}} {";',
                        "  return s;",
                        "}",
                        "export function second() {",
                        "  return 42;",
                        "}",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            out_ts, code_ts = format_outline_output(root, "braces.ts")
            self.assertEqual(code_ts, 0)
            self.assertIn("L1-L4 | fn first()", out_ts)
            self.assertIn("L5-L7 | fn second()", out_ts)

            # 7) C# 逐字字符串 @"..." 含引号与花括号不影响起止行计算
            cs_file = root / "Demo.cs"
            cs_file.write_text(
                "\n".join(
                    [
                        "public class Demo {",
                        "    public string First() {",
                        '        var s = @"}}} "" {";',
                        "        return s;",
                        "    }",
                        "    public int Second() {",
                        "        return 1;",
                        "    }",
                        "}",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            out_cs, code_cs = format_outline_output(root, "Demo.cs")
            self.assertEqual(code_cs, 0)
            self.assertIn("L1-L9 | class Demo", out_cs)
            self.assertIn("L2-L5 |   method First()", out_cs)
            self.assertIn("L6-L8 |   method Second()", out_cs)


class TestCtxUnifiedFlags(unittest.TestCase):
    """验证各子命令统一兼容 --scope / --file / --regex / -i 等常用参数。"""

    def test_cross_subcommand_flag_compatibility(self) -> None:
        # 1) ui-text 接受 --scope ui 与 --file，非法 scope 返回 2
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ctx.main(["ui-text", "取消收藏|回收站", "--regex", "--scope", "ui"])
        self.assertEqual(rc, 0)
        self.assertIn("[ui-text]", buf.getvalue())

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_file = ctx.main(["ui-text", "回收站", "--scope", "ui", "--file", "TrashView"])
        self.assertEqual(rc_file, 0)
        out_file = buf.getvalue()
        hit_lines = [ln for ln in out_file.splitlines() if not ln.startswith("[ui-text]")]
        self.assertTrue(hit_lines)
        for ln in hit_lines:
            self.assertIn("TrashView", ln.split(":", 1)[0])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_bad_scope = ctx.main(["ui-text", "回收站", "--scope", "bogus"])
        self.assertEqual(rc_bad_scope, 2)

        # 2) symbol 接受 --regex / -i / --file，非法正则返回 2
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_sym = ctx.main(
                ["symbol", "format_ui_text_output|format_symbol_output", "--regex", "-i", "--scope", "tools", "--file", "ctx.py"]
            )
        self.assertEqual(rc_sym, 0)
        self.assertIn("format_ui_text_output", buf.getvalue())
        self.assertIn("format_symbol_output", buf.getvalue())

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_sym_bad = ctx.main(["symbol", "[unclosed", "--regex"])
        self.assertEqual(rc_sym_bad, 2)

        # 3) file / outline 接受 -i；component 接受 --scope ui（拒绝无关 scope）
        for cmd in (
            ["file", "回收站", "--scope", "ui", "-i", "--limit", "5"],
            ["outline", "tools/ctx_file_index.py", "-f", "dispatch", "-i"],
            ["component", "JustifiedGrid", "--scope", "ui", "--limit", "5"],
        ):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_ok = ctx.main(cmd)
            self.assertEqual(rc_ok, 0, f"failed cmd: {cmd} -> {buf.getvalue()}")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_comp_bad = ctx.main(["component", "JustifiedGrid", "--scope", "core"])
        self.assertEqual(rc_comp_bad, 2)


if __name__ == "__main__":
    unittest.main()
