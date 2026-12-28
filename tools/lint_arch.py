"""PhanesDB 静态架构门禁（索引/站点/规则/角色/裸拷贝/主题色/依赖/私有直访/巨石）。

无第三方依赖，集中执行 9 项机械门禁：
1. 生成索引零漂移校验（复用 tools/gen_code_map.py --check）
2. 站点硬编码回流与反向依赖守卫（core/ 与 ui/src/，排除 hunter 与历史基线）
3. 规则目录洁净度与体积上限校验（.agents/rules/ 仅保留 AGENTS.md 且 <= 8 KB）
4. 单文件职责摘要完整性提示（缺失 docstring / @role 注释时逐行提示）
5. 裸文件拷贝禁令（core/ 与 plugins/ 拦截 shutil.copy*，排除 core/plugin_sdk.py）
6. 主题硬编码色与 var(--x) 注册表存在性校验（ui/src、ui/index.html、plugins/*、host/*.cs）
7. 前后端依赖环、单向分层边界、跨插件导入与 core/ sys.path 篡改校验
8. 路由层私有成员直访棘轮校验（core/routes/**/*.py）
9. 红灯巨石文件棘轮校验（禁止新增 >700 行与存量膨胀 >基线+50）

用法：
  python tools/lint_arch.py
  python tools/lint_arch.py --strict-roles
  python tools/lint_arch.py --root /path/to/repo --skip-code-map
"""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys
from typing import Iterator

PROJECT_ROOT = Path(__file__).resolve().parent.parent

if __package__:
    from . import code_map_indexers, gen_code_map, lint_colors, lint_modularity
else:
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    from tools import code_map_indexers, gen_code_map, lint_colors, lint_modularity

COLOR_DEF_WHITELIST_FILES = lint_colors.COLOR_DEF_WHITELIST_FILES
COLOR_DEF_WHITELIST_PREFIXES = lint_colors.COLOR_DEF_WHITELIST_PREFIXES
ALLOWED_PLUGIN_BADGE_TONES = lint_colors.ALLOWED_PLUGIN_BADGE_TONES

RULES_MAX_BYTES: int = 8 * 1024
DEFAULT_SITE_IDS: frozenset[str] = frozenset({"twitter", "pixiv", "douyin", "ehentai", "jmcomic"})
EXEMPT_SITE_IDS: frozenset[str] = frozenset({"hunter"})
EXCLUDED_SUBDIRS: frozenset[str] = frozenset(
    {"__pycache__", "node_modules", "dist", "data", "hunter", ".git", ".venv"}
)
RAW_COPY_EXCLUDED_SUBDIRS: frozenset[str] = frozenset(
    {"__pycache__", "node_modules", "dist", "data", ".git", ".venv"}
)
RAW_COPY_FUNCS: frozenset[str] = frozenset({"copy", "copy2", "copyfile", "copytree"})
RAW_COPY_EXEMPT_FILES: frozenset[str] = frozenset({"core/plugin_sdk.py"})
_NOQA_RAW_COPY_RE = re.compile(r"#\s*noqa\s*:\s*raw-copy\b", re.IGNORECASE)
UI_EXTENSIONS: frozenset[str] = frozenset({".ts", ".tsx", ".js", ".jsx", ".vue"})

# 历史站点硬编码基线（棘轮表：只减不增；任何新文件或超出配额的新增引用均会被直接阻断）
BASELINE_ALLOWLIST: dict[str, int] = {
    "core/thumbs/service.py": 1,
    "ui/src/components/CatsMonitorPanel.vue": 8,
    "ui/src/components/DetailView.vue": 1,
    "ui/src/components/artist/ArtistFolderHeader.vue": 7,
    "ui/src/components/detail/DetailMetaSection.vue": 10,
    "ui/src/components/gallery/CreatorGalleryRow.vue": 3,
    "ui/src/composables/useArtistBatchedLoader.ts": 2,
    "ui/src/composables/useNavHistory.ts": 1,
    "ui/src/utils/detailMetaText.ts": 6,
}

_VUE_STYLE_RE = re.compile(r"<style\b[^>]*>.*?</style>", re.IGNORECASE | re.DOTALL)
_JS_COMMENT_OR_STRING_RE = re.compile(
    r"<!--.*?-->|/\*.*?\*/|//[^\n]*|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`",
    re.DOTALL,
)
_FALLBACK_IDENT_HINTS: tuple[str, ...] = ("source", "src", "plugin", "site")


@dataclass(frozen=True)
class LintIssue:
    severity: str  # "error" | "warning" | "info"
    rule: str
    path: str
    message: str
    line: int | None = None

    def format_line(self) -> str:
        loc = f"{self.path}:{self.line}" if self.line is not None else self.path
        return f"  [{self.severity.upper()}][{self.rule}] {loc} - {self.message}"


@dataclass(frozen=True)
class SiteHit:
    relpath: str
    line: int
    kind: str  # "site-branch" | "site-fallback" | "site-includes"
    site: str
    snippet: str = ""


def _iter_files(
    base_dir: Path,
    extensions: frozenset[str],
    *,
    excluded_subdirs: frozenset[str] = EXCLUDED_SUBDIRS,
) -> Iterator[Path]:
    if not base_dir.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(base_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in excluded_subdirs and not d.startswith("."))
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            fp = Path(dirpath) / fname
            if fp.suffix.lower() in extensions:
                yield fp


def discover_site_ids(root: Path) -> frozenset[str]:
    """合并默认已知站点 ID 与 plugins/*/manifest.json 声明的插件 ID（排除 hunter）。"""
    discovered = set(DEFAULT_SITE_IDS)
    plugins_dir = root / "plugins"
    if plugins_dir.is_dir():
        for entry in sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower()):
            manifest_path = entry / "manifest.json"
            if not entry.is_dir() or entry.name.startswith(".") or not manifest_path.is_file():
                continue
            pid = entry.name.strip().lower()
            try:
                data = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("id"), str) and data["id"].strip():
                    pid = data["id"].strip().lower()
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                pass
            if pid:
                discovered.add(pid)
    return frozenset(s for s in discovered if s not in EXEMPT_SITE_IDS)


def check_code_map_drift(root: Path) -> list[LintIssue]:
    """复用 gen_code_map --check 校验 docs/generated/*.md 零漂移。"""
    ok, items = gen_code_map.sync_code_maps(root, check_only=True)
    if ok:
        return []
    return [
        LintIssue("error", "code-map-drift", item.split(" ", 1)[0], f"{item}（请运行 python tools/gen_code_map.py 刷新）")
        for item in items
    ]


def check_rules_dir(root: Path, *, max_bytes: int = RULES_MAX_BYTES) -> list[LintIssue]:
    """校验 .agents/rules/ 仅包含 AGENTS.md 且体积不超过 max_bytes。"""
    rules_dir = root / ".agents" / "rules"
    if not rules_dir.is_dir():
        return [LintIssue("error", "rules-dir-missing", ".agents/rules", "缺少 .agents/rules 目录")]

    issues: list[LintIssue] = []
    for entry in sorted(rules_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.name != "AGENTS.md":
            rel = entry.relative_to(root).as_posix()
            issues.append(
                LintIssue("error", "rules-dir-extra", rel, ".agents/rules/ 仅允许保留 AGENTS.md，请将专题/参考文档迁至 docs/")
            )

    agents_file = rules_dir / "AGENTS.md"
    if not agents_file.is_file():
        issues.append(LintIssue("error", "rules-agents-missing", ".agents/rules/AGENTS.md", "缺少常驻规则文件 AGENTS.md"))
        return issues

    size = agents_file.stat().st_size
    if size > max_bytes:
        issues.append(
            LintIssue(
                "error",
                "rules-agents-size",
                ".agents/rules/AGENTS.md",
                f"体积 {size} B 超过上限 {max_bytes} B（{max_bytes // 1024} KB），请将低频规则迁入 docs/guides/",
            )
        )
    return issues


def _extract_site_literal(node: ast.AST, site_ids: frozenset[str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        lowered = node.value.strip().lower()
        if lowered in site_ids:
            return lowered
    return None


def _expr_looks_like_source_ref(node: ast.AST) -> bool:
    name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""
    low = name.lower()
    return bool(low) and any(hint in low for hint in _FALLBACK_IDENT_HINTS)


def _scan_python_file(fp: Path, relpath: str, site_ids: frozenset[str]) -> tuple[list[LintIssue], list[SiteHit]]:
    """扫描 core/**/*.py：拦截反向 import plugins 与站点硬编码分支/静默回退。"""
    try:
        text = fp.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [LintIssue("error", "read-error", relpath, f"无法读取源码文件：{exc}")], []

    lines = text.splitlines()
    try:
        tree = ast.parse(text, filename=relpath)
    except SyntaxError:
        return _scan_python_regex_fallback(lines, relpath, site_ids)

    import_issues: list[LintIssue] = []
    hits: list[SiteHit] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "plugins" or alias.name.startswith("plugins."):
                    import_issues.append(
                        LintIssue("error", "core-import-plugins", relpath, f"严禁 core/ 静态反向导入插件模块: import {alias.name}", node.lineno)
                    )
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level == 0 and (mod == "plugins" or mod.startswith("plugins.")):
                import_issues.append(
                    LintIssue("error", "core-import-plugins", relpath, f"严禁 core/ 静态反向导入插件模块: from {mod} import ...", node.lineno)
                )
        elif isinstance(node, ast.Compare):
            if not any(isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn)) for op in node.ops):
                continue
            snippet = lines[node.lineno - 1].strip() if 0 < node.lineno <= len(lines) else ""
            for operand in (node.left, *node.comparators):
                site = _extract_site_literal(operand, site_ids)
                if site:
                    hits.append(SiteHit(relpath, node.lineno, "site-branch", site, snippet))
                elif isinstance(operand, (ast.Tuple, ast.List, ast.Set)):
                    for elt in operand.elts:
                        elt_site = _extract_site_literal(elt, site_ids)
                        if elt_site:
                            hits.append(SiteHit(relpath, node.lineno, "site-branch", elt_site, snippet))
        elif isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            snippet = lines[node.lineno - 1].strip() if 0 < node.lineno <= len(lines) else ""
            for value in node.values[1:]:
                site = _extract_site_literal(value, site_ids)
                if site:
                    hits.append(SiteHit(relpath, node.lineno, "site-fallback", site, snippet))
        elif isinstance(node, ast.IfExp):
            site = _extract_site_literal(node.orelse, site_ids)
            if site and _expr_looks_like_source_ref(node.test):
                snippet = lines[node.lineno - 1].strip() if 0 < node.lineno <= len(lines) else ""
                hits.append(SiteHit(relpath, node.lineno, "site-fallback", site, snippet))
    return import_issues, hits


def _scan_python_regex_fallback(
    lines: list[str], relpath: str, site_ids: frozenset[str]
) -> tuple[list[LintIssue], list[SiteHit]]:
    import_issues: list[LintIssue] = []
    hits: list[SiteHit] = []
    site_alt = "|".join(re.escape(s) for s in sorted(site_ids))
    imp_re = re.compile(r"^\s*(?:from|import)\s+plugins(?:\.|\b)")
    cmp_re = re.compile(rf"(?:==|!=)\s*['\"]({site_alt})['\"]|['\"]({site_alt})['\"]\s*(?:==|!=)", re.IGNORECASE)
    or_re = re.compile(rf"\bor\s+['\"]({site_alt})['\"]", re.IGNORECASE)

    for idx, line in enumerate(lines, 1):
        code = line.split("#", 1)[0]
        if imp_re.search(code):
            import_issues.append(LintIssue("error", "core-import-plugins", relpath, "严禁 core/ 静态反向导入插件模块", idx))
        for m in cmp_re.finditer(code):
            hits.append(SiteHit(relpath, idx, "site-branch", (m.group(1) or m.group(2) or "").lower(), line.strip()))
        for m in or_re.finditer(code):
            hits.append(SiteHit(relpath, idx, "site-fallback", m.group(1).lower(), line.strip()))
    return import_issues, hits


def _strip_ui_comments_and_styles(text: str, *, is_vue: bool) -> str:
    """移除 Vue <style> 块与 HTML/JS 注释，同时保留精确换行数以维持行号对齐。"""
    if is_vue:
        text = _VUE_STYLE_RE.sub(lambda m: "\n" * m.group(0).count("\n"), text)

    def _replace_token(match: re.Match[str]) -> str:
        token = match.group(0)
        return "\n" * token.count("\n") if token.startswith(("<!--", "/*", "//")) else token

    return _JS_COMMENT_OR_STRING_RE.sub(_replace_token, text)


def _compile_ui_patterns(site_ids: frozenset[str]) -> tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str]]:
    site_alt = "|".join(re.escape(s) for s in sorted(site_ids))
    cmp_re = re.compile(
        rf"(?:===|!==|==|!=)\s*['\"]({site_alt})['\"]|['\"]({site_alt})['\"]\s*(?:===|!==|==|!=)", re.IGNORECASE
    )
    fallback_re = re.compile(rf"(?:\|\||\?\?)\s*['\"]({site_alt})['\"]", re.IGNORECASE)
    includes_re = re.compile(rf"\[[^\]]*['\"]({site_alt})['\"][^\]]*\]\s*\.\s*includes\s*\(", re.IGNORECASE)
    return cmp_re, fallback_re, includes_re


def _scan_ui_file(
    fp: Path, relpath: str, patterns: tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str]]
) -> list[SiteHit]:
    """扫描 ui/src/**/*.{ts,tsx,js,jsx,vue} 中的站点硬编码比较、回退与集合判断。"""
    try:
        raw_text = fp.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    raw_lines = raw_text.splitlines()
    cleaned = _strip_ui_comments_and_styles(raw_text, is_vue=fp.suffix.lower() == ".vue")
    cmp_re, fallback_re, includes_re = patterns
    hits: list[SiteHit] = []
    for idx, line in enumerate(cleaned.splitlines(), 1):
        snippet = raw_lines[idx - 1].strip() if idx <= len(raw_lines) else line.strip()
        for m in cmp_re.finditer(line):
            hits.append(SiteHit(relpath, idx, "site-branch", (m.group(1) or m.group(2) or "").lower(), snippet))
        for m in fallback_re.finditer(line):
            hits.append(SiteHit(relpath, idx, "site-fallback", m.group(1).lower(), snippet))
        for m in includes_re.finditer(line):
            hits.append(SiteHit(relpath, idx, "site-includes", m.group(1).lower(), snippet))
    return hits


def check_site_hardcoding(root: Path, *, baseline: dict[str, int] | None = None) -> list[LintIssue]:
    """扫描 core/ 与 ui/src/，拦截新增站点硬编码分支、静默回退与 core 反向导入 plugins。"""
    allowlist = BASELINE_ALLOWLIST if baseline is None else baseline
    site_ids = discover_site_ids(root)
    issues: list[LintIssue] = []
    hits_by_file: dict[str, list[SiteHit]] = defaultdict(list)

    for fp in _iter_files(root / "core", frozenset({".py"})):
        rel = fp.relative_to(root).as_posix()
        imp_issues, py_hits = _scan_python_file(fp, rel, site_ids)
        issues.extend(imp_issues)
        if py_hits:
            hits_by_file[rel].extend(py_hits)

    ui_patterns = _compile_ui_patterns(site_ids)
    for fp in _iter_files(root / "ui" / "src", UI_EXTENSIONS):
        rel = fp.relative_to(root).as_posix()
        ui_hits = _scan_ui_file(fp, rel, ui_patterns)
        if ui_hits:
            hits_by_file[rel].extend(ui_hits)

    for rel in sorted(hits_by_file):
        file_hits = hits_by_file[rel]
        allowed = allowlist.get(rel, 0)
        if len(file_hits) > allowed:
            preview = ", ".join(f"L{h.line}({h.kind}:{h.site})" for h in file_hits[:5])
            extra = f" 等共 {len(file_hits)} 处" if len(file_hits) > 5 else ""
            issues.append(
                LintIssue(
                    "error",
                    "site-hardcoding",
                    rel,
                    f"检测到 {len(file_hits)} 处站点硬编码（允许基线 {allowed}）：{preview}{extra}；请改用 manifest 能力或 core_hooks",
                    file_hits[0].line,
                )
            )

    for rel, allowed in sorted(allowlist.items()):
        if not (root / rel).is_file():
            continue
        actual = len(hits_by_file.get(rel, ()))
        if actual < allowed:
            issues.append(
                LintIssue("info", "baseline-tightenable", rel, f"站点硬编码已减少（当前 {actual} < 基线 {allowed}），可收紧 BASELINE_ALLOWLIST")
            )
    return issues


def _line_has_noqa_raw_copy(lines: list[str], start_line: int, end_line: int | None) -> bool:
    hi = end_line if isinstance(end_line, int) and end_line >= start_line else start_line
    for ln in range(max(1, start_line), min(len(lines), hi) + 1):
        if _NOQA_RAW_COPY_RE.search(lines[ln - 1]):
            return True
    return False


def _scan_raw_file_copy(fp: Path, relpath: str) -> list[LintIssue]:
    """AST 级扫描单个 Python 文件中的裸 shutil.copy/copy2/copyfile/copytree 调用。"""
    try:
        text = fp.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [LintIssue("error", "read-error", relpath, f"无法读取源码文件：{exc}")]

    lines = text.splitlines()
    try:
        tree = ast.parse(text, filename=relpath)
    except SyntaxError:
        return []

    shutil_aliases: set[str] = set()
    direct_copy_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "shutil":
                    shutil_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module == "shutil":
                for alias in node.names:
                    if alias.name in RAW_COPY_FUNCS:
                        direct_copy_aliases[alias.asname or alias.name] = alias.name

    if not shutil_aliases and not direct_copy_aliases:
        return []

    issues: list[LintIssue] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        matched_fn: str | None = None
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in shutil_aliases
            and node.func.attr in RAW_COPY_FUNCS
        ):
            matched_fn = node.func.attr
        elif isinstance(node.func, ast.Name) and node.func.id in direct_copy_aliases:
            matched_fn = direct_copy_aliases[node.func.id]

        if not matched_fn:
            continue
        if _line_has_noqa_raw_copy(lines, node.lineno, getattr(node, "end_lineno", None)):
            continue
        issues.append(
            LintIssue(
                "error",
                "no-raw-file-copy",
                relpath,
                f"禁止裸调 shutil.{matched_fn}，请改用 core.plugin_sdk 统一原子原语（或单行 # noqa: raw-copy 显式豁免）",
                node.lineno,
            )
        )
    return issues


def check_no_raw_file_copy(root: Path) -> list[LintIssue]:
    """扫描 core/ 与 plugins/（排除 core/plugin_sdk.py 与 tools/），拦截裸 shutil.copy* 调用。"""
    issues: list[LintIssue] = []
    for subdir in ("core", "plugins"):
        for fp in _iter_files(root / subdir, frozenset({".py"}), excluded_subdirs=RAW_COPY_EXCLUDED_SUBDIRS):
            rel = fp.relative_to(root).as_posix()
            if rel in RAW_COPY_EXEMPT_FILES:
                continue
            issues.extend(_scan_raw_file_copy(fp, rel))
    return issues


def check_missing_roles(root: Path) -> list[LintIssue]:
    """检查所有受索引源码文件是否具备 docstring / @role 摘要（缺失时输出提示）。"""
    legacy_roles = code_map_indexers._load_legacy_roles(root)
    issues: list[LintIssue] = []
    for fp in code_map_indexers._collect_source_files(root):
        rel = fp.relative_to(root).as_posix()
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if code_map_indexers.extract_file_role(fp, text, legacy_roles, rel) == "-":
            hint = "顶部添加模块 docstring 首行" if fp.suffix.lower() in {".py", ".pyw"} else "顶部添加 @role 注释"
            issues.append(LintIssue("warning", "missing-role", rel, f"缺少文件职责摘要（请{hint}，详见 docs/guides/modularization.md）"))
    return issues


def check_hardcoded_colors(
    root: Path,
    *,
    check_vars: bool = True,
    check_host_defaults: bool = True,
) -> list[LintIssue]:
    """全仓零豁免扫描 ui/index.html、ui/src、plugins/*、host/*.cs，拦截硬编码色、未注册 var(--x) 与宿主默认漂移。"""
    findings = lint_colors.check_hardcoded_colors(
        root,
        check_vars=check_vars,
        check_host_defaults=check_host_defaults,
    )
    return [LintIssue(f.severity, f.rule, f.path, f.message, f.line) for f in findings]


def check_css_var_references(root: Path) -> list[LintIssue]:
    """校验 tokens.css ↔ tokenRegistry.ts 同步及全仓 var(--x) 引用存在性。"""
    findings = lint_colors.check_css_var_references(root)
    return [LintIssue(f.severity, f.rule, f.path, f.message, f.line) for f in findings]


def check_dependency_boundaries(
    root: Path,
    *,
    py_cycle_baseline: frozenset[tuple[str, ...]] | None = None,
    core_syspath_baseline: dict[str, int] | None = None,
) -> list[LintIssue]:
    """检查前后端循环依赖、单向分层边界、跨插件导入与 core/ sys.path 篡改。"""
    findings = lint_modularity.check_dependency_boundaries(
        root,
        py_cycle_baseline=py_cycle_baseline,
        core_syspath_baseline=core_syspath_baseline,
    )
    return [LintIssue(f.severity, f.rule, f.path, f.message, f.line) for f in findings]


def check_route_private_access(root: Path, *, baseline: dict[str, int] | None = None) -> list[LintIssue]:
    """检查 core/routes/**/*.py 对 srv/server/db/pm/plugin_manager/hub 私有成员直访。"""
    findings = lint_modularity.check_route_private_access(root, baseline=baseline)
    return [LintIssue(f.severity, f.rule, f.path, f.message, f.line) for f in findings]


def check_red_monoliths(
    root: Path,
    *,
    baseline: dict[str, int] | None = None,
    growth_tolerance: int = 50,
) -> list[LintIssue]:
    """检查新增红灯巨石与存量红灯巨石行数膨胀棘轮。"""
    findings = lint_modularity.check_red_monoliths(root, baseline=baseline, growth_tolerance=growth_tolerance)
    return [LintIssue(f.severity, f.rule, f.path, f.message, f.line) for f in findings]


def run_lint(
    root: Path,
    *,
    skip_code_map: bool = False,
    strict_roles: bool = False,
    max_rules_bytes: int = RULES_MAX_BYTES,
    baseline: dict[str, int] | None = None,
) -> tuple[bool, list[LintIssue]]:
    """执行全部架构门禁检查，返回 (passed, issues)。"""
    issues: list[LintIssue] = []
    if not skip_code_map:
        issues.extend(check_code_map_drift(root))
    issues.extend(check_rules_dir(root, max_bytes=max_rules_bytes))
    issues.extend(check_site_hardcoding(root, baseline=baseline))
    issues.extend(check_hardcoded_colors(root))
    issues.extend(check_no_raw_file_copy(root))
    issues.extend(check_missing_roles(root))
    issues.extend(check_dependency_boundaries(root))
    issues.extend(check_route_private_access(root))
    issues.extend(check_red_monoliths(root))

    has_error = any(i.severity == "error" for i in issues)
    if strict_roles and any(i.rule == "missing-role" for i in issues):
        has_error = True
    return not has_error, issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run PhanesDB static architecture lint checks.")
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT, help="Repository root directory.")
    parser.add_argument("--skip-code-map", action="store_true", help="Skip docs/generated/*.md drift check.")
    parser.add_argument("--strict-roles", action="store_true", help="Treat missing docstring / @role as errors.")
    parser.add_argument("--max-rules-bytes", type=int, default=RULES_MAX_BYTES, help="Max AGENTS.md size in bytes.")
    args = parser.parse_args(argv)

    passed, issues = run_lint(
        args.root.resolve(),
        skip_code_map=args.skip_code_map,
        strict_roles=args.strict_roles,
        max_rules_bytes=args.max_rules_bytes,
    )
    errors = [i for i in issues if i.severity == "error"]
    warnings = [i for i in issues if i.severity == "warning"]
    infos = [i for i in issues if i.severity == "info"]

    for issue in (*errors, *warnings, *infos):
        print(issue.format_line())

    tag = "OK" if passed else "FAILED"
    print(f"[lint_arch] {tag}: {len(errors)} error(s), {len(warnings)} warning(s), {len(infos)} info(s).")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
