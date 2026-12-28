"""tools/lint_modularity.py 依赖与巨石门禁单测。"""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tools import lint_modularity  # noqa: E402


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class TestLintModularityRealRepo(unittest.TestCase):
    """验证真实仓库通过三项模块化门禁且零 error/warning/info。"""

    def test_real_repo_dependency_boundaries_clean(self) -> None:
        findings = lint_modularity.check_dependency_boundaries(Path(PROJECT_ROOT))
        self.assertEqual(findings, [])

    def test_real_repo_route_private_access_clean(self) -> None:
        findings = lint_modularity.check_route_private_access(Path(PROJECT_ROOT))
        self.assertEqual(findings, [])

    def test_real_repo_red_monoliths_clean(self) -> None:
        findings = lint_modularity.check_red_monoliths(Path(PROJECT_ROOT))
        self.assertEqual(findings, [])


class TestPythonDependencyBoundaries(unittest.TestCase):
    """Python 运行时环、分层违例、跨插件导入与 sys.path 故障注入测试。"""

    def test_top_level_and_lazy_cycles_detected_and_type_checking_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 顶层环：a <-> b
            _write(root / "core" / "pkg_a.py", "from core import pkg_b\n")
            _write(root / "core" / "pkg_b.py", "from core import pkg_a\n")
            # 函数内懒导入环：c <-> d
            _write(root / "core" / "lazy_c.py", "def f():\n    from core import lazy_d\n    return lazy_d\n")
            _write(root / "core" / "lazy_d.py", "def g():\n    import core.lazy_c\n    return core.lazy_c\n")
            # TYPE_CHECKING 分支：e <-> f 不得误报
            _write(
                root / "core" / "tc_e.py",
                "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from core import tc_f\n",
            )
            _write(
                root / "core" / "tc_f.py",
                "import typing\nif typing.TYPE_CHECKING:\n    from core import tc_e\n",
            )

            findings = lint_modularity.check_dependency_boundaries(
                root,
                py_cycle_baseline=frozenset(),
                core_syspath_baseline={},
            )
            cycles = [f for f in findings if f.rule == "py-dependency-cycle"]
            self.assertEqual(len(cycles), 2, findings)
            joined = "\n".join(c.message for c in cycles)
            self.assertIn("core.pkg_a <-> core.pkg_b", joined)
            self.assertIn("core.lazy_c <-> core.lazy_d", joined)
            self.assertNotIn("tc_e", joined)

    def test_py_cycle_baseline_tightenable_only_when_all_members_exist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 缺失成员模块：不得误报 baseline-tightenable
            missing = lint_modularity.check_dependency_boundaries(
                root,
                py_cycle_baseline=frozenset({("core.alpha", "core.beta")}),
                core_syspath_baseline={},
            )
            self.assertEqual([f for f in missing if f.rule == "baseline-tightenable"], [])

            # 成员均存在且已解环：应触发 info
            _write(root / "core" / "alpha.py", "x = 1\n")
            _write(root / "core" / "beta.py", "from core import alpha\n")
            fixed = lint_modularity.check_dependency_boundaries(
                root,
                py_cycle_baseline=frozenset({("core.alpha", "core.beta")}),
                core_syspath_baseline={},
            )
            infos = [f for f in fixed if f.severity == "info" and f.rule == "baseline-tightenable"]
            self.assertEqual(len(infos), 1, fixed)

    def test_layer_violation_cross_plugin_and_syspath_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "core" / "routes" / "ep.py", "x = 1\n")
            _write(
                root / "core" / "db" / "bad.py",
                "from core.routes import ep\nimport sys\nsys.path.insert(0, '.')\n",
            )
            _write(root / "plugins" / "alpha" / "spider.py", "from plugins.beta import hook\n")
            _write(root / "plugins" / "beta" / "hook.py", "y = 2\n")
            # TYPE_CHECKING 内跨层导入不应误报
            _write(
                root / "core" / "db" / "ok_tc.py",
                "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from core.routes import ep\n",
            )

            findings = lint_modularity.check_dependency_boundaries(
                root,
                py_cycle_baseline=frozenset(),
                core_syspath_baseline={"core/db/missing.py": 1},
            )
            by_rule: dict[str, list[lint_modularity.ModularityFinding]] = {}
            for f in findings:
                by_rule.setdefault(f.rule, []).append(f)

            self.assertEqual(len(by_rule.get("py-layer-violation", [])), 1, findings)
            self.assertEqual(by_rule["py-layer-violation"][0].path, "core/db/bad.py")
            self.assertEqual(len(by_rule.get("cross-plugin-import", [])), 1, findings)
            self.assertEqual(by_rule["cross-plugin-import"][0].path, "plugins/alpha/spider.py")
            self.assertEqual(len(by_rule.get("core-syspath-mutation", [])), 1, findings)
            self.assertEqual(by_rule["core-syspath-mutation"][0].path, "core/db/bad.py")
            self.assertEqual(by_rule.get("baseline-tightenable", []), [], findings)

            # 基线收紧提示：文件存在且次数下降
            tight = lint_modularity.check_dependency_boundaries(
                root,
                py_cycle_baseline=frozenset(),
                core_syspath_baseline={"core/db/bad.py": 2},
            )
            self.assertEqual(
                [f.path for f in tight if f.rule == "baseline-tightenable"],
                ["core/db/bad.py"],
            )


class TestUiDependencyBoundaries(unittest.TestCase):
    """前端循环依赖、反向分层与注释豁免故障注入测试。"""

    def test_ui_cycle_reverse_layer_and_vue_comment_exempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 循环依赖：composables/a.ts <-> composables/b.ts
            _write(root / "ui" / "src" / "composables" / "a.ts", "import { b } from './b'\nexport const a = b\n")
            _write(root / "ui" / "src" / "composables" / "b.ts", "import { a } from './a'\nexport const b = a\n")
            # 分层违例：types -> composables, utils -> components
            _write(root / "ui" / "src" / "types.ts", "import { a } from './composables/a'\nexport type T = typeof a\n")
            _write(
                root / "ui" / "src" / "utils" / "u.ts",
                "import Card from '../components/Card.vue'\nexport const c = Card\n",
            )
            # Vue 组件：注释里的 import 与 <template> 中的文本不得误报
            _write(
                root / "ui" / "src" / "components" / "Card.vue",
                "<template>\n  <div>import { u } from '../utils/u'</div>\n</template>\n"
                "<script setup lang=\"ts\">\n"
                "// import { u } from '../utils/u'\n"
                "/* import { u } from '../utils/u' */\n"
                "export const ok = 1\n"
                "</script>\n",
            )

            findings = lint_modularity.check_dependency_boundaries(
                root,
                py_cycle_baseline=frozenset(),
                core_syspath_baseline={},
            )
            cycles = [f for f in findings if f.rule == "ui-dependency-cycle"]
            layers = [f for f in findings if f.rule == "ui-layer-violation"]
            self.assertEqual(len(cycles), 1, findings)
            self.assertIn("composables/a.ts <-> composables/b.ts", cycles[0].message)
            self.assertEqual({f.path for f in layers}, {"ui/src/types.ts", "ui/src/utils/u.ts"})


class TestRoutePrivateAccessAndRedMonoliths(unittest.TestCase):
    """路由私有直访与红灯巨石棘轮故障注入测试。"""

    def test_route_private_access_detection_and_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "core" / "routes" / "bad.py",
                "def handler(db, srv, self):\n"
                "    db._get_conn()\n"
                "    setattr(db, '_x', 1)\n"
                "    _ = srv._x\n"
                "    db.public_call()\n"
                "    _ = db.__class__\n"
                "    self.server._send_json({})\n",
            )
            _write(root / "core" / "routes" / "clean.py", "def ok(db):\n    return db.list_works()\n")

            findings = lint_modularity.check_route_private_access(
                root,
                baseline={"core/routes/missing.py": 5, "core/routes/clean.py": 2},
            )
            errors = [f for f in findings if f.severity == "error" and f.rule == "route-private-access"]
            infos = [f for f in findings if f.severity == "info" and f.rule == "baseline-tightenable"]
            self.assertEqual(len(errors), 1, findings)
            self.assertEqual(errors[0].path, "core/routes/bad.py")
            self.assertIn("3 处", errors[0].message)
            # missing.py 不得误报 info，clean.py 真实存在且实际 < 基线应报 info
            self.assertEqual([i.path for i in infos], ["core/routes/clean.py"])

    def test_red_monolith_ratchet_exemptions_and_tightening(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def _lines(n: int) -> str:
                return "x = 1\n" * n

            _write(root / "core" / "new_big.py", _lines(701))
            _write(root / "core" / "base_ok.py", _lines(749))
            _write(root / "core" / "base_grow.py", _lines(751))
            _write(root / "core" / "shrunk.py", _lines(650))
            # 豁免路径超 700 行不得误报
            _write(root / "tests" / "test_huge.py", _lines(900))
            _write(root / "host" / "Main.cs", "// @role: host\n" + _lines(900))
            _write(root / "tools" / "migrations" / "m001.py", _lines(900))

            findings = lint_modularity.check_red_monoliths(
                root,
                baseline={
                    "core/base_ok.py": 700,
                    "core/base_grow.py": 700,
                    "core/shrunk.py": 750,
                    "core/nonexistent.py": 800,
                },
                growth_tolerance=50,
            )
            by_rule: dict[str, list[str]] = {}
            for f in findings:
                by_rule.setdefault(f.rule, []).append(f.path)

            self.assertEqual(by_rule.get("new-red-monolith"), ["core/new_big.py"])
            self.assertEqual(by_rule.get("red-monolith-growth"), ["core/base_grow.py"])
            self.assertEqual(by_rule.get("baseline-tightenable"), ["core/shrunk.py"])


if __name__ == "__main__":
    unittest.main()
