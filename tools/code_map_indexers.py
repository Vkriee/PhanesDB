"""机器索引扩展生成器：全仓文件行号职责表与契约章节目录。"""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
from typing import Any

SCAN_SUBDIRS: tuple[str, ...] = (
    "core",
    "ui/src",
    "plugins",
    "host",
    "tools",
    "tests",
)

SOURCE_EXTENSIONS: frozenset[str] = frozenset(
    {".py", ".pyw", ".ts", ".tsx", ".js", ".jsx", ".vue", ".cs", ".css"}
)
ROOT_ENTRY_EXTENSIONS: frozenset[str] = frozenset({".py", ".pyw"})

EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        "__pycache__",
        "node_modules",
        "dist",
        "data",
        "webview2_data",
        "fixtures",
        "assets",
        ".git",
        ".venv",
        "venv",
        ".pytest_cache",
    }
)

# 参照 docs/guides/modularization.md：单文件 C# 宿主、测试、一次性迁移、纯声明/图标/Schema 豁免行数预警
EXEMPT_EXACT_RELPATHS: frozenset[str] = frozenset(
    {
        "ui/src/icons.ts",
        "core/db/schema_sql.py",
    }
)

ROLE_MAX_CHARS: int = 120

_PY_ROLE_COMMENT_RE = re.compile(r"^\s*#\s*@role\s*:\s*(.+?)\s*$", re.IGNORECASE)
_SLASH_ROLE_COMMENT_RE = re.compile(r"^\s*//\s*@role\s*:\s*(.+?)\s*$", re.IGNORECASE)
_HTML_ROLE_COMMENT_RE = re.compile(r"<!--\s*@role\s*:\s*(.+?)\s*-->", re.IGNORECASE | re.DOTALL)
_CSS_ROLE_COMMENT_RE = re.compile(r"/\*\s*@role\s*:\s*(.+?)\s*\*/", re.IGNORECASE | re.DOTALL)
_SECTION_BREAK_RE = re.compile(
    r"^(?:[-*•]\s|\d+[.)]\s|#{1,6}\s|={3,}|-{3,}|(?:用法|目标|说明|注意|参数|示例)\s*[:：])"
)
_NEWLINE_RE = re.compile(r"[\r\n\x0b\x0c\x1c-\x1e\x85\u2028\u2029]+")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")
_VUE_SCRIPT_RE = re.compile(r"<script\b[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL)
_TRAILING_PATH_PAREN_RE = re.compile(
    r"\s*[（(]`?(?:[^\s()（）`]+\.(?:py|pyw|ts|tsx|js|jsx|vue|cs|css)|[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]*)`?[）)]\s*$"
)
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


def _is_exempt_from_line_threshold(relpath: str, ext: str) -> bool:
    if relpath in EXEMPT_EXACT_RELPATHS:
        return True
    if relpath.startswith(("tests/", "tools/migrations/")):
        return True
    if ext == ".cs" and relpath.startswith("host/"):
        return True
    if ext == ".css":
        return True
    return False


def _normalize_role(raw: str, max_chars: int = ROLE_MAX_CHARS) -> str:
    """将提取到的职责摘要清洗为单行（去除全部换行符）、Markdown 安全且 ≤ max_chars 字符的文本。"""
    if not raw:
        return ""
    para_lines: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            if para_lines:
                break
            continue
        if para_lines and _SECTION_BREAK_RE.match(stripped):
            break
        para_lines.append(stripped)
    if not para_lines:
        return ""
    joined = para_lines[0]
    for nxt in para_lines[1:]:
        sep = "" if (_CJK_CHAR_RE.search(joined[-1]) and _CJK_CHAR_RE.search(nxt[0])) else " "
        joined = f"{joined}{sep}{nxt}"
    cleaned = _NEWLINE_RE.sub(" ", joined)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = cleaned.rstrip("。.,，:：;；")
    cleaned = _TRAILING_PATH_PAREN_RE.sub("", cleaned).strip()
    cleaned = cleaned.rstrip("。.,，:：;；")
    if len(cleaned) > max_chars:
        cut = cleaned[: max_chars - 1].rstrip(" 。.,，:：;；、-—（([/与和及")
        cleaned = f"{cut}…" if cut else cleaned[:max_chars]
    return cleaned.replace("|", r"\|")


def _load_legacy_roles(root: Path) -> dict[str, str]:
    """读取过渡期 tools/file_roles_legacy.json，缺失或格式异常时优雅降级为空映射。"""
    legacy_path = root / "tools" / "file_roles_legacy.json"
    if not legacy_path.is_file():
        return {}
    try:
        data = json.loads(legacy_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in data.items():
        if isinstance(k, str) and isinstance(v, str) and v.strip():
            out[k.replace("\\", "/")] = v.strip()
    return out


def extract_file_role(file_path: Path, text: str, legacy_roles: dict[str, str], relpath: str) -> str:
    """按优先级提取单文件职责摘要：文件头 docstring/@role > legacy 映射 > '-'。"""
    ext = file_path.suffix.lower()
    raw = ""

    if ext in {".py", ".pyw"}:
        try:
            tree = ast.parse(text.lstrip("\ufeff"), filename=str(file_path))
            doc = ast.get_docstring(tree)
            if doc:
                raw = doc
        except SyntaxError:
            pass
        if not raw:
            for line in text.splitlines()[:8]:
                m = _PY_ROLE_COMMENT_RE.match(line.lstrip("\ufeff"))
                if m:
                    raw = m.group(1)
                    break
    elif ext in {".ts", ".tsx", ".js", ".jsx", ".cs"}:
        for line in text.splitlines()[:8]:
            m = _SLASH_ROLE_COMMENT_RE.match(line.lstrip("\ufeff"))
            if m:
                raw = m.group(1)
                break
    elif ext == ".vue":
        head = "\n".join(text.splitlines()[:8]).lstrip("\ufeff")
        m = _HTML_ROLE_COMMENT_RE.search(head)
        if m:
            raw = m.group(1)
    elif ext == ".css":
        head = "\n".join(text.splitlines()[:8]).lstrip("\ufeff")
        m = _CSS_ROLE_COMMENT_RE.search(head)
        if m:
            raw = m.group(1)

    if not raw:
        raw = legacy_roles.get(relpath, "")

    normalized = _normalize_role(raw, max_chars=ROLE_MAX_CHARS)
    return normalized if normalized else "-"


def _count_vue_script_lines(text: str) -> int:
    total = 0
    for match in _VUE_SCRIPT_RE.finditer(text):
        body = match.group(1).strip("\r\n")
        if body:
            total += len(body.splitlines())
    return total


def _format_lines_cell(relpath: str, ext: str, total_lines: int, script_lines: int) -> tuple[str, str]:
    """返回 (lines_cell, severity)，severity 为 '' | 'warn' | 'crit'。"""
    if _is_exempt_from_line_threshold(relpath, ext):
        return str(total_lines), ""

    if ext == ".vue":
        if total_lines > 700:
            if script_lines > 300:
                return f"{total_lines} (s:{script_lines}) 🔴", "crit"
            return f"{total_lines} 🔴", "crit"
        if total_lines > 600 or script_lines > 300:
            if script_lines > 300:
                return f"{total_lines} (s:{script_lines}) 🟡", "warn"
            return f"{total_lines} 🟡", "warn"
        return str(total_lines), ""

    if ext in {".py", ".pyw", ".ts", ".tsx", ".js", ".jsx"}:
        if total_lines > 700:
            return f"{total_lines} 🔴", "crit"
        if total_lines > 500:
            return f"{total_lines} 🟡", "warn"

    return str(total_lines), ""


def _collect_source_files(root: Path) -> list[Path]:
    collected: list[Path] = []

    if root.is_dir():
        root_entries = [
            p
            for p in root.iterdir()
            if p.is_file()
            and not p.name.startswith(".")
            and p.suffix.lower() in ROOT_ENTRY_EXTENSIONS
        ]
        root_entries.sort(key=lambda p: p.name.lower())
        collected.extend(root_entries)

    for subdir in SCAN_SUBDIRS:
        base = root / subdir
        if not base.is_dir():
            continue
        sub_files: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(
                d for d in dirnames if d not in EXCLUDED_DIRS and not d.startswith(".")
            )
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                fp = Path(dirpath) / fname
                if fp.suffix.lower() in SOURCE_EXTENSIONS:
                    sub_files.append(fp)
        sub_files.sort(key=lambda p: p.relative_to(root).as_posix().lower())
        collected.extend(sub_files)

    return collected


def generate_file_index(root: Path) -> str:
    """扫描仓库源码文件，生成 docs/generated/file_index.md。"""
    legacy_roles = _load_legacy_roles(root)
    files = _collect_source_files(root)

    rows: list[str] = []
    warn_count = 0
    crit_count = 0
    missing_role_count = 0

    for fp in files:
        relpath = fp.relative_to(root).as_posix()
        ext = fp.suffix.lower()
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            rows.append(f"| `{relpath}` | `READ_ERR` | - |")
            missing_role_count += 1
            continue

        total_lines = len(text.splitlines())
        script_lines = _count_vue_script_lines(text) if ext == ".vue" else 0
        lines_cell, severity = _format_lines_cell(relpath, ext, total_lines, script_lines)
        if severity == "warn":
            warn_count += 1
        elif severity == "crit":
            crit_count += 1

        role = extract_file_role(fp, text, legacy_roles, relpath)
        if role == "-":
            missing_role_count += 1

        rows.append(f"| `{relpath}` | {lines_cell} | {role} |")

    lines = [
        "# Repository File & Line Index",
        "",
        "> Auto-generated by `python tools/gen_code_map.py`. Do not edit manually.",
        "> Thresholds: Py/TS >500 🟡 >700 🔴 | Vue >600 or `<script>` >300 🟡 >700 🔴 (exempt: `host/*.cs`, `tests/`, `tools/migrations/`, pure schema/icon).",
        "",
        f"Files: **{len(files)}** | Warn: **{warn_count}** 🟡 · **{crit_count}** 🔴 | Missing role: **{missing_role_count}**",
        "",
        "| File | Lines | Role |",
        "| :--- | :---: | :--- |",
        *rows,
        "",
    ]
    return "\n".join(lines)


# ============================================================================
# 契约章节目录 (docs/generated/contracts_toc.md)
# ============================================================================

def _extract_contract_headings(md_text: str) -> list[dict[str, Any]]:
    """提取 Markdown 中 ## / ### 标题及其精确起止行号（自动忽略围栏代码块内的伪标题）。"""
    all_lines = md_text.splitlines()
    total = len(all_lines)
    raw_headings: list[dict[str, Any]] = []

    in_fence = False
    fence_char = ""
    fence_len = 0

    for idx, line in enumerate(all_lines, start=1):
        fm = _FENCE_RE.match(line)
        if fm:
            marker = fm.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0
                continue
        if in_fence:
            continue

        hm = _HEADING_RE.match(line)
        if hm:
            hashes, title = hm.group(1), hm.group(2).strip()
            raw_headings.append(
                {
                    "level": len(hashes),
                    "hashes": hashes,
                    "title": title.replace("|", r"\|"),
                    "start": idx,
                    "end": total,
                }
            )

    for i, item in enumerate(raw_headings):
        cur_level = item["level"]
        end_line = total
        for nxt in raw_headings[i + 1 :]:
            if nxt["level"] <= cur_level:
                end_line = nxt["start"] - 1
                break
        while end_line > item["start"] and not all_lines[end_line - 1].strip():
            end_line -= 1
        item["end"] = end_line

    return [item for item in raw_headings if item["level"] in (2, 3)]


def generate_contracts_toc(root: Path) -> str:
    """扫描 docs/contracts/*.md 的 ## / ### 章节，生成 docs/generated/contracts_toc.md。"""
    contracts_dir = root / "docs" / "contracts"
    md_files: list[Path] = []
    if contracts_dir.is_dir():
        md_files = sorted(
            (p for p in contracts_dir.glob("*.md") if p.is_file()),
            key=lambda p: (0 if p.name.lower() == "readme.md" else 1, p.name.lower()),
        )

    rows: list[str] = []
    for md_path in md_files:
        rel = md_path.relative_to(root).as_posix()
        try:
            text = md_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            rows.append(f"| `{rel}` | - | `READ_ERROR` |")
            continue

        headings = _extract_contract_headings(text)
        for h in headings:
            loc = f"{rel}:L{h['start']}-L{h['end']}"
            rows.append(f"| `{loc}` | `{h['hashes']}` | {h['title']} |")

    lines = [
        "# Contracts Table of Contents",
        "",
        "> Auto-generated by `python tools/gen_code_map.py`. Do not edit manually.",
        "> Use `read_file` with `StartLine` / `EndLine` to jump directly to target sections.",
        "",
        f"Contracts: **{len(md_files)}** | Sections: **{len(rows)}**",
        "",
        "| Location | Level | Section |",
        "| :--- | :---: | :--- |",
        *rows,
        "",
    ]
    return "\n".join(lines)
