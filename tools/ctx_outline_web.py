"""Vue 模板/样式与独立 CSS 文件的轻量化结构大纲解析模块。"""

from __future__ import annotations

from dataclasses import dataclass
import re

MAX_LABEL_LEN = 52

_VUE_BLOCK_OPEN_RE = re.compile(r"^<(template|script|style)\b([^>]*)>", re.IGNORECASE)
_HTML_SINGLE_COMMENT_RE = re.compile(r"^\s*<!--\s*(.+?)\s*-->\s*$")
_TPL_OPEN_TAG_RE = re.compile(r"<(template|transition-group|transition|teleport)(?=[\s/>]|$)", re.IGNORECASE)
_TEMPLATE_DIR_RE = re.compile(
  r"(#[A-Za-z0-9_.:-]+|v-slot(?::[A-Za-z0-9_.:-]+)?(?:\s*=\s*\"[^\"]*\"|\s*=\s*'[^']*')?|v-else-if\s*=\s*\"[^\"]*\"|v-else-if\s*=\s*'[^']*'|v-if\s*=\s*\"[^\"]*\"|v-if\s*=\s*'[^']*'|v-for\s*=\s*\"[^\"]*\"|v-for\s*=\s*'[^']*'|(?<![\w:-])v-else(?![\w-]))"
)
_ATTR_VAL_RE = r"""(?:=\s*"([^"]*)"|=\s*'([^']*)'|=\s*([^\s>]+))"""
_TRANSITION_NAME_RE = re.compile(rf"""(?<![\w-])(:?name)\s*{_ATTR_VAL_RE}""")
_TELEPORT_TO_RE = re.compile(rf"""(?<![\w-])(:?to)\s*{_ATTR_VAL_RE}""")
_CSS_AT_RULE_RE = re.compile(r"^@(keyframes|media|supports|layer)\b(.*)", re.IGNORECASE)
_SKIP_COMMENT_RE = re.compile(r"^(?:@role\s*:|eslint|prettier|stylelint|ts-|TODO\b|FIXME\b|NOTE\b|[\s\-=*#_/]+$)",
  re.IGNORECASE)

@dataclass(frozen=True)
class OutlineItem:
  line: int
  end_line: int
  kind: str
  name: str
  detail: str = ""
  indent: int = 0

@dataclass(frozen=True)
class VueSfcBlock:
  tag: str
  attrs: str
  start_line: int
  end_line: int

def _compact(text: str, max_len: int = MAX_LABEL_LEN) -> str:
  single = " ".join(text.split())
  if len(single) <= max_len:
    return single
  return single[: max_len - 1].rstrip() + "…"

def _is_meaningful_comment(text: str) -> bool:
  s = text.strip()
  if len(s) < 2:
    return False
  return not _SKIP_COMMENT_RE.match(s)

def _strip_html_comments_stateful(line: str, in_comment: bool, *, mask_spaces: bool = False) -> tuple[str, bool]:
  """剥离 HTML 注释并保持跨行注释状态，避免注释内标签干扰深度计数。"""
  out: list[str] = []
  pos = 0
  n = len(line)
  while pos < n:
    if in_comment:
      end = line.find("-->", pos)
      if end == -1:
        if mask_spaces:
          out.append(" " * (n - pos))
        return "".join(out), True
      if mask_spaces:
        out.append(" " * (end + 3 - pos))
      pos = end + 3
      in_comment = False
    else:
      start = line.find("<!--", pos)
      if start == -1:
        out.append(line[pos:])
        break
      out.append(line[pos:start])
      if mask_spaces:
        out.append("    ")
      pos = start + 4
      in_comment = True
  return "".join(out), in_comment

def _find_open_tag_end(lines: list[str], start_idx: int, start_col: int) -> tuple[int, int, bool]:
  """引号感知跨行定位标签闭合 `>`，返回 (end_idx, end_col_after_gt, self_closing)。"""
  quote: str | None = None
  limit_idx = min(len(lines), start_idx + 16)
  for idx in range(start_idx, limit_idx):
    line = lines[idx]
    col = start_col if idx == start_idx else 0
    while col < len(line):
      ch = line[col]
      if quote is not None:
        if ch == quote:
          quote = None
      elif ch in ('"', "'"):
        quote = ch
      elif ch == ">":
        before = line[:col].rstrip()
        self_closing = before.endswith("/")
        return idx, col + 1, self_closing
      col += 1
  return start_idx, len(lines[start_idx]), False

def _collect_tag_slice(lines: list[str], start_idx: int, start_col: int, end_idx: int, end_col: int) -> str:
  if start_idx == end_idx:
    return lines[start_idx][start_col:end_col]
  parts = [lines[start_idx][start_col:]]
  for idx in range(start_idx + 1, end_idx):
    parts.append(lines[idx])
  parts.append(lines[end_idx][:end_col])
  return " ".join(parts)

def _find_matching_tag_end(lines: list[str], start_idx: int, start_col: int, tag_name: str, *,
  fallback_col0: bool = False) -> int:
  """从标签开符号 `start_col` 后起，跟踪同名嵌套深度与跨行 HTML 注释返回 1-based 结束行号。"""
  tag_l = tag_name.lower()
  token_re = re.compile(rf"<(/?){re.escape(tag_l)}(?=[\s/>]|$)", re.IGNORECASE)
  end_idx, end_col, self_closing = _find_open_tag_end(lines, start_idx, start_col)
  if self_closing:
    return end_idx + 1

  depth = 1
  in_comment = False
  idx = end_idx
  col_start = end_col
  while idx < len(lines):
    raw_seg = lines[idx][col_start:]
    cleaned, in_comment = _strip_html_comments_stateful(raw_seg, in_comment)
    pos = 0
    while pos < len(cleaned):
      m = token_re.search(cleaned, pos)
      if not m:
        break
      if m.group(1) == "/":
        depth -= 1
        pos = m.end()
        if depth <= 0:
          return idx + 1
      else:
        # 仅在同行能判断是否自闭合；多行开标签视为非自闭合
        gt = cleaned.find(">", m.end())
        is_sc = False
        if gt != -1:
          quote: str | None = None
          real_gt = -1
          for k in range(m.end(), len(cleaned)):
            ch = cleaned[k]
            if quote is not None:
              if ch == quote:
                quote = None
            elif ch in ('"', "'"):
              quote = ch
            elif ch == ">":
              real_gt = k
              break
          if real_gt != -1:
            is_sc = cleaned[:real_gt].rstrip().endswith("/")
            pos = real_gt + 1
          else:
            pos = m.end()
        else:
          pos = m.end()
        if not is_sc:
          depth += 1
    idx += 1
    col_start = 0

  if fallback_col0:
    close_col0 = re.compile(rf"^</{re.escape(tag_l)}\s*>", re.IGNORECASE)
    for j in range(len(lines) - 1, start_idx, -1):
      if close_col0.match(lines[j]):
        return j + 1
  return len(lines)

def parse_vue_sfc_blocks(lines: list[str]) -> list[VueSfcBlock]:
  """解析 Vue 单文件顶层 <template>/<script>/<style> 区块（正确处理嵌套 <template>）。"""
  blocks: list[VueSfcBlock] = []
  idx = 0
  while idx < len(lines):
    m = _VUE_BLOCK_OPEN_RE.match(lines[idx])
    if not m:
      idx += 1
      continue
    tag = m.group(1).lower()
    attrs = m.group(2).strip()
    if tag == "template":
      # 传入 `>` 之前的起始位置 `m.start()` 会匹配自身；这里直接从开标签 `<template` 后扫描，
      # 让 _find_matching_tag_end 按 depth=1 跟踪嵌套闭合。
      end_line = _find_matching_tag_end(lines, idx, m.start() + 1, "template", fallback_col0=True)
    else:
      same_line_close = re.search(rf"</{tag}\s*>", lines[idx][m.end() :], re.IGNORECASE)
      if same_line_close:
        end_line = idx + 1
      else:
        col0_re = re.compile(rf"^</{tag}\s*>", re.IGNORECASE)
        any_re = re.compile(rf"^\s*</{tag}\s*>", re.IGNORECASE)
        col0_hit = -1
        any_hit = -1
        for j in range(idx + 1, len(lines)):
          if col0_re.match(lines[j]):
            col0_hit = j + 1
            break
          if any_hit == -1 and any_re.match(lines[j]):
            any_hit = j + 1
        if col0_hit != -1:
          end_line = col0_hit
        elif any_hit != -1:
          end_line = any_hit
        else:
          end_line = len(lines)
    blocks.append(VueSfcBlock(tag=tag, attrs=attrs, start_line=idx + 1, end_line=end_line))
    idx = max(idx + 1, end_line)
  return blocks

def _extract_attr_label(tag_slice: str, pattern: re.Pattern[str]) -> str:
  m = pattern.search(tag_slice)
  if not m:
    return ""
  attr_name = m.group(1)
  val = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else (m.group(4) or ""))
  return _compact(f"{attr_name}={val}", 36)

def parse_vue_template_anchors(inner_lines: list[str], *, line_offset: int, indent: int = 1) -> list[OutlineItem]:
  """提取 Vue <template> 内的轻量二级地标（区块注释、具名插槽、多行条件模板、过渡与传送门）。"""
  items: list[OutlineItem] = []
  in_comment = False
  for idx, raw_line in enumerate(inner_lines):
    if not in_comment:
      cm = _HTML_SINGLE_COMMENT_RE.match(raw_line)
      if cm:
        comment_text = cm.group(1).strip()
        if _is_meaningful_comment(comment_text):
          ln = line_offset + idx + 1
          items.append(OutlineItem(ln, ln, "section", _compact(comment_text, 52), indent=indent))
        continue

    cleaned, in_comment = _strip_html_comments_stateful(raw_line, in_comment, mask_spaces=True)
    if not cleaned.strip():
      continue

    # 避免匹配闭合标签，只扫描开标签（注释已等宽替换为空格，索引与原文一致）
    for m in _TPL_OPEN_TAG_RE.finditer(cleaned):
      if m.start() > 0 and cleaned[m.start() - 1] == "/":
        continue
      tag_raw = m.group(1)
      tag_l = tag_raw.lower()
      raw_pos = m.start()
      end_open_idx, end_open_col, self_closing = _find_open_tag_end(inner_lines, idx, raw_pos + 1)
      tag_slice = _collect_tag_slice(inner_lines, idx, raw_pos + 1, end_open_idx, end_open_col)
      start_ln = line_offset + idx + 1
      if self_closing:
        end_ln = line_offset + end_open_idx + 1
      else:
        rel_end = _find_matching_tag_end(inner_lines, idx, raw_pos + 1, tag_l)
        end_ln = line_offset + rel_end

      if tag_l == "template":
        dm = _TEMPLATE_DIR_RE.search(tag_slice)
        if not dm:
          continue
        token = dm.group(1).strip()
        if token.startswith("#") or token.startswith("v-slot"):
          items.append(OutlineItem(start_ln, end_ln, "slot", _compact(token, 46), indent=indent))
        elif end_ln > start_ln:
          items.append(OutlineItem(start_ln, end_ln, "tpl", _compact(token, 44), indent=indent))
      elif tag_l in {"transition", "transition-group"}:
        name_lbl = _extract_attr_label(tag_slice, _TRANSITION_NAME_RE)
        label = f"{tag_raw} {name_lbl}" if name_lbl else tag_raw
        items.append(OutlineItem(start_ln, end_ln, "transition", _compact(label, 52), indent=indent))
      elif tag_l == "teleport":
        to_lbl = _extract_attr_label(tag_slice, _TELEPORT_TO_RE)
        label = f"{tag_raw} {to_lbl}" if to_lbl else tag_raw
        items.append(OutlineItem(start_ln, end_ln, "teleport", _compact(label, 52), indent=indent))

  return items

def _css_clean_line(line: str, state: dict[str, object]) -> tuple[str, list[str]]:
  """逐字符过滤 CSS 字符串与注释（跨行保持状态），返回 (去注释/去字符串内容文本, 该行发现的独立注释文本列表)。"""
  out: list[str] = []
  comments: list[str] = []
  pos = 0
  n = len(line)
  in_comment = bool(state["in_comment"])
  quote = state["quote"]
  comment_buf: list[str] = state["comment_buf"]  # type: ignore[assignment]

  while pos < n:
    ch = line[pos]
    if in_comment:
      end = line.find("*/", pos)
      if end == -1:
        comment_buf.append(line[pos:])
        pos = n
      else:
        comment_buf.append(line[pos:end])
        full = "".join(comment_buf)
        comment_buf.clear()
        comments.append(full)
        in_comment = False
        pos = end + 2
    elif quote is not None:
      if ch == "\\":
        pos += 2
      elif ch == quote:
        quote = None
        pos += 1
      else:
        pos += 1
    else:
      if ch == "/" and pos + 1 < n and line[pos + 1] == "*":
        in_comment = True
        pos += 2
      elif ch in ('"', "'"):
        quote = ch
        pos += 1
      else:
        out.append(ch)
        pos += 1

  state["in_comment"] = in_comment
  state["quote"] = quote
  return "".join(out), comments

def parse_css_outline(lines: list[str], *, line_offset: int = 0, indent: int = 0) -> list[OutlineItem]:
  """解析独立 CSS/SCSS/LESS 或 Vue <style> 区块：注释标题、@规则与连续选择器智能分组。"""
  items: list[OutlineItem] = []
  state: dict[str, object] = {"in_comment": False, "quote": None, "comment_buf": []}
  depth = 0
  header_parts: list[str] = []
  header_start_ln = 0
  block_kind = ""
  block_name = ""
  block_start_ln = 0

  pending_style: dict[str, object] | None = None
  had_break = True

  def _flush_style() -> None:
    nonlocal pending_style
    if pending_style is None:
      return
    count = int(pending_style["count"])  # type: ignore[arg-type]
    detail = f" (+{count})" if count > 0 else ""
    items.append(
      OutlineItem(
        line=int(pending_style["start"]),  # type: ignore[arg-type]
        end_line=int(pending_style["end"]),  # type: ignore[arg-type]
        kind="style",
        name=str(pending_style["name"]),
        detail=detail,
        indent=indent,
      )
    )
    pending_style = None

  for idx, raw_line in enumerate(lines):
    ln = line_offset + idx + 1
    if not raw_line.strip() and depth == 0 and not header_parts:
      had_break = True
      continue

    was_in_comment = bool(state["in_comment"])
    cleaned, found_comments = _css_clean_line(raw_line, state)

    if depth == 0 and not header_parts:
      if found_comments and not cleaned.strip():
        first_meaningful = ""
        for c_text in found_comments:
          for c_line in c_text.splitlines():
            cand = c_line.strip(" \t*-=")
            if cand and _is_meaningful_comment(cand):
              first_meaningful = cand
              break
          if first_meaningful:
            break
        if first_meaningful:
          _flush_style()
          items.append(OutlineItem(ln, ln, "section", _compact(first_meaningful, 55), indent=indent))
        had_break = True
        continue
      if was_in_comment and not cleaned.strip():
        had_break = True
        continue

    pos = 0
    while pos < len(cleaned):
      ch = cleaned[pos]
      if depth == 0:
        if ch == "{":
          header = " ".join("".join(header_parts).split()).strip()
          header_parts.clear()
          if not header_start_ln:
            header_start_ln = ln
          am = _CSS_AT_RULE_RE.match(header)
          if am:
            block_kind = am.group(1).lower()
            block_name = _compact(am.group(2).strip() or f"@{block_kind}", 50)
          else:
            first_sel = header.split(",", 1)[0].strip()
            if len(header.split(",")) > 1:
              first_sel = f"{first_sel}, …"
            block_kind = "style"
            block_name = _compact(first_sel or "{...}", 46)
          block_start_ln = header_start_ln
          header_start_ln = 0
          depth = 1
        elif ch == ";":
          header_parts.clear()
          header_start_ln = 0
          had_break = True
        elif not ch.isspace():
          if not header_start_ln:
            header_start_ln = ln
          header_parts.append(ch)
        elif header_parts:
          header_parts.append(" ")
      else:
        if ch == "{":
          depth += 1
        elif ch == "}":
          depth -= 1
          if depth == 0:
            if block_kind == "style":
              if pending_style is not None and not had_break:
                pending_style["end"] = ln
                pending_style["count"] = int(pending_style["count"]) + 1  # type: ignore[arg-type]
              else:
                _flush_style()
                pending_style = {"start": block_start_ln, "end": ln, "name": block_name, "count": 0}
              had_break = False
            else:
              _flush_style()
              items.append(OutlineItem(block_start_ln, ln, block_kind, block_name, indent=indent))
              had_break = True
            block_kind = ""
            block_name = ""
            block_start_ln = 0
      pos += 1

  _flush_style()
  return items
