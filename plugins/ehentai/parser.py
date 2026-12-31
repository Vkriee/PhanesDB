"""
EHentai 三级 HTML 解析器 (plugins/ehentai/parser.py)，基于 Python 标准库 html.parser。
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
import html
from html.parser import HTMLParser
import re
from typing import Any
from urllib.parse import urljoin

_GALLERY_URL_RE = re.compile(r"/g/(\d+)/([0-9a-fA-F]+)/?")
_PAGE_URL_RE = re.compile(r"/s/([0-9a-fA-F]+)/(\d+)-(\d+)")
_LENGTH_PAGES_RE = re.compile(r"(\d+)\s*pages?", re.IGNORECASE)
_POSTED_RE = re.compile(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})")
_NL_RE = re.compile(r"nl\(['\"]([^'\"]+)['\"]\)")
_BG_URL_RE = re.compile(r"url\((['\"]?)(https?://[^)'\"]+)\1\)")
_ARCHIVER_URL_RE = re.compile(r"((?:https?://[^'\"\s<>]+/)?archiver\.php\?[^'\"\s<>]+)", re.IGNORECASE)
_ARCHIVER_KEY_RE = re.compile(r"(?:&amp;|&|\?)or=([^'\"\s<>&]+)", re.IGNORECASE)

_VOID_TAGS = frozenset(
  {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})
_P_CLOSERS = frozenset(
  {"address", "article", "aside", "blockquote", "div", "dl", "fieldset", "footer", "form", "h1", "h2", "h3", "h4", "h5",
    "h6", "header", "hr", "main", "nav", "ol", "p", "pre", "section", "table", "ul"}
)

@dataclass(slots=True)
class _HtmlNode:
  tag: str
  attrs: dict[str, str] = field(default_factory=dict)
  children: list[_HtmlNode | str] = field(default_factory=list)

  def get(self, key: str, default: str | None = None) -> str | None:
    return self.attrs.get(key, default)

  def itertext(self) -> Iterator[str]:
    for child in self.children:
      if isinstance(child, str):
        yield child
      else:
        yield from child.itertext()

  def text(self) -> str:
    return "".join(self.itertext())

  def direct_children(self, tag: str | None = None) -> list[_HtmlNode]:
    return [child for child in self.children if isinstance(child, _HtmlNode) and (tag is None or child.tag == tag)]

  def iter_descendants(self, tag: str | None = None) -> Iterator[_HtmlNode]:
    for child in self.children:
      if isinstance(child, _HtmlNode):
        if tag is None or child.tag == tag:
          yield child
        yield from child.iter_descendants(tag)

  def iter_subtree(self, tag: str | None = None) -> Iterator[_HtmlNode]:
    if tag is None or self.tag == tag:
      yield self
    yield from self.iter_descendants(tag)

class _HtmlTreeBuilder(HTMLParser):
  def __init__(self) -> None:
    super().__init__(convert_charrefs=True)
    self.root = _HtmlNode("#document")
    self._stack: list[_HtmlNode] = [self.root]

  def _pop_if_open_within(self, tags: set[str], stop_tags: set[str]) -> None:
    for idx in range(len(self._stack) - 1, 0, -1):
      cur_tag = self._stack[idx].tag
      if cur_tag in stop_tags:
        return
      if cur_tag in tags:
        del self._stack[idx:]
        return

  def _apply_implicit_close(self, tag: str) -> None:
    if tag in ("td", "th"):
      self._pop_if_open_within({"td", "th"}, {"tr", "table", "tbody", "thead", "tfoot"})
    elif tag == "tr":
      self._pop_if_open_within({"td", "th", "tr"}, {"table", "tbody", "thead", "tfoot"})
    elif tag == "li":
      self._pop_if_open_within({"li"}, {"ul", "ol"})
    elif tag == "a":
      self._pop_if_open_within({"a"}, {"table", "tbody", "tr", "td", "th"})
    elif tag in _P_CLOSERS and len(self._stack) > 1 and self._stack[-1].tag == "p":
      self._stack.pop()

  @staticmethod
  def _make_node(tag: str, attrs: list[tuple[str, str | None]]) -> _HtmlNode:
    attr_map: dict[str, str] = {}
    for k, v in attrs:
      key = k.lower()
      if key not in attr_map:
        attr_map[key] = "" if v is None else v
    return _HtmlNode(tag=tag, attrs=attr_map)

  def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
    tag_l = tag.lower()
    self._apply_implicit_close(tag_l)
    node = self._make_node(tag_l, attrs)
    self._stack[-1].children.append(node)
    if tag_l not in _VOID_TAGS:
      self._stack.append(node)

  def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
    tag_l = tag.lower()
    self._apply_implicit_close(tag_l)
    node = self._make_node(tag_l, attrs)
    self._stack[-1].children.append(node)

  def handle_endtag(self, tag: str) -> None:
    tag_l = tag.lower()
    if tag_l in _VOID_TAGS:
      return
    for idx in range(len(self._stack) - 1, 0, -1):
      if self._stack[idx].tag == tag_l:
        del self._stack[idx:]
        return

  def handle_data(self, data: str) -> None:
    if data:
      self._stack[-1].children.append(data)

def _parse_html_doc(html_text: str) -> _HtmlNode:
  builder = _HtmlTreeBuilder()
  builder.feed(html_text or "")
  builder.close()
  return builder.root

class EHQuotaExhaustedError(RuntimeError):
  """509.gif 图片配额耗尽错误"""

class EHBanError(RuntimeError):
  """IP 临时封禁或 Sad Panda 拒绝访问"""

class EHAuthError(RuntimeError):
  """未登录或 Cookies 失效"""

def check_eh_page_health(html_text: str, *, status_code: int = 200, content_type: str = "") -> None:
  if status_code == 403 or status_code == 429:
    raise EHBanError(f"EHentai 返回状态码 HTTP {status_code}，可能触发了频率限制")
  if content_type.lower().startswith("image/"):
    raise EHBanError("里站返回了图片响应 (Sad Panda)，请检查 igneous Cookie 是否有效")
  low = (html_text or "").lower()
  if "your ip address has been temporarily banned" in low:
    raise EHBanError("IP 已被 EHentai 临时封禁，请立即停止抓取并等待解封")
  if "509.gif" in low:
    raise EHQuotaExhaustedError("触发 509.gif 图片流量配额耗尽，已停止本轮下载")
  if "this page requires you to log on" in low or "you must be logged in" in low:
    raise EHAuthError("EHentai 需要登录态，请在核心配置中点击「更新 Cookies」同步登录信息")

def parse_favorites_page(html_text: str, base_url: str = "https://e-hentai.org") -> dict[str, Any]:
  """
    解析收藏夹页面 (favorites.php?favcat=N)：
    - 0–9 共 10 个收藏夹的自定义名称 (`favcat_names`) 与实时数量 (`favcat_counts`)
    - 当前页全部图集 (`galleries`: [{gid, token, url, title}])
    - 下一页 URL (`next_url`)
    """
  check_eh_page_health(html_text)
  doc = _parse_html_doc(html_text)

  favcat_names: dict[int, str] = {i: f"Favorites {i}" for i in range(10)}
  favcat_counts: dict[int, int] = {}
  fp_nodes = [n for n in doc.iter_descendants("div") if "fp" in (n.get("class") or "").split()]
  cat_idx = 0
  for fp in fp_nodes:
    onclick = fp.get("onclick") or ""
    m_cat = re.search(r"favcat=(\d+)", onclick)
    idx = int(m_cat.group(1)) if m_cat else cat_idx
    if 0 <= idx <= 9:
      divs = fp.direct_children("div")
      if divs:
        name_txt = divs[-1].text().strip()
        if name_txt:
          favcat_names[idx] = name_txt
        # 真实 E-Hentai 收藏夹块为 3 个子 div：[数量, 图标, 名称]
        if len(divs) >= 3:
          cnt_txt = divs[0].text().strip()
          if cnt_txt.isdigit():
            favcat_counts[idx] = int(cnt_txt)
    cat_idx += 1

  galleries: list[dict[str, str]] = []
  seen_gids: set[str] = set()
  for a in doc.iter_descendants("a"):
    if "href" not in a.attrs:
      continue
    href = a.attrs["href"]
    m = _GALLERY_URL_RE.search(href)
    if not m:
      continue
    gid, token = m.group(1), m.group(2)
    if gid in seen_gids:
      continue
    seen_gids.add(gid)
    title_node = next((n for n in a.iter_descendants() if "glink" in (n.get("class") or "")), None)
    title_txt = title_node.text().strip() if title_node is not None else a.text().strip()
    galleries.append(
      {"gid": gid, "token": token, "url": urljoin(base_url, f"/g/{gid}/{token}/"), "title": title_txt or gid})

  next_url: str | None = None
  for a in doc.iter_descendants("a"):
    if a.get("id") in ("dnext", "unext") and "href" in a.attrs:
      cand = a.attrs["href"].strip()
      if cand and cand != "#":
        next_url = urljoin(base_url, cand)
      break

  return {"favcat_names": favcat_names, "favcat_counts": favcat_counts, "galleries": galleries, "next_url": next_url}

def parse_gallery_page(html_text: str, base_url: str = "https://e-hentai.org") -> dict[str, Any]:
  """
    解析图集主页 (/g/{gid}/{token}/?p=N)：
    - title (gn), title_jpn (gj), category, uploader, posted_at, total_pages, cover_url
    - tags: [{namespace, name}]
    - pages: [(page_num, page_url)]
    - next_url: 图集内部翻页链接
    """
  check_eh_page_health(html_text)
  doc = _parse_html_doc(html_text)

  gn = next((n for n in doc.iter_descendants("h1") if n.get("id") == "gn"), None)
  gj = next((n for n in doc.iter_descendants("h1") if n.get("id") == "gj"), None)
  title = gn.text().strip() if gn is not None else ""
  title_jpn = gj.text().strip() if gj is not None else ""

  cat_node = next((n for n in doc.iter_descendants("div") if n.get("id") == "gdc"), None)
  category = cat_node.text().strip() if cat_node is not None else ""

  uploader_node = next((n for n in doc.iter_descendants("div") if n.get("id") == "gdn"), None)
  uploader = uploader_node.text().strip() if uploader_node is not None else ""

  gdd_text = "".join(n.text() for n in doc.iter_descendants("div") if n.get("id") == "gdd")
  m_len = _LENGTH_PAGES_RE.search(gdd_text)
  total_pages = int(m_len.group(1)) if m_len else 0

  posted_at = 0
  m_post = _POSTED_RE.search(gdd_text)
  if m_post:
    try:
      dt = datetime.strptime(m_post.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
      posted_at = int(dt.timestamp())
    except ValueError:
      pass

  cover_url = ""
  gd1_style = "".join(
    sub.attrs["style"]
    for gd1 in doc.iter_descendants("div")
    if gd1.get("id") == "gd1"
    for sub in gd1.iter_descendants("div")
    if "style" in sub.attrs
  )
  m_bg = _BG_URL_RE.search(gd1_style)
  if m_bg:
    cover_url = m_bg.group(2)

  tags: list[dict[str, str]] = []
  seen_tags: set[tuple[str, str]] = set()
  for taglist in doc.iter_descendants("div"):
    if taglist.get("id") != "taglist":
      continue
    for tr in taglist.iter_descendants("tr"):
      tds = tr.direct_children("td")
      if len(tds) < 2:
        continue
      ns = tds[0].text().strip().rstrip(":").lower() or "misc"
      for a in tds[1].iter_descendants("a"):
        t_name = a.text().strip()
        if t_name and (ns, t_name.lower()) not in seen_tags:
          seen_tags.add((ns, t_name.lower()))
          tags.append({"namespace": ns, "name": t_name, "translated_name": ""})

  pages: list[tuple[int, str]] = []
  seen_pnums: set[int] = set()
  for gdt in doc.iter_descendants("div"):
    if gdt.get("id") != "gdt":
      continue
    for a in gdt.iter_descendants("a"):
      if "href" not in a.attrs:
        continue
      href = a.attrs["href"]
      m_p = _PAGE_URL_RE.search(href)
      if not m_p:
        continue
      pnum = int(m_p.group(3))
      if pnum in seen_pnums:
        continue
      seen_pnums.add(pnum)
      pages.append((pnum, urljoin(base_url, href)))
  pages.sort(key=lambda x: x[0])

  if total_pages <= 0 and pages:
    total_pages = max(p[0] for p in pages)

  next_url: str | None = None
  for table in doc.iter_descendants("table"):
    if "ptt" not in (table.get("class") or ""):
      continue
    for container in table.iter_subtree():
      tds = container.direct_children("td")
      if not tds:
        continue
      for a in tds[-1].direct_children("a"):
        if "href" in a.attrs:
          cand = a.attrs["href"].strip()
          if cand and cand != "#":
            next_url = urljoin(base_url, cand)
          break
      if next_url is not None:
        break
    if next_url is not None:
      break

  m_arch_url = _ARCHIVER_URL_RE.search(html_text)
  archiver_url = urljoin(base_url, html.unescape(m_arch_url.group(1).strip())) if m_arch_url else ""
  m_arch = _ARCHIVER_KEY_RE.search(archiver_url or html_text)
  archiver_key = m_arch.group(1).strip() if m_arch else ""

  return {"title": title, "title_jpn": title_jpn, "category": category, "uploader": uploader, "posted_at": posted_at,
    "total_pages": total_pages, "cover_url": cover_url, "archiver_url": archiver_url, "archiver_key": archiver_key,
    "tags": tags, "pages": pages, "next_url": next_url}

def classify_gallery_group(tags: list[dict[str, str]], favcat_name: str) -> tuple[str, str]:
  """
    左侧多级导航栏归类优先级：cosplayer -> artist -> group -> favcat_name。
    返回 (group_type, group_name)。
    """
  for ns in ("cosplayer", "artist", "group"):
    for tg in tags or []:
      if str(tg.get("namespace") or "").lower() == ns and tg.get("name"):
        return ns, str(tg["name"]).strip()
  return "favcat", (favcat_name or "Favorites").strip()

def parse_image_viewer_page(html_text: str) -> dict[str, Any]:
  """
    解析单图查看页 (/s/{token}/{gid}-{page})：
    - image_url: <img id="img" src="...">
    - nl_token: loadfail onclick 中的 nl('...') 参数
    """
  check_eh_page_health(html_text)
  doc = _parse_html_doc(html_text)

  img_url = ""
  for img in doc.iter_descendants("img"):
    if img.get("id") == "img" and "src" in img.attrs:
      img_url = img.attrs["src"].strip()
      break
  if "509.gif" in img_url.lower():
    raise EHQuotaExhaustedError("触发 509.gif 图片流量配额耗尽，已停止本轮下载")

  nl_token = ""
  for a in doc.iter_descendants("a"):
    if a.get("id") == "loadfail" and "onclick" in a.attrs:
      m_nl = _NL_RE.search(a.attrs["onclick"])
      if m_nl:
        nl_token = m_nl.group(1)
      break
  if not nl_token:
    m_nl2 = _NL_RE.search(html_text)
    if m_nl2:
      nl_token = m_nl2.group(1)

  return {"image_url": img_url, "nl_token": nl_token}
