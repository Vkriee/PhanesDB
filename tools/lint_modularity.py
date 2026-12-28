"""模块依赖环、分层边界、路由私有直访与红灯巨石棘轮门禁。"""

from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass
import os
from pathlib import Path
import re

if __package__:
    from . import code_map_indexers
else:
    import code_map_indexers  # type: ignore[no-redef]

EXCLUDED_PY_DIRS: frozenset[str] = frozenset({"__pycache__", ".venv", "data", ".git"})
EXCLUDED_UI_DIRS: frozenset[str] = frozenset({"__tests__", "node_modules", "dist", ".git"})
ROUTE_PRIVATE_TARGETS: frozenset[str] = frozenset({"srv", "server", "db", "pm", "plugin_manager", "hub"})

PYTHON_RUNTIME_CYCLE_BASELINE: frozenset[tuple[str, ...]] = frozenset(
    {("core.cdp_hub", "core.cdp_hub.client", "core.cdp_hub.hub", "core.cookie_sync.cdp")}
)

LAYER_MAP: dict[str, str] = {
    "server": "server",
    "routes": "routes",
    **{k: "domain" for k in ("plugin_manager", "tagger", "series", "nl_search", "thumbs", "cookie_sync", "cdp_hub", "llm", "updater")},
    **{k: "base" for k in ("db", "app_config", "theme_config", "tag_dict", "tag_lexicon", "media_probe", "ratelimit", "creeper", "plugin_sdk", "autostart", "host_lifecycle", "chrome_profiles")},
}

ALLOWED_LAYER_DEPS: dict[str, frozenset[str]] = {
    "server": frozenset({"server", "routes", "domain", "base"}),
    "routes": frozenset({"routes", "domain", "base"}),
    "domain": frozenset({"domain", "base"}),
    "base": frozenset({"base"}),
}

CORE_SYSPATH_BASELINE: dict[str, int] = {"core/routes/hunter/context.py": 1}

ROUTE_PRIVATE_ACCESS_BASELINE: dict[str, int] = {
    "core/routes/ai_tagger.py": 5,
    "core/routes/hunter/context.py": 2,
    "core/routes/library.py": 12,
    "core/routes/system.py": 10,
}

RED_MONOLITH_BASELINE: dict[str, int] = {
    "core/db/hub.py": 940,
    "core/db/move_ops.py": 856,
    "core/db/queries_works.py": 1038,
    "core/db/trash_ops.py": 714,
    "core/plugin_sdk.py": 842,
    "core/routes/ai_tagger.py": 720,
    "core/series/job_manager.py": 728,
    "ui/src/api.ts": 825,
    "ui/src/components/artist/ArtistFolderHeader.vue": 832,
    "ui/src/components/config/PluginActionPreviewCard.vue": 910,
    "ui/src/components/detail/DetailMetaSection.vue": 718,
    "ui/src/components/TrashView.vue": 710,
    "ui/src/composables/useWorkActions.ts": 711,
    "plugins/jmcomic/album_downloader.py": 1114,
    "plugins/jmcomic/client_adapter.py": 708,
    "plugins/jmcomic/core_hooks.py": 775,
    "plugins/jmcomic/llm_dedup.py": 1059,
    "plugins/jmcomic/spider.py": 1418,
    "tools/create_test_env.py": 760,
    "tools/ctx.py": 1059,
    "tools/dedup_hardlinks.py": 789,
    "tools/gen_code_map.py": 902,
}

_UI_FORBIDDEN_DEPS: dict[str, frozenset[str]] = {
    "utils": frozenset({"components", "composables"}),
    "theme": frozenset({"components", "composables", "api"}),
    "api": frozenset({"components", "composables"}),
    "composables": frozenset({"components"}),
}
_VUE_SCRIPT_RE = re.compile(r"<script\b[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL)
_JS_COMMENT_OR_STRING_RE = re.compile(
    r"/\*.*?\*/|//[^\n]*|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`",
    re.DOTALL,
)
_UI_IMPORT_FROM_RE = re.compile(r"^\s*(?:import|export)\s+(?:[\w*{},\s$]+?\s+from\s+)['\"](\.\.?/[^'\"]+)['\"]", re.MULTILINE)
_UI_SIDE_EFFECT_IMPORT_RE = re.compile(r"^\s*import\s+['\"](\.\.?/[^'\"]+)['\"]", re.MULTILINE)


@dataclass(frozen=True)
class ModularityFinding:
    severity: str  # "error" | "warning" | "info"
    rule: str
    path: str
    message: str
    line: int | None = None


def _tarjan_sccs(graph: dict[str, set[str]]) -> list[tuple[str, ...]]:
    """迭代安全 Tarjan 算法，提取全部大小 > 1 的强连通分量（排序去重）。"""
    index_counter, indices, lowlink = 0, {}, {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[tuple[str, ...]] = []
    for start in sorted(set(graph) | {d for tgts in graph.values() for d in tgts}):
        if start in indices:
            continue
        call_stack: list[tuple[str, list[str], int]] = [(start, sorted(graph.get(start, ())), 0)]
        indices[start] = lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)
        while call_stack:
            v, neighbors, pos = call_stack[-1]
            if pos < len(neighbors):
                call_stack[-1] = (v, neighbors, pos + 1)
                w = neighbors[pos]
                if w not in indices:
                    indices[w] = lowlink[w] = index_counter
                    index_counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, sorted(graph.get(w, ())), 0))
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])
            else:
                call_stack.pop()
                if call_stack:
                    lowlink[call_stack[-1][0]] = min(lowlink[call_stack[-1][0]], lowlink[v])
                if lowlink[v] == indices[v]:
                    comp: list[str] = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    if len(comp) > 1:
                        sccs.append(tuple(sorted(comp)))
    return sorted(sccs)


def _iter_py_files(base_dir: Path) -> list[Path]:
    if not base_dir.is_dir():
        return []
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_PY_DIRS and not d.startswith("."))
        files.extend(Path(dirpath) / f for f in sorted(filenames) if f.endswith(".py") and not f.startswith("."))
    return files


def _path_to_module(relpath: str) -> str:
    parts = (relpath[:-3] if relpath.endswith(".py") else relpath).split("/")
    return ".".join(parts[:-1] if parts and parts[-1] == "__init__" else parts)


def _module_file_exists(root: Path, mod: str) -> bool:
    if not mod:
        return False
    base = root.joinpath(*mod.split("."))
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()


def _iter_runtime_nodes(root_node: ast.AST) -> list[ast.AST]:
    """遍历 AST 节点，跳过 if TYPE_CHECKING: 分支主体但保留函数内懒导入。"""
    result: list[ast.AST] = []
    pending: list[ast.AST] = [root_node]
    while pending:
        node = pending.pop()
        result.append(node)
        is_tc = isinstance(node, ast.If) and (
            (isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING")
            or (isinstance(node.test, ast.Attribute) and node.test.attr == "TYPE_CHECKING")
        )
        pending.extend(reversed(node.orelse if is_tc else list(ast.iter_child_nodes(node))))
    return result


def _core_layer(mod: str) -> str | None:
    parts = mod.split(".")
    return LAYER_MAP.get(parts[1]) if len(parts) >= 2 and parts[0] == "core" else None


def _plugin_id(mod: str) -> str | None:
    parts = mod.split(".")
    return parts[1] if len(parts) >= 2 and parts[0] == "plugins" and parts[1] else None


def _is_syspath_mutation(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"insert", "append"}
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "path"
        and isinstance(node.func.value.value, ast.Name)
        and node.func.value.value.id == "sys"
    )


def _resolve_import_from_targets(
    src_mod: str, is_pkg: bool, node: ast.ImportFrom, known_modules: set[str]
) -> tuple[list[str], list[str]]:
    if node.level > 0:
        base_parts = src_mod.split(".") if is_pkg else src_mod.split(".")[:-1]
        if node.level - 1 > len(base_parts):
            return [], []
        prefix = base_parts[: len(base_parts) - (node.level - 1)]
        target_base = ".".join((*prefix, node.module)) if node.module else ".".join(prefix)
    else:
        target_base = node.module or ""

    graph_targets: list[str] = []
    rule_targets: list[str] = []
    for alias in node.names:
        if alias.name == "*":
            if target_base:
                rule_targets.append(target_base)
                if target_base in known_modules:
                    graph_targets.append(target_base)
            continue
        sub = f"{target_base}.{alias.name}" if target_base else alias.name
        if sub in known_modules:
            graph_targets.append(sub)
            rule_targets.append(sub)
        elif target_base:
            rule_targets.extend((target_base, sub))
            if target_base in known_modules:
                graph_targets.append(target_base)
        else:
            rule_targets.append(sub)
    return graph_targets, rule_targets


def _check_python_boundaries(
    root: Path,
    py_cycle_baseline: frozenset[tuple[str, ...]],
    core_syspath_baseline: dict[str, int],
) -> list[ModularityFinding]:
    findings: list[ModularityFinding] = []
    entries = [
        (fp, fp.relative_to(root).as_posix(), _path_to_module(fp.relative_to(root).as_posix()), fp.name == "__init__.py")
        for subdir in ("core", "plugins")
        for fp in _iter_py_files(root / subdir)
    ]
    entries = [e for e in entries if e[2]]
    known_modules = {mod for _, _, mod, _ in entries}
    graph: dict[str, set[str]] = defaultdict(set)
    syspath_hits: dict[str, list[int]] = defaultdict(list)

    for fp, rel, src_mod, is_pkg in entries:
        try:
            tree = ast.parse(fp.read_text(encoding="utf-8", errors="replace"), filename=rel)
        except (OSError, SyntaxError):
            continue
        src_layer, src_plugin = _core_layer(src_mod), _plugin_id(src_mod)
        seen_layer, seen_plugin = set(), set()
        for node in _iter_runtime_nodes(tree):
            if isinstance(node, ast.Import):
                g_tgts = [a.name for a in node.names if a.name in known_modules]
                r_tgts = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                g_tgts, r_tgts = _resolve_import_from_targets(src_mod, is_pkg, node, known_modules)
            elif rel.startswith("core/") and _is_syspath_mutation(node):
                syspath_hits[rel].append(node.lineno)
                continue
            else:
                continue
            for dst in g_tgts:
                if dst != src_mod:
                    graph[src_mod].add(dst)
            for dst in r_tgts:
                dst_layer = _core_layer(dst) if src_layer is not None else None
                if src_layer is not None and dst_layer is not None and dst_layer not in ALLOWED_LAYER_DEPS[src_layer]:
                    if (dst_layer, node.lineno) not in seen_layer:
                        seen_layer.add((dst_layer, node.lineno))
                        findings.append(ModularityFinding("error", "py-layer-violation", rel, f"后端分层违例：{src_mod}({src_layer}) 禁止导入 {dst}({dst_layer})", node.lineno))
                dst_plugin = _plugin_id(dst) if src_plugin is not None else None
                if src_plugin is not None and dst_plugin is not None and dst_plugin != src_plugin:
                    if (dst_plugin, node.lineno) not in seen_plugin:
                        seen_plugin.add((dst_plugin, node.lineno))
                        findings.append(ModularityFinding("error", "cross-plugin-import", rel, f"禁止跨插件导入：plugins.{src_plugin} -> plugins.{dst_plugin} ({dst})", node.lineno))

    norm_base = {tuple(sorted(c)) for c in py_cycle_baseline}
    actual_sccs = _tarjan_sccs(graph)
    actual_set = set(actual_sccs)
    for scc in actual_sccs:
        if scc not in norm_base:
            findings.append(ModularityFinding("error", "py-dependency-cycle", scc[0].replace(".", "/"), f"检测到新增 Python 运行时循环依赖（{len(scc)} 模块）：{' <-> '.join(scc)}"))
    for base_scc in sorted(norm_base):
        if all(_module_file_exists(root, m) for m in base_scc) and base_scc not in actual_set:
            findings.append(ModularityFinding("info", "baseline-tightenable", base_scc[0].replace(".", "/"), f"Python 循环依赖基线已解除，可收紧 PYTHON_RUNTIME_CYCLE_BASELINE：{' <-> '.join(base_scc)}"))

    for rel in sorted(syspath_hits):
        lines, allowed = syspath_hits[rel], core_syspath_baseline.get(rel, 0)
        if len(lines) > allowed:
            findings.append(ModularityFinding("error", "core-syspath-mutation", rel, f"core/ 禁止篡改 sys.path（当前 {len(lines)} 处 > 基线 {allowed}）", lines[0]))
    for rel, allowed in sorted(core_syspath_baseline.items()):
        if (root / rel).is_file() and len(syspath_hits.get(rel, ())) < allowed:
            findings.append(ModularityFinding("info", "baseline-tightenable", rel, f"core/ sys.path 篡改已减少（当前 {len(syspath_hits.get(rel, ()))} < 基线 {allowed}），可收紧 CORE_SYSPATH_BASELINE"))
    return findings


def _strip_js_comments(text: str) -> str:
    return _JS_COMMENT_OR_STRING_RE.sub(lambda m: "\n" * m.group(0).count("\n") if m.group(0).startswith(("/*", "//")) else m.group(0), text)


def _extract_vue_scripts(text: str) -> str:
    chunks, cursor = [], 0
    for m in _VUE_SCRIPT_RE.finditer(text):
        chunks.extend(("\n" * text[cursor : m.start(1)].count("\n"), m.group(1)))
        cursor = m.end(1)
    return "".join(chunks)


def _ui_layer(ui_rel: str) -> str | None:
    for prefix in ("types", "utils", "theme", "api"):
        if ui_rel == f"{prefix}.ts" or ui_rel.startswith(f"{prefix}/"):
            return prefix
    for prefix in ("composables", "components"):
        if ui_rel.startswith(f"{prefix}/"):
            return prefix
    return None


def _resolve_ui_import(src_fp: Path, spec: str, ui_src_resolved: Path) -> tuple[str | None, str | None]:
    raw = (src_fp.parent / spec).resolve()
    try:
        fallback = raw.relative_to(ui_src_resolved).as_posix()
    except ValueError:
        return None, None
    for cand in (raw, Path(f"{raw}.ts"), Path(f"{raw}.vue"), raw / "index.ts"):
        if cand.is_file():
            try:
                return cand.relative_to(ui_src_resolved).as_posix(), fallback
            except ValueError:
                return None, fallback
    return None, fallback


def _check_ui_boundaries(root: Path) -> list[ModularityFinding]:
    ui_src = root / "ui" / "src"
    if not ui_src.is_dir():
        return []
    ui_src_resolved = ui_src.resolve()
    ui_files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(ui_src):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_UI_DIRS and not d.startswith("."))
        ui_files.extend(
            Path(dirpath) / f
            for f in sorted(filenames)
            if not f.startswith(".") and ".test." not in f and ".spec." not in f and f.endswith((".ts", ".vue"))
        )

    graph: dict[str, set[str]] = defaultdict(set)
    findings: list[ModularityFinding] = []
    for fp in ui_files:
        rel_repo, ui_rel = fp.relative_to(root).as_posix(), fp.relative_to(ui_src).as_posix()
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        cleaned = _strip_js_comments(_extract_vue_scripts(text) if fp.suffix.lower() == ".vue" else text)
        src_layer = _ui_layer(ui_rel)
        hits = sorted(
            (cleaned[: m.start()].count("\n") + 1, m.group(1))
            for pat in (_UI_IMPORT_FROM_RE, _UI_SIDE_EFFECT_IMPORT_RE)
            for m in pat.finditer(cleaned)
        )
        seen: set[tuple[str, int]] = set()
        for lineno, spec in hits:
            existing_rel, fallback_rel = _resolve_ui_import(fp, spec, ui_src_resolved)
            if existing_rel and existing_rel != ui_rel:
                graph[ui_rel].add(existing_rel)
            target = existing_rel or fallback_rel
            if not target or src_layer is None:
                continue
            dst_layer = _ui_layer(target)
            violated = (src_layer == "types" and dst_layer != "types") or (
                dst_layer is not None and dst_layer in _UI_FORBIDDEN_DEPS.get(src_layer, frozenset())
            )
            if violated and (target, lineno) not in seen:
                seen.add((target, lineno))
                findings.append(ModularityFinding("error", "ui-layer-violation", rel_repo, f"前端分层违例：{ui_rel}({src_layer}) 禁止导入 {target}({dst_layer or 'other'})", lineno))

    for scc in _tarjan_sccs(graph):
        findings.append(ModularityFinding("error", "ui-dependency-cycle", f"ui/src/{scc[0]}", f"检测到前端循环依赖（{len(scc)} 模块）：{' <-> '.join(scc)}"))
    return findings


def check_dependency_boundaries(
    root: Path,
    *,
    py_cycle_baseline: frozenset[tuple[str, ...]] | None = None,
    core_syspath_baseline: dict[str, int] | None = None,
) -> list[ModularityFinding]:
    """检查前后端循环依赖、单向分层边界、跨插件导入与 core/ sys.path 篡改。"""
    cycle_allow = PYTHON_RUNTIME_CYCLE_BASELINE if py_cycle_baseline is None else py_cycle_baseline
    syspath_allow = CORE_SYSPATH_BASELINE if core_syspath_baseline is None else core_syspath_baseline
    return _check_python_boundaries(root, cycle_allow, syspath_allow) + _check_ui_boundaries(root)


def _is_single_private(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__")


def check_route_private_access(root: Path, *, baseline: dict[str, int] | None = None) -> list[ModularityFinding]:
    """扫描 core/routes/**/*.py，拦截对 srv/server/db/pm/plugin_manager/hub 私有成员直访。"""
    allowlist = ROUTE_PRIVATE_ACCESS_BASELINE if baseline is None else baseline
    hits_by_file: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for fp in _iter_py_files(root / "core" / "routes"):
        rel = fp.relative_to(root).as_posix()
        try:
            tree = ast.parse(fp.read_text(encoding="utf-8", errors="replace"), filename=rel)
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in ROUTE_PRIVATE_TARGETS and _is_single_private(node.attr):
                hits_by_file[rel].append((node.lineno, f"{node.value.id}.{node.attr}"))
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"getattr", "setattr"}
                and len(node.args) >= 2
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id in ROUTE_PRIVATE_TARGETS
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
                and _is_single_private(node.args[1].value)
            ):
                hits_by_file[rel].append((node.lineno, f"{node.func.id}({node.args[0].id}, {node.args[1].value!r})"))

    findings: list[ModularityFinding] = []
    for rel in sorted(hits_by_file):
        hits = sorted(hits_by_file[rel])
        allowed = allowlist.get(rel, 0)
        if len(hits) > allowed:
            preview = ", ".join(f"L{ln}({expr})" for ln, expr in hits[:5])
            extra = f" 等共 {len(hits)} 处" if len(hits) > 5 else ""
            findings.append(ModularityFinding("error", "route-private-access", rel, f"路由层私有成员直访 {len(hits)} 处（允许基线 {allowed}）：{preview}{extra}", hits[0][0]))
    for rel, allowed in sorted(allowlist.items()):
        if (root / rel).is_file() and len(hits_by_file.get(rel, ())) < allowed:
            findings.append(ModularityFinding("info", "baseline-tightenable", rel, f"路由层私有成员直访已减少（当前 {len(hits_by_file.get(rel, ()))} < 基线 {allowed}），可收紧 ROUTE_PRIVATE_ACCESS_BASELINE"))
    return findings


def check_red_monoliths(
    root: Path, *, baseline: dict[str, int] | None = None, growth_tolerance: int = 50
) -> list[ModularityFinding]:
    """棘轮守卫：禁止新增红灯巨石，存量红灯文件净增严禁超过 growth_tolerance 行。"""
    allowlist = RED_MONOLITH_BASELINE if baseline is None else baseline
    findings: list[ModularityFinding] = []
    actual_severity: dict[str, str] = {}
    for fp in code_map_indexers._collect_source_files(root):
        rel, ext = fp.relative_to(root).as_posix(), fp.suffix.lower()
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        total_lines = len(text.splitlines())
        script_lines = code_map_indexers._count_vue_script_lines(text) if ext == ".vue" else 0
        _, severity = code_map_indexers._format_lines_cell(rel, ext, total_lines, script_lines)
        actual_severity[rel] = severity
        if severity != "crit":
            continue
        if rel not in allowlist:
            findings.append(ModularityFinding("error", "new-red-monolith", rel, f"新增红灯巨石文件（{total_lines} 行 > 700 阈值），请按职责拆分"))
        elif total_lines > allowlist[rel] + growth_tolerance:
            findings.append(ModularityFinding("error", "red-monolith-growth", rel, f"存量红灯巨石膨胀（当前 {total_lines} 行 > 基线 {allowlist[rel]} + 容差 {growth_tolerance}）"))
    for rel in sorted(allowlist):
        if (root / rel).is_file() and actual_severity.get(rel) != "crit":
            findings.append(ModularityFinding("info", "baseline-tightenable", rel, f"红灯巨石已降至阈值内（基线 {allowlist[rel]}），可收紧 RED_MONOLITH_BASELINE"))
    return findings
