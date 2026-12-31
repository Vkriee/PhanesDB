"""多语言纯格式紧凑化安全校验与 Git 增量筛选：TS 批量语法树检查、CSS/Vue 不变量与增量目标发现。"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

try:
  from . import fmt_compact_web as _web
except ImportError:
  import fmt_compact_web as _web

def _css_snapshot(src: str) -> tuple[list[str], list[str], dict[str, int]]:
  """提取 CSS 注释列表、字符串列表与关键括号计数，用于改写前后等价校验。"""
  toks = _web._scan_css_tokens(src)
  comments: list[str] = []
  strings: list[str] = []
  counts = {"(": 0, ")": 0, "{": 0, "}": 0}
  for k, s, e in toks:
    if k == "comment":
      comments.append(src[s:e].strip())
    elif k == "str":
      strings.append(src[s:e])
    elif k == "punct":
      ch = src[s:e]
      if ch in counts:
        counts[ch] += 1
  return comments, strings, counts

def verify_css(before: str, after: str) -> str | None:
  bc, bs, bn = _css_snapshot(before)
  ac, as_, an = _css_snapshot(after)
  if bc != ac:
    return "CSS 注释内容校验不一致，已拒绝写入"
  if bs != as_:
    return "CSS 字符串字面量校验不一致，已拒绝写入"
  if bn != an:
    return f"CSS 括号计数校验不一致（{bn} != {an}），已拒绝写入"
  return None

def _js_comments(src: str) -> list[str]:
  return [src[s:e].strip() for k, s, e in _web._scan_js_tokens(src) if k in ("comment", "ml_comment")]

def verify_js_comments(before: str, after: str) -> str | None:
  if _js_comments(before) != _js_comments(after):
    return "JS/TS 注释内容校验不一致，已拒绝写入"
  return None

def _extract_raw_blocks(src: str, tag: str) -> list[str]:
  pat = re.compile(rf"<{tag}\b[^>]*>([\s\S]*?)</{tag}\s*>", re.I)
  return [m.group(1) for m in pat.finditer(src)]

def _extract_vue_sections(src: str) -> list[tuple[str, str, str]]:
  """提取顶层 <template>/<script>/<style> 的 (tag_lower, open_tag, inner_body)。"""
  sections: list[tuple[str, str, str]] = []
  pos, n = 0, len(src)
  while pos < n:
    if src.startswith("<!--", pos):
      end = src.find("-->", pos + 4)
      pos = n if end == -1 else end + 3
      continue
    m = re.compile(r"<(template|script|style)\b[^>]*>", re.I).search(src, pos)
    if not m:
      break
    tag_name = m.group(1).lower()
    open_tag = m.group(0)
    depth = 1
    pat = re.compile(rf"<!--[\s\S]*?-->|<(?P<close>/)?{tag_name}\b[^>]*>", re.I)
    close_start = close_end = -1
    for tm in pat.finditer(src, m.end()):
      if tm.group(0).startswith("<!--") or tm.group(0).rstrip().endswith("/>"):
        continue
      depth += -1 if tm.group("close") else 1
      if depth == 0:
        close_start, close_end = tm.start(), tm.end()
        break
    if close_start == -1:
      break
    sections.append((tag_name, open_tag, src[m.end() : close_start]))
    pos = close_end
  return sections

def _html_comments(src: str) -> list[str]:
  return [m.group(0).strip() for m in re.finditer(r"<!--[\s\S]*?-->", src)]

def _template_attr_tokens(tpl: str) -> list[tuple[str, list[str]]]:
  """按顺序抽取模板内所有起始标签名与规范化属性集合，防折叠丢失或截断属性。"""
  items: list[tuple[str, list[str]]] = []
  i, n = 0, len(tpl)
  while i < n:
    if tpl.startswith("<!--", i):
      end = tpl.find("-->", i + 4)
      i = n if end == -1 else end + 3
      continue
    if tpl[i] != "<" or tpl.startswith("</", i):
      i += 1
      continue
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
    if m_open:
      self_close = tag.rstrip().endswith("/>")
      inner_end = tag.rfind("/>") if self_close else tag.rfind(">")
      attrs = _web._split_tag_attrs(tag[m_open.end() : inner_end])
      items.append((m_open.group(1), attrs))
    i = j
  return items

def verify_vue_and_collect_ts(path_key: str, before: str, after: str) -> tuple[str | None, list[dict[str, str]]]:
  """校验 Vue 注释、pre/textarea 原文、模板属性及样式不变量，并收集脚本供 TS 批量校验。"""
  if _html_comments(before) != _html_comments(after):
    return "Vue HTML 注释校验不一致，已拒绝写入", []
  b_secs = _extract_vue_sections(before)
  a_secs = _extract_vue_sections(after)
  if len(b_secs) != len(a_secs):
    return "Vue 顶层分段数量变化，已拒绝写入", []

  ts_items: list[dict[str, str]] = []
  for idx, ((bt, bo, bb), (at, ao, ab)) in enumerate(zip(b_secs, a_secs)):
    if bt != at or bo != ao:
      return "Vue 顶层标签属性变化，已拒绝写入", []
    if bt == "script":
      err = verify_js_comments(bb, ab)
      if err:
        return err, []
      if bb != ab:
        ts_items.append({"key": path_key, "name": f"{path_key}#script{idx}", "before": bb, "after": ab})
    elif bt == "style":
      err = verify_css(bb, ab)
      if err:
        return err, []
    else:
      for raw_tag in ("pre", "textarea"):
        if _extract_raw_blocks(bb, raw_tag) != _extract_raw_blocks(ab, raw_tag):
          return f"Vue <{raw_tag}> 原文变化，已拒绝写入", []
      if _template_attr_tokens(bb) != _template_attr_tokens(ab):
        return "Vue template 标签或属性列表不一致，已拒绝写入", []
  return None, ts_items

_TS_BATCH_SCRIPT = r"""
const ts = require(process.argv[1]);
let data = '';
process.stdin.on('data', c => data += c);
process.stdin.on('end', () => {
  const items = JSON.parse(data);
  const errs = {};
  for (const it of items) {
    const kind = /\.(js|mjs|cjs)$/i.test(it.name) ? ts.ScriptKind.JS : ts.ScriptKind.TS;
    const sb = ts.createSourceFile(it.name, it.before, ts.ScriptTarget.ESNext, true, kind);
    const sa = ts.createSourceFile(it.name, it.after, ts.ScriptTarget.ESNext, true, kind);
    const db = (sb.parseDiagnostics || []).map(d => ts.flattenDiagnosticMessageText(d.messageText, '\n'));
    const da = (sa.parseDiagnostics || []).map(d => ts.flattenDiagnosticMessageText(d.messageText, '\n'));
    if (da.length > db.length) {
      errs[it.key] = `TS 语法校验新增错误（${db.length}->${da.length}）：${da[0]}`;
    } else if (da.length > 0 && JSON.stringify(da) !== JSON.stringify(db)) {
      errs[it.key] = `TS 语法诊断变化：${da[0]}`;
    }
  }
  process.stdout.write(JSON.stringify(errs));
});
"""

def find_ts_module(root: Path) -> Path | None:
  for candidate in (root / "ui" / "node_modules" / "typescript", Path.cwd() / "ui" / "node_modules" / "typescript"):
    if candidate.is_dir():
      return candidate.resolve()
  return None

def verify_ts_batch(items: list[dict[str, str]], root: Path) -> tuple[dict[str, str], bool]:
  """批量用本地 TypeScript 解析器比对改写前后语法诊断；返回 (失败映射, 是否实际执行了 TS 校验)。"""
  if not items:
    return {}, True
  ts_mod = find_ts_module(root)
  if ts_mod is None:
    return {}, False
  try:
    proc = subprocess.run(["node", "-e", _TS_BATCH_SCRIPT, str(ts_mod)], input=json.dumps(items), text=True,
      encoding="utf-8", capture_output=True, timeout=60)
  except (OSError, subprocess.SubprocessError) as exc:
    return {it["key"]: f"调用 TypeScript 解析器失败：{exc}" for it in items}, False
  if proc.returncode != 0:
    msg = (proc.stderr or proc.stdout or "未知错误").strip().splitlines()[0]
    return {it["key"]: f"TypeScript 批量校验进程失败：{msg}" for it in items}, False
  return json.loads(proc.stdout or "{}"), True

def git_changed_targets(root: Path, supported_exts: set[str], skip_dirs: set[str], skip_exts: set[str]) -> list[Path]:
  """从 git status 收集当前新增/修改/重命名文件（含未跟踪文件），跳过删除、C# 与排除目录。"""
  proc = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "-z", "-uall"], capture_output=True,
    check=False)
  if proc.returncode != 0:
    err = proc.stderr.decode("utf-8", errors="replace").strip()
    raise RuntimeError(f"无法读取 git 变更列表：{err}")
  entries = proc.stdout.decode("utf-8", errors="surrogateescape").split("\0")
  files: list[Path] = []
  seen: set[Path] = set()
  i = 0
  while i < len(entries):
    entry = entries[i]
    i += 1
    if len(entry) < 4:
      continue
    status = entry[:2]
    rel_str = entry[3:]
    # 重命名/拷贝（R/C）在 -z 模式下后面紧跟一条原路径，需跳过
    if status[0] in ("R", "C") or status[1] in ("R", "C"):
      i += 1
    if "D" in status:
      continue
    fp = (root / rel_str)
    if not fp.is_file():
      continue
    ext = fp.suffix.lower()
    if ext not in supported_exts or ext in skip_exts:
      continue
    rel_parts = Path(rel_str).parts[:-1]
    if any(part in skip_dirs for part in rel_parts):
      continue
    rp = fp.resolve()
    if rp not in seen:
      seen.add(rp)
      files.append(fp)
  return sorted(files)
