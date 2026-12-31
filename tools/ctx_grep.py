"""单文件精准行号检索与统一路径过滤辅助模块。"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys
from typing import Any, Callable

if __package__:
  from .ctx_outline_web import parse_vue_sfc_blocks
else:
  _ROOT = Path(__file__).resolve().parent.parent
  if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
  from tools.ctx_outline_web import parse_vue_sfc_blocks

DEFAULT_GREP_LIMIT = 40
DEFAULT_MAX_LINE_LEN = 160
MAX_SCAN_BYTES = 2 * 1024 * 1024
MAX_CONTEXT_LINES = 10

_REGEX_META_CHARS = frozenset("|*+?^$()[]{}")
_VALID_SECTIONS = frozenset({"", "all", "template", "script", "style"})
_LINE_ENTRY_RE = re.compile(r"^(.+?):(\d+) ([|-])(?: (.*))?$")

def compact_file_lines(entries: list[str]) -> list[str]:
  """按连续相同文件分组折叠重复路径：单条保持单行，多条顶部输出一次 `rel:` 后缩进。"""
  out: list[str] = []
  cur_rel: str | None = None
  buf: list[tuple[int, str, str]] = []

  def _flush() -> None:
    nonlocal cur_rel, buf
    if cur_rel is None or not buf:
      return
    if len(buf) == 1:
      ln, sep, text = buf[0]
      out.append(f"{cur_rel}:{ln} {sep} {text}" if text else f"{cur_rel}:{ln} {sep}")
    else:
      out.append(f"{cur_rel}:")
      for ln, sep, text in buf:
        out.append(f"  {ln} {sep} {text}" if text else f"  {ln} {sep}")
    cur_rel = None
    buf = []

  for entry in entries:
    m = _LINE_ENTRY_RE.match(entry)
    if not m:
      _flush()
      out.append(entry)
      continue
    rel, ln_s, sep, text = m.group(1), m.group(2), m.group(3), m.group(4) or ""
    if rel != cur_rel:
      _flush()
      cur_rel = rel
    buf.append((int(ln_s), sep, text))
  _flush()
  return out

IGNORED_DIR_NAMES = frozenset(
  {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist",
    "build", "PhanesDBDB"}
)
IGNORED_REL_PREFIXES: tuple[str, ...] = ("data", "ui/dist", "host/bin", "host/obj")
BINARY_EXTENSIONS = frozenset(
  {".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm", ".exe", ".dll", ".pdb", ".ico", ".riv", ".png", ".jpg", ".jpeg",
    ".webp", ".gif", ".bmp", ".svg", ".mp4", ".mkv", ".webm", ".mov", ".mp3", ".m4a", ".wav", ".flac", ".ogg", ".zip",
    ".7z", ".tar", ".gz", ".woff", ".woff2", ".ttf", ".eot", ".pyc", ".pyo", ".pyd", ".so", ".bin", ".pdf"}
)

def _trim_line(text: str, max_len: int = DEFAULT_MAX_LINE_LEN) -> str:
  compact = text.rstrip("\r\n").strip()
  if len(compact) <= max_len:
    return compact
  return compact[: max_len - 1] + "…"

def compile_file_filter(file_filter: str) -> Callable[[str], bool] | None:
  """编译统一的 --file 路径过滤谓词（支持子串、逗号分隔多文件、`re:` 或含元字符的正则）。"""
  raw = (file_filter or "").strip()
  if not raw:
    return None
  if raw.startswith("re:"):
    expr = raw[3:]
    try:
      pat = re.compile(expr, re.IGNORECASE)
    except re.error as exc:
      raise ValueError(f"invalid --file pattern {raw!r}: {exc}") from exc
    return lambda rel: pat.search(rel) is not None

  segments = [raw] if "{" in raw else raw.split(",")
  matchers: list[Callable[[str], bool]] = []
  for seg in segments:
    token = seg.strip()
    if not token:
      continue
    if any(ch in _REGEX_META_CHARS for ch in token):
      try:
        pat = re.compile(token, re.IGNORECASE)
      except re.error as exc:
        raise ValueError(f"invalid --file pattern {token!r}: {exc}") from exc
      matchers.append(lambda rel, p=pat: p.search(rel) is not None)
    else:
      needle = token.replace("\\", "/").lower()
      matchers.append(lambda rel, n=needle: n in rel.lower())

  if not matchers:
    return None
  return lambda rel: any(m(rel) for m in matchers)

def _is_forbidden_path(target: Path, root: Path) -> str | None:
  """校验目标路径是否命中禁止读取目录或索引文件，命中时返回原因字符串。"""
  try:
    rel = target.relative_to(root).as_posix()
  except ValueError:
    rel = ""

  if rel:
    rel_l = rel.lower()
    if rel_l == "docs/generated/file_index.md":
      return f"forbidden index file: {rel}"
    parts = rel.split("/")
    for part in parts[:-1]:
      if part in IGNORED_DIR_NAMES:
        return f"forbidden directory {part!r}: {rel}"
    for prefix in IGNORED_REL_PREFIXES:
      if rel_l == prefix or rel_l.startswith(prefix + "/"):
        return f"forbidden path prefix {prefix!r}: {rel}"
    if len(parts) >= 3 and parts[0].lower() == "plugins" and parts[2].lower() == "data":
      return f"forbidden plugin data path: {rel}"
  else:
    for part in target.parts[:-1]:
      if part in IGNORED_DIR_NAMES:
        return f"forbidden directory {part!r}: {target.as_posix()}"
  return None

def _resolve_target(root: Path, raw_path: str) -> tuple[Path, str]:
  candidate = Path(raw_path.replace("\\", "/"))
  if not candidate.is_absolute():
    candidate = root / candidate
  resolved = candidate.resolve()
  try:
    display = resolved.relative_to(root).as_posix()
  except ValueError:
    display = resolved.as_posix()
  return resolved, display

def _read_checked_lines(target: Path, root: Path, display: str) -> list[str]:
  if not target.exists():
    raise FileNotFoundError(f"file not found: {display}")
  if not target.is_file():
    raise ValueError(f"not a regular file: {display}")
  reason = _is_forbidden_path(target, root)
  if reason:
    raise ValueError(reason)
  if target.suffix.lower() in BINARY_EXTENSIONS:
    raise ValueError(f"binary file not supported: {display}")
  size = target.stat().st_size
  if size > MAX_SCAN_BYTES:
    raise ValueError(f"file too large ({size} bytes > {MAX_SCAN_BYTES}): {display}")
  raw = target.read_bytes()
  if b"\x00" in raw:
    raise ValueError(f"binary content detected: {display}")
  return raw.decode("utf-8", errors="replace").splitlines()

def _merge_windows(hit_lines: list[int], r_start: int, r_end: int, context: int) -> list[tuple[int, int]]:
  windows: list[tuple[int, int]] = []
  for ln in hit_lines:
    ws = max(r_start, ln - context)
    we = min(r_end, ln + context)
    if windows and ws <= windows[-1][1] + 1:
      windows[-1] = (windows[-1][0], max(windows[-1][1], we))
    else:
      windows.append((ws, we))
  return windows

def search_file_lines(root: Path, files_arg: str, query: str, *, use_regex: bool = False, ignore_case: bool = False,
  section: str = "", context: int = 0, limit: int = DEFAULT_GREP_LIMIT) -> dict[str, Any]:
  """在指定的 1 个或多个已知文件内按行检索关键词/正则，返回精确行号与可选上下文。"""
  if not query:
    raise ValueError("query must not be empty")
  if context < 0:
    raise ValueError(f"context must be >= 0 (got {context})")
  clamped_from: int | None = None
  effective_context = context
  if context > MAX_CONTEXT_LINES:
    effective_context = MAX_CONTEXT_LINES
    clamped_from = context
  sec_norm = (section or "").strip().lower()
  if sec_norm not in _VALID_SECTIONS:
    raise ValueError(f"invalid --section {section!r} (expected: template|script|style)")

  pattern = re.compile(query if use_regex else re.escape(query), re.IGNORECASE if ignore_case else 0)
  raw_paths = [p.strip() for p in (files_arg or "").split(",") if p.strip()]
  if not raw_paths:
    raise ValueError("provide at least one target file path")

  root_resolved = root.resolve()
  targets: list[tuple[Path, str]] = [_resolve_target(root_resolved, p) for p in raw_paths]

  items: list[tuple[str, int, str, str, bool]] = []
  total_hits = 0

  for target, rel in targets:
    lines = _read_checked_lines(target, root_resolved, rel)
    if sec_norm in {"", "all"}:
      ranges = [(1, len(lines))] if lines else []
    else:
      if target.suffix.lower() != ".vue":
        raise ValueError(f"--section {sec_norm!r} only applies to .vue files: {rel}")
      ranges = [(b.start_line, b.end_line) for b in parse_vue_sfc_blocks(lines) if b.tag == sec_norm]

    first_hunk = True
    for r_start, r_end in ranges:
      hits_in_range = [ln for ln in range(r_start, min(r_end, len(lines)) + 1) if pattern.search(lines[ln - 1])]
      if not hits_in_range:
        continue
      total_hits += len(hits_in_range)
      if effective_context == 0:
        for ln in hits_in_range:
          items.append((rel, ln, "|", _trim_line(lines[ln - 1]), False))
      else:
        hit_set = set(hits_in_range)
        for ws, we in _merge_windows(hits_in_range, r_start, min(r_end, len(lines)), effective_context):
          for idx, ln in enumerate(range(ws, we + 1)):
            sep = "|" if ln in hit_set else "-"
            items.append((rel, ln, sep, _trim_line(lines[ln - 1]), idx == 0 and not first_hunk))
          first_hunk = False

  total_lines = len(items)
  shown_items = items if limit <= 0 else items[:limit]
  shown_count = len(shown_items)

  rendered: list[str] = []
  pos = 0
  while pos < shown_count:
    rel = shown_items[pos][0]
    end = pos + 1
    while end < shown_count and shown_items[end][0] == rel:
      end += 1
    if end - pos == 1:
      _, ln, sep, text, _ = shown_items[pos]
      rendered.append(f"{rel}:{ln} {sep} {text}" if text else f"{rel}:{ln} {sep}")
    else:
      rendered.append(f"{rel}:")
      for idx in range(pos, end):
        _, ln, sep, text, hunk_sep = shown_items[idx]
        if idx > pos and hunk_sep:
          rendered.append("  --")
        rendered.append(f"  {ln} {sep} {text}" if text else f"  {ln} {sep}")
    pos = end

  return {"lines": rendered, "total_hits": total_hits, "total_lines": total_lines, "shown_lines": shown_count,
    "files_count": len(targets), "clamped_context_from": clamped_from}

def format_grep_output(root: Path, files_arg: str, query: str, *, use_regex: bool = False, ignore_case: bool = False,
  section: str = "", context: int = 0, limit: int = DEFAULT_GREP_LIMIT) -> tuple[str, int]:
  """格式化单文件/多文件精准行号检索结果，返回 (output, exit_code)。"""
  try:
    res = search_file_lines(root, files_arg, query, use_regex=use_regex, ignore_case=ignore_case, section=section,
      context=context, limit=limit)
  except FileNotFoundError as exc:
    return f"[grep] ERROR: {exc}", 1
  except (ValueError, re.error) as exc:
    return f"[grep] ERROR: {exc}", 2

  out_lines = list(res["lines"])
  shown_count = int(res.get("shown_lines", len(out_lines)))
  truncated = max(0, int(res["total_lines"]) - shown_count)
  summary = (f"[grep] files={res['files_count']} query={query!r} " f"hits={res['total_hits']} shown={shown_count}")
  if truncated:
    summary += f" truncated={truncated} (use --limit or narrower query)"
  clamped_from = res.get("clamped_context_from")
  if clamped_from is not None:
    summary += f" (note: -C {clamped_from} clamped to {MAX_CONTEXT_LINES}; use outline/read_file for larger blocks)"
  out_lines.append(summary)
  return "\n".join(out_lines), 0

def register_grep_subparser(
  sub: argparse._SubParsersAction,  # type: ignore[type-arg]
  *,
  default_limit: int = DEFAULT_GREP_LIMIT,
) -> None:
  p = sub.add_parser("grep", help="在指定单个或多个已知文件内精准查找关键字/正则行号")
  p.add_argument("file", help="目标文件路径（支持逗号分隔 2~5 个已知文件）")
  p.add_argument("query", help="要检索的关键词或正则表达式")
  p.add_argument("-r", "--regex", action="store_true", help="将 query 按正则表达式解析")
  p.add_argument("-i", "--ignore-case", action="store_true", help="忽略大小写")
  p.add_argument("-C", "--context", type=int, default=0, help=f"命中行前后附带预览行数（默认 0，上限 {MAX_CONTEXT_LINES}，超限自动截断）")
  p.add_argument("--section", default="", help="仅限 .vue 文件按区块筛选：template|script|style")
  p.add_argument("--limit", "--max", dest="limit", type=int, default=default_limit, help=f"最大输出行数（默认 {default_limit}，0 为不限）")

def dispatch_grep(root: Path, args: argparse.Namespace) -> tuple[str, int]:
  return format_grep_output(root, args.file, args.query, use_regex=args.regex, ignore_case=args.ignore_case,
    section=args.section, context=args.context, limit=args.limit)

def main(argv: list[str] | None = None) -> int:
  if hasattr(sys.stdout, "reconfigure"):
    try:
      sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
      pass
  parser = argparse.ArgumentParser(prog="tools/ctx_grep.py", description="在指定单个或多个已知文件内精准查找关键字/正则行号")
  parser.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
  parser.add_argument("file")
  parser.add_argument("query")
  parser.add_argument("-r", "--regex", action="store_true")
  parser.add_argument("-i", "--ignore-case", action="store_true")
  parser.add_argument("-C", "--context", type=int, default=0)
  parser.add_argument("--section", default="")
  parser.add_argument("--limit", "--max", dest="limit", type=int, default=DEFAULT_GREP_LIMIT)
  args = parser.parse_args(argv)
  output, code = dispatch_grep(Path(args.root).resolve(), args)
  print(output)
  return code

if __name__ == "__main__":
  raise SystemExit(main())
