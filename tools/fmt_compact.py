"""多语言纯格式紧凑化工具：按行宽贪心折为 2~4 行（非逐项展开），Python 统一 2 空格，跳过 C#。"""
from __future__ import annotations

import argparse
import ast
import difflib
import io
import os
import re
import sys
import tokenize
from dataclasses import dataclass
from pathlib import Path

try:
  from . import fmt_compact_verify as _ver
  from . import fmt_compact_web as _web
except ImportError:
  import fmt_compact_verify as _ver
  import fmt_compact_web as _web

_pack_lines = _web._pack_lines
_collapse_blank_lines = _web._collapse_blank_lines
format_ts_like = _web.format_ts_like
format_css = _web.format_css
format_vue = _web.format_vue

SKIP_DIRS = {".git", ".venv", "node_modules", "data", "dist", "__pycache__", ".pytest_cache", "host"}
SUPPORTED_EXTS = {".py", ".ts", ".mts", ".cts", ".js", ".mjs", ".cjs", ".vue", ".css"}
SKIP_EXTS = {".cs"}

@dataclass
class FormatResult:
  path: Path
  changed: bool
  old_lines: int
  new_lines: int
  old_chars: int
  new_chars: int
  error: str | None = None
  diff: str = ""

def _strip_bom_and_norm_lf(raw: str) -> tuple[str, str, bool]:
  bom = "\ufeff" if raw.startswith("\ufeff") else ""
  body = raw[1:] if bom else raw
  body = body.replace("\r\n", "\n").replace("\r", "\n")
  had_final_nl = body.endswith("\n")
  return bom, body, had_final_nl

# ---------------------------------------------------------------------------
# Python：tokenize 驱动的 2 空格重缩进 + 最内层优先贪心折行 + AST/注释双重校验
# ---------------------------------------------------------------------------

def _detect_py_indent_unit(tokens: list[tokenize.TokenInfo]) -> int:
  prev_len = 0
  stack = [0]
  deltas: list[int] = []
  for tok in tokens:
    if tok.type == tokenize.INDENT:
      cur_len = len(tok.string.expandtabs(4))
      if cur_len > prev_len:
        deltas.append(cur_len - prev_len)
      stack.append(cur_len)
      prev_len = cur_len
    elif tok.type == tokenize.DEDENT:
      if len(stack) > 1:
        stack.pop()
      prev_len = stack[-1]
  return min(deltas) if deltas else 4

def _reindent_python(src: str, target_indent: int = 2) -> tuple[str, set[int]]:
  tokens = list(tokenize.generate_tokens(io.StringIO(src).readline))
  unit = _detect_py_indent_unit(tokens)
  protected_rows: set[int] = set()
  for tok in tokens:
    if tok.type == tokenize.STRING and tok.start[0] < tok.end[0]:
      for r in range(tok.start[0] + 1, tok.end[0] + 1):
        protected_rows.add(r)

  # 记录逻辑缩进栈（原始前缀 -> 目标缩进前缀）与每行首 token 的缩进
  raw_stack: list[tuple[str, int]] = [("", 0)]
  line_indent: dict[int, str] = {}
  paren_depth = 0
  stmt_raw_len = 0
  stmt_new_len = 0
  at_line_start = True

  for tok in tokens:
    ttype, tstr, (srow, scol), (_, _), _ = tok
    if ttype == tokenize.INDENT:
      depth = raw_stack[-1][1] + 1
      raw_stack.append((tstr, depth))
      continue
    if ttype == tokenize.DEDENT:
      if len(raw_stack) > 1:
        raw_stack.pop()
      continue
    if ttype in (tokenize.NL, tokenize.NEWLINE):
      at_line_start = True
      continue
    if ttype == tokenize.ENDMARKER:
      continue

    if at_line_start and srow not in protected_rows and srow not in line_indent:
      if paren_depth == 0:
        # 优先在缩进栈里精确匹配，否则按检测到的缩进单位等比缩放
        raw_ws = tstr[:0] if scol == 0 else tok.line[:scol]
        matched = next((d for raw_s, d in reversed(raw_stack) if raw_s == raw_ws), None)
        if matched is not None:
          new_ws = " " * (matched * target_indent)
        else:
          raw_w = len(raw_ws.expandtabs(unit))
          new_ws = " " * (round(raw_w / unit) * target_indent)
        line_indent[srow] = new_ws
        stmt_raw_len = len(raw_ws.expandtabs(unit))
        stmt_new_len = len(new_ws)
      else:
        raw_ws = tok.line[:scol]
        raw_w = len(raw_ws.expandtabs(unit))
        extra = raw_w - stmt_raw_len
        scaled = round(extra / unit) * target_indent if extra > 0 else 0
        line_indent[srow] = " " * (stmt_new_len + max(0, scaled))
      at_line_start = False

    if ttype == tokenize.OP:
      if tstr in "([{":
        paren_depth += 1
      elif tstr in ")]}":
        paren_depth = max(0, paren_depth - 1)

  lines = src.split("\n")
  out: list[str] = []
  for idx, line in enumerate(lines, 1):
    if idx in protected_rows or not line.strip():
      out.append(line if idx in protected_rows else "")
      continue
    new_ws = line_indent.get(idx)
    content = line.lstrip(" \t").rstrip(" \t")
    out.append((new_ws if new_ws is not None else line[: len(line) - len(line.lstrip(" \t"))]) + content)
  return "\n".join(out), protected_rows

def _repack_python_brackets(src: str, max_width: int, indent_unit: int) -> str:
  tokens = list(tokenize.generate_tokens(io.StringIO(src).readline))
  lines = src.split("\n")
  line_starts: list[int] = [0]
  for ln in lines:
    line_starts.append(line_starts[-1] + len(ln) + 1)

  def pos_off(rc: tuple[int, int]) -> int:
    return line_starts[rc[0] - 1] + rc[1]

  # 收集所有跨行成对括号区间，按内部长度升序（最内层优先）筛选不重叠修改
  stack: list[tuple[int, str, tokenize.TokenInfo]] = []
  groups: list[tuple[int, int, str, str, list[tokenize.TokenInfo]]] = []
  for idx, tok in enumerate(tokens):
    if tok.type == tokenize.OP and tok.string in "([{":
      stack.append((idx, tok.string, tok))
    elif tok.type == tokenize.OP and tok.string in ")]}":
      if not stack:
        continue
      open_idx, open_ch, open_tok = stack.pop()
      close_ch = tok.string
      if open_tok.start[0] == tok.end[0]:
        continue
      inner_toks = tokens[open_idx + 1 : idx]
      groups.append((pos_off(open_tok.start), pos_off(tok.end), open_ch, close_ch, inner_toks))

  # 仅处理没有被更内层已改动区间覆盖、且内部无注释/多行字符串/反斜杠续行的安全组
  candidates = sorted(groups, key=lambda g: g[1] - g[0])
  edits: list[tuple[int, int, str]] = []
  edited_ranges: list[tuple[int, int]] = []

  for start_off, end_off, open_ch, close_ch, inner_toks in candidates:
    if any(not (es >= end_off or ee <= start_off) for es, ee in edited_ranges):
      continue
    if any(t.type == tokenize.COMMENT for t in inner_toks):
      continue
    if any(t.type == tokenize.STRING and "\n" in t.string for t in inner_toks):
      continue
    seg = src[start_off:end_off]
    if "\\" in re.sub(r'["\'][^"\']*["\']', "", seg):
      # 存在裸反斜杠续行时保守跳过
      if re.search(r"\\[ \t]*\n", seg):
        continue

    # 切分顶层逗号项（跳过嵌套括号内部逗号）
    items_raw: list[tuple[int, int]] = []
    depth = 0
    item_start = start_off + 1
    had_trailing_comma = False
    for t in inner_toks:
      if t.type == tokenize.OP and t.string in "([{":
        depth += 1
      elif t.type == tokenize.OP and t.string in ")]}":
        depth = max(0, depth - 1)
      elif depth == 0 and t.type == tokenize.OP and t.string == ",":
        items_raw.append((item_start, pos_off(t.start)))
        item_start = pos_off(t.end)
    tail_chunk = src[item_start : end_off - 1]
    if tail_chunk.strip():
      items_raw.append((item_start, end_off - 1))
    else:
      had_trailing_comma = bool(items_raw)

    # 规整每个 item 内部换行与多余缩进（只压缩非字符串空白）
    items: list[str] = []
    skip = False
    for a, b in items_raw:
      # 用 tokenize 区间内文本，若包含跨行空白则收成单空格
      raw_item = src[a:b].strip()
      if not raw_item:
        continue
      compact = _collapse_inline_ws_py(raw_item)
      if compact is None:
        skip = True
        break
      items.append(compact)
    if skip or not items:
      continue

    # 计算所在行前缀与行尾后缀（严格拆分为“开括号前”和“闭括号后”，确保开闭符绝不丢失）
    line_start_off = src.rfind("\n", 0, start_off) + 1
    line_end_off = src.find("\n", end_off)
    if line_end_off == -1:
      line_end_off = len(src)
    before_open = src[line_start_off:start_off]
    after_close = src[end_off:line_end_off]
    line_prefix = before_open + open_ch
    line_suffix = close_ch + after_close
    base_indent = before_open[: len(before_open) - len(before_open.lstrip(" "))]
    cont_indent = base_indent + " " * indent_unit

    # 单元素且自身超宽时（如多行 `and/or` 条件），保留原排版避免产生超长单行
    if len(items) == 1 and len(cont_indent + items[0] + line_suffix) > max_width:
      continue

    # 1 元素圆括号元组必须保留尾随逗号以保 AST 等价
    is_single_tuple = len(items) == 1 and open_ch == "(" and had_trailing_comma
    single_trailing = "," if is_single_tuple else ""
    single_line = line_prefix + ", ".join(items) + single_trailing + line_suffix
    if len(single_line) <= max_width:
      replacement = open_ch + ", ".join(items) + single_trailing + close_ch
    else:
      packed = _pack_lines(line_prefix, items, ", ", line_suffix, cont_indent, max_width, single_trailing)
      joined = "\n".join(packed)
      p_len = len(before_open)
      s_len = len(after_close)
      replacement = joined[p_len : len(joined) - s_len if s_len else len(joined)]
      if not (replacement.startswith(open_ch) and replacement.endswith(close_ch)):
        continue
      if replacement.count("\n") >= seg.count("\n"):
        continue

    if replacement != seg:
      edits.append((start_off, end_off, replacement))
      edited_ranges.append((start_off, end_off))

  if not edits:
    return src
  out = src
  for s, e, rep in sorted(edits, key=lambda x: x[0], reverse=True):
    out = out[:s] + rep + out[e:]
  return out

def _collapse_inline_ws_py(raw_item: str) -> str | None:
  """把 Python 片段内的换行/缩进压为单空格，严格保护字符串内容。"""
  if "\n" not in raw_item:
    return raw_item
  out: list[str] = []
  i, n = 0, len(raw_item)
  while i < n:
    ch = raw_item[i]
    if ch in ('"', "'"):
      quote = raw_item[i : i + 3] if raw_item[i : i + 3] in ('"""', "'''") else ch
      j = i + len(quote)
      while j < n:
        if raw_item[j] == "\\":
          j += 2
          continue
        if raw_item.startswith(quote, j):
          j += len(quote)
          break
        j += 1
      lit = raw_item[i:j]
      if "\n" in lit:
        return None
      out.append(lit)
      i = j
      continue
    if ch in " \t\n":
      while i < n and raw_item[i] in " \t\n":
        i += 1
      # 紧挨括号内侧不留多余空格
      if out and out[-1] in ("(", "[", "{"):
        continue
      if i < n and raw_item[i] in (")", "]", "}", ","):
        continue
      out.append(" ")
      continue
    out.append(ch)
    i += 1
  return "".join(out).strip()

def _py_comments(src: str) -> list[str]:
  return [t.string.strip() for t in tokenize.generate_tokens(io.StringIO(src).readline) if t.type == tokenize.COMMENT]

def format_python(src: str, width: int = 120, indent: int = 2, max_blank: int = 1, verify: bool = True) -> tuple[str, str | None]:
  try:
    orig_ast = ast.dump(ast.parse(src)) if verify else None
    orig_comments = _py_comments(src) if verify else None
  except (SyntaxError, tokenize.TokenError) as exc:
    return src, f"Python 解析失败，已跳过：{exc}"

  try:
    reindented, protected_rows = _reindent_python(src, target_indent=indent)
    collapsed = _collapse_blank_lines(reindented, protected_rows, max_blank=max_blank)
    # 最多迭代 3 轮，让内层收紧后外层能继续合并成 1~4 行
    cur = collapsed
    for _ in range(3):
      nxt = _repack_python_brackets(cur, max_width=width, indent_unit=indent)
      if nxt == cur:
        break
      cur = nxt
    _, final_protected = _reindent_python(cur, target_indent=indent)
    cur = _collapse_blank_lines(cur, final_protected, max_blank=max_blank)
  except (SyntaxError, tokenize.TokenError) as exc:
    return src, f"Python 格式化失败，已跳过：{exc}"

  if verify:
    try:
      if ast.dump(ast.parse(cur)) != orig_ast:
        return src, "AST 校验不一致，已拒绝写入"
      if _py_comments(cur) != orig_comments:
        return src, "注释内容校验不一致，已拒绝写入"
    except (SyntaxError, tokenize.TokenError) as exc:
      return src, f"结果语法校验失败，已拒绝写入：{exc}"
  return cur, None

# ---------------------------------------------------------------------------
# 文件调度、原子写入与 CLI
# ---------------------------------------------------------------------------

def _iter_targets(paths: list[str]) -> list[Path]:
  files: list[Path] = []
  seen: set[Path] = set()
  for raw in paths:
    p = Path(raw)
    if not p.exists():
      continue
    if p.is_file():
      rp = p.resolve()
      if rp.suffix.lower() in SUPPORTED_EXTS and rp.suffix.lower() not in SKIP_EXTS and rp not in seen:
        seen.add(rp)
        files.append(p)
      continue
    for root, dirs, names in os.walk(p):
      dirs[:] = [d for d in sorted(dirs) if d not in SKIP_DIRS]
      root_p = Path(root)
      for name in sorted(names):
        fp = root_p / name
        if fp.suffix.lower() in SUPPORTED_EXTS and fp.suffix.lower() not in SKIP_EXTS:
          rp = fp.resolve()
          if rp not in seen:
            seen.add(rp)
            files.append(fp)
  return files

def _prepare_file(path: Path, args: argparse.Namespace) -> tuple[FormatResult, str, str, list[dict[str, str]]]:
  """在内存中格式化并执行单文件静态校验（Python AST/注释、CSS/Vue/JS 不变量），暂不落盘。"""
  raw = path.read_text(encoding="utf-8")
  bom, body, _ = _strip_bom_and_norm_lf(raw)
  ext = path.suffix.lower()
  verify = not args.no_verify
  ts_items: list[dict[str, str]] = []
  path_key = str(path)

  if ext == ".py":
    new_body, err = format_python(body, width=args.py_width, indent=args.py_indent, max_blank=args.max_blank, verify=verify)
  elif ext == ".vue":
    new_body, err = format_vue(body, ts_width=args.ts_width, css_width=args.css_width, tpl_width=args.tpl_width, max_blank=args.max_blank)
    if err is None and verify and new_body != body:
      err, ts_items = _ver.verify_vue_and_collect_ts(path_key, body, new_body)
  elif ext == ".css":
    new_body, err = format_css(body, width=args.css_width, max_blank=args.max_blank)
    if err is None and verify and new_body != body:
      err = _ver.verify_css(body, new_body)
  else:
    new_body, err = format_ts_like(body, width=args.ts_width, max_blank=args.max_blank)
    if err is None and verify and new_body != body:
      err = _ver.verify_js_comments(body, new_body)
      if err is None:
        ts_items.append({"key": path_key, "name": path_key, "before": body, "after": new_body})

  new_raw = bom + new_body
  changed = (new_raw != raw) and err is None
  diff_txt = ""
  if changed and args.diff:
    diff_txt = "".join(difflib.unified_diff(raw.splitlines(True), new_raw.splitlines(True), fromfile=path_key, tofile=path_key))
  res = FormatResult(path=path, changed=changed, old_lines=len(raw.splitlines()), new_lines=len(new_raw.splitlines()),
    old_chars=len(raw), new_chars=len(new_raw), error=err, diff=diff_txt)
  return res, raw, new_raw, ts_items

def _atomic_write(path: Path, content: str) -> None:
  tmp = path.with_name(f".{path.name}.fmt.tmp")
  tmp.write_text(content, encoding="utf-8", newline="")
  os.replace(tmp, path)

def format_file(path: Path, args: argparse.Namespace) -> FormatResult:
  """单文件便捷入口：含 TS 批量校验（如有）并按 --write 原子写回。"""
  res, _, new_raw, ts_items = _prepare_file(path, args)
  if res.error is None and not args.no_verify and ts_items:
    ts_errs, _ = _ver.verify_ts_batch(ts_items, Path(args.root))
    if str(path) in ts_errs:
      res.error = ts_errs[str(path)]
      res.changed = False
  if res.changed and args.write:
    _atomic_write(path, new_raw)
  return res

def main(argv: list[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description="多语言纯格式紧凑化工具（默认仅预览，不修改文件；跳过 C#）")
  ap.add_argument("paths", nargs="*", help="目标文件或目录（配合 --git-changed 可省略）")
  ap.add_argument("--git-changed", action="store_true", help="仅处理 git 当前新增/修改/重命名文件（增量模式）")
  ap.add_argument("--root", default=".", help="仓库根目录（用于 --git-changed 与定位 TypeScript 解析器）")
  ap.add_argument("--write", action="store_true", help="校验全部通过后原子写回文件（.tmp + os.replace）")
  ap.add_argument("--check", action="store_true", help="若有文件需格式化则返回退出码 1")
  ap.add_argument("--diff", action="store_true", help="输出 unified diff")
  ap.add_argument("--quiet", action="store_true", help="仅输出错误与汇总行")
  ap.add_argument("--py-indent", type=int, default=2, help="Python 缩进空格数（默认 2）")
  ap.add_argument("--py-width", type=int, default=120, help="Python 目标行宽（默认 120）")
  ap.add_argument("--ts-width", type=int, default=120, help="TS/JS/Vue script 目标行宽（默认 120）")
  ap.add_argument("--tpl-width", type=int, default=120, help="Vue template 起始标签目标行宽（默认 120）")
  ap.add_argument("--css-width", type=int, default=140, help="CSS 目标行宽（默认 140）")
  ap.add_argument("--max-blank", type=int, default=1, help="最大连续空行数（默认 1）")
  ap.add_argument("--no-verify", action="store_true", help="跳过 AST/注释/TS 语法等价校验")
  args = ap.parse_args(argv)

  if not args.paths and not args.git_changed:
    ap.error("请指定目标路径，或传入 --git-changed 启用增量模式")
  root = Path(args.root).resolve()
  if args.git_changed:
    targets = _ver.git_changed_targets(root, SUPPORTED_EXTS, SKIP_DIRS, SKIP_EXTS)
    if args.paths:
      explicit = {p.resolve() for p in _iter_targets(args.paths)}
      targets = [p for p in targets if p.resolve() in explicit]
  else:
    targets = _iter_targets(args.paths)

  # 阶段 1：全部在内存中格式化并收集 TS 语法校验批次
  prepared: list[tuple[FormatResult, str]] = []
  ts_batch: list[dict[str, str]] = []
  for fp in targets:
    res, _, new_raw, ts_items = _prepare_file(fp, args)
    prepared.append((res, new_raw))
    ts_batch.extend(ts_items)

  # 阶段 2：单次批量调用本地 TypeScript 解析器校验全部 TS/JS/Vue 脚本改动
  ts_errs: dict[str, str] = {}
  if ts_batch and not args.no_verify:
    ts_errs, ts_ran = _ver.verify_ts_batch(ts_batch, root)
    if not ts_ran and not ts_errs:
      print("[WARN] 未找到本地 ui/node_modules/typescript，已跳过 TS 语法树校验")

  # 阶段 3：汇总并在确认无校验错误后原子落盘
  changed_cnt = err_cnt = 0
  old_l_sum = new_l_sum = old_c_sum = new_c_sum = 0
  for res, new_raw in prepared:
    key = str(res.path)
    if key in ts_errs:
      res.error = ts_errs[key]
      res.changed = False
    old_l_sum += res.old_lines
    new_l_sum += res.new_lines if res.error is None else res.old_lines
    old_c_sum += res.old_chars
    new_c_sum += res.new_chars if res.error is None else res.old_chars
    if res.error:
      err_cnt += 1
      print(f"[ERROR] {res.path}: {res.error}")
      continue
    if res.changed:
      changed_cnt += 1
      if args.write:
        _atomic_write(res.path, new_raw)
      if not args.quiet:
        mode = "WRITE" if args.write else "WOULD"
        dl = res.new_lines - res.old_lines
        dc = res.new_chars - res.old_chars
        print(f"[{mode}] {res.path}: lines {res.old_lines}->{res.new_lines} ({dl:+d}), chars {res.old_chars}->{res.new_chars} ({dc:+d})")
        if res.diff:
          print(res.diff, end="")
  print(f"[fmt] files={len(targets)} changed={changed_cnt} errors={err_cnt} lines={old_l_sum}->{new_l_sum} chars={old_c_sum}->{new_c_sum}")
  if err_cnt:
    return 2
  return 1 if (args.check and changed_cnt) else 0

if __name__ == "__main__":
  sys.exit(main())
