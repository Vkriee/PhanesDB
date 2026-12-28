"""PhanesDB 机器生成结构化架构索引脚本 (tools/gen_code_map.py)。

仅使用 Python 标准库（ast / json / re / pathlib），扫描仓库并原子生成以下只读索引：
- docs/generated/plugin_matrix.md : 插件能力开关与 core_hooks.py 已实现 Hook 矩阵
- docs/generated/routes_index.md  : core/routes/**/*.py 后端 HTTP 路由表
- docs/generated/ui_wiring.md     : ui/src/**/*.vue 核心共享组件挂载、Props 与事件接线表
- docs/generated/file_index.md    : 全仓源码文件行数、模块化预警与职责摘要表
- docs/generated/contracts_toc.md : docs/contracts/*.md 章节起止行号速查目录

用法：
  python tools/gen_code_map.py            # 生成/刷新索引
  python tools/gen_code_map.py --check    # 校验磁盘索引是否与代码同步（不同步返回码 1）
"""

from __future__ import annotations

import argparse
import ast
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent

if __package__:
    from .code_map_indexers import generate_contracts_toc, generate_file_index
else:
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    from tools.code_map_indexers import generate_contracts_toc, generate_file_index

DEFAULT_TARGET_COMPONENTS: tuple[str, ...] = (
    "JustifiedGrid",
    "WorkContextMenu",
    "ArtistFolderHeader",
    "WorkFolderHeader",
    "DetailMetaSection",
)

_MATRIX_CAP_FIELDS: tuple[str, ...] = (
    "scan_mode",
    "work_as_folder",
    "supports_online_unfavorite",
    "supports_move_favorite",
    "unfavorite_cascades_favorite_folders",
)

_EXTRA_BOOL_CAPS: tuple[str, ...] = (
    "supports_collects_sync",
    "supports_sidecar_audio",
    "match_favorites_by_folder",
    "work_moves_across_creators",
    "gallery_order_by_favcat",
    "supports_subnav",
    "hide_generic_controls",
)

_PRIORITY_HOOKS: tuple[str, ...] = (
    "normalize_config",
    "resolve_targets",
    "resolve_folder_role",
    "list_favorite_folders",
    "move_favorite_work",
    "unfavorite_work",
    "sync_collects",
    "sync_cookies",
)

_STRUCTURAL_DIRECTIVES = frozenset(
    {"v-if", "v-else-if", "v-else", "v-show", "v-for", "key", ":key", "ref"}
)
_IGNORED_ATTRS = frozenset({"class", ":class", "style", ":style"})

_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


# ============================================================================
# 1. 插件能力与 Hook 矩阵 (docs/generated/plugin_matrix.md)
# ============================================================================

def _extract_string_list_constant(node: ast.AST) -> list[str] | None:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        out: list[str] = []
        for elt in node.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                out.append(elt.value)
        return out
    return None


def _collect_local_callable_names(py_path: Path) -> set[str]:
    """静态收集指定模块顶层的 def / async def 名称（用于校验相对再导出）。"""
    try:
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return set()
    names: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(stmt.name)
    return names


def _resolve_relative_module_path(current_file: Path, level: int, module: str | None) -> Path | None:
    base = current_file.parent
    for _ in range(max(0, level - 1)):
        base = base.parent
    if module:
        rel_parts = module.split(".")
        cand_file = base.joinpath(*rel_parts).with_suffix(".py")
        if cand_file.is_file():
            return cand_file
        cand_pkg = base.joinpath(*rel_parts, "__init__.py")
        if cand_pkg.is_file():
            return cand_pkg
        return None
    cand_init = base / "__init__.py"
    return cand_init if cand_init.is_file() else None


def extract_core_hooks(hook_file: Path) -> tuple[list[str], str | None]:
    """从插件 core_hooks.py 静态提取公开 Hook 函数名（兼容同包相对再导出与 __all__）。"""
    if not hook_file.is_file():
        return [], None
    try:
        source = hook_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(hook_file))
    except SyntaxError as exc:
        return [], f"SYNTAX_ERROR(L{exc.lineno})"
    except (OSError, UnicodeDecodeError) as exc:
        return [], f"READ_ERROR({type(exc).__name__})"

    defined_funcs: set[str] = set()
    reexported_funcs: set[str] = set()
    explicit_all: list[str] | None = None

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defined_funcs.add(stmt.name)
        elif isinstance(stmt, ast.ImportFrom) and stmt.level > 0:
            target_path = _resolve_relative_module_path(hook_file, stmt.level, stmt.module)
            target_funcs = _collect_local_callable_names(target_path) if target_path else None
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                exported = alias.asname or alias.name
                if exported.startswith("_") or exported.isupper():
                    continue
                if target_funcs is None or alias.name in target_funcs:
                    reexported_funcs.add(exported)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "__all__":
                    parsed = _extract_string_list_constant(stmt.value)
                    if parsed is not None:
                        explicit_all = parsed

    candidates = defined_funcs | reexported_funcs
    if explicit_all is not None:
        all_set = set(explicit_all)
        public_funcs = [
            name for name in candidates
            if name in all_set and not name.startswith("_") and not name.isupper()
        ]
    else:
        public_funcs = [
            name for name in candidates
            if not name.startswith("_") and not name.isupper()
        ]

    priority_index = {name: idx for idx, name in enumerate(_PRIORITY_HOOKS)}
    public_funcs.sort(key=lambda n: (0 if n in priority_index else 1, priority_index.get(n, 999), n))
    return public_funcs, None


def _fmt_bool_cell(value: Any, *, present: bool) -> str:
    if not present or value is None:
        return "-"
    return "true" if bool(value) else "false"


def generate_plugin_matrix(root: Path) -> str:
    plugins_dir = root / "plugins"
    rows: list[str] = []
    if plugins_dir.is_dir():
        for entry in sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_dir() or entry.name.startswith((".", "_")):
                continue
            manifest_path = entry / "manifest.json"
            if not manifest_path.is_file():
                continue
            pid = entry.name
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(manifest, dict):
                    raise ValueError("manifest root must be dict")
            except Exception:
                rows.append(f"| `{pid}` | `INVALID_JSON` | - | - | - | - | - | - |")
                continue

            hooks_rel = str(manifest.get("hooks_module") or "core_hooks.py").strip() or "core_hooks.py"
            hook_names, hook_err = extract_core_hooks(entry / hooks_rel)
            if hook_err:
                hooks_cell = f"`{hook_err}`"
            elif hook_names:
                hooks_cell = ", ".join(f"`{h}`" for h in hook_names)
            else:
                hooks_cell = "-"

            extra_flags = [k for k in _EXTRA_BOOL_CAPS if manifest.get(k) is True]
            extra_cell = ", ".join(f"`{k}`" for k in extra_flags) if extra_flags else "-"

            scan_mode = f"`{manifest['scan_mode']}`" if "scan_mode" in manifest else "-"
            rows.append(
                "| "
                + " | ".join(
                    [
                        f"`{pid}`",
                        scan_mode,
                        _fmt_bool_cell(manifest.get("work_as_folder"), present="work_as_folder" in manifest),
                        _fmt_bool_cell(
                            manifest.get("supports_online_unfavorite"),
                            present="supports_online_unfavorite" in manifest,
                        ),
                        _fmt_bool_cell(
                            manifest.get("supports_move_favorite"),
                            present="supports_move_favorite" in manifest,
                        ),
                        _fmt_bool_cell(
                            manifest.get("unfavorite_cascades_favorite_folders"),
                            present="unfavorite_cascades_favorite_folders" in manifest,
                        ),
                        extra_cell,
                        hooks_cell,
                    ]
                )
                + " |"
            )

    lines = [
        "# Plugin Capability & Hook Matrix",
        "",
        "> Auto-generated by `python tools/gen_code_map.py`. Do not edit manually.",
        "",
        "| plugin_id | scan_mode | work_as_folder | online_unfav | move_fav | unfav_cascade | extra_caps | core_hooks |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :--- | :--- |",
        *rows,
        "",
    ]
    return "\n".join(lines)


# ============================================================================
# 2. 后端 HTTP 路由表 (docs/generated/routes_index.md)
# ============================================================================

def _is_path_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Name) and node.id == "path":
        return True
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "ctx"
        and node.attr == "path"
    ):
        return True
    return False


def _is_method_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Name) and node.id == "method":
        return True
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "ctx"
        and node.attr == "method"
    ):
        return True
    return False


def _extract_str_const(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _extract_methods_from_compare(node: ast.Compare) -> tuple[str, ...] | None:
    if len(node.ops) != 1 or len(node.comparators) != 1:
        return None
    if not _is_method_expr(node.left):
        return None
    op = node.ops[0]
    comp = node.comparators[0]
    if isinstance(op, ast.Eq):
        val = _extract_str_const(comp)
        if val and val.upper() in _HTTP_METHODS:
            return (val.upper(),)
    elif isinstance(op, ast.In):
        vals = _extract_string_list_constant(comp)
        if vals:
            methods = tuple(v.upper() for v in vals if v.upper() in _HTTP_METHODS)
            if methods:
                return methods
    return None


def _extract_guard_method(node: ast.If) -> tuple[str, ...] | None:
    """识别 `if ctx.method != "POST": return ...` 类早退守卫。"""
    if not node.body or not isinstance(node.body[-1], ast.Return):
        return None
    test = node.test
    if (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and len(test.comparators) == 1
        and _is_method_expr(test.left)
    ):
        op = test.ops[0]
        comp = test.comparators[0]
        if isinstance(op, ast.NotEq):
            val = _extract_str_const(comp)
            if val and val.upper() in _HTTP_METHODS:
                return (val.upper(),)
        elif isinstance(op, ast.NotIn):
            vals = _extract_string_list_constant(comp)
            if vals:
                methods = tuple(v.upper() for v in vals if v.upper() in _HTTP_METHODS)
                if methods:
                    return methods
    return None


def _flatten_and_clauses(expr: ast.AST) -> list[ast.AST]:
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.And):
        out: list[ast.AST] = []
        for v in expr.values:
            out.extend(_flatten_and_clauses(v))
        return out
    return [expr]


def _extract_group_call(expr: ast.AST) -> tuple[str, int] | None:
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "group"
        and isinstance(expr.func.value, ast.Name)
        and len(expr.args) == 1
        and isinstance(expr.args[0], ast.Constant)
        and isinstance(expr.args[0].value, int)
    ):
        return (expr.func.value.id, expr.args[0].value)
    return None


def _specialize_regex_action(pattern: str, action_val: str) -> str:
    """将 `(messages|chat|results|...)` 捕获组替换为命中的具体 action 路径，提升可读性。"""
    alternation_re = re.compile(r"\((?:[A-Za-z0-9_-]+\|)+[A-Za-z0-9_-]+\)")
    for m in alternation_re.finditer(pattern):
        options = m.group(0)[1:-1].split("|")
        if action_val in options:
            return pattern[: m.start()] + action_val + pattern[m.end() :]
    return f"{pattern} [action={action_val}]"


def _format_route_path(raw: str) -> str:
    if raw.startswith("^") or raw.endswith("$"):
        cleaned = raw.removeprefix("^").removesuffix("$")
        return cleaned
    return raw


def _collect_regex_constants(tree: ast.Module) -> dict[str, str]:
    regex_vars: dict[str, str] = {}
    for stmt in tree.body:
        if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
            continue
        target = stmt.targets[0]
        if not isinstance(target, ast.Name):
            continue
        val = stmt.value
        if (
            isinstance(val, ast.Call)
            and isinstance(val.func, ast.Attribute)
            and isinstance(val.func.value, ast.Name)
            and val.func.value.id == "re"
            and val.func.attr == "compile"
            and val.args
        ):
            pat = _extract_str_const(val.args[0])
            if pat:
                regex_vars[target.id] = pat
    return regex_vars


def _extract_routes_from_file(py_path: Path, rel_path: str) -> tuple[list[dict[str, Any]], str | None]:
    try:
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    except SyntaxError as exc:
        return [], f"{rel_path}: SYNTAX_ERROR(L{exc.lineno})"
    except (OSError, UnicodeDecodeError) as exc:
        return [], f"{rel_path}: READ_ERROR({type(exc).__name__})"

    regex_vars = _collect_regex_constants(tree)
    routes: list[dict[str, Any]] = []

    def walk_block(
        stmts: list[ast.stmt],
        func_name: str,
        match_vars: dict[str, str],
        action_vars: dict[str, str],
        inherited_path: str | None,
        inherited_methods: tuple[str, ...] | None,
    ) -> None:
        local_matches = dict(match_vars)
        local_actions = dict(action_vars)
        cur_methods = inherited_methods

        for stmt in stmts:
            # 1) 捕获 `m = _RE_XXX.match(path)` 与 `sid, action = m.group(1), m.group(2)`
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                tgt = stmt.targets[0]
                if (
                    isinstance(tgt, ast.Name)
                    and isinstance(stmt.value, ast.Call)
                    and isinstance(stmt.value.func, ast.Attribute)
                    and stmt.value.func.attr in ("match", "fullmatch")
                    and isinstance(stmt.value.func.value, ast.Name)
                    and stmt.value.func.value.id in regex_vars
                ):
                    local_matches[tgt.id] = regex_vars[stmt.value.func.value.id]
                    continue

                if isinstance(tgt, (ast.Tuple, ast.List)) and isinstance(stmt.value, (ast.Tuple, ast.List)):
                    for t_el, v_el in zip(tgt.elts, stmt.value.elts):
                        if isinstance(t_el, ast.Name):
                            grp = _extract_group_call(v_el)
                            if grp and grp[0] in local_matches:
                                local_actions[t_el.id] = local_matches[grp[0]]
                elif isinstance(tgt, ast.Name):
                    grp = _extract_group_call(stmt.value)
                    if grp and grp[0] in local_matches:
                        local_actions[tgt.id] = local_matches[grp[0]]
                continue

            if not isinstance(stmt, ast.If):
                continue

            # 2) 识别早退 method 守卫：`if ctx.method != "POST": return False`
            guard_methods = _extract_guard_method(stmt)
            if guard_methods is not None and not stmt.orelse:
                cur_methods = guard_methods
                continue

            # 3) 解析当前 if 条件中的 path / regex / method / action
            found_path: str | None = None
            found_methods: tuple[str, ...] | None = None
            found_action: tuple[str, str] | None = None  # (pattern, action_value)

            for clause in _flatten_and_clauses(stmt.test):
                if isinstance(clause, ast.Compare) and len(clause.ops) == 1 and len(clause.comparators) == 1:
                    if isinstance(clause.ops[0], ast.Eq) and _is_path_expr(clause.left):
                        p_val = _extract_str_const(clause.comparators[0])
                        if p_val:
                            found_path = p_val
                            continue
                    m_val = _extract_methods_from_compare(clause)
                    if m_val is not None:
                        found_methods = m_val
                        continue
                    if (
                        isinstance(clause.ops[0], ast.Eq)
                        and isinstance(clause.left, ast.Name)
                        and clause.left.id in local_actions
                    ):
                        a_val = _extract_str_const(clause.comparators[0])
                        if a_val:
                            found_action = (local_actions[clause.left.id], a_val)
                            continue
                elif isinstance(clause, ast.Name) and clause.id in local_matches:
                    found_path = local_matches[clause.id]

            eff_path = found_path or inherited_path
            if found_action is not None:
                eff_path = _specialize_regex_action(found_action[0], found_action[1])
            eff_methods = found_methods or cur_methods

            has_new_signal = bool(found_path or found_methods or found_action)
            if has_new_signal and eff_path and eff_methods:
                routes.append(
                    {
                        "methods": "/".join(eff_methods),
                        "path": _format_route_path(eff_path),
                        "file": rel_path,
                        "line": stmt.lineno,
                        "handler": func_name,
                    }
                )
            elif found_path or found_action:
                # 仅匹配了路径（如 `if path == "/api/settings":` 或 `if m_s:`），继续深入分支提取子方法
                walk_block(stmt.body, func_name, local_matches, local_actions, eff_path, cur_methods)
            else:
                # 其他普通条件（如 `if not plugin:`），保持继承上下文继续检查内部是否有路由
                walk_block(stmt.body, func_name, local_matches, local_actions, inherited_path, cur_methods)

            if stmt.orelse:
                walk_block(stmt.orelse, func_name, local_matches, local_actions, inherited_path, cur_methods)

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            walk_block(stmt.body, stmt.name, {}, {}, None, None)

    return routes, None


def generate_routes_index(root: Path) -> str:
    routes_dir = root / "core" / "routes"
    all_routes: list[dict[str, Any]] = []
    errors: list[str] = []

    if routes_dir.is_dir():
        py_files = sorted(
            (p for p in routes_dir.rglob("*.py") if "__pycache__" not in p.parts),
            key=lambda p: p.relative_to(root).as_posix().lower(),
        )
        for py_path in py_files:
            rel_path = py_path.relative_to(root).as_posix()
            file_routes, err = _extract_routes_from_file(py_path, rel_path)
            if err:
                errors.append(err)
            all_routes.extend(file_routes)

    rows = [
        f"| `{r['methods']}` | `{r['path']}` | `{r['file']}:L{r['line']}` | `{r['handler']}` |"
        for r in all_routes
    ]

    lines = [
        "# Backend HTTP Routes Index",
        "",
        "> Auto-generated by `python tools/gen_code_map.py`. Do not edit manually.",
        "",
        f"Total routes: **{len(all_routes)}**",
        "",
        "| Method | Path / Pattern | Location | Handler |",
        "| :--- | :--- | :--- | :--- |",
        *rows,
    ]
    if errors:
        lines.extend(["", "Parse warnings:", *(f"- `{e}`" for e in errors)])
    lines.append("")
    return "\n".join(lines)


# ============================================================================
# 3. 前端核心共享组件接线表 (docs/generated/ui_wiring.md)
# ============================================================================

def _to_kebab(pascal: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "-", pascal).lower()


def _strip_html_comments_preserve_lines(text: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        return "\n" * m.group(0).count("\n")

    return re.sub(r"<!--.*?-->", _repl, text, flags=re.DOTALL)


def _extract_vue_template(sfc_text: str) -> tuple[str, int] | None:
    """提取 Vue SFC 顶层 `<template>...</template>` 块及起始 1-based 行号。"""
    m_open = re.search(r"<template(?:\s[^>]*)?>", sfc_text)
    if not m_open:
        return None
    end_idx = sfc_text.rfind("</template>")
    if end_idx == -1 or end_idx < m_open.end():
        return None
    start_line = sfc_text[: m_open.end()].count("\n") + 1
    return sfc_text[m_open.end() : end_idx], start_line


def _scan_open_tag_end(text: str, start_pos: int) -> int:
    """引号感知扫描 HTML/Vue 开标签结束 `>` 位置（免疫属性值中的 `=>` 与 `>`）。"""
    quote: str | None = None
    i = start_pos
    n = len(text)
    while i < n:
        ch = text[i]
        if quote is not None:
            if ch == quote:
                quote = None
        else:
            if ch in ('"', "'"):
                quote = ch
            elif ch == ">":
                return i
        i += 1
    return -1


def _find_matching_close_tag(text: str, tag_name: str, after_open_end: int) -> int:
    """查找双标签的配对闭合标签起点（仅用于检测内部具名插槽）。"""
    close_pat = re.compile(rf"</\s*{re.escape(tag_name)}\s*>")
    m = close_pat.search(text, after_open_end)
    return m.start() if m else -1


def _parse_vue_tag_attributes(attr_src: str) -> tuple[list[str], list[str], list[str]]:
    """用引号感知词法器拆解 Vue 开标签属性为 (props, events, directives)。"""
    props: list[str] = []
    events: list[str] = []
    directives: list[str] = []

    i = 0
    n = len(attr_src)
    while i < n:
        while i < n and attr_src[i].isspace():
            i += 1
        if i >= n:
            break
        name_start = i
        while i < n and not attr_src[i].isspace() and attr_src[i] not in ("=", "/", ">"):
            i += 1
        raw_name = attr_src[name_start:i].strip()
        if not raw_name:
            i += 1
            continue

        # 跳过可选属性值（支持引号内包含任意字符与换行）
        while i < n and attr_src[i].isspace():
            i += 1
        if i < n and attr_src[i] == "=":
            i += 1
            while i < n and attr_src[i].isspace():
                i += 1
            if i < n and attr_src[i] in ('"', "'"):
                q = attr_src[i]
                i += 1
                while i < n and attr_src[i] != q:
                    i += 1
                if i < n:
                    i += 1
            else:
                while i < n and not attr_src[i].isspace():
                    i += 1

        if raw_name in _IGNORED_ATTRS:
            continue
        if raw_name in _STRUCTURAL_DIRECTIVES:
            directives.append(raw_name)
        elif raw_name.startswith("@"):
            events.append(raw_name)
        elif raw_name.startswith("v-on:"):
            events.append("@" + raw_name[5:])
        elif raw_name == "v-bind":
            props.append("v-bind")
        elif raw_name.startswith("v-bind:"):
            props.append(raw_name[7:])
        elif raw_name.startswith("v-model"):
            props.append(raw_name)
        elif raw_name.startswith(":"):
            props.append(raw_name[1:])
        elif raw_name.startswith("v-"):
            directives.append(raw_name)
        else:
            props.append(raw_name)

    return props, events, directives


def extract_component_mounts(
    vue_path: Path,
    rel_path: str,
    target_components: tuple[str, ...],
) -> list[dict[str, Any]]:
    try:
        sfc_text = vue_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []

    tpl = _extract_vue_template(sfc_text)
    if tpl is None:
        return []
    tpl_body, base_line = tpl
    cleaned = _strip_html_comments_preserve_lines(tpl_body)

    tag_to_canonical: dict[str, str] = {}
    for comp in target_components:
        tag_to_canonical[comp] = comp
        tag_to_canonical[_to_kebab(comp)] = comp

    tag_alternation = "|".join(re.escape(k) for k in sorted(tag_to_canonical, key=len, reverse=True))
    tag_open_re = re.compile(rf"<({tag_alternation})(?=[\s/>])")

    mounts: list[dict[str, Any]] = []
    for m in tag_open_re.finditer(cleaned):
        raw_tag = m.group(1)
        canonical = tag_to_canonical[raw_tag]
        end_gt = _scan_open_tag_end(cleaned, m.end())
        if end_gt == -1:
            continue

        line_no = base_line + cleaned[: m.start()].count("\n")
        inner = cleaned[m.end() : end_gt]
        self_closing = inner.rstrip().endswith("/")
        attr_src = inner.rstrip()[:-1] if self_closing else inner
        props, events, directives = _parse_vue_tag_attributes(attr_src)

        slots: list[str] = []
        if not self_closing:
            close_pos = _find_matching_close_tag(cleaned, raw_tag, end_gt + 1)
            if close_pos != -1:
                body_slice = cleaned[end_gt + 1 : close_pos]
                slots = sorted(set(re.findall(r"<template\s+#([A-Za-z0-9_:-]+)", body_slice)))

        mounts.append(
            {
                "component": canonical,
                "file": rel_path,
                "line": line_no,
                "self_closing": self_closing,
                "directives": directives,
                "slots": slots,
                "props": props,
                "events": events,
            }
        )
    return mounts


def generate_ui_wiring(
    root: Path,
    target_components: tuple[str, ...] = DEFAULT_TARGET_COMPONENTS,
) -> str:
    ui_src = root / "ui" / "src"
    mounts_by_comp: dict[str, list[dict[str, Any]]] = {c: [] for c in target_components}

    if ui_src.is_dir():
        vue_files = sorted(
            ui_src.rglob("*.vue"),
            key=lambda p: p.relative_to(root).as_posix().lower(),
        )
        for vue_path in vue_files:
            rel_path = vue_path.relative_to(root).as_posix()
            for item in extract_component_mounts(vue_path, rel_path, target_components):
                mounts_by_comp[item["component"]].append(item)

    rows: list[str] = []
    total_mounts = 0
    for comp in target_components:
        comp_mounts = mounts_by_comp[comp]
        total_mounts += len(comp_mounts)
        if not comp_mounts:
            rows.append(f"| `{comp}` | *(unmounted)* | - | - | - |")
            continue
        for item in comp_mounts:
            tags: list[str] = []
            if item["directives"]:
                tags.extend(item["directives"])
            if not item["self_closing"]:
                tags.append("paired")
            if item["slots"]:
                tags.extend(f"#{s}" for s in item["slots"])
            meta_cell = ", ".join(f"`{t}`" for t in tags) if tags else "-"
            props_cell = ", ".join(f"`{p}`" for p in item["props"]) if item["props"] else "-"
            events_cell = ", ".join(f"`{e}`" for e in item["events"]) if item["events"] else "-"
            rows.append(
                f"| `{comp}` | `{item['file']}:L{item['line']}` | {meta_cell} | {props_cell} | {events_cell} |"
            )

    lines = [
        "# UI Shared Component Wiring Index",
        "",
        "> Auto-generated by `python tools/gen_code_map.py`. Do not edit manually.",
        "",
        f"Tracked components: **{len(target_components)}** | Mounts: **{total_mounts}**",
        "",
        "| Component | Mounted At | Cond / Slots | Props | Events |",
        "| :--- | :--- | :--- | :--- | :--- |",
        *rows,
        "",
    ]
    return "\n".join(lines)


# ============================================================================
# 4. 原子写盘与 CLI 入口
# ============================================================================

def build_all_maps(
    root: Path,
    target_components: tuple[str, ...] = DEFAULT_TARGET_COMPONENTS,
) -> dict[str, str]:
    return {
        "plugin_matrix.md": generate_plugin_matrix(root),
        "routes_index.md": generate_routes_index(root),
        "ui_wiring.md": generate_ui_wiring(root, target_components=target_components),
        "file_index.md": generate_file_index(root),
        "contracts_toc.md": generate_contracts_toc(root),
    }


def _atomic_write_text(path: Path, content: str) -> bool:
    """仅当内容变化时，通过 .tmp + os.replace 原子写入 UTF-8 (LF) 文本。"""
    if path.is_file():
        try:
            if path.read_text(encoding="utf-8") == content:
                return False
        except OSError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return True


def sync_code_maps(
    root: Path,
    *,
    check_only: bool = False,
    target_components: tuple[str, ...] = DEFAULT_TARGET_COMPONENTS,
) -> tuple[bool, list[str]]:
    """生成或校验 docs/generated/*.md。返回 (is_clean_or_ok, changed_or_drifted_relpaths)。"""
    out_dir = root / "docs" / "generated"
    generated = build_all_maps(root, target_components=target_components)
    changed: list[str] = []

    for filename, expected in generated.items():
        target = out_dir / filename
        rel = target.relative_to(root).as_posix()
        if check_only:
            if not target.is_file():
                changed.append(f"{rel} (missing)")
                continue
            try:
                actual = target.read_text(encoding="utf-8")
            except OSError:
                changed.append(f"{rel} (unreadable)")
                continue
            if actual != expected:
                changed.append(f"{rel} (drifted)")
        else:
            if _atomic_write_text(target, expected):
                changed.append(rel)

    if check_only:
        return len(changed) == 0, changed
    return True, changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate or verify PhanesDB docs/generated code maps.")
    parser.add_argument(
        "--root",
        type=Path,
        default=PROJECT_ROOT,
        help="Repository root directory (default: PhanesDB project root).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify docs/generated/*.md are up-to-date without writing files (exit 1 on drift).",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()

    ok, items = sync_code_maps(root, check_only=args.check)
    if args.check:
        if ok:
            print("[gen_code_map] OK: docs/generated/*.md are up-to-date.")
            return 0
        print("[gen_code_map] DRIFT detected in docs/generated:")
        for item in items:
            print(f"  - {item}")
        print("Run `python tools/gen_code_map.py` to refresh.")
        return 1

    if items:
        print(f"[gen_code_map] Updated {len(items)} file(s):")
        for item in items:
            print(f"  - {item}")
    else:
        print("[gen_code_map] All docs/generated/*.md already up-to-date.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
