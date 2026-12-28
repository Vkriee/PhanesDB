"""提取单文件类、函数、方法与区块起止行号大纲（支持 Python/Vue/TS/JS/C#/Markdown）。"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
from pathlib import Path
import re
import sys

DEFAULT_OUTLINE_LIMIT = 80
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_SIG_LEN = 50
MAX_DOC_LEN = 45

BINARY_EXTENSIONS = frozenset(
    {
        ".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm",
        ".exe", ".dll", ".pdb", ".ico", ".riv",
        ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg",
        ".mp4", ".mkv", ".webm", ".mov", ".mp3", ".m4a", ".wav", ".flac", ".ogg",
        ".zip", ".7z", ".tar", ".gz",
        ".woff", ".woff2", ".ttf", ".eot",
        ".pyc", ".pyo", ".pyd", ".so", ".bin", ".pdf",
    }
)

TS_JS_EXTENSIONS = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})

_TS_KEYWORDS = frozenset(
    {"if", "for", "while", "switch", "catch", "return", "else", "try", "do", "new", "throw", "with"}
)
_CS_KEYWORDS = frozenset(
    {"if", "for", "foreach", "while", "switch", "catch", "using", "lock", "fixed", "return", "new", "throw", "else", "try", "do", "when", "where"}
)

_PY_FALLBACK_CLASS_RE = re.compile(r"^(\s*)class\s+([A-Za-z_]\w*)\b")
_PY_FALLBACK_DEF_RE = re.compile(r"^(\s*)(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(")

_TS_FUNC_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$]\w*)\s*(?:<[^>]*>)?\s*\(([^)]*)"
)
_TS_CLASS_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$]\w*)\b"
)
_TS_TYPE_RE = re.compile(
    r"^\s*(?:export\s+)?(interface|type|enum)\s+([A-Za-z_$]\w*)\b"
)
_TS_ARROW_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$]\w*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|[A-Za-z_$]\w*\s*=>)"
)
_TS_VUE_CONST_RE = re.compile(
    r"^\s*(?:export\s+)?const\s+([A-Za-z_$]\w*)\s*(?::[^=]+)?=\s*(computed|defineStore)\s*(?:<[^>]*>)?\("
)
_TS_VUE_MACRO_RE = re.compile(
    r"^\s*(?:const\s+\w+\s*=\s*)?(defineProps|defineEmits|defineExpose|watch|watchEffect|onMounted|onUnmounted|onBeforeUnmount)\s*(?:<[^>]*>)?\("
)
_TS_METHOD_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|static|readonly|override|async|get|set)\s+)*([A-Za-z_$]\w*)\s*(?:<[^>]*>)?\s*\(([^)]*)\)\s*(?::\s*[^{;=]+)?\{"
)

_CS_NS_RE = re.compile(r"^\s*namespace\s+([A-Za-z_][\w.]*)")
_CS_TYPE_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|sealed|abstract|partial|new|readonly)\s+)*(class|struct|interface|enum|record)\s+([A-Za-z_]\w*)\b"
)
_CS_METHOD_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|virtual|override|abstract|sealed|async|extern|unsafe|new|partial)\s+)*(?:[\w<>\[\]?.,\s]+?\s+)?([A-Za-z_]\w*)\s*(?:<[^>]*>)?\s*\(([^;{}]*)\)"
)

_VUE_BLOCK_OPEN_RE = re.compile(r"^<(template|script|style)\b([^>]*)>", re.IGNORECASE)
_MD_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_MD_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")


@dataclass
class OutlineItem:
    line: int
    end_line: int
    kind: str
    name: str
    detail: str = ""
    indent: int = 0


def _compact(text: str, max_len: int) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def _find_brace_block_end(lines: list[str], start_idx: int, *, csharp: bool = False) -> int:
    """从 start_idx（0-based）起匹配花括号闭合行（1-based），跳过字符串与注释。"""
    depth = 0
    started = False
    in_block_comment = False
    in_str: str | None = None
    in_verbatim = False
    scan_limit = min(len(lines), start_idx + 6) if not started else len(lines)

    i = start_idx
    while i < len(lines):
        if not started and i >= scan_limit:
            break
        line = lines[i]
        n = len(line)
        j = 0
        while j < n:
            ch = line[j]
            nxt = line[j + 1] if j + 1 < n else ""

            if in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    j += 2
                    continue
                j += 1
                continue

            if in_str is not None:
                if in_verbatim:
                    if ch == '"' and nxt == '"':
                        j += 2
                        continue
                    if ch == '"':
                        in_str = None
                        in_verbatim = False
                    j += 1
                    continue
                if ch == "\\":
                    j += 2
                    continue
                if ch == in_str:
                    in_str = None
                j += 1
                continue

            if ch == "/" and nxt == "/":
                break
            if ch == "/" and nxt == "*":
                in_block_comment = True
                j += 2
                continue
            if csharp and ch == "@" and nxt == '"':
                in_str = '"'
                in_verbatim = True
                j += 2
                continue
            if ch in ('"', "'") or (not csharp and ch == "`"):
                in_str = ch
                j += 1
                continue

            if ch == "{":
                depth += 1
                started = True
            elif ch == "}":
                if started:
                    depth -= 1
                    if depth == 0:
                        return i + 1
            elif ch == ";" and not started:
                return i + 1
            j += 1
        i += 1
    return start_idx + 1


def _py_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    try:
        raw = ast.unparse(node.args)
    except Exception:
        parts = [a.arg for a in node.args.args]
        raw = ", ".join(parts)
    if not raw:
        return "()"
    return f"({_compact(raw, MAX_SIG_LEN)})"


def _py_doc_hint(node: ast.AST) -> str:
    doc = ast.get_docstring(node) if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) else None
    if not doc:
        return ""
    first = next((ln.strip() for ln in doc.splitlines() if ln.strip()), "")
    return f"  # {_compact(first, MAX_DOC_LEN)}" if first else ""


def _parse_python(text: str) -> tuple[list[OutlineItem], str]:
    source = text.lstrip("\ufeff")
    try:
        tree = ast.parse(source)
    except SyntaxError:
        items: list[OutlineItem] = []
        for idx, line in enumerate(source.splitlines(), start=1):
            m_cls = _PY_FALLBACK_CLASS_RE.match(line)
            if m_cls:
                items.append(OutlineItem(idx, idx, "class", m_cls.group(2), indent=1 if m_cls.group(1) else 0))
                continue
            m_def = _PY_FALLBACK_DEF_RE.match(line)
            if m_def:
                kind = "method" if m_def.group(1) else "def"
                items.append(OutlineItem(idx, idx, kind, m_def.group(2), indent=1 if m_def.group(1) else 0))
        return items, "python(fallback)"

    items = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            end = node.end_lineno or node.lineno
            items.append(OutlineItem(start, end, "class", node.name, _py_doc_hint(node), indent=0))
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    s_start = min([sub.lineno, *(d.lineno for d in sub.decorator_list)])
                    s_end = sub.end_lineno or sub.lineno
                    kind = "async method" if isinstance(sub, ast.AsyncFunctionDef) else "method"
                    items.append(
                        OutlineItem(
                            s_start,
                            s_end,
                            kind,
                            sub.name,
                            f"{_py_signature(sub)}{_py_doc_hint(sub)}",
                            indent=1,
                        )
                    )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            end = node.end_lineno or node.lineno
            kind = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            items.append(
                OutlineItem(
                    start,
                    end,
                    kind,
                    node.name,
                    f"{_py_signature(node)}{_py_doc_hint(node)}",
                    indent=0,
                )
            )
    return items, "python"


def _parse_ts_js(
    lines: list[str],
    *,
    line_offset: int = 0,
    indent_offset: int = 0,
    vue_script: bool = False,
) -> list[OutlineItem]:
    items: list[OutlineItem] = []
    in_block_comment = False
    active_class_end = 0
    brace_depth = 0

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if in_block_comment:
            if "*/" in stripped:
                in_block_comment = False
            continue
        if stripped.startswith("/*"):
            if "*/" not in stripped:
                in_block_comment = True
            continue
        if not stripped or stripped.startswith("//"):
            continue

        line_no = idx + 1 + line_offset
        if active_class_end and (idx + 1) > active_class_end:
            active_class_end = 0

        if brace_depth == 0:
            m_cls = _TS_CLASS_RE.match(line)
            if m_cls:
                end_rel = _find_brace_block_end(lines, idx)
                active_class_end = end_rel
                items.append(OutlineItem(line_no, end_rel + line_offset, "class", m_cls.group(1), indent=indent_offset))
            elif m_fn := _TS_FUNC_RE.match(line):
                end_rel = _find_brace_block_end(lines, idx)
                sig = f"({_compact(m_fn.group(2), MAX_SIG_LEN)})"
                items.append(OutlineItem(line_no, end_rel + line_offset, "fn", m_fn.group(1), sig, indent=indent_offset))
            elif m_type := _TS_TYPE_RE.match(line):
                end_rel = _find_brace_block_end(lines, idx) if m_type.group(1) != "type" or "{" in line else idx + 1
                items.append(OutlineItem(line_no, end_rel + line_offset, m_type.group(1), m_type.group(2), indent=indent_offset))
            elif m_arrow := _TS_ARROW_RE.match(line):
                end_rel = _find_brace_block_end(lines, idx)
                items.append(OutlineItem(line_no, end_rel + line_offset, "fn", m_arrow.group(1), indent=indent_offset))
            elif m_vc := _TS_VUE_CONST_RE.match(line):
                end_rel = _find_brace_block_end(lines, idx)
                items.append(OutlineItem(line_no, end_rel + line_offset, m_vc.group(2), m_vc.group(1), indent=indent_offset))
            elif vue_script and (m_macro := _TS_VUE_MACRO_RE.match(line)):
                end_rel = _find_brace_block_end(lines, idx)
                items.append(OutlineItem(line_no, end_rel + line_offset, "hook", m_macro.group(1), indent=indent_offset))
        elif active_class_end and brace_depth == 1:
            m_meth = _TS_METHOD_RE.match(line)
            if m_meth and m_meth.group(1) not in _TS_KEYWORDS:
                end_rel = _find_brace_block_end(lines, idx)
                sig = f"({_compact(m_meth.group(2), MAX_SIG_LEN)})"
                items.append(OutlineItem(line_no, end_rel + line_offset, "method", m_meth.group(1), sig, indent=indent_offset + 1))

        # 简易花括号深度推进（过滤常见行内注释与字符串）
        scrubbed = re.sub(r"//.*$|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`", "", line)
        brace_depth = max(0, brace_depth + scrubbed.count("{") - scrubbed.count("}"))

    return items


def _parse_vue(text: str) -> tuple[list[OutlineItem], str]:
    lines = text.splitlines()
    items: list[OutlineItem] = []
    idx = 0
    while idx < len(lines):
        m = _VUE_BLOCK_OPEN_RE.match(lines[idx])
        if not m:
            idx += 1
            continue
        tag = m.group(1).lower()
        attrs = m.group(2).strip()
        label_attrs = ""
        if "setup" in attrs.split():
            label_attrs += " setup"
        if "scoped" in attrs.split():
            label_attrs += " scoped"
        close_re = re.compile(rf"^\s*</{tag}\s*>", re.IGNORECASE)
        end_idx = idx
        for j in range(idx + 1, len(lines)):
            if close_re.match(lines[j]):
                end_idx = j
                break
        items.append(OutlineItem(idx + 1, end_idx + 1, "block", f"<{tag}{label_attrs}>", indent=0))
        if tag == "script" and end_idx > idx:
            inner = lines[idx + 1 : end_idx]
            items.extend(_parse_ts_js(inner, line_offset=idx + 1, indent_offset=1, vue_script=True))
        idx = end_idx + 1
    return items, "vue"


def _parse_csharp(text: str) -> tuple[list[OutlineItem], str]:
    lines = text.splitlines()
    items: list[OutlineItem] = []
    type_end_stack: list[int] = []
    in_block_comment = False

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if in_block_comment:
            if "*/" in stripped:
                in_block_comment = False
            continue
        if stripped.startswith("/*"):
            if "*/" not in stripped:
                in_block_comment = True
            continue
        if not stripped or stripped.startswith("//") or stripped.startswith("["):
            continue

        line_no = idx + 1
        while type_end_stack and line_no > type_end_stack[-1]:
            type_end_stack.pop()

        if m_ns := _CS_NS_RE.match(line):
            end_line = _find_brace_block_end(lines, idx, csharp=True)
            items.append(OutlineItem(line_no, end_line, "namespace", m_ns.group(1), indent=0))
            continue

        if m_type := _CS_TYPE_RE.match(line):
            end_line = _find_brace_block_end(lines, idx, csharp=True)
            indent = len(type_end_stack)
            items.append(OutlineItem(line_no, end_line, m_type.group(1), m_type.group(2), indent=indent))
            type_end_stack.append(end_line)
            continue

        if type_end_stack and (m_meth := _CS_METHOD_RE.match(line)):
            name = m_meth.group(1)
            if name not in _CS_KEYWORDS and "=" not in line.split("(", 1)[0]:
                # 排除普通函数调用语句（以 ; 结尾且无 { 或 =>）
                tail_has_body = "{" in line or "=>" in line or (
                    idx + 1 < len(lines) and lines[idx + 1].lstrip().startswith("{")
                )
                if tail_has_body:
                    end_line = _find_brace_block_end(lines, idx, csharp=True)
                    sig = f"({_compact(m_meth.group(2), MAX_SIG_LEN)})"
                    items.append(OutlineItem(line_no, end_line, "method", name, sig, indent=len(type_end_stack)))

    return items, "csharp"


def _parse_markdown(text: str) -> tuple[list[OutlineItem], str]:
    lines = text.splitlines()
    raw_headings: list[tuple[int, int, str]] = []
    in_fence = False
    fence_char = ""
    for idx, line in enumerate(lines, start=1):
        m_fence = _MD_FENCE_RE.match(line)
        if m_fence:
            ch = m_fence.group(1)[0]
            if not in_fence:
                in_fence, fence_char = True, ch
            elif ch == fence_char:
                in_fence = False
            continue
        if in_fence:
            continue
        m_h = _MD_HEADING_RE.match(line)
        if m_h:
            raw_headings.append((idx, len(m_h.group(1)), m_h.group(2).strip()))

    total = len(lines)
    items: list[OutlineItem] = []
    for i, (line_no, level, title) in enumerate(raw_headings):
        end_line = total
        for next_line, next_level, _ in raw_headings[i + 1 :]:
            if next_level <= level:
                end_line = next_line - 1
                break
        items.append(OutlineItem(line_no, max(line_no, end_line), f"h{level}", title, indent=level - 1))
    return items, "markdown"


def _resolve_target_path(root: Path, file_path: str) -> Path:
    candidate = Path(file_path.replace("\\", "/"))
    if not candidate.is_absolute():
        candidate = root / candidate
    return candidate.resolve()


def _display_relpath(root: Path, target: Path) -> str:
    try:
        return target.relative_to(root).as_posix()
    except ValueError:
        return target.as_posix()


def extract_outline_items(path: Path, text: str) -> tuple[list[OutlineItem], str]:
    ext = path.suffix.lower()
    if ext in {".py", ".pyw"}:
        return _parse_python(text)
    if ext == ".vue":
        return _parse_vue(text)
    if ext in TS_JS_EXTENSIONS:
        return _parse_ts_js(text.splitlines()), "ts/js"
    if ext == ".cs":
        return _parse_csharp(text)
    if ext == ".md":
        return _parse_markdown(text)
    return [], ""


def format_outline_output(
    root: Path,
    file_path: str,
    *,
    filter_query: str = "",
    use_regex: bool = False,
    ignore_case: bool = True,
    limit: int = DEFAULT_OUTLINE_LIMIT,
) -> tuple[str, int]:
    """生成单文件结构大纲文本，返回 (output, exit_code)。"""
    target = _resolve_target_path(root, file_path)
    if not target.exists():
        return f"ERROR: file not found: {file_path}", 1
    if not target.is_file():
        return f"ERROR: not a regular file: {file_path}", 2

    ext = target.suffix.lower()
    if ext in BINARY_EXTENSIONS:
        return f"ERROR: binary file not supported: {file_path}", 2

    size = target.stat().st_size
    if size > MAX_FILE_BYTES:
        return f"ERROR: file too large ({size} bytes > {MAX_FILE_BYTES}): {file_path}", 2

    pattern: re.Pattern[str] | None = None
    needle = filter_query.lower() if ignore_case else filter_query
    if filter_query and use_regex:
        flags = re.IGNORECASE if ignore_case else 0
        try:
            pattern = re.compile(filter_query, flags)
        except re.error as exc:
            return f"ERROR: invalid regex {filter_query!r}: {exc}", 2

    text = target.read_text(encoding="utf-8", errors="replace")
    total_lines = len(text.splitlines())
    items, lang = extract_outline_items(target, text)
    if not lang:
        return f"ERROR: unsupported extension {ext!r} (supported: .py/.pyw/.vue/.ts/.tsx/.js/.jsx/.mjs/.cjs/.cs/.md)", 2

    if filter_query:
        filtered: list[OutlineItem] = []
        for item in items:
            haystack = f"{item.kind} {item.name} {item.detail}"
            if pattern is not None:
                if pattern.search(haystack):
                    filtered.append(item)
            else:
                target_str = haystack.lower() if ignore_case else haystack
                if needle in target_str:
                    filtered.append(item)
        items = filtered

    total = len(items)
    shown_items = items if limit <= 0 else items[:limit]
    shown = len(shown_items)

    out_lines: list[str] = []
    for item in shown_items:
        span = f"L{item.line}-L{item.end_line}" if item.end_line > item.line else f"L{item.line}"
        pad = "  " * item.indent
        out_lines.append(f"{span} | {pad}{item.kind} {item.name}{item.detail}")

    rel = _display_relpath(root, target)
    footer = f"[outline] file='{rel}' lang={lang} lines={total_lines} total={total} shown={shown}"
    if shown < total:
        footer += f" (truncated={total - shown})"
    out_lines.append(footer)
    return "\n".join(out_lines), 0


def register_outline_subparser(
    sub: argparse._SubParsersAction,  # type: ignore[type-arg]
    *,
    default_limit: int = DEFAULT_OUTLINE_LIMIT,
) -> None:
    p = sub.add_parser("outline", help="提取单文件类/函数/方法/区块的起止行号大纲")
    p.add_argument("file", help="目标文件路径（相对仓库根或绝对路径）")
    p.add_argument("-f", "--filter", dest="filter", default="", help="按名称/类型/摘要过滤")
    p.add_argument("-r", "--regex", action="store_true", help="将 --filter 按正则表达式解析")
    p.add_argument("-i", "--ignore-case", action="store_true", help="忽略大小写（默认已忽略，兼容保留）")
    p.add_argument("--case-sensitive", action="store_true", help="区分大小写（默认忽略大小写）")
    p.add_argument("--limit", type=int, default=default_limit, help=f"最大输出条数（默认 {default_limit}，0 为不限）")


def dispatch_outline(root: Path, args: argparse.Namespace) -> tuple[str, int]:
    return format_outline_output(
        root,
        args.file,
        filter_query=args.filter,
        use_regex=args.regex,
        ignore_case=not args.case_sensitive,
        limit=args.limit,
    )


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(
        prog="tools/ctx_outline.py",
        description="提取单文件类/函数/方法/区块起止行号大纲",
    )
    parser.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    parser.add_argument("file")
    parser.add_argument("-f", "--filter", dest="filter", default="")
    parser.add_argument("-r", "--regex", action="store_true")
    parser.add_argument("-i", "--ignore-case", action="store_true")
    parser.add_argument("--case-sensitive", action="store_true")
    parser.add_argument("--limit", type=int, default=DEFAULT_OUTLINE_LIMIT)
    args = parser.parse_args(argv)
    output, code = dispatch_outline(Path(args.root).resolve(), args)
    print(output)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
