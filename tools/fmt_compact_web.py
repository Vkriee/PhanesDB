"""多语言纯格式紧凑化器（Web 段）：JS/TS、CSS 与 Vue SFC 的贪心折行实现，及共用行打包工具。"""
from __future__ import annotations

import re

def _pack_lines(prefix: str, items: list[str], sep: str, suffix: str, cont_indent: str, max_width: int,
  trailing_sep: str = "") -> list[str]:
  """单行能放下则收成 1 行；超宽则按 max_width 贪心装填成 2~4 行而非逐项竖排。"""
  if not items:
    return [prefix + suffix]
  single = prefix + sep.join(items) + trailing_sep + suffix
  if len(single) <= max_width:
    return [single]

  # 多行时若原始有尾随分隔符（如 Python 尾逗号/CSS 分号），保留在最后一项上
  lines: list[str] = []
  cur = prefix
  first_on_line = True
  item_sep = sep.rstrip()

  for idx, item in enumerate(items):
    is_last = idx == len(items) - 1
    end = (trailing_sep + suffix) if is_last else item_sep
    joiner = "" if first_on_line else " "
    candidate = cur + joiner + item + end
    if len(candidate) <= max_width:
      cur = cur + joiner + item + (trailing_sep + suffix if is_last else item_sep)
      first_on_line = False
      continue
    # 当前行放不下该项：先把已有内容落行，再以 cont_indent 新起一行
    if not first_on_line:
      lines.append(cur)
    elif cur.rstrip():
      lines.append(cur.rstrip())
    cur = cont_indent + item + (trailing_sep + suffix if is_last else item_sep)
    first_on_line = False

  if cur:
    lines.append(cur)
  # 若最后一行仅剩闭合符且可并回上一行，避免孤立括号占行
  if len(lines) >= 2 and suffix and lines[-1].strip() == suffix.strip():
    merged = lines[-2] + suffix
    if len(merged) <= max_width:
      lines[-2] = merged
      lines.pop()
  return lines

def _collapse_blank_lines(text: str, protected_rows: set[int], max_blank: int) -> str:
  """折叠连续空行（跳过受保护的多行字符串/注释/pre 内部行）。"""
  lines = text.split("\n")
  out: list[str] = []
  blank_run = 0
  for idx, line in enumerate(lines, 1):
    if idx in protected_rows:
      out.append(line)
      blank_run = 0
      continue
    if not line.strip():
      blank_run += 1
      if blank_run <= max_blank:
        out.append("")
      continue
    blank_run = 0
    out.append(line)
  return "\n".join(out)

# ---------------------------------------------------------------------------
# JS/TS：状态机词法扫描 + 最内层括号/对象贪心折行（保护字符串/模板/正则/注释）
# ---------------------------------------------------------------------------

_REGEX_PREV_KEYWORDS = {"return", "case", "throw", "typeof", "void", "delete", "in", "of", "yield", "await", "new"}

def _scan_js_tokens(src: str) -> list[tuple[str, int, int]]:
  """轻量词法扫描：返回 (kind, start, end)，kind 为 punct/str/tmpl/comment/ml_comment/regex/word/other。"""
  toks: list[tuple[str, int, int]] = []
  i, n = 0, len(src)
  last_sig: tuple[str, str] | None = None

  while i < n:
    ch = src[i]
    if ch in " \t\n":
      i += 1
      continue
    if ch == "/" and i + 1 < n and src[i + 1] == "/":
      j = src.find("\n", i)
      j = n if j == -1 else j
      toks.append(("comment", i, j))
      i = j
      continue
    if ch == "/" and i + 1 < n and src[i + 1] == "*":
      j = src.find("*/", i + 2)
      j = n if j == -1 else j + 2
      toks.append(("ml_comment", i, j))
      i = j
      continue
    if ch in ("'", '"'):
      j = i + 1
      while j < n:
        if src[j] == "\\":
          j += 2
          continue
        if src[j] == ch:
          j += 1
          break
        j += 1
      toks.append(("str", i, j))
      last_sig = ("str", ch)
      i = j
      continue
    if ch == "`":
      j, depth = i + 1, 0
      while j < n:
        c = src[j]
        if c == "\\":
          j += 2
          continue
        if c == "`" and depth == 0:
          j += 1
          break
        if c == "$" and j + 1 < n and src[j + 1] == "{":
          depth += 1
          j += 2
          continue
        if c == "}" and depth > 0:
          depth -= 1
        j += 1
      toks.append(("tmpl", i, j))
      last_sig = ("tmpl", "`")
      i = j
      continue
    if ch == "/":
      is_regex = (
        last_sig is None
        or (last_sig[0] == "punct" and last_sig[1] in "=([,!|&?:;{}<>+-*%^~")
        or (last_sig[0] == "word" and last_sig[1] in _REGEX_PREV_KEYWORDS)
      )
      if is_regex:
        j, in_cls = i + 1, False
        while j < n and src[j] != "\n":
          if src[j] == "\\":
            j += 2
            continue
          if src[j] == "[":
            in_cls = True
          elif src[j] == "]":
            in_cls = False
          elif src[j] == "/" and not in_cls:
            j += 1
            while j < n and src[j].isalpha():
              j += 1
            break
          j += 1
        toks.append(("regex", i, j))
        last_sig = ("regex", "/")
        i = j
        continue
    if ch in "()[]{},;":
      toks.append(("punct", i, i + 1))
      last_sig = ("punct", ch)
      i += 1
      continue
    if ch.isalpha() or ch in "_$":
      j = i + 1
      while j < n and (src[j].isalnum() or src[j] in "_$"):
        j += 1
      toks.append(("word", i, j))
      last_sig = ("word", src[i:j])
      i = j
      continue
    toks.append(("other", i, i + 1))
    last_sig = ("punct" if ch in "=<>+-*%^~!?&|:" else "other", ch)
    i += 1
  return toks

def _collapse_inline_ws_js(seg: str) -> str | None:
  """将 JS/TS 片段里的换行压缩为空格，严格跳过字符串/模板/注释/正则及多行花括号块。"""
  if "\n" not in seg:
    return seg.strip()
  toks = _scan_js_tokens(seg)
  if any(k == "comment" or ("\n" in seg[s:e] and k in ("tmpl", "ml_comment")) for k, s, e in toks):
    return None
  # 若片段内部仍含跨行 `{ ... }`（如 TS 类型字面量/对象/代码块），禁止外层将其压平
  brace_stack: list[int] = []
  for k, s, e in toks:
    if k == "punct":
      c = seg[s:e]
      if c == "{":
        brace_stack.append(s)
      elif c == "}" and brace_stack:
        bs = brace_stack.pop()
        if "\n" in seg[bs:e]:
          return None
  if brace_stack:
    return None
  out: list[str] = []
  cursor = 0
  for _, s, e in toks:
    gap = seg[cursor:s]
    if gap and out:
      if "\n" in gap:
        prev_c = out[-1][-1]
        next_c = seg[s]
        if prev_c not in "([{" and next_c not in ")]},;":
          out.append(" ")
      else:
        out.append(" " if " " in gap or "\t" in gap else gap)
    out.append(seg[s:e])
    cursor = e
  return "".join(out).strip()

_JS_OBJ_PREV_PUNCT = {"=", "(", "[", ",", ":", "?", "{", "return"}
_JS_OBJ_PREV_WORDS = {"import", "export", "from", "return", "default", "case", "yield", "await", "throw", "as"}

def _is_safe_js_brace_group(src: str, start_s: int, end_e: int, inner: list[tuple[str, int, int]], prev_tok: tuple[str, int, int] | None) -> bool:
  """仅允许对象字面量/导入导出/解构等逗号分隔 `{ ... }`，跳过函数体/接口/TS 类型字面量/控制流块。"""
  if prev_tok is None:
    return False
  pk, ps, pe = prev_tok
  ptxt = src[ps:pe]
  if pk == "punct" and ptxt not in _JS_OBJ_PREV_PUNCT:
    return False
  if pk == "other" and ptxt not in ("=", "?", ":"):
    return False
  if pk == "word" and ptxt not in _JS_OBJ_PREV_WORDS:
    return False
  if pk not in ("punct", "other", "word"):
    return False
  # 检查顶层 `;` 与逗号完整性，并要求除末行外每条顶层行均以 `,` 结尾（精准拦截无逗号 TS 类型字面量）
  depth = 0
  top_commas = 0
  for k, s, e in inner:
    if k == "punct":
      c = src[s:e]
      if c in "([{":
        depth += 1
      elif c in ")]}":
        depth = max(0, depth - 1)
      elif depth == 0 and c == ";":
        return False
      elif depth == 0 and c == ",":
        top_commas += 1
  if top_commas == 0:
    return False
  # 对非末行且不在嵌套括号内的顶层行，若不以 `,` 结尾则视为 TS 类型字段或 ASI 语句，保守跳过
  body_lines = [ln.strip() for ln in src[start_s + 1 : end_e - 1].splitlines() if ln.strip()]
  if len(body_lines) > 1:
    b_depth = 0
    for ln in body_lines[:-1]:
      if b_depth == 0 and not ln.endswith((",", "(", "[", "{", "?", ":", "&&", "||", "+", "-")):
        return False
      for ch in ln:
        if ch in "([{":
          b_depth += 1
        elif ch in ")]}":
          b_depth = max(0, b_depth - 1)
  return True

def _repack_js_once(src: str, max_width: int) -> str:
  toks = _scan_js_tokens(src)
  stack: list[tuple[int, str, int, tuple[str, int, int] | None]] = []
  groups: list[tuple[int, int, str, str, list[tuple[str, int, int]], tuple[str, int, int] | None]] = []

  for idx, (kind, s, e) in enumerate(toks):
    if kind != "punct":
      continue
    ch = src[s:e]
    if ch in "([{":
      prev_tok = toks[idx - 1] if idx > 0 else None
      stack.append((idx, ch, s, prev_tok))
    elif ch in ")]}" and stack:
      open_idx, open_ch, open_s, prev_tok = stack.pop()
      if src.count("\n", open_s, e) == 0:
        continue
      groups.append((open_s, e, open_ch, ch, toks[open_idx + 1 : idx], prev_tok))

  edits: list[tuple[int, int, str]] = []
  edited: list[tuple[int, int]] = []
  for start_s, end_e, open_ch, close_ch, inner, prev_tok in sorted(groups, key=lambda g: g[1] - g[0]):
    if any(not (es >= end_e or ee <= start_s) for es, ee in edited):
      continue
    if open_ch == "{" and not _is_safe_js_brace_group(src, start_s, end_e, inner, prev_tok):
      continue
    if any(k == "comment" for k, _, _ in inner):
      continue
    if any(k in ("tmpl", "ml_comment") and "\n" in src[s:e] for k, s, e in inner):
      continue
    seg = src[start_s:end_e]
    if "\n\n" in seg:
      continue

    items: list[str] = []
    depth = 0
    item_start = start_s + 1
    for k, s, e in inner:
      if k == "punct":
        c = src[s:e]
        if c in "([{":
          depth += 1
        elif c in ")]}":
          depth = max(0, depth - 1)
        elif depth == 0 and c == ",":
          comp = _collapse_inline_ws_js(src[item_start:s])
          if comp is None:
            items = []
            break
          if comp:
            items.append(comp)
          item_start = e
    else:
      tail = src[item_start : end_e - 1]
      if tail.strip():
        comp = _collapse_inline_ws_js(tail)
        if comp is None:
          items = []
        elif comp:
          items.append(comp)
    if not items:
      continue

    line_start = src.rfind("\n", 0, start_s) + 1
    line_end = src.find("\n", end_e)
    line_end = len(src) if line_end == -1 else line_end
    before_open = src[line_start:start_s]
    after_close = src[end_e:line_end]
    pad = " " if open_ch == "{" else ""
    prefix = before_open + open_ch + pad
    suffix = pad + close_ch + after_close
    base_indent = before_open[: len(before_open) - len(before_open.lstrip(" \t"))]
    cont_indent = base_indent + "  "

    if len(items) == 1 and len(cont_indent + items[0] + suffix) > max_width:
      continue

    single = prefix + ", ".join(items) + suffix
    if len(single) <= max_width:
      rep = open_ch + pad + ", ".join(items) + pad + close_ch
    else:
      packed = _pack_lines(prefix, items, ", ", suffix, cont_indent, max_width, "")
      joined = "\n".join(packed)
      p_len = len(before_open)
      s_len = len(after_close)
      rep = joined[p_len : len(joined) - s_len if s_len else len(joined)]
      if not (rep.startswith(open_ch) and rep.endswith(close_ch)):
        continue
      if rep.count("\n") >= seg.count("\n"):
        continue

    if rep != seg:
      edits.append((start_s, end_e, rep))
      edited.append((start_s, end_e))

  if not edits:
    return src
  out = src
  for s, e, rep in sorted(edits, key=lambda x: x[0], reverse=True):
    out = out[:s] + rep + out[e:]
  return out

def format_ts_like(src: str, width: int = 120, max_blank: int = 1) -> tuple[str, str | None]:
  # 记录跨行模板字符串和块注释内部行，防止折叠空行时误伤
  def _protected(text: str) -> set[int]:
    rows: set[int] = set()
    for k, s, e in _scan_js_tokens(text):
      if k in ("tmpl", "ml_comment") and "\n" in text[s:e]:
        r0 = text.count("\n", 0, s) + 1
        r1 = text.count("\n", 0, e) + 1
        rows.update(range(r0 + 1, r1 + 1))
    return rows

  cur = _collapse_blank_lines(src, _protected(src), max_blank=max_blank)
  for _ in range(3):
    nxt = _repack_js_once(cur, max_width=width)
    if nxt == cur:
      break
    cur = nxt
  return _collapse_blank_lines(cur, _protected(cur), max_blank=max_blank), None

# ---------------------------------------------------------------------------
# CSS：梯度/函数参数与短规则单行化，超宽则贪心折为 2~4 行
# ---------------------------------------------------------------------------

def _scan_css_tokens(src: str) -> list[tuple[str, int, int]]:
  toks: list[tuple[str, int, int]] = []
  i, n = 0, len(src)
  while i < n:
    ch = src[i]
    if ch == "/" and i + 1 < n and src[i + 1] == "*":
      j = src.find("*/", i + 2)
      j = n if j == -1 else j + 2
      toks.append(("comment", i, j))
      i = j
      continue
    if ch in ("'", '"'):
      j = i + 1
      while j < n:
        if src[j] == "\\":
          j += 2
          continue
        if src[j] == ch:
          j += 1
          break
        j += 1
      toks.append(("str", i, j))
      i = j
      continue
    if ch in "(){};,":
      toks.append(("punct", i, i + 1))
    i += 1
  return toks

def _split_top_css_raw(seg: str, delim: str) -> list[str]:
  toks = _scan_css_tokens(seg)
  parts: list[str] = []
  depth = 0
  start = 0
  for k, s, e in toks:
    if k != "punct":
      continue
    c = seg[s:e]
    if c == "(":
      depth += 1
    elif c == ")":
      depth = max(0, depth - 1)
    elif depth == 0 and c == delim:
      parts.append(seg[start:s].strip())
      start = e
  parts.append(seg[start:].strip())
  return [p for p in parts if p]

def _split_top_css(seg: str, delim: str) -> list[str]:
  return [re.sub(r"\s+", " ", p).strip() for p in _split_top_css_raw(seg, delim)]

def _format_css_functions(src: str, max_width: int) -> str:
  toks = _scan_css_tokens(src)
  stack: list[tuple[int, int]] = []
  groups: list[tuple[int, int, list[tuple[str, int, int]]]] = []
  for idx, (k, s, e) in enumerate(toks):
    if k != "punct":
      continue
    c = src[s:e]
    if c == "(":
      stack.append((idx, s))
    elif c == ")" and stack:
      oi, os_ = stack.pop()
      if "\n" in src[os_:e]:
        groups.append((os_, e, toks[oi + 1 : idx]))

  edits: list[tuple[int, int, str]] = []
  edited: list[tuple[int, int]] = []
  for os_, oe, inner in sorted(groups, key=lambda g: g[1] - g[0]):
    if any(not (es >= oe or ee <= os_) for es, ee in edited):
      continue
    if any(k == "comment" and "\n" in src[s:e] for k, s, e in inner):
      continue
    seg = src[os_:oe]
    args = _split_top_css(seg[1:-1], ",")
    if not args:
      continue
    line_start = src.rfind("\n", 0, os_) + 1
    line_end = src.find("\n", oe)
    line_end = len(src) if line_end == -1 else line_end
    before_open = src[line_start:os_]
    after_close = src[oe:line_end]
    prefix = before_open + "("
    suffix = ")" + after_close
    base_indent = before_open[: len(before_open) - len(before_open.lstrip(" \t"))]
    single = prefix + ", ".join(args) + suffix
    if len(single) <= max_width:
      rep = "(" + ", ".join(args) + ")"
    else:
      packed = _pack_lines(prefix, args, ", ", suffix, base_indent + "  ", max_width)
      joined = "\n".join(packed)
      p_len = len(before_open)
      s_len = len(after_close)
      rep = joined[p_len : len(joined) - s_len if s_len else len(joined)]
      if not (rep.startswith("(") and rep.endswith(")")):
        continue
      if rep.count("\n") >= seg.count("\n"):
        continue
    if rep != seg:
      edits.append((os_, oe, rep))
      edited.append((os_, oe))

  out = src
  for s, e, rep in sorted(edits, key=lambda x: x[0], reverse=True):
    out = out[:s] + rep + out[e:]
  return out

def _format_css_blocks(src: str, max_width: int) -> str:
  toks = _scan_css_tokens(src)
  stack: list[tuple[int, int]] = []
  edits: list[tuple[int, int, str]] = []
  for idx, (k, s, e) in enumerate(toks):
    if k != "punct":
      continue
    c = src[s:e]
    if c == "{":
      stack.append((idx, s))
    elif c == "}" and stack:
      oi, os_ = stack.pop()
      inner = toks[oi + 1 : idx]
      # 仅压平叶子规则（不含嵌套 `{}` 且内部无跨行注释）
      if any(ik == "punct" and src[is_:ie] in "{}" for ik, is_, ie in inner):
        continue
      if any(ik == "comment" and "\n" in src[is_:ie] for ik, is_, ie in inner):
        continue
      body = src[os_ + 1 : s]
      if "\n" not in body:
        continue
      raw_decls = _split_top_css_raw(body, ";")
      if not raw_decls:
        continue
      # 若某条声明经函数折行后仍多行，说明本身超宽，保留内部换行不强压成超长单行
      if any("\n" in d for d in raw_decls):
        continue
      decls = [re.sub(r"\s+", " ", d).strip() for d in raw_decls]
      # 查找选择器起始行
      line_start = src.rfind("\n", 0, os_) + 1
      sel_part = src[line_start:os_].rstrip()
      base_indent = sel_part[: len(sel_part) - len(sel_part.lstrip(" \t"))]
      single_body = "; ".join(decls) + ";"
      single_line = f"{sel_part} {{ {single_body} }}"
      if len(single_line) <= max_width:
        rep = f"{{ {single_body} }}"
      else:
        packed = _pack_lines(f"{sel_part} {{ ", decls, "; ", " }", base_indent + "  ", max_width, ";")
        if len(packed) >= src[os_:e].count("\n") + 1:
          continue
        rep = "\n".join(packed)[len(sel_part) + 1 :]
      edits.append((os_, e, rep))

  out = src
  for s, e, rep in sorted(edits, key=lambda x: x[0], reverse=True):
    out = out[:s] + rep + out[e:]
  return out

def format_css(src: str, width: int = 140, max_blank: int = 1) -> tuple[str, str | None]:
  cur = _format_css_functions(src, max_width=width)
  cur = _format_css_blocks(cur, max_width=width)
  protected: set[int] = set()
  for k, s, e in _scan_css_tokens(cur):
    if k == "comment" and "\n" in cur[s:e]:
      protected.update(range(cur.count("\n", 0, s) + 2, cur.count("\n", 0, e) + 2))
  return _collapse_blank_lines(cur, protected, max_blank=max_blank), None

# ---------------------------------------------------------------------------
# Vue SFC：顶层三段分治，template 仅折叠多行起始标签内属性，绝不碰节点间空白
# ---------------------------------------------------------------------------

def _split_tag_attrs(attr_str: str) -> list[str]:
  attrs: list[str] = []
  i, n = 0, len(attr_str)
  while i < n:
    while i < n and attr_str[i].isspace():
      i += 1
    if i >= n:
      break
    start = i
    while i < n and not attr_str[i].isspace():
      if attr_str[i] in ('"', "'"):
        q = attr_str[i]
        i += 1
        while i < n and attr_str[i] != q:
          if attr_str[i] == "\\":
            i += 2
            continue
          i += 1
        i += 1 if i < n else 0
      else:
        i += 1
    attrs.append(attr_str[start:i])
  return attrs

def _format_vue_template(tpl: str, max_width: int) -> str:
  out: list[str] = []
  i, n = 0, len(tpl)
  raw_depth = 0
  while i < n:
    if tpl.startswith("<!--", i):
      end = tpl.find("-->", i + 4)
      end = n if end == -1 else end + 3
      out.append(tpl[i:end])
      i = end
      continue
    if tpl[i] != "<":
      out.append(tpl[i])
      i += 1
      continue
    # 关闭标签直接原样保留并维护 pre/textarea 保护
    if tpl.startswith("</", i):
      end = tpl.find(">", i + 2)
      end = n if end == -1 else end + 1
      tag = tpl[i:end]
      if re.match(r"^</\s*(pre|textarea)\b", tag, re.I):
        raw_depth = max(0, raw_depth - 1)
      out.append(tag)
      i = end
      continue
    # 引号感知查找起始标签结尾 `>`
    j = i + 1
    while j < n:
      c = tpl[j]
      if c in ('"', "'"):
        j += 1
        while j < n and tpl[j] != c:
          if tpl[j] == "\\":
            j += 2
            continue
          j += 1
        j += 1 if j < n else 0
        continue
      if c == ">":
        j += 1
        break
      j += 1
    tag = tpl[i:j]
    m_open = re.match(r"^<([A-Za-z][A-Za-z0-9_.:-]*)", tag)
    if m_open and m_open.group(1).lower() in ("pre", "textarea") and not tag.rstrip().endswith("/>"):
      raw_depth += 1
    if raw_depth == 0 and "\n" in tag and m_open:
      name = m_open.group(1)
      self_close = tag.rstrip().endswith("/>")
      suffix = " />" if self_close else ">"
      inner_end = tag.rfind("/>") if self_close else tag.rfind(">")
      attrs = _split_tag_attrs(tag[m_open.end() : inner_end])
      if attrs:
        prev_nl = tpl.rfind("\n", 0, i) + 1
        indent = tpl[prev_nl:i]
        indent = indent if not indent.strip() else ""
        packed = _pack_lines(f"{indent}<{name} ", attrs, " ", suffix, indent + "  ", max_width)
        candidate = "\n".join(packed)[len(indent) :]
        if candidate.count("\n") < tag.count("\n"):
          out.append(candidate)
          i = j
          continue
    out.append(tag)
    i = j
  return "".join(out)

def format_vue(src: str, ts_width: int = 120, css_width: int = 140, tpl_width: int = 120, max_blank: int = 1) -> tuple[str, str | None]:
  """按顶层 <template>/<script>/<style> 分段匹配并分别调用对应格式化器。"""
  out: list[str] = []
  pos, n = 0, len(src)
  while pos < n:
    if src.startswith("<!--", pos):
      end = src.find("-->", pos + 4)
      end = n if end == -1 else end + 3
      out.append(src[pos:end])
      pos = end
      continue
    m = re.compile(r"<(template|script|style)\b[^>]*>", re.I).search(src, pos)
    if not m:
      out.append(src[pos:])
      break
    out.append(src[pos : m.start()])
    tag_name = m.group(1).lower()
    open_tag = m.group(0)
    # 深度匹配对应闭合标签（处理 template 内嵌 <template #slot>）
    depth = 1
    scan = m.end()
    pat = re.compile(rf"<!--[\s\S]*?-->|<(?P<close>/)?{tag_name}\b[^>]*>", re.I)
    close_start = close_end = -1
    for tm in pat.finditer(src, scan):
      if tm.group(0).startswith("<!--") or tm.group(0).rstrip().endswith("/>"):
        continue
      depth += -1 if tm.group("close") else 1
      if depth == 0:
        close_start, close_end = tm.start(), tm.end()
        break
    if close_start == -1:
      out.append(src[m.start() :])
      break
    body = src[m.end() : close_start]
    if tag_name == "script":
      new_body, _ = format_ts_like(body, width=ts_width, max_blank=max_blank)
    elif tag_name == "style":
      new_body, _ = format_css(body, width=css_width, max_blank=max_blank)
    else:
      new_body = _format_vue_template(body, max_width=tpl_width)
    out.append(open_tag + new_body + src[close_start:close_end])
    pos = close_end
  return "".join(out), None
