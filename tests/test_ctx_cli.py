"""离线测试：tools/ctx.py 瘦身检索与运行时探针 CLI（含真实仓库与故障注入/边界场景）。"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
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
    out, code = ctx.format_symbol_output(self.root, "resolve_creator_folder_capabilities", scope="core", limit=40)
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
    out, code = ctx.format_probe_role_output(self.root, "ehentai", fields=["favcat=0"], as_json=True)
    self.assertEqual(code, 0)
    data = json.loads(out)
    self.assertTrue(data["ok"])
    self.assertEqual(data["source"], "ehentai")
    self.assertTrue(data["capabilities"]["is_likes_folder"])
    self.assertTrue(data["capabilities"]["supports_online_unfavorite"])
    self.assertTrue(data["capabilities"]["supports_move_favorite"])
    self.assertIn("resolve_folder_role", data["hooks"])

    # work 模式映射 WorkDetail 字段
    out_work, code_work = ctx.format_probe_role_output(self.root, "ehentai", fields=["creator_favcat=0"],
      work_mode=True, as_json=True)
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
      (root / "ui" / "src" / "App.vue").write_text("<template><button>唯一目标文案</button></template>\n", encoding="utf-8")
      # 必须忽略的目录与二进制文件
      for rel in ("data/cache.json", "ui/dist/bundle.js", "ui/src/node_modules/pkg/index.js",
        "plugins/demo/data/state.json", "core/__pycache__/mod.py"):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("唯一目标文案 def TargetSym(): pass\n", encoding="utf-8")

      # 含 NUL 字节的伪装 .ts 二进制文件不得崩溃或命中
      (root / "ui" / "src" / "corrupt.ts").write_bytes(b"\x00\x01\x02" + "唯一目标文案".encode("utf-8"))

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
        "# hot_helper comment should not be def\ndef hot_helper(n):\n    return n\n", encoding="utf-8")

      out, code = ctx.format_symbol_output(root, "hot_helper", scope="core", limit=10)
      self.assertEqual(code, 0)
      self.assertIn("[DEFINITIONS] (1/1)", out)
      self.assertIn("core/z_def.py:2 | def hot_helper(n):", out)
      self.assertIn("[REFERENCES] (9/61)", out)
      self.assertIn("truncated=52", out)
      self.assertEqual(out.count("core/a_refs.py"), 1)
      self.assertIn("core/a_refs.py:\n", out)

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
      out_file, code_file = ctx.format_probe_role_output(root, "ehentai", f"@{payload_file}", as_json=True)
      self.assertEqual(code_file, 0)
      self.assertTrue(json.loads(out_file)["capabilities"]["is_likes_folder"])

    sanitized = ctx._sanitize_value({"is_likes_folder": True, "cookie": "secret_val", "nested": {"api_key": "k123"}})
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

    out_re, code_re = ctx.format_file_index_output(self.root, "trash|回收站", scope="core,ui", use_regex=True)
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
        "\n".join(["# Repository File & Line Index", "| File | Lines | Role |", "| :--- | :---: | :--- |", r"| `core/alpha.py` | 100 | 左半段 \| 右半段关键字 |", "| `core/beta.py` | 550 🟡 | 警告模块 |", "| `core/gamma.py` | 800 🔴 | 巨石模块 |"]) + "\n",
        encoding="utf-8")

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
        "\n".join(["export function first() {", '  const s = "}}}}} {";', "  return s;", "}", "export function second() {", "  return 42;", "}"]) + "\n",
        encoding="utf-8")
      out_ts, code_ts = format_outline_output(root, "braces.ts")
      self.assertEqual(code_ts, 0)
      self.assertIn("L1-L4 | fn first()", out_ts)
      self.assertIn("L5-L7 | fn second()", out_ts)

      # 7) C# 逐字字符串 @"..." 含引号与花括号不影响起止行计算
      cs_file = root / "Demo.cs"
      cs_file.write_text(
        "\n".join(["public class Demo {", "    public string First() {", '        var s = @"}}} "" {";', "        return s;", "    }", "    public int Second() {", "        return 1;", "    }", "}"]) + "\n",
        encoding="utf-8")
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
    hit_lines = [ln for ln in out_file.splitlines() if not ln.startswith("[ui-text]") and not ln.startswith("  ")]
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
    for cmd in (["file", "回收站", "--scope", "ui", "-i", "--limit", "5"],
      ["outline", "tools/ctx_file_index.py", "-f", "dispatch", "-i"],
      ["component", "JustifiedGrid", "--scope", "ui", "--limit", "5"]):
      buf = io.StringIO()
      with contextlib.redirect_stdout(buf):
        rc_ok = ctx.main(cmd)
      self.assertEqual(rc_ok, 0, f"failed cmd: {cmd} -> {buf.getvalue()}")

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
      rc_comp_bad = ctx.main(["component", "JustifiedGrid", "--scope", "core"])
    self.assertEqual(rc_comp_bad, 2)

class TestCtxWebOutlineGrepAndFilters(unittest.TestCase):
  """验证多文件/正则 --file、CSS 支持、--scope all 修复、Vue 嵌套大纲与 grep 子命令。"""

  def setUp(self) -> None:
    self.root = Path(PROJECT_ROOT)

  def test_multi_file_and_regex_file_filter_across_subcommands(self) -> None:
    # 1) ui-text 支持 `|` 正则、逗号多文件与 Windows 反斜杠字面路径
    out_re, code_re = ctx.format_ui_text_output(self.root, "pane-fade|prefers-reduced-motion", use_regex=True,
      file_filter="motion.css|SpatialAppHost")
    self.assertEqual(code_re, 0)
    self.assertIn("ui/src/styles/motion.css:", out_re)
    self.assertIn("ui/src/components/spatial/SpatialAppHost.vue:", out_re)

    out_csv, code_csv = ctx.format_ui_text_output(self.root, "回收站", file_filter="TrashView,SpatialAppHost", limit=0)
    self.assertEqual(code_csv, 0)
    hit_files = {
      ln.split(":", 1)[0] for ln in out_csv.splitlines() if not ln.startswith("[ui-text]") and not ln.startswith("  ")}
    self.assertTrue(any("TrashView" in f for f in hit_files), out_csv)
    self.assertTrue(all("TrashView" in f or "SpatialAppHost" in f for f in hit_files), out_csv)

    out_bs, code_bs = ctx.format_ui_text_output(self.root, "fluent-shimmer", file_filter=r"ui\src\styles\motion.css")
    self.assertEqual(code_bs, 0)
    self.assertIn("ui/src/styles/motion.css:", out_bs)

    # 2) symbol 与 component 统一支持多文件/正则 --file
    out_sym, code_sym = ctx.format_symbol_output(self.root, "format_grep_output|format_ui_text_output", use_regex=True,
      scope="tools", file_filter="ctx.py,ctx_grep.py")
    self.assertEqual(code_sym, 0)
    self.assertIn("tools/ctx_grep.py:", out_sym)
    self.assertIn("tools/ctx.py:", out_sym)

    out_comp, code_comp = ctx.format_component_output(self.root, "DetailView", file_filter="SpatialAppHost|App.vue",
      limit=20)
    self.assertEqual(code_comp, 0)
    self.assertIn("SpatialAppHost.vue:", out_comp)

    # 3) 非法正则 --file 在三个子命令上均返回退出码 2
    for fn in (lambda: ctx.format_ui_text_output(self.root, "foo", file_filter="[unclosed"),
      lambda: ctx.format_symbol_output(self.root, "foo", scope="tools", file_filter="[unclosed"),
      lambda: ctx.format_component_output(self.root, "DetailView", file_filter="[unclosed")):
      out_err, code_err = fn()
      self.assertEqual(code_err, 2, out_err)
      self.assertIn("ERROR", out_err)

  def test_css_support_and_scope_all_fix(self) -> None:
    # 1) ui-text 默认扫描独立 CSS；--template-only 跳过 CSS
    out_css, code_css = ctx.format_ui_text_output(self.root, "prefers-reduced-motion", file_filter="motion.css")
    self.assertEqual(code_css, 0)
    self.assertIn("ui/src/styles/motion.css:", out_css)

    out_tpl, code_tpl = ctx.format_ui_text_output(self.root, "prefers-reduced-motion", file_filter="motion.css",
      template_only=True)
    self.assertEqual(code_tpl, 0)
    self.assertIn("total=0", out_tpl)

    # 2) ui-text --scope all 真正覆盖非 UI 目录
    out_all, code_all = ctx.format_ui_text_output(self.root, "PhanesDB", scope="all", limit=200)
    self.assertEqual(code_all, 0)
    hit_paths = [
      ln.split(":", 1)[0] for ln in out_all.splitlines() if not ln.startswith("[ui-text]") and not ln.startswith("  ")]
    self.assertTrue(any(p.startswith(("core/", "tools/", "plugins/")) for p in hit_paths), out_all[:400])

    # 3) symbol 识别 CSS @keyframes、自定义属性与选择器定义优先于引用
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      css_dir = root / "ui" / "src" / "styles"
      css_dir.mkdir(parents=True)
      (css_dir / "demo.css").write_text(
        "\n".join([":root {", "  --demo-token: #112233;", "}", "@keyframes demo-spin {", "  to { transform: rotate(360deg); }", "}", ".demo-box {", "  color: var(--demo-token);", "  animation: demo-spin 1s linear infinite;", "}"]) + "\n",
        encoding="utf-8")
      res_kf = ctx.search_symbol(root, "demo-spin", scope="ui", use_regex=True)
      self.assertEqual(res_kf["def_total"], 1)
      self.assertEqual(res_kf["ref_total"], 1)
      self.assertIn(":4 |", res_kf["definitions"][0])

      res_tok = ctx.search_symbol(root, "--demo-token", scope="ui", use_regex=True)
      self.assertEqual(res_tok["def_total"], 1)
      self.assertEqual(res_tok["ref_total"], 1)
      self.assertIn(":2 |", res_tok["definitions"][0])

  def test_vue_nested_template_and_css_outline_real_and_fault_injection(self) -> None:
    from tools.ctx_outline import format_outline_output

    # 1) 真实仓库 Vue 嵌套 <template> 不再提前截断 + 二级地标（按实际区块起止动态校验，避免格式化改动行号导致脆断）
    host_lines = (self.root / "ui/src/components/spatial/SpatialAppHost.vue").read_text(encoding="utf-8").splitlines()
    out_host, code_host = format_outline_output(self.root, "ui/src/components/spatial/SpatialAppHost.vue")
    self.assertEqual(code_host, 0)
    m_host_tpl = re.search(r"L(\d+)-L(\d+) \| block <template>", out_host)
    self.assertIsNotNone(m_host_tpl, out_host)
    self.assertEqual(int(m_host_tpl.group(2)), len(host_lines))
    self.assertIn("slot #detail", out_host)
    self.assertIn("slot #overlays", out_host)
    self.assertIn("transition Transition", out_host)

    hdr_lines = (self.root / "ui/src/components/artist/ArtistFolderHeader.vue").read_text(encoding="utf-8").splitlines()
    hdr_tpl_start = next(i for i, ln in enumerate(hdr_lines, 1) if ln.startswith("<template"))
    hdr_tpl_end = next(i for i in range(len(hdr_lines), 0, -1) if hdr_lines[i - 1].startswith("</template>"))
    out_hdr, code_hdr = format_outline_output(self.root, "ui/src/components/artist/ArtistFolderHeader.vue")
    self.assertEqual(code_hdr, 0)
    self.assertRegex(out_hdr, rf"L{hdr_tpl_start}-L{hdr_tpl_end} \| block <template>")
    self.assertIn("keyframes artist-sync-spin", out_hdr)
    self.assertIn("block <style scoped>", out_hdr)

    # 2) 真实仓库独立 CSS 文件大纲
    out_motion, code_motion = format_outline_output(self.root, "ui/src/styles/motion.css")
    self.assertEqual(code_motion, 0)
    self.assertIn("lang=css", out_motion)
    self.assertIn("keyframes fluent-shimmer", out_motion)
    self.assertIn("media (prefers-reduced-motion: reduce)", out_motion)
    self.assertIn("section ", out_motion)

    # 3) 故障注入：注释内伪闭合标签、同行注释+真标签、CSS 字符串含花括号
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      vue_p = root / "Nested.vue"
      vue_p.write_text(
        "\n".join(["<template>", "  <!-- 主体区 -->", "  <!-- </template> -->", '  <template v-if="ok">', "    <div>A</div>", "  </template>", '  <!-- fake <template #ghost> --> <template #after>', '    <Transition name="fade">', "      <span>B</span>", "    </Transition>", "  </template>", "</template>", "<style scoped>", "/* 按钮样式 */", ".btn {", '  content: "}}} {";', "}", "@keyframes spin {", "  to { transform: rotate(360deg); }", "}", "</style>"]) + "\n",
        encoding="utf-8")
      out_v, code_v = format_outline_output(root, "Nested.vue")
      self.assertEqual(code_v, 0)
      self.assertIn("L1-L12 | block <template>", out_v)
      self.assertIn("section 主体区", out_v)
      self.assertIn('tpl v-if="ok"', out_v)
      self.assertIn("slot #after", out_v)
      self.assertNotIn("#ghost", out_v)
      self.assertIn("transition Transition name=fade", out_v)
      self.assertIn("L13-L21 | block <style scoped>", out_v)
      self.assertIn("section 按钮样式", out_v)
      self.assertIn("keyframes spin", out_v)

  def test_grep_subcommand_real_and_fault_injection(self) -> None:
    # 1) 真实仓库 Vue --section style 与 --section template
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
      rc = ctx.main(
        ["grep", "ui/src/components/artist/ArtistFolderHeader.vue", "transition|@keyframes", "-r", "--section", "style"]
      )
    self.assertEqual(rc, 0)
    out = buf.getvalue()
    self.assertIn("@keyframes artist-sync-spin", out)
    self.assertEqual(out.count("ui/src/components/artist/ArtistFolderHeader.vue"), 1)
    hdr_lines = (self.root / "ui/src/components/artist/ArtistFolderHeader.vue").read_text(encoding="utf-8").splitlines()
    hdr_style_start = next(i for i, ln in enumerate(hdr_lines, 1) if ln.startswith("<style"))
    content_lines = [
      ln for ln in out.splitlines() if not ln.startswith("[grep]") and ln != "  --" and ln.startswith("  ")]
    self.assertTrue(content_lines)
    for ln in content_lines:
      lineno = int(ln.strip().split(" ", 1)[0])
      self.assertGreaterEqual(lineno, hdr_style_start, ln)

    host_lines = (self.root / "ui/src/components/spatial/SpatialAppHost.vue").read_text(encoding="utf-8").splitlines()
    host_tpl_start = next(i for i, ln in enumerate(host_lines, 1) if ln.startswith("<template"))
    host_tpl_end = next(i for i in range(len(host_lines), 0, -1) if host_lines[i - 1].startswith("</template>"))
    out_tpl, code_tpl = ctx.format_grep_output(self.root, "ui/src/components/spatial/SpatialAppHost.vue", "pane-fade",
      section="template")
    self.assertEqual(code_tpl, 0)
    m_hit = re.search(r":(\d+) \|", out_tpl)
    self.assertIsNotNone(m_hit, out_tpl)
    self.assertTrue(host_tpl_start <= int(m_hit.group(1)) <= host_tpl_end, out_tpl)

    # 2) 故障注入与边界场景
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      (root / "a.txt").write_text("l1\nHIT1\nl3\nHIT2\nl5\nl6\nl7\nHIT3\n", encoding="utf-8")
      (root / "b.txt").write_text("hello HITB\n", encoding="utf-8")
      (root / "c.css").write_text(".x { color: red; }\n", encoding="utf-8")
      (root / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")
      (root / "bin.txt").write_bytes(b"abc\x00def")
      (root / "data").mkdir()
      (root / "data" / "secret.txt").write_text("HIT\n", encoding="utf-8")
      (root / "ui" / "dist").mkdir(parents=True)
      (root / "ui" / "dist" / "app.js").write_text("HIT\n", encoding="utf-8")
      (root / "plugins" / "demo" / "data").mkdir(parents=True)
      (root / "plugins" / "demo" / "data" / "x.txt").write_text("HIT\n", encoding="utf-8")
      (root / "docs" / "generated").mkdir(parents=True)
      (root / "docs" / "generated" / "file_index.md").write_text("HIT\n", encoding="utf-8")

      # 多文件 + 上下文合并与 -- 分隔 + --limit
      out_multi, code_multi = ctx.format_grep_output(root, "a.txt,b.txt", "HIT", context=1)
      self.assertEqual(code_multi, 0)
      self.assertIn("files=2", out_multi)
      self.assertIn("hits=4", out_multi)
      self.assertIn("shown=8", out_multi)
      self.assertEqual(out_multi.count("a.txt"), 1)
      self.assertIn("a.txt:\n", out_multi)
      self.assertIn("\n  --\n", out_multi)
      self.assertIn("b.txt:1 | hello HITB", out_multi)

      out_lim, code_lim = ctx.format_grep_output(root, "a.txt", "HIT", limit=2)
      self.assertEqual(code_lim, 0)
      self.assertEqual(out_lim.count("a.txt"), 1)
      self.assertIn("shown=2", out_lim)
      self.assertIn("truncated=1", out_lim)

      # 区块边界处截断不产生尾部 -- 分隔线
      out_bnd, code_bnd = ctx.format_grep_output(root, "a.txt", "HIT", context=1, limit=5)
      self.assertEqual(code_bnd, 0)
      self.assertIn("shown=5", out_bnd)
      self.assertIn("truncated=2", out_bnd)
      self.assertNotIn("  --", out_bnd)

      # 超上限 -C 自动截断回落到 MAX_CONTEXT_LINES 并给出提示
      long_lines = [f"line {i}" if i != 20 else "TARGET line 20" for i in range(1, 41)]
      (root / "long.txt").write_text("\n".join(long_lines) + "\n", encoding="utf-8")
      out_clamp, code_clamp = ctx.format_grep_output(root, "long.txt", "TARGET", context=25, limit=0)
      self.assertEqual(code_clamp, 0)
      self.assertEqual(out_clamp.count("long.txt"), 1)
      self.assertIn("long.txt:\n", out_clamp)
      self.assertIn("  20 | TARGET line 20", out_clamp)
      self.assertIn("  10 - line 10", out_clamp)
      self.assertIn("  30 - line 30", out_clamp)
      self.assertNotIn("  9 - line 9", out_clamp)
      self.assertNotIn("  31 - line 31", out_clamp)
      self.assertIn("shown=21", out_clamp)
      self.assertIn("-C 25 clamped to 10", out_clamp)

      # 缺失文件 -> 1
      _, code_miss = ctx.format_grep_output(root, "missing.txt", "HIT")
      self.assertEqual(code_miss, 1)

      # 禁止路径 / 二进制 / 非法参数 -> 2
      for bad_args in (dict(files_arg="data/secret.txt", query="HIT"), dict(files_arg="ui/dist/app.js", query="HIT"),
        dict(files_arg="plugins/demo/data/x.txt", query="HIT"),
        dict(files_arg="docs/generated/file_index.md", query="HIT"), dict(files_arg="pic.png", query="PNG"),
        dict(files_arg="bin.txt", query="abc"), dict(files_arg="c.css", query="color", section="template"),
        dict(files_arg="a.txt", query="[bad", use_regex=True), dict(files_arg="a.txt", query="HIT", context=-1),
        dict(files_arg="a.txt", query=""), dict(files_arg="a.txt", query="HIT", section="bogus")):
        _, c = ctx.format_grep_output(root, **bad_args)
        self.assertEqual(c, 2, f"expected 2 for {bad_args}")

  def test_max_alias_and_scope_all_includes_host(self) -> None:
    # 1) --scope all 应覆盖 host/ 目录（ui-text 与 symbol 均能命中 WebRequest）
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
      rc = ctx.main(["ui-text", "WebRequest", "--scope", "all", "--max", "5"])
    self.assertEqual(rc, 0, buf.getvalue())
    self.assertIn("host/PhanesDBHost.cs:", buf.getvalue())

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
      rc_sym = ctx.main(["symbol", "WebRequest", "--scope", "all", "--max", "5"])
    self.assertEqual(rc_sym, 0, buf.getvalue())
    self.assertIn("host/PhanesDBHost.cs:", buf.getvalue())

    # 2) 所有检索/大纲子命令均兼容 --max 作为 --limit 别名
    for cmd in (["file", "ctx", "--scope", "tools", "--max", "2"], ["outline", "tools/ctx_file_index.py", "--max", "2"],
      ["grep", "tools/ctx_file_index.py", "def ", "--max", "2"],
      ["component", "DetailView", "--file", "SpatialAppHost", "--max", "5"]):
      buf = io.StringIO()
      with contextlib.redirect_stdout(buf):
        rc_cmd = ctx.main(cmd)
      self.assertEqual(rc_cmd, 0, f"failed cmd: {cmd} -> {buf.getvalue()}")

if __name__ == "__main__":
  unittest.main()
