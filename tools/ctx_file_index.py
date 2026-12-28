"""检索 docs/generated/file_index.md 的轻量索引查询模块（按路径/职责/红黄灯过滤并截断输出）。"""

from __future__ import annotations

import argparse
from pathlib import Path
import re

FILE_INDEX_RELPATH = Path("docs") / "generated" / "file_index.md"
DEFAULT_LIMIT = 40

FILE_SCOPE_PREFIXES: dict[str, tuple[str, ...]] = {
    "all": (),
    "core": ("core/",),
    "ui": ("ui/src/", "ui/"),
    "plugins": ("plugins/",),
    "tools": ("tools/",),
    "tests": ("tests/",),
    "host": ("host/",),
    "root": (),
}

_ROW_RE = re.compile(r"^\|\s*`([^`]+)`\s*\|\s*([^|]+?)\s*\|\s*(.*)\s*\|$")


def _parse_scopes(scope: str) -> tuple[list[str], str | None]:
    tokens = [part.strip().lower() for part in (scope or "all").split(",") if part.strip()]
    if not tokens:
        return ["all"], None
    invalid = [tok for tok in tokens if tok not in FILE_SCOPE_PREFIXES]
    if invalid:
        valid = "|".join(FILE_SCOPE_PREFIXES.keys())
        return [], f"ERROR: invalid --scope {','.join(invalid)!r} (expected: {valid})"
    return tokens, None


def _matches_scope(relpath: str, scopes: list[str]) -> bool:
    if "all" in scopes:
        return True
    for tok in scopes:
        if tok == "root":
            if "/" not in relpath:
                return True
        elif any(relpath.startswith(prefix) for prefix in FILE_SCOPE_PREFIXES[tok]):
            return True
    return False


def _parse_file_index_rows(text: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for line in text.splitlines():
        m = _ROW_RE.match(line.strip())
        if not m:
            continue
        path, lines_raw, raw_role = m.group(1), m.group(2).strip(), m.group(3).strip()
        if "🔴" in lines_raw:
            level = "red"
        elif "🟡" in lines_raw:
            level = "warn"
        else:
            level = "ok"
        role = raw_role.replace(r"\|", "|")
        rows.append(
            {
                "path": path,
                "lines_raw": lines_raw,
                "level": level,
                "role": role,
            }
        )
    return rows


def format_file_index_output(
    root: Path,
    query: str = "",
    *,
    scope: str = "all",
    use_regex: bool = False,
    ignore_case: bool = True,
    red_only: bool = False,
    warn_only: bool = False,
    limit: int = DEFAULT_LIMIT,
) -> tuple[str, int]:
    """过滤并格式化 docs/generated/file_index.md 表格行，默认截断 ≤ limit 条。"""
    scopes, scope_err = _parse_scopes(scope)
    if scope_err:
        return scope_err, 2

    if not query.strip() and not red_only and not warn_only and "all" in scopes:
        return "ERROR: provide a query or filter (--red / --warn / --scope)", 2

    pattern: re.Pattern[str] | None = None
    needle = query if not ignore_case else query.lower()
    if use_regex and query:
        flags = re.IGNORECASE if ignore_case else 0
        try:
            pattern = re.compile(query, flags)
        except re.error as exc:
            return f"ERROR: invalid regex {query!r}: {exc}", 2

    index_path = root / FILE_INDEX_RELPATH
    if not index_path.is_file():
        return (
            "ERROR: docs/generated/file_index.md not found; run python tools/gen_code_map.py",
            1,
        )

    text = index_path.read_text(encoding="utf-8", errors="replace")
    all_rows = _parse_file_index_rows(text)

    matched: list[dict[str, str]] = []
    for row in all_rows:
        if not _matches_scope(row["path"], scopes):
            continue
        if red_only and row["level"] != "red":
            continue
        if warn_only and row["level"] not in {"warn", "red"}:
            continue
        if query:
            haystack = f"{row['path']} {row['role']}"
            if pattern is not None:
                if not pattern.search(haystack):
                    continue
            else:
                target = haystack if not ignore_case else haystack.lower()
                if needle not in target:
                    continue
        matched.append(row)

    total = len(matched)
    shown_rows = matched if limit <= 0 else matched[:limit]
    shown = len(shown_rows)

    level_label = "red" if red_only else ("warn" if warn_only else "all")
    out_lines = [
        f"{row['path']} | {row['lines_raw']} | {row['role']}"
        for row in shown_rows
    ]
    footer = f"[file] query={query!r} scope={scope} level={level_label} total={total} shown={shown}"
    if shown < total:
        footer += f" (truncated={total - shown})"
    out_lines.append(footer)
    return "\n".join(out_lines), 0


def register_file_subparser(
    sub: argparse._SubParsersAction,  # type: ignore[type-arg]
    *,
    default_limit: int = DEFAULT_LIMIT,
) -> None:
    p = sub.add_parser("file", help="检索 docs/generated/file_index.md（按路径/职责/红黄灯过滤）")
    p.add_argument("query", nargs="?", default="", help="可选关键词（同时匹配路径与职责摘要）")
    p.add_argument("--scope", default="all", help="范围：all|core|ui|plugins|tools|tests|host|root，支持逗号分隔")
    p.add_argument("-r", "--regex", action="store_true", help="将 query 按正则表达式解析")
    p.add_argument("-i", "--ignore-case", action="store_true", help="忽略大小写（默认已忽略，兼容保留）")
    p.add_argument("--case-sensitive", action="store_true", help="区分大小写（默认忽略大小写）")
    p.add_argument("--red", action="store_true", help="仅列出 🔴 红灯巨石文件")
    p.add_argument("--warn", action="store_true", help="列出 🟡 预警与 🔴 红灯文件")
    p.add_argument("--limit", type=int, default=default_limit, help=f"最大输出行数（默认 {default_limit}，0 为不限）")


def dispatch_file(root: Path, args: argparse.Namespace) -> tuple[str, int]:
    return format_file_index_output(
        root,
        args.query,
        scope=args.scope,
        use_regex=args.regex,
        ignore_case=not args.case_sensitive,
        red_only=args.red,
        warn_only=args.warn,
        limit=args.limit,
    )
