"""PhanesDB 项目专用瘦身检索与运行时探针 CLI (tools/ctx.py)。

目标：
1. 自动忽略 data/、ui/dist/、node_modules/、__pycache__/、plugins/*/data/ 与二进制文件，
   从源头消灭 20KB+ 截断噪音。
2. 所有检索子命令默认限制输出 ≤40 行并明确汇报命中总数与截断量。
3. 提供 probe-role 真实运行时探针，直接调用 PluginManager 与 core_hooks 验证能力判定结果。

用法：
  python tools/ctx.py file "[关键词]" [--scope all|core|ui|plugins|tools|tests|host|root] [--regex] [--red|--warn] [--limit 40]
  python tools/ctx.py outline "<文件路径>" [--filter <词>] [--regex] [--limit 80]
  python tools/ctx.py ui-text "<精确文案>" [--limit 40] [--ignore-case] [--regex]
  python tools/ctx.py symbol "<符号名>" [--scope all|core|ui|plugins|tools|tests] [--limit 40]
  python tools/ctx.py component "<组件名>" [--limit 40] [--file <子串>]
  python tools/ctx.py probe-role <source> [creator_json|@file.json] [--work] [--json]
"""

from __future__ import annotations

import argparse
import contextlib
import inspect
import io
import json
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from typing import Any, Iterable

PROJECT_ROOT = Path(__file__).resolve().parent.parent

if __package__:
    from .ctx_file_index import dispatch_file, format_file_index_output, register_file_subparser
    from .ctx_outline import dispatch_outline, register_outline_subparser
else:
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    from tools.ctx_file_index import dispatch_file, format_file_index_output, register_file_subparser
    from tools.ctx_outline import dispatch_outline, register_outline_subparser

DEFAULT_LIMIT = 40
DEFAULT_MAX_LINE_LEN = 160
MAX_SCAN_BYTES = 2 * 1024 * 1024

IGNORED_DIR_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        "PhanesDBDB",
    }
)

IGNORED_REL_PREFIXES: tuple[str, ...] = (
    "data",
    "ui/dist",
    "docs/generated",
    "host/bin",
    "host/obj",
)

BINARY_EXTENSIONS = frozenset(
    {
        ".db",
        ".sqlite",
        ".sqlite3",
        ".db-wal",
        ".db-shm",
        ".exe",
        ".dll",
        ".pdb",
        ".ico",
        ".riv",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".bmp",
        ".svg",
        ".mp4",
        ".mkv",
        ".webm",
        ".mov",
        ".mp3",
        ".m4a",
        ".wav",
        ".flac",
        ".ogg",
        ".zip",
        ".7z",
        ".tar",
        ".gz",
        ".woff",
        ".woff2",
        ".ttf",
        ".eot",
        ".pyc",
        ".pyo",
        ".pyd",
        ".so",
        ".bin",
        ".pdf",
    }
)

UI_TEXT_EXTENSIONS = frozenset({".vue", ".ts", ".tsx", ".js", ".jsx", ".html", ".json"})
SYMBOL_EXTENSIONS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".vue", ".cs"})

SCOPE_ROOTS: dict[str, tuple[str, ...]] = {
    "core": ("core",),
    "ui": ("ui/src",),
    "plugins": ("plugins",),
    "tools": ("tools",),
    "tests": ("tests",),
    "host": ("host",),
    "all": ("core", "ui/src", "plugins", "tools"),
}

_STRUCTURAL_DIRECTIVES = frozenset(
    {"v-if", "v-else-if", "v-else", "v-show", "v-for", "key", ":key", "ref"}
)
_STYLE_ATTRS = frozenset({"class", ":class", "style", ":style"})

_SAFE_MANIFEST_FLAG_KEYS: tuple[str, ...] = (
    "scan_mode",
    "work_as_folder",
    "supports_online_unfavorite",
    "supports_move_favorite",
    "unfavorite_cascades_favorite_folders",
    "supports_collects_sync",
    "match_favorites_by_folder",
    "work_moves_across_creators",
)
_SENSITIVE_KEY_TOKENS = ("cookie", "token", "secret", "password", "passwd", "apikey", "api_key", "auth")


# ============================================================================
# 公共文件系统过滤与输出瘦身辅助
# ============================================================================

def _rel_posix(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _is_ignored_rel(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    if any(p in IGNORED_DIR_NAMES for p in parts[:-1]):
        return True
    for prefix in IGNORED_REL_PREFIXES:
        if rel_posix == prefix or rel_posix.startswith(prefix + "/"):
            return True
    # 忽略 plugins/<id>/data/** 与任意插件本地 data 目录
    if len(parts) >= 3 and parts[0] == "plugins" and parts[2] == "data":
        return True
    return False


def _is_ignored_dir_rel(rel_posix: str) -> bool:
    if not rel_posix or rel_posix == ".":
        return False
    parts = rel_posix.split("/")
    if any(p in IGNORED_DIR_NAMES for p in parts):
        return True
    for prefix in IGNORED_REL_PREFIXES:
        if rel_posix == prefix or rel_posix.startswith(prefix + "/"):
            return True
    if len(parts) >= 3 and parts[0] == "plugins" and parts[2] == "data":
        return True
    return False


def iter_source_files(
    root: Path,
    rel_dirs: Iterable[str],
    extensions: frozenset[str],
) -> list[Path]:
    """安全遍历指定子目录下的源码文件，自动跳过禁止目录、插件 data 与二进制文件。"""
    results: list[Path] = []
    seen: set[Path] = set()

    for rel_dir in rel_dirs:
        base = (root / rel_dir).resolve()
        if not base.exists() or not base.is_dir():
            continue
        for cur_root, dirnames, filenames in os.walk(base):
            cur_path = Path(cur_root)
            try:
                cur_rel = cur_path.relative_to(root.resolve()).as_posix()
            except ValueError:
                dirnames[:] = []
                continue

            # 原地剪枝，避免进入重目录或禁止读取目录
            pruned: list[str] = []
            for d in sorted(dirnames):
                child_rel = d if cur_rel == "." else f"{cur_rel}/{d}"
                if d in IGNORED_DIR_NAMES or _is_ignored_dir_rel(child_rel):
                    continue
                pruned.append(d)
            dirnames[:] = pruned

            for fname in sorted(filenames):
                fpath = cur_path / fname
                suffix = fpath.suffix.lower()
                if suffix in BINARY_EXTENSIONS or suffix not in extensions:
                    continue
                rel_p = fname if cur_rel == "." else f"{cur_rel}/{fname}"
                if _is_ignored_rel(rel_p):
                    continue
                if fpath not in seen:
                    seen.add(fpath)
                    results.append(fpath)

    return results


def _read_text_safe(path: Path, max_bytes: int = MAX_SCAN_BYTES) -> str | None:
    """读取文本文件；自动跳过二进制（含 NUL 字节）与超大文件。"""
    try:
        st = path.stat()
        if st.st_size > max_bytes:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw[:4096]:
        return None
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def _trim_line(text: str, max_len: int = DEFAULT_MAX_LINE_LEN) -> str:
    compact = " ".join(text.strip().split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 3] + "..."


def _sanitize_value(obj: Any) -> Any:
    """递归脱敏可能包含 Cookie / Token / Secret 的字典字段。"""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(tok in kl for tok in _SENSITIVE_KEY_TOKENS):
                out[str(k)] = "***REDACTED***"
            else:
                out[str(k)] = _sanitize_value(v)
        return out
    if isinstance(obj, list):
        return [_sanitize_value(x) for x in obj]
    return obj


# ============================================================================
# 子命令 1：ui-text
# ============================================================================

def search_ui_text(
    root: Path, query: str, *, limit: int = DEFAULT_LIMIT, ignore_case: bool = False,
    use_regex: bool = False, template_only: bool = False, scope: str = "ui", file_filter: str = "",
) -> tuple[list[str], int]:
    """检索模板与文案（默认 ui/src/，可按 --scope/--file 过滤），返回 (展示行列表, 总命中数)。"""
    if not query:
        return [], 0
    pattern = re.compile(query if use_regex else re.escape(query), re.IGNORECASE if ignore_case else 0)
    root_resolved = root.resolve()
    scope_norm = (scope or "ui").strip().lower()
    if scope_norm in {"ui", "all"}:
        scan_dirs, exts = ("ui/src",), UI_TEXT_EXTENSIONS
    else:
        scan_dirs, exts = _resolve_scope_dirs(scope), UI_TEXT_EXTENSIONS | {".py", ".cs"}
    file_needle = file_filter.lower()
    hits: list[str] = []
    for fpath in iter_source_files(root_resolved, scan_dirs, exts):
        rel = _rel_posix(fpath, root_resolved)
        if file_needle and file_needle not in rel.lower():
            continue
        text = _read_text_safe(fpath)
        if text is None:
            continue
        if template_only and fpath.suffix.lower() == ".vue":
            tpl = _extract_vue_template(text)
            if tpl is None:
                continue
            scan_text, start_line = tpl
        else:
            scan_text, start_line = text, 1
        for offset, line in enumerate(scan_text.splitlines()):
            if pattern.search(line):
                hits.append(f"{rel}:{start_line + offset} | {_trim_line(line)}")
    total = len(hits)
    return (hits if limit <= 0 else hits[:limit]), total


def format_ui_text_output(
    root: Path, query: str, *, limit: int = DEFAULT_LIMIT, ignore_case: bool = False,
    use_regex: bool = False, template_only: bool = False, scope: str = "ui", file_filter: str = "",
) -> tuple[str, int]:
    try:
        shown, total = search_ui_text(
            root, query, limit=limit, ignore_case=ignore_case, use_regex=use_regex,
            template_only=template_only, scope=scope, file_filter=file_filter,
        )
    except (re.error, ValueError) as exc:
        return f"[ui-text] ERROR: {exc}", 2
    lines = list(shown)
    truncated = max(0, total - len(shown))
    summary = f"[ui-text] query={query!r} total={total} shown={len(shown)}"
    if truncated:
        summary += f" truncated={truncated} (use --limit or narrower query)"
    lines.append(summary)
    return "\n".join(lines), 0


# ============================================================================
# 子命令 2：symbol
# ============================================================================

_CONTROL_KEYWORDS = frozenset({"if", "for", "while", "switch", "catch", "return", "else", "elif"})


def _build_symbol_patterns(
    symbol: str, *, substring: bool, use_regex: bool = False, ignore_case: bool = False,
) -> tuple[re.Pattern[str], dict[str, list[re.Pattern[str]]]]:
    flags = re.IGNORECASE if ignore_case else 0
    if use_regex:
        core_expr = f"(?:{symbol})"
        match_pat = re.compile(core_expr, flags)
        sym_expr = core_expr
    elif substring:
        esc = re.escape(symbol)
        match_pat = re.compile(esc, flags)
        sym_expr = rf"[A-Za-z0-9_]*{esc}[A-Za-z0-9_]*"
    else:
        esc = re.escape(symbol)
        match_pat = re.compile(rf"(?<![A-Za-z0-9_]){esc}(?![A-Za-z0-9_])", flags)
        sym_expr = rf"{esc}(?![A-Za-z0-9_])"

    py_defs = [
        re.compile(rf"^\s*(?:async\s+)?def\s+{sym_expr}\s*\(", flags),
        re.compile(rf"^\s*class\s+{sym_expr}\b", flags),
        # 顶层/单层类常量或类型别名赋值
        re.compile(rf"^(?:    )?{sym_expr}\s*(?::[^=\n]+)?=(?!=)", flags),
    ]
    ts_defs = [
        re.compile(rf"^\s*(?:export\s+(?:default\s+)?)?(?:declare\s+)?(?:async\s+)?function\s+{sym_expr}\s*[<(]", flags),
        re.compile(rf"^\s*(?:export\s+(?:default\s+)?)?(?:declare\s+)?(?:abstract\s+)?class\s+{sym_expr}\b", flags),
        re.compile(rf"^\s*(?:export\s+)?(?:declare\s+)?(?:interface|type|enum)\s+{sym_expr}\b", flags),
        re.compile(rf"^\s*(?:export\s+)?(?:const|let|var)\s+{sym_expr}\b", flags),
        # 类/对象方法简写（如 foo(a: string) {）
        re.compile(rf"^\s*(?:public|private|protected|static|readonly|async|\s)*{sym_expr}\s*\([^)]*\)\s*(?::[^{{]+)?\{{", flags),
    ]
    cs_defs = [
        re.compile(rf"^\s*(?:public|private|protected|internal|static|sealed|abstract|partial|\s)*(?:class|struct|interface|enum|record)\s+{sym_expr}\b", flags),
        re.compile(rf"^\s*(?:public|private|protected|internal|static|async|override|virtual|readonly|\s)+[^\n=;()]+\b{sym_expr}\s*\(", flags),
    ]
    return match_pat, {"py": py_defs, "ts": ts_defs, "cs": cs_defs}


def _is_comment_line(stripped: str, lang: str) -> bool:
    if not stripped:
        return True
    if lang == "py":
        return stripped.startswith("#")
    return stripped.startswith(("//", "/*", "*", "<!--"))


def _lang_for_suffix(suffix: str) -> str:
    s = suffix.lower()
    if s == ".py":
        return "py"
    if s == ".cs":
        return "cs"
    return "ts"


def _resolve_scope_dirs(scope: str) -> list[str]:
    dirs: list[str] = []
    for part in scope.split(","):
        key = part.strip().lower()
        if not key:
            continue
        if key not in SCOPE_ROOTS:
            raise ValueError(f"未知 scope: {key!r}（可选: {', '.join(sorted(SCOPE_ROOTS))}）")
        for d in SCOPE_ROOTS[key]:
            if d not in dirs:
                dirs.append(d)
    return dirs or list(SCOPE_ROOTS["all"])


def search_symbol(
    root: Path, symbol: str, *, scope: str = "all", limit: int = DEFAULT_LIMIT,
    substring: bool = False, use_regex: bool = False, ignore_case: bool = False, file_filter: str = "",
) -> dict[str, Any]:
    """区分定义行与引用行检索符号，优先保障定义行不被高频引用淹没。"""
    if not symbol:
        return {"definitions": [], "references": [], "def_total": 0, "ref_total": 0}
    scope_dirs = _resolve_scope_dirs(scope)
    match_pat, def_patterns = _build_symbol_patterns(
        symbol, substring=substring, use_regex=use_regex, ignore_case=ignore_case
    )
    root_resolved = root.resolve()
    file_needle = file_filter.lower()

    definitions: list[str] = []
    references: list[str] = []

    for fpath in iter_source_files(root_resolved, scope_dirs, SYMBOL_EXTENSIONS):
        rel = _rel_posix(fpath, root_resolved)
        if file_needle and file_needle not in rel.lower():
            continue
        text = _read_text_safe(fpath)
        if text is None or not match_pat.search(text):
            continue
        lang = _lang_for_suffix(fpath.suffix)
        pats = def_patterns[lang]

        for lineno, line in enumerate(text.splitlines(), start=1):
            if not match_pat.search(line):
                continue
            stripped = line.strip()
            is_def = False
            if not _is_comment_line(stripped, lang):
                # 排除控制流关键字被误判为方法定义
                first_word = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)", stripped)
                if not (first_word and first_word.group(1) in _CONTROL_KEYWORDS):
                    is_def = any(p.search(line) for p in pats)

            entry = f"{rel}:{lineno} | {_trim_line(line)}"
            if is_def:
                definitions.append(entry)
            else:
                references.append(entry)

    def_total = len(definitions)
    ref_total = len(references)

    if limit <= 0:
        shown_defs = definitions
        shown_refs = references
    else:
        shown_defs = definitions[:limit]
        remaining = max(0, limit - len(shown_defs))
        shown_refs = references[:remaining]

    return {
        "definitions": shown_defs,
        "references": shown_refs,
        "def_total": def_total,
        "ref_total": ref_total,
    }


def format_symbol_output(
    root: Path, symbol: str, *, scope: str = "all", limit: int = DEFAULT_LIMIT,
    substring: bool = False, use_regex: bool = False, ignore_case: bool = False, file_filter: str = "",
) -> tuple[str, int]:
    try:
        res = search_symbol(
            root, symbol, scope=scope, limit=limit, substring=substring,
            use_regex=use_regex, ignore_case=ignore_case, file_filter=file_filter,
        )
    except (ValueError, re.error) as exc:
        return f"[symbol] ERROR: {exc}", 2

    lines: list[str] = []
    if res["definitions"]:
        lines.append(f"[DEFINITIONS] ({len(res['definitions'])}/{res['def_total']})")
        lines.extend(res["definitions"])
    else:
        lines.append("[DEFINITIONS] (0/0)")

    if res["references"]:
        lines.append(f"[REFERENCES] ({len(res['references'])}/{res['ref_total']})")
        lines.extend(res["references"])
    else:
        lines.append(f"[REFERENCES] (0/{res['ref_total']})")

    truncated = (res["def_total"] - len(res["definitions"])) + (
        res["ref_total"] - len(res["references"])
    )
    summary = (
        f"[symbol] name={symbol!r} scope={scope} "
        f"definitions={res['def_total']} (shown {len(res['definitions'])}), "
        f"references={res['ref_total']} (shown {len(res['references'])})"
    )
    if truncated > 0:
        summary += f", truncated={truncated}"
    lines.append(summary)
    return "\n".join(lines), 0


# ============================================================================
# 子命令 3：component（精准提取 Vue 跨行挂载块，免疫 => 与注释）
# ============================================================================

def _to_kebab(pascal: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "-", pascal).lower()


def _to_pascal(name: str) -> str:
    if "-" not in name:
        return name
    return "".join(part.capitalize() for part in name.split("-") if part)


def _strip_html_comments_preserve_lines(text: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        return "\n" * m.group(0).count("\n")

    return re.sub(r"<!--.*?-->", _repl, text, flags=re.DOTALL)


def _extract_vue_template(sfc_text: str) -> tuple[str, int] | None:
    m_open = re.search(r"<template(?:\s[^>]*)?>", sfc_text)
    if not m_open:
        return None
    end_idx = sfc_text.rfind("</template>")
    if end_idx == -1 or end_idx < m_open.end():
        return None
    start_line = sfc_text[: m_open.end()].count("\n") + 1
    return sfc_text[m_open.end() : end_idx], start_line


def _scan_open_tag_end(text: str, start_pos: int) -> int:
    """引号感知扫描 HTML/Vue 开标签结束 `>`（免疫属性值内的 `=>` 与 `>`）。"""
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


def _parse_vue_attr_entries(
    attr_src: str,
    *,
    include_style: bool = False,
) -> list[tuple[str, str]]:
    """拆解 Vue 开标签属性为 (kind, rendered_attr) 列表，kind ∈ {'dir', 'prop', 'evt'}。"""
    entries: list[tuple[str, str]] = []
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

        raw_val: str | None = None
        while i < n and attr_src[i].isspace():
            i += 1
        if i < n and attr_src[i] == "=":
            i += 1
            while i < n and attr_src[i].isspace():
                i += 1
            if i < n and attr_src[i] in ('"', "'"):
                q = attr_src[i]
                i += 1
                val_start = i
                while i < n and attr_src[i] != q:
                    i += 1
                raw_val = attr_src[val_start:i]
                if i < n:
                    i += 1
            else:
                val_start = i
                while i < n and not attr_src[i].isspace():
                    i += 1
                raw_val = attr_src[val_start:i]

        if not include_style and raw_name in _STYLE_ATTRS:
            continue

        if raw_name in _STRUCTURAL_DIRECTIVES or (
            raw_name.startswith("v-")
            and not raw_name.startswith(("v-bind", "v-model", "v-on:"))
        ):
            kind = "dir"
        elif raw_name.startswith(("@", "v-on:")):
            kind = "evt"
        else:
            kind = "prop"

        if raw_val is None:
            rendered = raw_name
        else:
            compact_val = " ".join(raw_val.split())
            if len(compact_val) > 100:
                compact_val = compact_val[:97] + "..."
            rendered = f'{raw_name}="{compact_val}"'
        entries.append((kind, rendered))

    return entries


def extract_component_blocks(
    root: Path,
    component_name: str,
    *,
    file_filter: str = "",
    include_style: bool = False,
) -> list[dict[str, Any]]:
    """精准提取 ui/src/**/*.vue 中指定组件的每一个挂载调用块。"""
    if not component_name.strip():
        return []

    raw_name = component_name.strip()
    pascal = _to_pascal(raw_name)
    kebab = _to_kebab(pascal)
    variants = sorted({raw_name, pascal, kebab}, key=len, reverse=True)
    tag_re = re.compile(rf"<({'|'.join(re.escape(v) for v in variants)})(?=[\s/>])")

    root_resolved = root.resolve()
    blocks: list[dict[str, Any]] = []

    for vue_path in iter_source_files(root_resolved, ("ui/src",), frozenset({".vue"})):
        rel = _rel_posix(vue_path, root_resolved)
        if file_filter and file_filter.lower() not in rel.lower():
            continue
        text = _read_text_safe(vue_path)
        if text is None:
            continue
        tpl = _extract_vue_template(text)
        if tpl is None:
            continue
        tpl_body, base_line = tpl
        cleaned = _strip_html_comments_preserve_lines(tpl_body)

        for m in tag_re.finditer(cleaned):
            matched_tag = m.group(1)
            end_gt = _scan_open_tag_end(cleaned, m.end())
            if end_gt == -1:
                continue
            line_no = base_line + cleaned[: m.start()].count("\n")
            inner = cleaned[m.end() : end_gt]
            self_closing = inner.rstrip().endswith("/")
            attr_src = inner.rstrip()[:-1] if self_closing else inner
            attrs = _parse_vue_attr_entries(attr_src, include_style=include_style)

            slots: list[str] = []
            if not self_closing:
                close_m = re.search(rf"</\s*{re.escape(matched_tag)}\s*>", cleaned[end_gt + 1 :])
                if close_m:
                    body_slice = cleaned[end_gt + 1 : end_gt + 1 + close_m.start()]
                    slots = sorted(set(re.findall(r"<template\s+#([A-Za-z0-9_:-]+)", body_slice)))

            blocks.append(
                {
                    "file": rel,
                    "line": line_no,
                    "tag": matched_tag,
                    "self_closing": self_closing,
                    "attrs": attrs,
                    "slots": slots,
                }
            )

    return blocks


def format_component_output(
    root: Path,
    component_name: str,
    *,
    limit: int = DEFAULT_LIMIT,
    file_filter: str = "",
    include_style: bool = False,
) -> tuple[str, int]:
    blocks = extract_component_blocks(
        root,
        component_name,
        file_filter=file_filter,
        include_style=include_style,
    )
    rendered_lines: list[str] = []
    for blk in blocks:
        suffix = " />" if blk["self_closing"] else ">"
        rendered_lines.append(f"{blk['file']}:{blk['line']} <{blk['tag']}{suffix}")
        for kind, attr_text in blk["attrs"]:
            rendered_lines.append(f"  [{kind:<4}] {attr_text}")
        if blk["slots"]:
            rendered_lines.append("  [slot] " + ", ".join(f"#{s}" for s in blk["slots"]))

    total_lines = len(rendered_lines)
    shown_lines = rendered_lines if limit <= 0 else rendered_lines[:limit]
    files_count = len({b["file"] for b in blocks})

    out = list(shown_lines)
    truncated = max(0, total_lines - len(shown_lines))
    summary = (
        f"[component] name={component_name!r} mounts={len(blocks)} files={files_count} "
        f"lines={len(shown_lines)}/{total_lines}"
    )
    if truncated:
        summary += f" truncated={truncated} (use --limit or --file)"
    out.append(summary)
    return "\n".join(out), 0


# ============================================================================
# 子命令 4：probe-role（真实 PluginManager + core_hooks 运行时探针）
# ============================================================================

def _parse_json_arg(raw: str | None) -> dict[str, Any]:
    if raw is None or not raw.strip():
        return {}
    s = raw.strip()
    if s.startswith("@"):
        fpath = Path(s[1:])
        if not fpath.is_file():
            raise ValueError(f"JSON 文件不存在: {fpath}")
        s = fpath.read_text(encoding="utf-8-sig")
    parsed = json.loads(s)
    if not isinstance(parsed, dict):
        raise ValueError("creator_json 必须是 JSON 对象（dict）")
    return parsed


def _parse_field_overrides(fields: list[str] | None) -> dict[str, Any]:
    """解析 `-f key=value` 字段覆盖（规避 Windows PowerShell 5.1 JSON 双引号转义坑）。"""
    out: dict[str, Any] = {}
    for item in fields or []:
        if "=" not in item:
            raise ValueError(f"--field 格式错误（应为 key=value）: {item!r}")
        key, raw_val = item.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"--field 键名不能为空: {item!r}")
        val_s = raw_val.strip()
        if val_s in ("true", "false", "null") or (
            val_s and (val_s[0] in '[{"' or val_s.lstrip("-").isdigit())
        ):
            try:
                out[key] = json.loads(val_s)
                continue
            except json.JSONDecodeError:
                pass
        out[key] = raw_val
    return out


def _extract_loaded_hook_names(hooks: Any) -> list[str]:
    """从 PluginHooks.module 中提取公开 Hook 函数名（兼容同包相对再导出与 __all__）。"""
    mod = getattr(hooks, "module", None)
    if mod is None:
        return []
    explicit_all = getattr(mod, "__all__", None)
    mod_name = getattr(mod, "__name__", "")
    mod_pkg = getattr(mod, "__package__", "") or ""
    names: list[str] = []
    if isinstance(explicit_all, (list, tuple, set)):
        for name in explicit_all:
            if not isinstance(name, str) or name.startswith("_"):
                continue
            obj = getattr(mod, name, None)
            if inspect.isfunction(obj):
                names.append(name)
    else:
        for name, obj in vars(mod).items():
            if name.startswith("_") or name.isupper():
                continue
            if not inspect.isfunction(obj):
                continue
            obj_mod = getattr(obj, "__module__", "") or ""
            if obj_mod == mod_name or (mod_pkg and obj_mod.startswith(mod_pkg + ".")):
                names.append(name)
    return sorted(set(names))


def probe_folder_role(
    root: Path,
    source: str,
    creator_detail: dict[str, Any] | None = None,
    *,
    work_mode: bool = False,
) -> dict[str, Any]:
    """加载真实 PluginManager 与 core_hooks，执行权威角色与能力判定（零 DB/零 Chrome 副作用）。"""
    root_str = str(root.resolve())
    if root_str not in sys.path:
        sys.path.insert(0, root_str)

    from core.plugin_manager import PluginManager
    from core.routes.work_actions import (
        resolve_creator_folder_capabilities,
        resolve_work_folder_capabilities,
    )

    plugins_root = str((root.resolve() / "plugins"))
    pm = PluginManager(plugins_root, db=None, thumbs=None)  # type: ignore[arg-type]
    src = str(source or "").strip().lower()
    available = sorted(pm.plugins.keys())

    if src not in pm.plugins:
        return {
            "ok": False,
            "error": f"未找到插件: {src!r}",
            "available_plugins": available,
        }

    plugin = pm.get_plugin(src)
    detail = dict(creator_detail or {})
    detail.setdefault("source", src)

    srv_proxy = SimpleNamespace(plugin_manager=pm)
    if work_mode:
        capabilities = resolve_work_folder_capabilities(srv_proxy, detail)  # type: ignore[arg-type]
    else:
        capabilities = resolve_creator_folder_capabilities(srv_proxy, detail)  # type: ignore[arg-type]

    manifest = getattr(plugin, "manifest", None) or {}
    manifest_flags = {k: manifest[k] for k in _SAFE_MANIFEST_FLAG_KEYS if k in manifest}

    hooks = plugin.get_hooks() if hasattr(plugin, "get_hooks") else None
    hook_names = _extract_loaded_hook_names(hooks) if hooks is not None else []
    hook_load_error = getattr(hooks, "load_error", None) if hooks is not None else None

    hook_role_raw: Any = None
    hook_role_error: str | None = None
    if hooks is not None:
        role_fn = hooks.get("resolve_folder_role")
        if role_fn is not None:
            try:
                cfg = plugin.load_config() or {}
            except Exception:
                cfg = {}
            probe_input = detail
            if work_mode:
                probe_input = {
                    "source": detail.get("source"),
                    "id": detail.get("creator_id"),
                    "handle": detail.get("creator_handle"),
                    "display_name": detail.get("creator_display_name"),
                    "external_id": detail.get("creator_external_id"),
                    "folder_rel_path": detail.get("creator_folder_rel_path"),
                    "group_name": detail.get("creator_group_name"),
                    "group_type": detail.get("creator_group_type"),
                    "favcat": detail.get("creator_favcat"),
                    "favcat_name": detail.get("creator_favcat_name"),
                }
            try:
                hook_role_raw = _sanitize_value(role_fn(probe_input, cfg))
            except Exception as exc:
                hook_role_error = f"{type(exc).__name__}: {exc}"

    return {
        "ok": True,
        "source": src,
        "mode": "work" if work_mode else "creator",
        "capabilities": capabilities,
        "manifest_flags": manifest_flags,
        "hooks": hook_names,
        "hook_load_error": hook_load_error,
        "hook_role_raw": hook_role_raw,
        "hook_role_error": hook_role_error,
    }


def format_probe_role_output(
    root: Path,
    source: str,
    creator_json: str | None = None,
    *,
    fields: list[str] | None = None,
    work_mode: bool = False,
    as_json: bool = False,
) -> tuple[str, int]:
    try:
        detail = _parse_json_arg(creator_json)
        detail.update(_parse_field_overrides(fields))
    except (ValueError, json.JSONDecodeError) as exc:
        err = {
            "ok": False,
            "error": (
                f"参数解析失败: {exc} "
                "(PowerShell 推荐改用 `-f key=value` 或 `@payload.json`)"
            ),
        }
        if as_json:
            return json.dumps(err, ensure_ascii=False, indent=2), 2
        return f"[probe-role] ERROR: {err['error']}", 2

    if as_json:
        # 隔离插件加载期间可能写入 stdout 的诊断日志，确保 --json 永远输出纯净 JSON
        with contextlib.redirect_stdout(io.StringIO()):
            res = probe_folder_role(root, source, detail, work_mode=work_mode)
        return json.dumps(res, ensure_ascii=False, indent=2), (0 if res.get("ok") else 2)

    res = probe_folder_role(root, source, detail, work_mode=work_mode)

    if not res.get("ok"):
        avail = ", ".join(res.get("available_plugins") or [])
        return f"[probe-role] ERROR: {res.get('error')} (available: {avail})", 2

    caps = res["capabilities"]
    lines = [
        f"[probe-role] source={res['source']} mode={res['mode']}",
        (
            "  capabilities: "
            f"is_likes_folder={caps['is_likes_folder']} | "
            f"supports_online_unfavorite={caps['supports_online_unfavorite']} | "
            f"supports_move_favorite={caps['supports_move_favorite']}"
        ),
        "  manifest_flags: " + json.dumps(res["manifest_flags"], ensure_ascii=False),
        "  hooks: " + (", ".join(res["hooks"]) if res["hooks"] else "(none)"),
    ]
    if res.get("hook_load_error"):
        lines.append(f"  hook_load_error: {res['hook_load_error']}")
    if res["hook_role_error"]:
        lines.append(f"  hook_role_error: {res['hook_role_error']}")
    elif res["hook_role_raw"] is not None:
        lines.append("  hook_role_raw: " + json.dumps(res["hook_role_raw"], ensure_ascii=False))
    return "\n".join(lines), 0


# ============================================================================
# CLI 入口
# ============================================================================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tools/ctx.py",
        description="PhanesDB 瘦身检索与运行时探针 CLI（默认忽略 data/dist/node_modules/二进制，限输出 ≤40 行）",
    )
    parser.add_argument(
        "--root",
        default=str(PROJECT_ROOT),
        help="仓库根目录路径（默认自动定位项目根）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    register_file_subparser(sub, default_limit=DEFAULT_LIMIT)
    register_outline_subparser(sub)

    p_ui = sub.add_parser("ui-text", help="仅检索 ui/src/ 中的模板与文案")
    p_ui.add_argument("query", help="要检索的精确文案（默认字面匹配）")
    p_ui.add_argument("--scope", default="ui", help="范围：默认 ui（ui/src），支持 all|ui|core|plugins|tools|tests|host 逗号组合")
    p_ui.add_argument("--file", default="", help="按相对路径子串过滤")
    p_ui.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="最大输出行数（默认 40，0 为不限）")
    p_ui.add_argument("-i", "--ignore-case", action="store_true", help="忽略大小写")
    p_ui.add_argument("-r", "--regex", action="store_true", help="将 query 按正则表达式解析")
    p_ui.add_argument("--template-only", action="store_true", help="仅搜索 .vue 文件的 <template> 区块")

    p_sym = sub.add_parser("symbol", help="区分定义行与引用行检索符号")
    p_sym.add_argument("name", help="符号名（函数/类/常量/接口等）")
    p_sym.add_argument("--scope", default="all", help="范围：all|core|ui|plugins|tools|tests|host，支持逗号分隔（默认 all）")
    p_sym.add_argument("--file", default="", help="按相对路径子串过滤")
    p_sym.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="最大输出总条数（默认 40，优先保留定义行）")
    p_sym.add_argument("--substring", action="store_true", help="允许子串匹配（默认按完整标识符词边界匹配）")
    p_sym.add_argument("-r", "--regex", action="store_true", help="将 name 按正则表达式解析")
    p_sym.add_argument("-i", "--ignore-case", action="store_true", help="忽略大小写")

    p_comp = sub.add_parser("component", help="精准提取 Vue 组件跨行挂载块（只打 props/events/directives/slots）")
    p_comp.add_argument("name", help="组件名（支持 PascalCase 或 kebab-case）")
    p_comp.add_argument("--scope", default="ui", help="兼容参数（仅扫描 ui/src，接受 ui/all）")
    p_comp.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="最大输出行数（默认 40，0 为不限）")
    p_comp.add_argument("--file", default="", help="按相对路径子串过滤指定 Vue 文件")
    p_comp.add_argument("--include-style", action="store_true", help="保留 class/style 属性（默认过滤降噪）")

    p_probe = sub.add_parser("probe-role", help="真实调用 PluginManager/core_hooks 探针验证文件夹角色与能力")
    p_probe.add_argument("source", help="插件 ID（如 twitter / douyin / ehentai / jmcomic / pixiv）")
    p_probe.add_argument(
        "creator_json",
        nargs="?",
        default=None,
        help="可选 creator JSON 对象字符串，或 @path/to/payload.json",
    )
    p_probe.add_argument(
        "-f",
        "--field",
        action="append",
        default=[],
        help="键值覆盖（如 -f handle=likes -f favcat=0，可重复传入，免 PowerShell 引号转义）",
    )
    p_probe.add_argument("--work", action="store_true", help="按 WorkDetail 结构调用 resolve_work_folder_capabilities")
    p_probe.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = build_parser()
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()

    if args.command == "file":
        output, code = dispatch_file(root, args)
    elif args.command == "outline":
        output, code = dispatch_outline(root, args)
    elif args.command == "ui-text":
        output, code = format_ui_text_output(
            root, args.query, limit=args.limit, ignore_case=args.ignore_case,
            use_regex=args.regex, template_only=args.template_only,
            scope=args.scope, file_filter=args.file,
        )
    elif args.command == "symbol":
        output, code = format_symbol_output(
            root, args.name, scope=args.scope, limit=args.limit, substring=args.substring,
            use_regex=args.regex, ignore_case=args.ignore_case, file_filter=args.file,
        )
    elif args.command == "component":
        if args.scope.strip().lower() not in {"", "ui", "all"}:
            output, code = "[component] ERROR: component 仅支持 --scope ui/all", 2
        else:
            output, code = format_component_output(
                root, args.name, limit=args.limit, file_filter=args.file, include_style=args.include_style,
            )
    elif args.command == "probe-role":
        output, code = format_probe_role_output(
            root,
            args.source,
            args.creator_json,
            fields=args.field,
            work_mode=args.work,
            as_json=args.json,
        )
    else:
        parser.print_help()
        return 2

    print(output)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
