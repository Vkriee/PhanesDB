"""PhanesDB 颜色硬编码与 CSS Token 引用存在性静态门禁 (tools/lint_colors.py)。

无第三方依赖，复用 tools/color_audit_parsers.py 解析原语，提供四项机械门禁：
1. 全仓零豁免硬编码字面量色拦截（扫描 ui/index.html、ui/src、plugins/* 含静态 JSON
   manifest/config_schema/default_config.json 及 host/*.cs），仅放行 transparent/currentColor/inherit
   与三处定义处白名单（ui/src/styles/tokens.css、ui/src/theme/tokenRegistry.ts + presets/、
   host/ThemeDefaults.cs）；阶段 4 已清零全部历史基线并移除基线豁免机制。
2. var(--x) 注册表存在性校验与 tokens.css ↔ tokenRegistry.ts 双向同步校验，
   防拼写错误与废弃变量（如 --*-rgb）静默回流（同时覆盖 plugins/* UI 文件）。
3. host/ThemeDefaults.cs 与默认预设 + tokenRegistry.ts 漂移校验。
4. plugins/*/manifest.json 语义 badge_tone 枚举校验（杜绝色值或非法枚举值混入）。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import Iterator

if __package__:
    from . import color_audit_parsers as cap
    from . import gen_host_theme_defaults as host_defaults_gen
else:
    import color_audit_parsers as cap  # type: ignore[no-redef]
    import gen_host_theme_defaults as host_defaults_gen  # type: ignore[no-redef]

EXCLUDED_DIRS: frozenset[str] = frozenset(
    {"__pycache__", "node_modules", "dist", "data", ".git", ".venv", "__tests__"}
)
COLOR_SCAN_EXTS: frozenset[str] = frozenset(
    {".vue", ".css", ".ts", ".tsx", ".js", ".jsx", ".html", ".cs"}
)
VAR_SCAN_EXTS: frozenset[str] = frozenset(
    {".vue", ".css", ".ts", ".tsx", ".js", ".jsx", ".html"}
)
_TEST_FILE_RE = re.compile(r"\.(?:test|spec)\.[a-z0-9]+$", re.IGNORECASE)

# 合法「定义处」白名单（仅允许定义字面量色值，严禁向此表添加业务文件）
COLOR_DEF_WHITELIST_FILES: frozenset[str] = frozenset(
    {
        "ui/src/styles/tokens.css",
        "ui/src/theme/tokenRegistry.ts",
        "host/ThemeDefaults.cs",
    }
)
COLOR_DEF_WHITELIST_PREFIXES: tuple[str, ...] = (
    "ui/src/theme/presets/",
)

PLUGIN_STATIC_JSON_NAMES: tuple[str, ...] = ("manifest.json", "config_schema.json", "default_config.json")
# 插件 manifest.json 合法的语义徽章角色枚举（严禁写入具体色值）
ALLOWED_PLUGIN_BADGE_TONES: frozenset[str] = frozenset(
    {"accent", "info", "warning", "danger", "purple"}
)

# 合法全局系统/种子 CSS 变量（非 TOKEN_REGISTRY 颜色条目，但允许全局 var() 引用）
SYSTEM_CSS_VARS: frozenset[str] = frozenset(
    {
        "--seed-accent",
        "--seed-neutral",
        "--app-bg-opacity",
        "--font-scale",
    }
)

_REGISTRY_TOKEN_RE = re.compile(r"\bname\s*:\s*['\"](--[a-zA-Z0-9_-]+)['\"]")
_CSS_DEF_RE = re.compile(r"(?<![a-zA-Z0-9_-])(--[a-zA-Z0-9_-]+)\s*:")
_JS_LOCAL_VAR_DEF_RE = re.compile(
    r"(?:['\"](--[a-zA-Z0-9_-]+)['\"]\s*:|setProperty\s*\(\s*['\"](--[a-zA-Z0-9_-]+)['\"])"
)
_CSS_VAR_REF_RE = re.compile(r"\bvar\(\s*(--[a-zA-Z0-9_-]+)")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_TEMPLATE_INTERP_RE = re.compile(r"\$\{[^}]*\}")
_STRING_LIT_RE = re.compile(r"(\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`)", re.DOTALL)
_PROP_BEFORE_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)\s*[:=]\s*$")
_CS_NUMERIC_ARG_RE = re.compile(r"^(?:0x[0-9a-fA-F]+u?|\d+u?|[+\-*/|&<>() \t~]+)$")


@dataclass(frozen=True)
class ColorFinding:
    severity: str  # "error" | "warning" | "info"
    rule: str
    path: str
    message: str
    line: int | None = None


def _is_test_file(rel: str) -> bool:
    parts = rel.split("/")
    if "__tests__" in parts:
        return True
    return bool(_TEST_FILE_RE.search(parts[-1]))


def _is_color_def_whitelisted(rel: str) -> bool:
    if rel in COLOR_DEF_WHITELIST_FILES:
        return True
    return any(rel.startswith(prefix) for prefix in COLOR_DEF_WHITELIST_PREFIXES)


def _iter_targets(root: Path, extensions: frozenset[str], *, include_host: bool) -> Iterator[tuple[Path, str]]:
    ui_index = root / "ui" / "index.html"
    if ui_index.is_file() and ".html" in extensions:
        yield ui_index, "ui_html"

    roots: list[tuple[str, str]] = [("ui/src", "ui_src"), ("plugins", "plugins")]
    if include_host:
        roots.append(("host", "host_cs"))

    for base_rel, area in roots:
        base = root / base_rel
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS and not d.startswith("."))
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                fp = Path(dirpath) / fname
                if fp.suffix.lower() not in extensions:
                    continue
                rel = fp.relative_to(root).as_posix()
                if _is_test_file(rel):
                    continue
                yield fp, area

    if include_host and (plugins_dir := root / "plugins").is_dir():
        for entry in sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            entry_res, runtime_cfg, seen = entry.resolve(), (entry / "config.json").resolve(), set()
            cands = list(PLUGIN_STATIC_JSON_NAMES)
            if (manifest := entry / "manifest.json").is_file():
                try:
                    data = json.loads(manifest.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        cands += [v.strip() for k in ("schema_file", "default_config_file") if isinstance((v := data.get(k)), str) and v.strip()]
                except (OSError, ValueError):
                    pass
            for raw in cands:
                cr = (entry / raw).resolve()
                if cr == runtime_cfg or cr in seen or cr.suffix.lower() != ".json" or not cr.is_relative_to(entry_res) or not cr.is_file():
                    continue
                rel_entry = cr.relative_to(entry_res)
                if not any(p in EXCLUDED_DIRS or p.startswith(".") for p in rel_entry.parts):
                    seen.add(cr)
                    yield entry / rel_entry, "plugins"


def _is_dynamic_template_color_expr(raw: str) -> bool:
    """判断脚本里的 rgba(${r}, ${g}, ${b}, ${a}) 是否为纯动态变量序列化器（无写死色值）。"""
    if "${" not in raw:
        return False
    m = re.match(r"^[a-zA-Z]+\s*\((.*)\)$", raw.strip(), re.DOTALL)
    if not m:
        return False
    stripped = _TEMPLATE_INTERP_RE.sub("", m.group(1))
    return not re.search(r"\d", stripped)


def _scan_script_colors(rel: str, area: str, src: str, start_line: int) -> list[cap.ColorHit]:
    """扫描 TS/JS/<script> 中的字面量色值，放行纯动态模板序列化器并补检颜色属性具名色。"""
    raw_hits = cap.scan_script_ts(rel, area, src, start_line, [])
    hits = [h for h in raw_hits if not _is_dynamic_template_color_expr(h.raw)]

    cleaned = cap._strip_js_comments(src)
    for m in _STRING_LIT_RE.finditer(cleaned):
        lit = m.group(1)[1:-1].strip()
        if not lit or len(lit) > 32:
            continue
        low = lit.lower()
        if low not in cap.NAMED_COLORS:
            continue
        ctx_before = cleaned[max(0, m.start() - 60) : m.start()]
        pm = _PROP_BEFORE_RE.search(ctx_before)
        if not pm:
            continue
        prop = pm.group(1)
        if any(hint in prop.lower() for hint in cap.COLOR_PROP_HINTS):
            line_no = start_line + cleaned.count("\n", 0, m.start())
            hits.append(cap.make_hit(rel, line_no, area, "script_ts", lit, prop, "<script>", "default", ["script-named-color"]))
    return hits


def _scan_template_colors(rel: str, area: str, src: str, start_line: int, ctx: str) -> list[cap.ColorHit]:
    """扫描 Vue 模板 / HTML 中的内联 style、SVG 属性与 :style 绑定色值（含具名色）。"""
    no_comments = _HTML_COMMENT_RE.sub(lambda m: "\n" * m.group(0).count("\n"), src)
    hits = cap.scan_template_or_svg(rel, area, no_comments, start_line, ctx)

    for m in re.finditer(r':style\s*=\s*"([^"]*)"', no_comments):
        body = m.group(1)
        base = start_line + no_comments.count("\n", 0, m.start(1))
        for sm in re.finditer(r"['\"]([a-zA-Z]{3,24})['\"]", body):
            word = sm.group(1)
            if word.lower() not in cap.NAMED_COLORS:
                continue
            before = body[max(0, sm.start() - 48) : sm.start()]
            pm = _PROP_BEFORE_RE.search(before)
            if pm and any(hint in pm.group(1).lower() for hint in cap.COLOR_PROP_HINTS):
                hits.append(
                    cap.make_hit(
                        rel,
                        base + body.count("\n", 0, sm.start()),
                        area,
                        ctx,
                        word,
                        pm.group(1),
                        "<vue-bind-style>",
                        "default",
                        ["inline-bind", "named-color"],
                    )
                )
    return hits


def _is_csharp_dynamic_from_argb(raw: str) -> bool:
    """放行 Color.FromArgb(255, r, g, b) 等含运行时变量参数的动态颜色构造。"""
    m = re.match(r"^Color\.(?:FromArgb|FromRgb)\s*\((.*)\)$", raw.strip(), re.DOTALL)
    if not m:
        return False
    args = [part.strip() for part in m.group(1).split(",") if part.strip()]
    if not args:
        return False
    return any(not _CS_NUMERIC_ARG_RE.match(arg) for arg in args)


def _scan_csharp_colors(rel: str, text: str) -> list[cap.ColorHit]:
    raw_hits = cap.scan_csharp_file(rel, text)
    return [h for h in raw_hits if not _is_csharp_dynamic_from_argb(h.raw)]


def _scan_file_hardcoded_colors(fp: Path, rel: str, area: str) -> list[cap.ColorHit]:
    try:
        text = fp.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    ext = fp.suffix.lower()
    hits: list[cap.ColorHit] = []
    if ext == ".css":
        hits.extend(cap.scan_css_block(rel, area, text, 1, [], []))
    elif ext == ".vue":
        for m in cap.STYLE_BLOCK_RE.finditer(text):
            hits.extend(cap.scan_css_block(rel, area, m.group(1), cap.line_of(text, m.start(1)), [], []))
        for m in cap.TEMPLATE_BLOCK_RE.finditer(text):
            hits.extend(_scan_template_colors(rel, area, m.group(1), cap.line_of(text, m.start(1)), "vue_template"))
        for m in cap.SCRIPT_BLOCK_RE.finditer(text):
            hits.extend(_scan_script_colors(rel, area, m.group(1), cap.line_of(text, m.start(1))))
    elif ext == ".html":
        for m in cap.STYLE_BLOCK_RE.finditer(text):
            hits.extend(cap.scan_css_block(rel, area, m.group(1), cap.line_of(text, m.start(1)), [], []))
        for m in cap.SCRIPT_BLOCK_RE.finditer(text):
            hits.extend(_scan_script_colors(rel, area, m.group(1), cap.line_of(text, m.start(1))))
        html_body = cap.STYLE_BLOCK_RE.sub(lambda m: "\n" * m.group(0).count("\n"), text)
        html_body = cap.SCRIPT_BLOCK_RE.sub(lambda m: "\n" * m.group(0).count("\n"), html_body)
        hits.extend(_scan_template_colors(rel, area, html_body, 1, "html"))
    elif ext in (".ts", ".tsx", ".js", ".jsx"):
        hits.extend(_scan_script_colors(rel, area, text, 1))
    elif ext == ".cs":
        hits.extend(_scan_csharp_colors(rel, text))
    elif ext == ".json":
        hits.extend(cap.scan_json_file(rel, area, text))
    return hits


def load_registered_tokens(root: Path) -> set[str]:
    """从单一真相源 ui/src/theme/tokenRegistry.ts 提取全部已注册 CSS Token 名称。"""
    reg_path = root / "ui" / "src" / "theme" / "tokenRegistry.ts"
    if not reg_path.is_file():
        return set()
    try:
        text = cap._strip_js_comments(reg_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return set()
    return set(_REGISTRY_TOKEN_RE.findall(text))


def _strip_comments_for_var_scan(text: str, ext: str) -> str:
    """按文件类型剥离注释并保留精确换行数，用于 var(--x) 行号定位与局部定义提取。"""
    if ext == ".css":
        return cap._strip_c_comments(text)
    if ext in (".ts", ".tsx", ".js", ".jsx"):
        return cap._strip_js_comments(text)
    if ext in (".vue", ".html"):
        out = _HTML_COMMENT_RE.sub(lambda m: "\n" * m.group(0).count("\n"), text)
        out = cap.STYLE_BLOCK_RE.sub(
            lambda m: m.group(0).replace(m.group(1), cap._strip_c_comments(m.group(1)), 1),
            out,
        )
        out = cap.SCRIPT_BLOCK_RE.sub(
            lambda m: m.group(0).replace(m.group(1), cap._strip_js_comments(m.group(1)), 1),
            out,
        )
        return out
    return text


def _collect_local_var_defs(cleaned: str, ext: str) -> set[str]:
    """收集同一文件内局部定义的 CSS 变量（仅允许用于组件内动态布局/进度变量）。"""
    defs: set[str] = set()
    if ext == ".css":
        defs.update(_CSS_DEF_RE.findall(cleaned))
        return defs
    if ext in (".vue", ".html"):
        for m in cap.STYLE_BLOCK_RE.finditer(cleaned):
            defs.update(_CSS_DEF_RE.findall(m.group(1)))
        for m in _JS_LOCAL_VAR_DEF_RE.finditer(cleaned):
            defs.add(m.group(1) or m.group(2))
        for m in re.finditer(r'(?i)style\s*=\s*"([^"]*)"', cleaned):
            defs.update(_CSS_DEF_RE.findall(m.group(1)))
        return defs
    for m in _JS_LOCAL_VAR_DEF_RE.finditer(cleaned):
        defs.add(m.group(1) or m.group(2))
    return defs


def check_css_var_references(root: Path) -> list[ColorFinding]:
    """校验 tokens.css ↔ tokenRegistry.ts 双向同步，以及全仓 var(--x) 均已在注册表或本文件局部定义。"""
    findings: list[ColorFinding] = []
    registered = load_registered_tokens(root)
    allowed_global = registered | SYSTEM_CSS_VARS

    # 1) 双向同步校验：tokens.css 与 tokenRegistry.ts 必须严格一致
    tokens_css = root / "ui" / "src" / "styles" / "tokens.css"
    registry_ts = root / "ui" / "src" / "theme" / "tokenRegistry.ts"
    if tokens_css.is_file() and registry_ts.is_file():
        css_clean = cap._strip_c_comments(tokens_css.read_text(encoding="utf-8", errors="replace"))
        css_defs = set(_CSS_DEF_RE.findall(css_clean)) - SYSTEM_CSS_VARS
        only_in_css = sorted(css_defs - registered)
        only_in_reg = sorted(registered - css_defs)
        if only_in_css:
            findings.append(
                ColorFinding(
                    "error",
                    "token-registry-mismatch",
                    "ui/src/styles/tokens.css",
                    f"tokens.css 定义了未在 tokenRegistry.ts 登记的 Token：{', '.join(only_in_css[:8])}",
                )
            )
        if only_in_reg:
            findings.append(
                ColorFinding(
                    "error",
                    "token-registry-mismatch",
                    "ui/src/theme/tokenRegistry.ts",
                    f"tokenRegistry.ts 登记了未在 tokens.css 定义的 Token：{', '.join(only_in_reg[:8])}",
                )
            )

    # 2) 全仓 var(--x) 存在性扫描
    strict_global_files = {"ui/src/styles/tokens.css", "ui/src/theme/tokenRegistry.ts"}
    for fp, _area in _iter_targets(root, VAR_SCAN_EXTS, include_host=False):
        rel = fp.relative_to(root).as_posix()
        try:
            raw_text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        ext = fp.suffix.lower()
        cleaned = _strip_comments_for_var_scan(raw_text, ext)
        local_defs = set() if rel in strict_global_files else _collect_local_var_defs(cleaned, ext)

        unknown_hits: list[tuple[int, str]] = []
        for idx, line in enumerate(cleaned.splitlines(), 1):
            for m in _CSS_VAR_REF_RE.finditer(line):
                token_name = m.group(1)
                if token_name in allowed_global or token_name in local_defs:
                    continue
                unknown_hits.append((idx, token_name))

        if unknown_hits:
            preview = ", ".join(f"L{ln}({tok})" for ln, tok in unknown_hits[:6])
            extra = f" 等共 {len(unknown_hits)} 处" if len(unknown_hits) > 6 else ""
            findings.append(
                ColorFinding(
                    "error",
                    "unknown-css-var",
                    rel,
                    f"引用了未在 tokenRegistry.ts 注册（且非本文件局部定义）的 CSS 变量：{preview}{extra}",
                    unknown_hits[0][0],
                )
            )

    return findings


def check_plugin_manifest_badge_tones(root: Path) -> list[ColorFinding]:
    """校验 plugins/*/manifest.json 的 badge_tone 仅使用约定语义枚举。"""
    findings: list[ColorFinding] = []
    plugins_dir = root / "plugins"
    if not plugins_dir.is_dir():
        return findings

    for entry in sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        manifest = entry / "manifest.json"
        if not manifest.is_file():
            continue
        rel = manifest.relative_to(root).as_posix()
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if "badge_tone" not in data or data["badge_tone"] is None:
            continue
        tone = data["badge_tone"]
        if not isinstance(tone, str) or tone not in ALLOWED_PLUGIN_BADGE_TONES:
            allowed_str = ", ".join(sorted(ALLOWED_PLUGIN_BADGE_TONES))
            findings.append(
                ColorFinding(
                    "error",
                    "invalid-plugin-badge-tone",
                    rel,
                    f"badge_tone={tone!r} 非法，必须为语义角色枚举之一：{allowed_str}",
                )
            )
    return findings


def check_host_theme_defaults_drift(root: Path) -> list[ColorFinding]:
    """校验 host/ThemeDefaults.cs 与默认预设 + tokenRegistry.ts 是否保持严格同步。"""
    findings: list[ColorFinding] = []
    preset_path = root / host_defaults_gen.DEFAULT_PRESET_REL
    registry_path = root / host_defaults_gen.TOKEN_REGISTRY_REL
    host_dir = root / "host"
    if not (preset_path.is_file() and registry_path.is_file() and host_dir.is_dir()):
        return findings

    try:
        up_to_date, _target = host_defaults_gen.generate_host_theme_defaults(root, check=True)
    except Exception as ex:
        findings.append(
            ColorFinding(
                "error",
                "host-theme-defaults-drift",
                host_defaults_gen.HOST_THEME_DEFAULTS_REL.as_posix(),
                f"无法从默认主题预设校验宿主出厂常量：{ex}",
            )
        )
        return findings

    if not up_to_date:
        findings.append(
            ColorFinding(
                "error",
                "host-theme-defaults-drift",
                host_defaults_gen.HOST_THEME_DEFAULTS_REL.as_posix(),
                "host/ThemeDefaults.cs 缺失或与默认预设/tokenRegistry.ts 漂移，请运行 python tools/gen_host_theme_defaults.py 刷新",
            )
        )
    return findings


def check_hardcoded_colors(
    root: Path,
    *,
    check_vars: bool = True,
    check_host_defaults: bool = True,
) -> list[ColorFinding]:
    """全仓零豁免扫描 ui/index.html、ui/src、plugins/*、host/*.cs，拦截硬编码色、未注册 var(--x) 与宿主默认漂移。"""
    findings: list[ColorFinding] = []
    hits_by_file: dict[str, list[cap.ColorHit]] = defaultdict(list)

    for fp, area in _iter_targets(root, COLOR_SCAN_EXTS, include_host=True):
        rel = fp.relative_to(root).as_posix()
        if _is_color_def_whitelisted(rel):
            continue
        file_hits = _scan_file_hardcoded_colors(fp, rel, area)
        if file_hits:
            hits_by_file[rel].extend(file_hits)

    for rel in sorted(hits_by_file):
        file_hits = hits_by_file[rel]
        preview = ", ".join(f"L{h.line}({h.raw})" for h in file_hits[:5])
        extra = f" 等共 {len(file_hits)} 处" if len(file_hits) > 5 else ""
        findings.append(
            ColorFinding(
                "error",
                "hardcoded-color",
                rel,
                f"检测到 {len(file_hits)} 处硬编码色值（零豁免）：{preview}{extra}；请改用 tokenRegistry.ts 中已注册的语义/组件 Token",
                file_hits[0].line,
            )
        )

    findings.extend(check_plugin_manifest_badge_tones(root))

    if check_vars:
        findings.extend(check_css_var_references(root))

    if check_host_defaults:
        findings.extend(check_host_theme_defaults_drift(root))

    return findings
