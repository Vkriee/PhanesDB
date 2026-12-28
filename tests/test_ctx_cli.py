"""离线测试：tools/ctx.py 瘦身检索与运行时探针 CLI（含真实仓库与故障注入/边界场景）。"""

from __future__ import annotations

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


if __name__ == "__main__":
    unittest.main()
